# Study Material and Quiz Generator (multi-agent, RAG, A2A, n8n, human approval)

Teacher uploads course material → agents write cited study notes and a quiz → unsupported questions are
found and revised → **teacher approves** → n8n stores the approved output and sends it by **real email to a
test inbox** → the backend **verifies receipt over IMAP**.

## Architecture

```
Streamlit UI ──(webhook)──► n8n WF-1 ──► FastAPI /runs ──► LangGraph run
                                                              │
  retrieve (RAG: BM25 over PDF/MD/TXT/DOCX, page+section) ◄───┤
  generate  ── CrewAI crew: Content Analyst → Quiz Creator    │
  verify    ── A2A call ► Grounding Verifier (separate process, own index)
  review    ── CrewAI: Accuracy Reviewer
  resolve   ── conflict policy ──► revise (Analyst + Creator) ─┘ (max rounds)
  prepare_approval ► human_approval (LangGraph interrupt, checkpointed in SQLite)
        │ approve                         │ reject + feedback → retrieve/generate again
        ▼
  finalize ──(webhook)──► n8n WF-2: store output → SMTP send → report status → wait → IMAP verify → record
```

| Requirement | Where |
|---|---|
| CrewAI collaborating agents (3 + A2A specialist) | `app/agents.py` – Content Analyst, Quiz Creator, Accuracy Reviewer; crews hand context to each other |
| LangGraph routing + shared state | `app/graph.py` |
| A2A specialist in a separate process | `app/a2a_server.py` (Agent Card + JSON-RPC `message/send`), `app/a2a_client.py` |
| n8n trigger, record, store, send | `n8n/wf1_generate.json`, `n8n/wf2_approved_email.json` |
| Verified receipt (not just node status) | `app/receipt.py`: IMAP search for the run's subject token **and** the content hash in the body |
| RAG with citations (source + page/section) | `app/rag.py`; every note/question stores `chunk_id`, verbatim `quote`, `citation` |
| Unsupported questions identified and revised | verifier + reviewer → `revise` node; unfixable items dropped and escalated |
| Escalation to human | missing evidence, unresolved conflicts, dropped items, specialist/reviewer outage |
| Teacher approval before finalization | structurally: `finalize` (the only path to n8n) is reachable only after `human_approval` |
| GUI | `ui/streamlit_app.py` |

### Conflict resolution policy
An item is **accepted only if both** the deterministic Grounding Verifier (A2A) and the LLM Accuracy Reviewer say *supported*.

| Verifier | Reviewer | Action |
|---|---|---|
| supported | supported | accept |
| unsupported | unsupported | revise |
| supported | unsupported / ambiguous | revise using the reviewer's hint |
| unsupported | supported | mechanical check wins: repair the citation if the quote exists in another passage, else revise |
| any | any, after `MAX_REVISION_ROUNDS` | escalate to the teacher; excluded unless the teacher overrides |

If the specialist is unreachable, items are **not** auto-accepted; they are escalated as unchecked.

## Setup (macOS, Python 3.10+)
```bash
cd study-quiz-generator
git init && git add -A && git commit -m "Initial study quiz generator"     # commit regularly
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # then edit .env yourself; never paste secrets into chat
ollama pull llama3.1     # local LLM (or set LLM_MODEL/LLM_API_KEY for an API model)
pytest -q                # RAG, verifier, A2A and graph tests (no LLM needed)
./scripts/run_all.sh     # A2A specialist :9100, API :8000, UI :8501
```

### Test inbox (use a dedicated account, not a personal one)
Create a dedicated Gmail account, turn on 2-step verification, create an **app password**, and put the address
in `TEST_INBOX`/`IMAP_USER` and the app password in `IMAP_PASSWORD` in `.env`. Use the same account in n8n's SMTP
credential (`smtp.gmail.com`, port 465, SSL). The backend only ever emails `TEST_INBOX`.

### n8n
1. Start n8n (`npx n8n`), open http://localhost:5678.
2. Create credentials: **Header Auth** "Quiz API key" (name `X-API-Key`, value = `API_KEY`), **Header Auth** "Quiz webhook secret"
   (name `X-Webhook-Secret`, value = `N8N_WEBHOOK_SECRET`), and **SMTP** "Test inbox SMTP".
3. Import `n8n/wf1_generate.json` and `n8n/wf2_approved_email.json`, attach the credentials to the nodes, **activate both**.
   (Edit `n8n/build_workflows.py` and re-run it if your API is not on `localhost:8000`.)

### Demo flow
1. Streamlit → upload material (sample files are in `data/docs`) → *Generate* (goes through n8n WF-1).
2. Review tab: ✅ supported / ⚠️ flagged items, escalations, agent log. Exclude or override items.
3. *Approve* → WF-2 stores `output/approved/<run>.json|md`, sends the real email, then the backend checks the inbox.
   The run page shows three separate facts: hand-off, what n8n claims, and the IMAP verification.

## Notes
* Retrieval is BM25 (dependency-free). A dense/embedding retriever can be dropped in behind `Index.search`.
* `runs/` (state, SQLite checkpoints) and `output/` are git-ignored.
