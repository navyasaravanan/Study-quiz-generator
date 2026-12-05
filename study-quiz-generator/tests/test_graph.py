"""Workflow tests with a stub LLM backend (no model needed). Requires langgraph."""
import pytest

pytest.importorskip("langgraph")
from langgraph.checkpoint.memory import MemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

from app import config  # noqa: E402
from app.a2a_client import A2AError  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.rag import Index  # noqa: E402
from app.verifier import verify_batch  # noqa: E402

INDEX = Index(config.DOCS_DIR)
STROMA = next(c for c in INDEX.chunks if "stroma" in c.text)
THYL = next(c for c in INDEX.chunks if "thylakoid" in c.text)


def good_q():
    return {"topic": "Calvin cycle", "question": "Where does the Calvin cycle take place?",
            "options": ["Thylakoid membrane", "Stroma", "Nucleus", "Cytoplasm"], "answer_index": 1,
            "explanation": "stroma", "chunk_id": STROMA.id,
            "quote": "The Calvin cycle takes place in the stroma of the chloroplast"}


def bad_q():
    return {"topic": "Calvin cycle", "question": "Which enzyme makes ATP in the Calvin cycle?",
            "options": ["Lipase", "Amylase", "Catalase", "Pepsin"], "answer_index": 0, "explanation": "?",
            "chunk_id": STROMA.id, "quote": "Lipase makes ATP during the Calvin cycle"}


class Stub:
    def __init__(self, questions, fix=None, review_all_ok=True):
        self.q, self.fix, self.ok = questions, fix, review_all_ok

    def generate(self, topics, passages, n, feedback=""):
        return {"notes": [{"topic": "Calvin cycle", "text": "The Calvin cycle takes place in the stroma of the chloroplast.",
                           "chunk_id": STROMA.id, "quote": "The Calvin cycle takes place in the stroma of the chloroplast"}],
                "gaps": [], "questions": [dict(x) for x in self.q]}

    def review(self, notes, questions, passages):
        return {"reviews": [{"id": i["id"], "verdict": "supported" if self.ok else "unsupported", "reason": "stub"}
                            for i in notes + questions]}

    def revise(self, failing, passages, feedback=""):
        return {"items": [{"id": f["id"], **self.fix} if self.fix else {"id": f["id"], "drop": True} for f in failing]}


class LocalVerifier:
    def verify(self, items):
        return {"agent": "local", "results": {r["id"]: r for r in verify_batch(INDEX, items)}}


class DownVerifier:
    def verify(self, items):
        raise A2AError("specialist down")


def run(backend, verifier=None, topics=("Calvin cycle",)):
    published = []
    g = build_graph(backend, verifier or LocalVerifier(), lambda f: published.append(f) or {"status": "triggered"},
                    INDEX, MemorySaver())
    cfg = {"configurable": {"thread_id": "t"}}
    out = g.invoke({"run_id": "r1", "request": {"course": "Bio", "topics": list(topics), "num_questions": 2}, "log": []}, cfg)
    return g, cfg, out, published


def test_nothing_published_until_teacher_approves_and_unsupported_question_never_ships():
    g, cfg, out, published = run(Stub([good_q(), bad_q()]))
    assert "__interrupt__" in out and published == []           # paused for human approval
    st = g.get_state(cfg).values
    assert st["status"] == "pending_approval"
    # bad question could not be fixed -> dropped on revision; the good one is accepted
    assert [q["status"] for q in st["questions"]] == ["accepted"]
    g.invoke(Command(resume={"decision": "approve", "approver": "T"}), cfg)
    assert len(published) == 1 and len(published[0]["questions"]) == 1
    assert published[0]["questions"][0]["citation"].startswith("photosynthesis.md")


def test_unsupported_question_is_revised_then_accepted():
    fix = {"question": "Where does the Calvin cycle take place?", "options": ["Stroma", "Nucleus", "Cytoplasm", "Vacuole"],
           "answer_index": 0, "chunk_id": STROMA.id, "quote": "The Calvin cycle takes place in the stroma of the chloroplast"}
    g, cfg, out, _ = run(Stub([bad_q()], fix=fix))
    assert g.get_state(cfg).values["questions"][0]["status"] == "accepted"


def test_missing_evidence_escalates_to_human():
    g, cfg, out, published = run(Stub([good_q()]), topics=("quantum chromodynamics",))
    pk = g.get_state(cfg).values["packet"]
    assert any(e["type"] == "missing_evidence" for e in pk["escalations"]) and published == []


def test_verifier_down_escalates_instead_of_silently_passing():
    g, cfg, out, _ = run(Stub([good_q()]), verifier=DownVerifier())
    pk = g.get_state(cfg).values["packet"]
    types = {e["type"] for e in pk["escalations"]}
    assert "verifier_unavailable" in types and "unchecked_item" in types


def test_reviewer_veto_unresolved_goes_to_teacher_and_is_excluded_unless_overridden():
    g, cfg, out, published = run(Stub([good_q()], fix=None, review_all_ok=False))
    pk = g.get_state(cfg).values["packet"]
    assert pk["needs_attention"]
    g.invoke(Command(resume={"decision": "approve"}), cfg)
    assert published[0]["questions"] == []
    assert published[0]["not_included"]


def test_teacher_reject_regenerates_with_feedback():
    g, cfg, out, published = run(Stub([good_q()]))
    out = g.invoke(Command(resume={"decision": "reject", "feedback": "more questions"}), cfg)
    assert "__interrupt__" in out and published == []
    assert g.get_state(cfg).values["teacher_round"] == 1
