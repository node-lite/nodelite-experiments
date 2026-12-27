"""Batch HTTP Execution Server for NodeLite V3 (Rev. 3.1 Section 6.1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import NodeLiteConfig
from .engine import NodeLiteEngine
from .models import TaskRequest


def create_app(engine: NodeLiteEngine):
    """Create a FastAPI app exposing /health, /window/register, /batch/{create,exec,evaluate,close}."""
    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel

    app = FastAPI(title="NodeLite V3 Execution Server")

    class WindowItem(BaseModel):
        task_id: str
        profile: dict[str, Any]
        source_dir: str
        release_ts: float = 0.0

    class CreateReq(BaseModel):
        profile: dict[str, Any]
        source_dir: str
        bug_patch: str = ""

    class ExecReq(BaseModel):
        sandbox_id: str
        cmd: str
        timeout: int = 120

    class CloseReq(BaseModel):
        sandbox_ids: list[str]

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "allocated_bytes": engine.rg.total_allocated_bytes(),
            "reserved_bytes": engine.p2.ledger.total_reserved_bytes(),
            "budget_bytes": engine.cfg.cache_budget_bytes,
            "active_pins": engine.rg.total_active_pins(),
            "metrics": engine.p2.metrics,
        }

    @app.post("/window/register")
    def register_window(items: list[WindowItem]):
        tasks = []
        for it in items:
            plan = engine.resolve_profile(it.profile, Path(it.source_dir))
            tasks.append(TaskRequest(task_id=it.task_id, plan=plan, release_ts=it.release_ts))
        engine.register_window(tasks)
        return {"registered": len(tasks)}

    @app.post("/batch/create")
    def batch_create(reqs: list[CreateReq]):
        out = []
        for r in reqs:
            plan = engine.resolve_profile(r.profile, Path(r.source_dir))
            handle, hit, wait_ms = engine.acquire_sandbox(plan, bug_patch=r.bug_patch)
            out.append({"sandbox_id": handle.sandbox_id, "cache_hit": hit, "wait_ms": round(wait_ms, 2)})
        return {"sandboxes": out}

    @app.post("/batch/exec")
    def batch_exec(reqs: list[ExecReq]):
        out = []
        for r in reqs:
            handle = engine._active_sandboxes.get(r.sandbox_id)
            if handle is None:
                raise HTTPException(status_code=404, detail=f"Unknown sandbox_id: {r.sandbox_id}")
            er = engine.exec_in_sandbox(handle, r.cmd, timeout=r.timeout)
            out.append({"sandbox_id": r.sandbox_id, "rc": er.rc, "stdout": er.stdout, "stderr": er.stderr, "wall_ms": round(er.wall_ms, 2)})
        return {"results": out}

    @app.post("/batch/close")
    def batch_close(req: CloseReq):
        closed = []
        for sid in req.sandbox_ids:
            ms = engine.release_sandbox(sid)
            closed.append({"sandbox_id": sid, "cleanup_ms": round(ms, 2)})
        return {"closed": closed}

    return app
