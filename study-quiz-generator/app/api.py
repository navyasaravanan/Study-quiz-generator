"""HTTP API used by n8n and the Streamlit UI.   Run:  uvicorn app.api:app --port 8000"""
from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import config, receipt
from .export import to_markdown
from .publisher import publish_to_n8n
from .runs import RunManager

mgr: RunManager | None = None


@asynccontextmanager
async def lifespan(app):
    global mgr
    mgr = RunManager()
    yield


app = FastAPI(title="Study Material and Quiz Generator", lifespan=lifespan)


def auth(x_api_key: str = Header(default="")):
    key = config.get("API_KEY")
    if not key or x_api_key != key:
        raise HTTPException(401, "bad or missing X-API-Key")


class NewRun(BaseModel):
    course: str = ""
    topics: list[str] = Field(default_factory=list)
    num_questions: int = Field(5, ge=1, le=20)


class Decision(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    approver: str = "teacher"
    feedback: str = ""
    excluded_ids: list[str] = Field(default_factory=list)
    override_ids: list[str] = Field(default_factory=list)


class Record(BaseModel):
    kind: str
    run_id: str
    payload: dict = Field(default_factory=dict)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/documents", dependencies=[Depends(auth)])
def documents():
    mgr.index.reload_if_changed()
    return {"documents": mgr.index.documents(), "chunks": len(mgr.index.chunks)}


@app.post("/runs", status_code=202, dependencies=[Depends(auth)])
def create_run(body: NewRun):
    return {"run_id": mgr.start(body.model_dump()), "status": "running"}


@app.get("/runs", dependencies=[Depends(auth)])
def list_runs():
    return {"runs": mgr.list()}


@app.get("/runs/{rid}", dependencies=[Depends(auth)])
def get_run(rid: str):
    try:
        return mgr.get(rid)
    except KeyError:
        raise HTTPException(404, "unknown run")


@app.post("/runs/{rid}/approval", dependencies=[Depends(auth)])
def approval(rid: str, d: Decision):
    try:
        mgr.approve(rid, d.model_dump())
    except KeyError:
        raise HTTPException(404, "unknown run")
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"run_id": rid, "status": "running"}


@app.post("/runs/{rid}/publish", dependencies=[Depends(auth)])
def republish(rid: str):
    """Retry the hand-off to n8n for an already approved run."""
    run = mgr.get(rid)
    if run["status"] != "approved" or not run["final"]:
        raise HTTPException(409, "run is not approved")
    res = publish_to_n8n(run["final"])
    mgr.update_meta(rid, email={**mgr.meta(rid).get("email", {}), "publish": res})
    return res


@app.post("/records", dependencies=[Depends(auth)])
def record(r: Record):
    """n8n records results here. 'approved_output' is the durable store of the approved quiz."""
    try:
        mgr.meta(r.run_id)
    except KeyError:
        raise HTTPException(404, "unknown run")
    if r.kind == "approved_output":
        run = mgr.get(r.run_id)
        if run["status"] != "approved":
            raise HTTPException(409, "refusing to store output of a run that is not teacher-approved")
        d = config.OUTPUT_DIR / "approved"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{r.run_id}.json").write_text(json.dumps(run["final"], indent=2, ensure_ascii=False))
        (d / f"{r.run_id}.md").write_text(to_markdown(run["final"]))
        mgr.update_meta(r.run_id, email={**mgr.meta(r.run_id).get("email", {}), "stored_by_n8n": time.strftime("%Y-%m-%dT%H:%M:%S")})
    with open(config.OUTPUT_DIR / "records.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": r.kind, "run_id": r.run_id,
                            "payload": r.payload if r.kind != "approved_output" else {"stored": True}}) + "\n")
    return {"ok": True}


@app.post("/runs/{rid}/email-status", dependencies=[Depends(auth)])
def email_status(rid: str, body: dict):
    """What n8n *claims* happened (send node status). NOT proof of delivery."""
    m = mgr.meta(rid)
    mgr.update_meta(rid, email={**m.get("email", {}), "n8n_reported": {**body, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}})
    return {"ok": True}


@app.post("/runs/{rid}/verify-receipt", dependencies=[Depends(auth)])
def verify_receipt(rid: str):
    """Look in the test inbox (IMAP) for the message and its content hash."""
    run = mgr.get(rid)
    if run["status"] != "approved":
        raise HTTPException(409, "run is not approved")
    res = receipt.check(rid, run["final"]["content_sha256"])
    m = mgr.meta(rid)
    mgr.update_meta(rid, email={**m.get("email", {}), "receipt": res})
    return res
