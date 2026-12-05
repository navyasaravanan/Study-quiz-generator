"""A2A specialist agent: "Grounding Verifier", run as its OWN process.

Implements the A2A JSON-RPC binding (stdlib only):
  GET  /.well-known/agent-card.json   -> Agent Card (discovery)
  POST /                              -> JSON-RPC 2.0: message/send, tasks/get
Run:  python -m app.a2a_server
"""
from __future__ import annotations

import json
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config
from .rag import Index
from .verifier import verify_batch

PORT = config.get_int("A2A_PORT", 9100)
HOST = config.get("A2A_HOST", "127.0.0.1")
INDEX = Index(config.DOCS_DIR)
TASKS: dict[str, dict] = {}


def agent_card() -> dict:
    return {
        "protocolVersion": "0.3.0",
        "name": "Grounding Verifier",
        "description": "Checks that quiz questions and study notes are supported by the course documents "
                       "(quote present in the cited passage, answer terms present). Deterministic, no LLM.",
        "url": f"http://{HOST}:{PORT}/",
        "preferredTransport": "JSONRPC",
        "version": "1.0.0",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [{
            "id": "verify_grounding",
            "name": "Verify grounding",
            "description": "Input: data part {skill:'verify_grounding', items:[{id,kind,chunk_id,quote,claim,answer?}]}. "
                           "Output: data artifact with a verdict per item.",
            "tags": ["rag", "verification", "citations"],
        }],
    }


def _rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def handle_rpc(req: dict) -> dict:
    rid = req.get("id")
    method = req.get("method")
    if req.get("jsonrpc") != "2.0" or not method:
        return _rpc_error(rid, -32600, "Invalid Request")
    if method == "message/send":
        msg = (req.get("params") or {}).get("message") or {}
        data = next((p.get("data") for p in msg.get("parts", []) if p.get("kind") == "data"), None)
        if not data or data.get("skill") != "verify_grounding":
            return _rpc_error(rid, -32602, "Expected a data part with skill 'verify_grounding'")
        items = data.get("items")
        if not isinstance(items, list):
            return _rpc_error(rid, -32602, "'items' must be a list")
        results = verify_batch(INDEX, items)
        task_id = str(uuid.uuid4())
        task = {
            "kind": "task",
            "id": task_id,
            "contextId": msg.get("contextId") or str(uuid.uuid4()),
            "status": {"state": "completed", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            "artifacts": [{
                "artifactId": str(uuid.uuid4()),
                "name": "grounding-report",
                "parts": [{"kind": "data", "data": {
                    "results": results,
                    "documents_indexed": INDEX.documents(),
                }}],
            }],
        }
        TASKS[task_id] = task
        return {"jsonrpc": "2.0", "id": rid, "result": task}
    if method == "tasks/get":
        tid = (req.get("params") or {}).get("id")
        if tid in TASKS:
            return {"jsonrpc": "2.0", "id": rid, "result": TASKS[tid]}
        return _rpc_error(rid, -32001, "Task not found")
    return _rpc_error(rid, -32601, f"Method not found: {method}")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            return self._send(200, agent_card())
        if self.path == "/health":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(200, _rpc_error(None, -32700, "Parse error"))
        self._send(200, handle_rpc(req))

    def log_message(self, fmt, *args):  # quiet
        pass


def serve():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"A2A Grounding Verifier listening on http://{HOST}:{PORT}  (docs: {config.DOCS_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    serve()
