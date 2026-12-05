"""Minimal A2A client (stdlib): discover the Agent Card, then call message/send."""
from __future__ import annotations

import json
import urllib.request
import uuid

from . import config


class A2AError(RuntimeError):
    pass


def _http(url: str, payload: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # network, timeout, bad JSON
        raise A2AError(f"A2A call to {url} failed: {e}") from e


class GroundingVerifierClient:
    SKILL = "verify_grounding"

    def __init__(self, base_url: str | None = None):
        self.base = (base_url or config.get("A2A_URL", "http://127.0.0.1:9100")).rstrip("/")

    def discover(self) -> dict:
        card = _http(f"{self.base}/.well-known/agent-card.json")
        if self.SKILL not in [s.get("id") for s in card.get("skills", [])]:
            raise A2AError(f"Agent at {self.base} does not advertise skill '{self.SKILL}'")
        return card

    def verify(self, items: list[dict]) -> dict:
        card = self.discover()
        rpc = {
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {
                "kind": "message", "role": "user", "messageId": str(uuid.uuid4()),
                "parts": [{"kind": "data", "data": {"skill": self.SKILL, "items": items}}],
            }},
        }
        resp = _http(card.get("url", self.base + "/").rstrip("/") + "/", rpc)
        if "error" in resp:
            raise A2AError(f"A2A error: {resp['error']}")
        task = resp["result"]
        if task.get("status", {}).get("state") != "completed":
            raise A2AError(f"A2A task not completed: {task.get('status')}")
        data = task["artifacts"][0]["parts"][0]["data"]
        return {"agent": card.get("name"), "results": {r["id"]: r for r in data["results"]}}
