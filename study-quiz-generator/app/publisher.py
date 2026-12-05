"""Hand the approved output to n8n (which stores it and sends the real email)."""
from __future__ import annotations

import json
import urllib.request

from . import config
from .export import to_html, to_markdown


def subject_token(run_id: str) -> str:
    return f"[StudyQuiz:{run_id}]"


def build_email(final: dict) -> dict:
    to = config.get("TEST_INBOX")
    if not to:
        raise RuntimeError("TEST_INBOX is not set; refusing to build an email")
    return {
        "run_id": final["run_id"],
        "to": to,                                   # ALWAYS the test inbox, never a payload-supplied address
        "subject": f"{subject_token(final['run_id'])} Approved study notes and quiz - {final.get('course') or 'course'}",
        "text": to_markdown(final),
        "html": to_html(final),
        "content_sha256": final["content_sha256"],
        "final": final,
    }


def publish_to_n8n(final: dict) -> dict:
    url = config.get("N8N_APPROVED_WEBHOOK")
    if not url:
        return {"status": "skipped", "error": "N8N_APPROVED_WEBHOOK not set"}
    payload = build_email(final)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Webhook-Secret": config.get("N8N_WEBHOOK_SECRET")})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return {"status": "triggered", "http": r.status, "to": payload["to"], "subject": payload["subject"]}
    except Exception as e:
        return {"status": "failed", "error": str(e), "to": payload["to"], "subject": payload["subject"]}
