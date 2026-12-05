"""Independent proof of delivery: look for the message in the TEST inbox over IMAP.

A green "email sent" node in n8n only proves SMTP accepted the message. This checks the
message actually arrived AND that its body carries the content hash of the approved output.
"""
from __future__ import annotations

import email
import imaplib
import time
from email.header import decode_header, make_header

from . import config
from .publisher import subject_token


def _body(msg) -> str:
    out = []
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            raw = part.get_payload(decode=True) or b""
            out.append(raw.decode(part.get_content_charset() or "utf-8", errors="ignore"))
    return "\n".join(out)


def check(run_id: str, content_sha256: str, timeout_s: int | None = None, interval: int = 8) -> dict:
    host, user, pw = config.get("IMAP_HOST"), config.get("IMAP_USER"), config.get("IMAP_PASSWORD")
    if not (host and user and pw):
        return {"verified": False, "error": "IMAP_HOST / IMAP_USER / IMAP_PASSWORD not set in .env"}
    timeout_s = timeout_s if timeout_s is not None else config.get_int("RECEIPT_TIMEOUT_S", 120)
    deadline = time.time() + timeout_s
    token, want = subject_token(run_id), content_sha256[:16]
    last_err = None
    while True:
        try:
            m = imaplib.IMAP4_SSL(host)
            m.login(user, pw)
            try:
                for box in ("INBOX", "[Gmail]/Spam"):
                    if m.select(f'"{box}"', readonly=True)[0] != "OK":
                        continue
                    _, data = m.search(None, "SUBJECT", f'"{token}"')
                    ids = data[0].split()
                    if not ids:
                        continue
                    _, msgdata = m.fetch(ids[-1], "(RFC822)")
                    msg = email.message_from_bytes(msgdata[0][1])
                    body = _body(msg)
                    return {
                        "verified": f"content-hash: {want}" in body,
                        "mailbox": box,
                        "subject": str(make_header(decode_header(msg.get("Subject", "")))),
                        "from": msg.get("From"), "date": msg.get("Date"), "message_id": msg.get("Message-ID"),
                        "hash_in_body": f"content-hash: {want}" in body,
                        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
            finally:
                try:
                    m.logout()
                except Exception:
                    pass
        except Exception as e:
            last_err = str(e)
        if time.time() >= deadline:
            return {"verified": False, "error": last_err or f"no message with subject {token} found within {timeout_s}s"}
        time.sleep(interval)
