"""LangGraph workflow: routing + shared state + human-in-the-loop approval.

retrieve -> generate -> verify(A2A) -> review -> resolve --+--> revise -> verify ...
                                                           +--> prepare_approval -> human_approval(interrupt)
human_approval --approve--> finalize -> END
               --reject---> retrieve (with teacher feedback) | END after MAX_TEACHER_ROUNDS

Acceptance rule (conflict resolution): an item is accepted only if the deterministic
verifier (A2A specialist) AND the LLM Accuracy Reviewer both say "supported".
  * both reject          -> revise
  * verifier ok, reviewer rejects (or "ambiguous") -> revise with reviewer's hint
  * verifier rejects, reviewer ok -> mechanical check wins: repair citation if the
    specialist found the quote elsewhere, else revise
  * still not accepted after MAX_REVISION_ROUNDS -> escalate to the teacher
"""
from __future__ import annotations

import hashlib
import json
import operator
import time
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import config
from .a2a_client import A2AError


class S(TypedDict, total=False):
    run_id: str
    request: dict
    topics: list
    passages: dict
    evidence_gaps: list
    notes: list
    questions: list
    verifier: dict
    reviews: dict
    escalations: list
    round: int
    teacher_round: int
    teacher_feedback: str
    packet: dict
    approval: dict
    final: dict
    publish: dict
    dropped: list
    status: str
    log: Annotated[list, operator.add]


def L(agent: str, msg: str) -> list:
    return [{"t": time.strftime("%H:%M:%S"), "agent": agent, "msg": msg}]


def _valid_question(q: dict) -> bool:
    o = q.get("options")
    return (isinstance(o, list) and len(o) >= 2 and isinstance(q.get("answer_index"), int)
            and 0 <= q["answer_index"] < len(o) and bool(q.get("question")))


def _answer(q: dict) -> str:
    return q["options"][q["answer_index"]]


def content_sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def build_graph(backend, verifier, publisher: Callable[[dict], dict], index, checkpointer=None):
    max_rounds = config.get_int("MAX_REVISION_ROUNDS", 2)
    max_teacher = config.get_int("MAX_TEACHER_ROUNDS", 3)
    min_cov = config.get_float("MIN_TOPIC_COVERAGE", 0.5)

    def items_of(s):
        return list(s.get("notes", [])) + list(s.get("questions", []))

    # ------------------------------------------------------------- retrieve
    def retrieve(s: S):
        req = s["request"]
        index.reload_if_changed()
        topics = req.get("topics") or index.outline_topics(req.get("num_topics", 4))
        passages, used, gaps = {}, [], []
        for t in topics:
            hits = index.search(t, k=3)
            if not hits or hits[0]["coverage"] < min_cov:
                gaps.append(t)
                continue
            used.append(t)
            for h in hits:
                passages[h["id"]] = h
        out = {"topics": used, "passages": passages, "evidence_gaps": gaps, "status": "running", "round": 0,
               "escalations": [], "dropped": [],
               "log": L("Retriever", f"{len(passages)} passages for {len(used)} topic(s); no evidence for: {gaps or 'none'}")}
        if not index.chunks:
            out["escalations"] = [{"type": "no_documents", "detail": "No course documents are indexed. Upload material first."}]
        if not used:
            out["notes"], out["questions"] = [], []
        return out

    def after_retrieve(s: S):
        return "generate" if s.get("topics") else "prepare_approval"

    # ------------------------------------------------------------- generate
    def generate(s: S):
        req = s["request"]
        last_err = None
        for _ in range(2):
            try:
                g = backend.generate(s["topics"], list(s["passages"].values()), int(req.get("num_questions", 5)),
                                     s.get("teacher_feedback", ""))
                break
            except Exception as e:  # LLM/JSON failure
                last_err = e
        else:
            return {"escalations": [{"type": "generation_failed", "detail": str(last_err)}], "notes": [], "questions": [],
                    "log": L("Crew", f"generation failed: {last_err}")}
        notes = [{**n, "id": f"n{i}", "dirty": True} for i, n in enumerate(g["notes"], 1) if n.get("text")]
        qs = [{**q, "id": f"q{i}", "dirty": True} for i, q in enumerate(g["questions"], 1) if _valid_question(q)]
        dropped = len(g["questions"]) - len(qs)
        gaps = list(dict.fromkeys(s.get("evidence_gaps", []) + [x for x in g.get("gaps", []) if x]))
        return {"notes": notes, "questions": qs, "evidence_gaps": gaps,
                "log": L("Content Analyst + Quiz Creator", f"{len(notes)} notes, {len(qs)} questions drafted" + (f" ({dropped} malformed dropped)" if dropped else ""))}

    # ------------------------------------------------------------- verify (A2A)
    def verify(s: S):
        todo = [i for i in items_of(s) if i.get("dirty", True)]
        payload = [{"id": i["id"], "kind": "question" if "options" in i else "note", "chunk_id": i.get("chunk_id"),
                    "quote": i.get("quote"), "claim": i.get("question") or i.get("text", ""),
                    **({"answer": _answer(i)} if "options" in i else {})} for i in todo]
        ver = dict(s.get("verifier", {}))
        esc = [e for e in s.get("escalations", []) if e["type"] != "verifier_unavailable"]
        if not payload:
            return {"log": L("Grounding Verifier (A2A)", "nothing new to verify")}
        try:
            res = verifier.verify(payload)
            ver.update(res["results"])
            msg = f"A2A '{res['agent']}' checked {len(payload)} item(s)"
        except A2AError as e:
            esc.append({"type": "verifier_unavailable", "detail": str(e)})
            msg = f"A2A specialist unreachable: {e}"
        return {"verifier": ver, "escalations": esc, "log": L("Grounding Verifier (A2A)", msg)}

    # ------------------------------------------------------------- review
    def review(s: S):
        todo = [i for i in items_of(s) if i.get("dirty", True)]
        notes = [i for i in todo if "options" not in i]
        qs = [i for i in todo if "options" in i]
        reviews = dict(s.get("reviews", {}))
        esc = [e for e in s.get("escalations", []) if e["type"] != "reviewer_failed"]
        if todo:
            try:
                r = backend.review(notes, qs, s["passages"])
                for x in r.get("reviews", []):
                    reviews[x["id"]] = x
                msg = f"reviewed {len(todo)} item(s)"
            except Exception as e:
                esc.append({"type": "reviewer_failed", "detail": str(e)})
                msg = f"review failed: {e}"
            return {"reviews": reviews, "escalations": esc, "log": L("Accuracy Reviewer", msg)}
        return {"log": L("Accuracy Reviewer", "nothing new to review")}

    # ------------------------------------------------------------- resolve conflicts
    def decide(item, ver, rev):
        v = ver.get(item["id"])
        r = rev.get(item["id"])
        if v is None or r is None:
            return "unchecked", "missing " + ("verifier" if v is None else "reviewer") + " result"
        vok, rok = v["verdict"] == "supported", r.get("verdict") == "supported"
        if vok and rok:
            return "accepted", ""
        if not vok and not rok:
            return "unsupported", f"verifier: {'; '.join(v['reasons'])} | reviewer: {r.get('reason', '')}"
        if vok and not rok:
            return "conflict", f"reviewer says {r.get('verdict')}: {r.get('reason', '')} (verifier passed it)"
        return "conflict", f"verifier: {'; '.join(v['reasons'])} (reviewer passed it)"

    def resolve(s: S):
        ver, rev = s.get("verifier", {}), s.get("reviews", {})
        repaired, log = 0, []
        for it in items_of(s):
            if not it.get("dirty", True) and it.get("status") == "accepted":
                continue
            st, why = decide(it, ver, rev)
            v = ver.get(it["id"])
            # mechanical check outranks the LLM: repair a wrong citation when the quote lives in another chunk
            if (st == "conflict" and v and v["verdict"] != "supported" and v.get("suggested_chunk_id")
                    and s.get("round", 0) < max_rounds):
                it["chunk_id"] = v["suggested_chunk_id"]
                it["dirty"] = True
                ver.pop(it["id"], None)
                repaired += 1
                log.append(f"{it['id']}: citation repaired -> {it['chunk_id']}")
                continue
            it["status"], it["why"] = st, why
            c = index.get(it.get("chunk_id", ""))
            it["citation"] = c.cite() if c else None
            it["dirty"] = False
            if st != "accepted":
                log.append(f"{it['id']}: {st}")
        return {"notes": s.get("notes", []), "questions": s.get("questions", []), "verifier": ver,
                "log": L("Coordinator", "; ".join(log) or "all items accepted"),
                "round": s.get("round", 0) + (1 if repaired else 0)}

    def after_resolve(s: S):
        items = items_of(s)
        if any(i.get("dirty") for i in items) and s.get("round", 0) <= max_rounds:
            return "verify"                       # citation repairs go straight back to the specialist
        bad = [i for i in items if i.get("status") in ("unsupported", "conflict")]
        if bad and s.get("round", 0) < max_rounds:
            return "revise"
        return "prepare_approval"

    # ------------------------------------------------------------- revise
    def revise(s: S):
        failing = [i for i in items_of(s) if i.get("status") in ("unsupported", "conflict")]
        passages = dict(s["passages"])
        for it in failing:                         # fetch fresh evidence for each failing item
            for h in index.search(it.get("question") or it.get("text", ""), k=3):
                passages[h["id"]] = h
        brief = [{"id": i["id"], "current": {k: i.get(k) for k in ("text", "question", "options", "answer_index", "chunk_id", "quote")},
                  "problem": i.get("why", "")} for i in failing]
        try:
            res = backend.revise(brief, list(passages.values()), s.get("teacher_feedback", ""))
            fixes = {x["id"]: x for x in res.get("items", []) if "id" in x}
        except Exception as e:
            return {"round": max_rounds, "log": L("Crew", f"revision failed: {e}")}   # force escalation
        failing_ids = {i["id"] for i in failing}
        why = {i["id"]: i.get("why", "") for i in failing}
        notes, qs, dropped = [], [], []
        for it in items_of(s):
            fx = fixes.get(it["id"])
            if it["id"] in failing_ids and fx:
                if fx.get("drop"):
                    dropped.append(it["id"])
                    continue
                new = {**it, **{k: fx[k] for k in ("text", "question", "options", "answer_index", "explanation", "chunk_id", "quote") if k in fx},
                       "dirty": True}
                if "options" in it and not _valid_question(new):
                    dropped.append(it["id"])
                    continue
                it = new
            (qs if "options" in it else notes).append(it)
        ver = {k: v for k, v in s.get("verifier", {}).items() if k not in failing_ids}
        rev = {k: v for k, v in s.get("reviews", {}).items() if k not in failing_ids}
        for i in failing:        # items with no returned fix are dropped too
            if i["id"] not in fixes:
                dropped.append(i["id"])
                notes = [n for n in notes if n["id"] != i["id"]]
                qs = [q for q in qs if q["id"] != i["id"]]
        return {"notes": notes, "questions": qs, "passages": passages, "verifier": ver, "reviews": rev,
                "dropped": s.get("dropped", []) + [{"id": d, "why": why.get(d, "")} for d in dropped],
                "round": s.get("round", 0) + 1,
                "log": L("Content Analyst + Quiz Creator", f"revised {len(failing) - len(dropped)}, dropped {len(dropped)} unsupported item(s)")}

    # ------------------------------------------------------------- escalation packet
    def prepare_approval(s: S):
        esc = list(s.get("escalations", []))
        for g in s.get("evidence_gaps", []):
            esc.append({"type": "missing_evidence", "detail": f"No supporting passages for topic: {g}"})
        for d in s.get("dropped", []):
            esc.append({"type": "dropped_item", "item_id": d["id"],
                        "detail": f"removed because it could not be supported by the material ({d['why']})"})
        for it in items_of(s):
            if it.get("status") != "accepted":
                esc.append({"type": "unresolved_item" if it.get("status") in ("unsupported", "conflict") else "unchecked_item",
                            "item_id": it["id"], "detail": it.get("why") or "not verified"})
        packet = {"run_id": s["run_id"], "notes": s.get("notes", []), "questions": s.get("questions", []),
                  "escalations": esc, "needs_attention": bool(esc), "teacher_round": s.get("teacher_round", 0),
                  "sources": sorted({c["source"] for c in s.get("passages", {}).values()})}
        return {"packet": packet, "escalations": esc, "status": "pending_approval",
                "log": L("Coordinator", f"awaiting teacher approval ({len(esc)} escalation(s))")}

    # ------------------------------------------------------------- human in the loop
    def human_approval(s: S):
        decision = interrupt(s["packet"])         # pauses the graph; resumed by Command(resume=...)
        return {"approval": decision, "status": "running",
                "log": L("Teacher", f"decision: {decision.get('decision')} by {decision.get('approver', '?')}")}

    def after_approval(s: S):
        d = s["approval"]
        if d.get("decision") == "approve":
            return "finalize"
        return "teacher_reject" if s.get("teacher_round", 0) + 1 < max_teacher else "rejected"

    def teacher_reject(s: S):
        return {"teacher_round": s.get("teacher_round", 0) + 1, "teacher_feedback": s["approval"].get("feedback", ""),
                "notes": [], "questions": [], "verifier": {}, "reviews": {},
                "log": L("Coordinator", "teacher requested changes; regenerating with feedback")}

    def rejected(s: S):
        return {"status": "rejected", "log": L("Coordinator", "rejected; revision budget used up")}

    # ------------------------------------------------------------- finalize
    def finalize(s: S):
        d = s["approval"]
        excluded = set(d.get("excluded_ids", []))
        override = set(d.get("override_ids", []))
        keep = [i for i in items_of(s) if i["id"] not in excluded and (i.get("status") == "accepted" or i["id"] in override)]
        clean = lambda i: {k: v for k, v in i.items() if k not in ("dirty",)}
        final = {
            "run_id": s["run_id"], "course": s["request"].get("course", ""), "topics": s.get("topics", []),
            "approved_by": d.get("approver", "teacher"), "approved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "notes": [clean(i) for i in keep if "options" not in i],
            "questions": [clean(i) for i in keep if "options" in i],
            "not_included": [{"id": i["id"], "why": i.get("why") or "excluded by teacher"} for i in items_of(s) if i["id"] not in {k["id"] for k in keep}]
                            + [{"id": d["id"], "why": "dropped: " + d["why"]} for d in s.get("dropped", [])],
            "evidence_gaps": s.get("evidence_gaps", []),
            "teacher_overrides": sorted(override),
        }
        final["content_sha256"] = content_sha({k: final[k] for k in ("notes", "questions")})
        try:
            pub = publisher(final)
        except Exception as e:
            pub = {"status": "failed", "error": str(e)}
        return {"final": final, "publish": pub, "status": "approved", "log": L("Coordinator", f"finalized; publish via n8n: {pub.get('status')}")}

    g = StateGraph(S)
    for name, fn in [("retrieve", retrieve), ("generate", generate), ("verify", verify), ("review", review),
                     ("resolve", resolve), ("revise", revise), ("prepare_approval", prepare_approval),
                     ("human_approval", human_approval), ("teacher_reject", teacher_reject),
                     ("rejected", rejected), ("finalize", finalize)]:
        g.add_node(name, fn)
    g.add_edge(START, "retrieve")
    g.add_conditional_edges("retrieve", after_retrieve, ["generate", "prepare_approval"])
    g.add_edge("generate", "verify")
    g.add_edge("verify", "review")
    g.add_edge("review", "resolve")
    g.add_conditional_edges("resolve", after_resolve, ["verify", "revise", "prepare_approval"])
    g.add_edge("revise", "verify")
    g.add_edge("prepare_approval", "human_approval")
    g.add_conditional_edges("human_approval", after_approval, ["finalize", "teacher_reject", "rejected"])
    g.add_edge("teacher_reject", "retrieve")
    g.add_edge("rejected", END)
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
