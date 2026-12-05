"""Run manager: starts the LangGraph workflow in background threads, persists metadata,
resumes paused runs when the teacher decides."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import config
from .a2a_client import GroundingVerifierClient
from .graph import build_graph
from .publisher import publish_to_n8n
from .rag import Index


class RunManager:
    def __init__(self, backend=None, verifier=None, publisher=None):
        config.RUNS_DIR.mkdir(exist_ok=True)
        config.OUTPUT_DIR.mkdir(exist_ok=True)
        self.index = Index(config.DOCS_DIR)
        if backend is None:
            from .agents import CrewBackend
            backend = CrewBackend()
        conn = sqlite3.connect(str(config.RUNS_DIR / "checkpoints.sqlite"), check_same_thread=False)
        self.graph = build_graph(backend, verifier or GroundingVerifierClient(), publisher or publish_to_n8n,
                                 self.index, SqliteSaver(conn))
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.lock = threading.Lock()

    # ------------------------------------------------------------ metadata
    def _meta_path(self, rid):
        return config.RUNS_DIR / rid / "meta.json"

    def meta(self, rid: str) -> dict:
        p = self._meta_path(rid)
        if not p.exists():
            raise KeyError(rid)
        return json.loads(p.read_text())

    def update_meta(self, rid: str, **kw) -> dict:
        with self.lock:
            m = self.meta(rid)
            m.update(kw)
            self._meta_path(rid).write_text(json.dumps(m, indent=2, ensure_ascii=False))
            return m

    def list(self) -> list[dict]:
        out = []
        for p in sorted(config.RUNS_DIR.glob("*/meta.json"), reverse=True):
            m = json.loads(p.read_text())
            out.append({k: m.get(k) for k in ("run_id", "created_at", "status", "request")})
        return sorted(out, key=lambda m: m["created_at"], reverse=True)

    # ------------------------------------------------------------ lifecycle
    def start(self, request: dict) -> str:
        rid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        (config.RUNS_DIR / rid).mkdir(parents=True)
        self._meta_path(rid).write_text(json.dumps({
            "run_id": rid, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": "running",
            "request": request, "error": None, "email": {}}, indent=2))
        self.pool.submit(self._drive, rid, {"run_id": rid, "request": request, "teacher_round": 0, "log": []})
        return rid

    def approve(self, rid: str, decision: dict) -> None:
        if self.get(rid)["status"] != "pending_approval":
            raise ValueError("run is not waiting for approval")
        self.update_meta(rid, status="running")
        self.pool.submit(self._drive, rid, Command(resume=decision))

    def _drive(self, rid: str, graph_input):
        cfg = {"configurable": {"thread_id": rid}}
        try:
            self.graph.invoke(graph_input, cfg)
            vals = self.graph.get_state(cfg).values
            self.update_meta(rid, status=vals.get("status", "running"))
            if vals.get("publish"):
                m = self.meta(rid)
                self.update_meta(rid, email={**m.get("email", {}), "publish": vals["publish"]})
        except Exception as e:
            self.update_meta(rid, status="failed", error=f"{type(e).__name__}: {e}")

    def get(self, rid: str) -> dict:
        m = self.meta(rid)
        st = self.graph.get_state({"configurable": {"thread_id": rid}})
        v = st.values or {}
        status = m["status"]          # kept in step with the graph by _drive()/approve()
        return {
            "run_id": rid, "status": status, "error": m.get("error"), "request": m["request"], "created_at": m["created_at"],
            "packet": v.get("packet"), "final": v.get("final"), "log": v.get("log", []),
            "evidence_gaps": v.get("evidence_gaps", []), "email": m.get("email", {}),
        }
