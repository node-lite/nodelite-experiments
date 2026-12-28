#!/usr/bin/env python3
"""NodeLite Rev.4 review probes for e634d08 and follow-up revisions.

python3 -B check_nodelite_rev4.py /path/to/v3
Optional: --frozen-dir FOLDER --exp6-json FILE --only server|archive|tables
Run with the target project's FastAPI, Pydantic and TestClient dependencies,
Node.js with node:test and TAP, and tar. No GPU, Docker, network or root needed.
Uses temporary fixtures and archived results only. Does not run the CPU matrix.
Nonzero exit = at least one failed or unexecuted probe. Passing is not proof of
the five-backend protocol. Update schema-specific checks after interface changes.
"""
import argparse
import importlib.util
import io
import json
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
results = []


def check(name, ok, **details):
    row = {"check": name, "ok": bool(ok), **details}
    results.append(row)
    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)


def module(name):
    spec = importlib.util.spec_from_file_location(name, v3 / "scripts" / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(v3), *sys.path]):
        spec.loader.exec_module(m)
    return m


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def server_checks():
    from nodelite_v3.server import EvalItemRequest, JobEvalCoordinator, ServerJobConfig, create_app
    node = shutil.which("node")
    if not node or not shutil.which("tar"):
        raise RuntimeError("Need node and tar in PATH")
    print(json.dumps({"python": platform.python_version(),
                      "node": subprocess.check_output([node, "-v"], text=True).strip()}))
    with tempfile.TemporaryDirectory(prefix="nl4-review-") as td:
        root = Path(td)
        src = root / "source"
        src.mkdir()
        (src / "sample.cjs").write_text(
            """const {test} = require('node:test');
const assert = require('node:assert/strict');
test.skip('protected_skipped', () => { assert.fail('not invoked'); });
test('helper_pass', () => { assert.equal(2 + 2, 4); });
""", encoding="utf-8")
        tb = root / "fixture.tar"
        with tarfile.open(tb, "w") as archive:
            archive.add(src / "sample.cjs", arcname="sample.cjs")
        cmd = "node --test --test-reporter=tap sample.cjs"
        tap = subprocess.run(cmd.split(), cwd=src, text=True, capture_output=True, check=True).stdout
        if not all(x in tap for x in ["protected_skipped", "# SKIP", "# pass 1", "# skipped 1"]):
            raise RuntimeError("TAP fixture did not produce the intended one-pass/one-skip result")
        item = dict(task_id="fixture", source_dir=str(src),
                    profile={"tarball_path": str(tb), "profile_id": "dev/fixture@a", "roots": []})

        def req(rid, target="helper_pass"):
            return EvalItemRequest(rollout_id=rid, **item, test_cmd=cmd,
                                   required_test_ids=[target], min_executed_tests=1)

        def coordinator(name, budget):
            return JobEvalCoordinator(ServerJobConfig(
                name, "tarball_js", root / name, budget_bytes=budget, fg_concurrency=2, backend_mode="mock"))

        c = coordinator("normal", 64 * 1024**2)
        try:
            ok = c.evaluate_item(req("positive"))
            check("real_target_runs", ok.status == "PASS" and ok.reward == 1, status=ok.status)
            r = c.evaluate_item(req("skip", "protected_skipped"))
            check("skip_is_not_a_protected_pass", r.status not in {"PASS", "FAIL"} and r.reward == 0,
                  status=r.status, reward=r.reward, reported=r.executed_tests, tap_pass=1, tap_skipped=1)
            try:
                r = c.evaluate_item(EvalItemRequest(rollout_id="empty", **item))
                check("no_test_is_not_a_pass", r.status not in {"PASS", "FAIL"} and r.reward == 0,
                      status=r.status, reward=r.reward, executed=r.executed_tests)
            except ValueError as exc:
                check("no_test_is_not_a_pass", True, rejected=str(exc)[:140])
            before = c.metrics_snapshot()["valid_traj_total"]
            batch = c.evaluate_batch([req("same"), req("same")])
            unique = c.metrics_snapshot()["valid_traj_total"] - before
            check("one_trajectory_for_duplicate_id", batch["valid_traj_count"] == unique == 1,
                  valid_in_batch=batch["valid_traj_count"], change_in_unique_count=unique)
            try:
                import fastapi
                import pydantic
                from fastapi.testclient import TestClient
                print(json.dumps({"fastapi": fastapi.__version__, "pydantic": pydantic.__version__}))
                app = create_app(c)
                with TestClient(app, raise_server_exceptions=False) as client:
                    def response(key, r):
                        check(key, r.status_code == 200, code=r.status_code,
                              detail=r.text[:170] if r.status_code != 200 else "")
                    response("http_health", client.get("/health"))
                    response("http_register_json", client.post("/window/register", json=[item]))
                    response("http_batch_json", client.post("/batch/eval", json=[vars(req("http"))]))
                    response("http_openapi", client.get("/openapi.json"))
            except Exception as exc:
                check("http_setup", False, error=repr(exc)[:280])
        finally:
            c.close()
        actual = tb.stat().st_blocks * 512
        budget = min(4096, actual - 1)
        if budget < 1:
            raise RuntimeError("Cannot measure test archive block allocation")
        c = coordinator("tiny", budget)
        try:
            r = c.evaluate_item(req("too_big"))
            check("oversize_tar_not_a_ready_hit", not r.cache_hit, budget=budget, allocated=actual,
                  cache_hit=r.cache_hit, status=r.status,
                  note="An allowed uncached stream must be charged as a miss.")
        finally:
            c.close()


def archive_checks():
    m = load(frozen / "manifest.json")
    pre = load(frozen / "preflight.json")
    e = load(args.exp6_json)
    src = (v3 / "scripts/icml_exp6_correctness_and_adversarial.py").read_text()
    forced = bool(re.search(r"&&\s*false\b", src))
    catalogs = {}
    for eco, count in [("js", 29), ("python", 8), ("cpp", 8)]:
        ps = load(frozen / Path(m["catalogs"][eco]).name)["profiles"]
        catalogs[eco] = ps
        pairs = e["table_6a_tri_language"][eco]["pairs"]
        ids = {p["profile_id"] for p in ps}
        keys = {(r["profile_id"], r["polarity"]) for r in pairs}
        check("profile_coverage_" + eco, len(ids) == len(ps) == count and len(pairs) == count * 2
              and keys == {(pid, tag) for pid in ids for tag in ["pos", "neg"]},
              profiles=len(ids), pairs=len(pairs))
        no_delete = {p["profile_id"] for p in ps if not p.get("artifact_neg_delete")}
        neg = [r for r in pairs if r["polarity"] == "neg" and r["profile_id"] in no_delete]
        check("no_forced_negative_" + eco, not (forced and neg), fallback_in_source=forced,
              no_delete=len(neg), both_rc_1=sum(r["nl_rc"] == r["ref_rc"] == 1 for r in neg),
              note="Static check for the Rev.4 fallback. Manually verify actual mutation and failing assertion.")
    # Rebuild the manifest in a temporary directory from the *same* archived observations.
    # Neither the catalog builder nor the measurement code may call a remote command here.
    fm = module("icml_freeze_catalogs_and_budgets")
    with tempfile.TemporaryDirectory(prefix="nl4-freeze-") as td:
        root = Path(td)
        def refusal(*a, **kw):
            raise RuntimeError("External commands disabled for manifest-only replay")
        with (patch.object(fm, "ROOT", root), patch.object(fm, "FROZEN_DIR", root),
              patch.object(fm, "STREAMS_DIR", root), patch.object(sys, "argv", ["freeze"]),
              patch.object(fm, "build_frozen_catalogs", return_value=catalogs),
              patch.object(fm, "measure_working_set_and_preflight", side_effect=lambda eco, *a: pre[eco]),
              patch.object(subprocess, "Popen", side_effect=refusal), redirect_stdout(io.StringIO())):
            fm.main()
        again = load(root / "manifest.json")
        for k in ("js", "python", "cpp"):
            new = again["budgets_by_ecosystem"][k]["B_med"]
            old = m["budgets_by_ecosystem"][k]["B_med"]
            check("rebuild_B_med_" + k, new == old, replayed=new, frozen=old,
                  largest_B7=pre[k]["max_single_b7_bytes"])
        check("rebuild_docker_digest", bool(m.get("docker_base_digest")) and
              again.get("docker_base_digest") == m["docker_base_digest"],
              replay_has_digest=bool(again.get("docker_base_digest")))
    runner = module("icml_exp2_exp3_runner")
    specs = runner.build_run_specs(m, [2028, 2029, 2030], {"all"})
    check("cpu_schedule", len(specs) == len({s["run_id"] for s in specs}) == 204, n=len(specs))
    routes = sorted({s["runner"] for s in specs if s["eco"] == "python" and
                     "MiniSandbox" in s["run_id"]})
    check("official_label_not_routed_to_tarball_js", "tarball_js" not in routes,
          routes=routes, note="Inspect the official implementation or label an adaptation explicitly.")


def table_checks():
    t = module("icml_rebuild_tables")
    seeds = [2028, 2029, 2030]

    def render(rows):
        d = {}
        for method, seed, wall in rows:
            rid = f"js_Bmed_F1_{method}_s{seed}"
            d[rid] = dict(run_id=rid, seed=seed, wall_s=wall, status="OK", n_tasks=87, completed=87,
                          tests_passed=87, budget_respected=True, leftover_overlay_mounts=0,
                          budget_bytes=100, peak_ledger_committed_bytes=90)
        line = next(line for line in t.render_table_2a(d, seeds, "Bmed").splitlines()
                    if line.startswith("| NodeLite"))
        return [s.strip() for s in line.strip("|").split("|")][-2:]

    control = render([(method, seed, wall) for seed in seeds for method, wall in
                      [("B7_P2_GDSF", 100), ("NodeLite_V3", 10), ("P2_RG_W_GDSF", 20)]])
    check("table_paired_control", "10.00" in control[0] and "-50.0" in control[1], cells=control)
    cells = render([("B7_P2_GDSF", 2028, 100), ("NodeLite_V3", 2029, 10), ("P2_RG_W_GDSF", 2030, 20)])
    check("no_speedup_without_common_seed", not any(re.search(r"\d", x) for x in cells),
          common_seeds=0, printed=cells, synthetic=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("v3", type=Path)
    ap.add_argument("--frozen-dir", type=Path)
    ap.add_argument("--exp6-json", type=Path)
    ap.add_argument("--only", choices=["server", "archive", "tables"])
    args = ap.parse_args()
    v3 = args.v3.resolve()
    if not (v3 / "nodelite_v3/server.py").is_file():
        ap.error("Provide the v3 directory containing nodelite_v3 and scripts")
    sys.path.insert(0, str(v3))
    frozen = args.frozen_dir or v3 / "results/icml2027_frozen"
    args.exp6_json = args.exp6_json or v3 / "results/icml2027_final/exp6_correctness_adversarial.json"
    for name, fn in (("server", server_checks), ("archive", archive_checks), ("tables", table_checks)):
        if args.only and args.only != name:
            continue
        try:
            fn()
        except Exception as exc:
            check(name + "_not_completed", False, error=repr(exc)[:400])
    failed = [r["check"] for r in results if not r["ok"]]
    print(json.dumps({"checks": len(results), "failed": len(failed), "names": failed}))
    sys.exit(1 if failed else 0)
