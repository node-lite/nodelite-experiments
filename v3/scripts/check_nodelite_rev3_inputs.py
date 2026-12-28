#!/usr/bin/env python3
"""Offline NodeLite V3 cache correctness checks (GPT exact script)."""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile

sys.dont_write_bytecode = True
CASES = ("js", "py", "cpp")


def exe(name):
    p = shutil.which(name)
    if not p:
        raise FileNotFoundError("missing tool: " + name)
    return os.path.abspath(p)


def wheel(directory, version):
    stem = "nlprobe-" + version
    info = stem + ".dist-info/"
    files = {
        "nlprobe/__init__.py": f"VALUE = {version[0]}\n",
        info+"WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        info+"METADATA": f"Metadata-Version: 2.1\nName: nlprobe\nVersion: {version}\n\n",
    }
    records = []
    with zipfile.ZipFile(directory / (stem + "-py3-none-any.whl"), "w") as archive:
        for name, content in files.items():
            b = content.encode()
            digest = base64.urlsafe_b64encode(hashlib.sha256(b).digest()).decode().rstrip("=")
            records.append(f"{name},sha256={digest},{len(b)}")
            entry = zipfile.ZipInfo(name)
            archive.writestr(entry, b)
        archive.writestr(zipfile.ZipInfo(info+"RECORD"),
                         "\n".join(records+[info+"RECORD,,"])+"\n")


def fixture(case, root, value):
    root.mkdir()
    if case == "js":
        (root/"package.json").write_text(json.dumps({
            "name":"nl-offline-example","version":"1.0.0","private":True,
            "scripts":{"postinstall":"node setup.cjs"}}))
        (root/"setup.cjs").write_text(
            "const fs = require('node:fs'); fs.mkdirSync('node_modules',{recursive:true});"
            "fs.writeFileSync('node_modules/answer.txt',String(require('./helper.cjs')));\n")
        (root/"helper.cjs").write_text(f"module.exports={value};\n")
        bindirs = os.pathsep.join(dict.fromkeys(str(Path(exe(n)).parent) for n in ["node","npm"]))
        cmd = ('PATH='+shlex.quote(bindirs)+':"$PATH" npm install --offline --ignore-scripts=false '
               '--no-fund --no-audit --no-update-notifier --package-lock=false')
        version = subprocess.check_output([exe("node"),"-p","process.versions.node"],text=True).strip()
        return "javascript", "npm", cmd, "cat node_modules/answer.txt", {"node_version":version}
    if case == "py":
        exe("uv")
        (root/"requirements.txt").write_text("-r base.txt\n")
        (root/"base.txt").write_text(f"nlprobe=={value}.0\n")
        for v in ("1.0","2.0"):
            wheel(root, v)
        return ("python", "uv",
                "uv pip install --python .venv/bin/python --offline --no-index --find-links . -r requirements.txt",
                ".venv/bin/python -I -c 'import nlprobe; print(nlprobe.VALUE)'",
                {"python_version":sys.executable})
    compiler = exe("g++")
    (root/"config.h.in").write_text(f"#define VALUE {value}\n")
    (root/"main.cpp").write_text('#include "config.h"\n#include <cstdio>\nint main(){std::printf("%d",VALUE);}\n')
    (root/"Makefile").write_text(
        "all:\n\tmkdir -p build\n\tcp config.h.in build/config.h\n\t"+
        shlex.quote(compiler)+" -Ibuild main.cpp -o build/answer\n")
    return "cpp","make","make","./build/answer",{}


def run_case(case, root):
    from nodelite_v3.config import NodeLiteConfig
    from nodelite_v3.engine import NodeLiteEngine
    a, b = root/"a", root/"b"
    lang, pm, command, check, extra = fixture(case, a, 1)
    fixture(case, b, 2)
    changed = sorted(p.name for p in a.iterdir() if p.read_bytes() != (b/p.name).read_bytes())
    if len(changed) != 1:
        raise RuntimeError("fixture must differ in only one file")
    def run(store, sequence, exact=True):
        cfg = NodeLiteConfig(store_root=store,cache_budget_bytes=512*1024**2,
                             backend_mode="mock",bg_workers=0,enable_p2=False,
                             use_whole_tree_view=False,enable_rg_exact=exact,
                             enable_rg_incremental=False,enable_costdb_dispatch=False,use_ccache=False)
        eng = NodeLiteEngine(cfg)
        results = []
        try:
            if case == "py":
                original = eng.p2._python_build_env
                def env(*args, **kwargs):
                    e = original(*args, **kwargs)
                    e["PATH"] = str(Path(exe("uv")).parent)+os.pathsep+e["PATH"]
                    e.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_NO_CONFIG="1")
                    return e
                eng.p2._python_build_env = env
            for source in sequence:
                profile = dict(owner="fixture",repo=case,commit=source.name,
                               profile_id="fixture/"+case+"@"+source.name,
                               language=lang,package_manager=pm,
                               roots=[{"dependency_root":".","install_commands":[command]}], **extra)
                plan = eng.resolve_profile(profile, source)
                h, hit, _ = eng.acquire_sandbox(plan)
                try:
                    out = eng.exec_in_sandbox(h, check, timeout=30)
                    if out.rc:
                        raise RuntimeError(out.stderr[-500:])
                    results.append(dict(commit=source.name,dep=plan.ordered_node_ids[0],
                                        hit=hit,value=out.stdout.strip()))
                finally:
                    eng.release_sandbox(h.sandbox_id)
        finally:
            eng.close()
        if eng.rg.total_active_pins() or eng.p2.ledger.total_reserved_bytes():
            raise RuntimeError("pin or reservation leak")
        return results
    first, repeat, warm = run(root/"shared", [a,a,b])
    cold, = run(root/"independent", [b])
    ref_a, ref_b = run(root/"commit-keyed", [a,b], exact=False)
    if [first["value"],repeat["value"],cold["value"],ref_a["value"]] != ["1","1","2","1"]:
        raise RuntimeError("control outputs do not match fixture")
    return dict(case=case,changed=changed[0],first_A=first,repeat_A=repeat,
                warm_B=warm,cold_B=cold,exact_off_B=ref_b,
                correct=warm["value"]==cold["value"]==ref_b["value"],
                same_input_hit=repeat["hit"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo",type=Path, help="repository root or v3 directory")
    parser.add_argument("--case", choices=CASES,action="append",help="repeat to select languages")
    opts = parser.parse_args()
    base = opts.repo.resolve()
    if (base/"v3"/"nodelite_v3").is_dir():
        base = base/"v3"
    if not (base/"nodelite_v3"/"engine.py").is_file():
        parser.error("missing nodelite_v3/engine.py")
    sys.path.insert(0,str(base))
    errors = failures = 0
    for case in opts.case or CASES:
        try:
            with tempfile.TemporaryDirectory(prefix="nl-closure-") as td:
                result = run_case(case,Path(td))
                failures += int(not result["correct"])
        except Exception as exc:
            errors += 1
            result = dict(case=case, error=type(exc).__name__,detail=str(exc)[:700])
        print(json.dumps(result,ensure_ascii=False),flush=True)
    print(json.dumps(dict(cases=len(opts.case or CASES),incorrect=failures,errors=errors)))
    return 2 if errors else int(failures>0)


if __name__ == "__main__":
    sys.exit(main())
