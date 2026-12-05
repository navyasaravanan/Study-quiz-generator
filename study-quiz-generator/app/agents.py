"""CrewAI layer: three collaborating agents.

Content Analyst  – reads retrieved passages, writes cited study notes, finds evidence gaps.
Quiz Creator     – writes multiple-choice questions, each pinned to a passage + verbatim quote.
Accuracy Reviewer – checks every note/question against its cited passage.

`CrewBackend` is what the LangGraph nodes call. Tests swap in a stub backend.
"""
from __future__ import annotations

import json

from . import config
from .jsonutil import extract_json

RULES = (
    "Use ONLY the numbered passages given. Cite with the passage id exactly as shown (e.g. c_1a2b3c4d). "
    "Every 'quote' must be copied word-for-word from that passage (max 25 words). "
    "If the passages do not support something, leave it out; never use outside knowledge."
)


def fmt_passages(passages: list[dict]) -> str:
    return "\n\n".join(f"[{p['id']}] ({p['cite']})\n{p['text']}" for p in passages)


class CrewBackend:
    def __init__(self):
        from crewai import Agent, LLM  # imported lazily so the rest of the app works without crewai

        model = config.get("LLM_MODEL", "ollama/llama3.1")
        kw = {"model": model, "temperature": 0.2}
        base = config.get("LLM_BASE_URL") or ("http://localhost:11434" if model.startswith("ollama/") else "")
        if base:
            kw["base_url"] = base
        if config.get("LLM_API_KEY"):
            kw["api_key"] = config.get("LLM_API_KEY")
        llm = LLM(**kw)
        common = dict(llm=llm, allow_delegation=False, verbose=False)
        self.analyst = Agent(
            role="Content Analyst",
            goal="Turn retrieved course passages into accurate, cited study notes and flag topics the material does not cover.",
            backstory="A careful teaching assistant who never states anything the course material does not say.", **common)
        self.creator = Agent(
            role="Quiz Creator",
            goal="Write clear multiple-choice questions whose correct answers are stated in the cited passage.",
            backstory="An assessment writer who writes plausible distractors and always keeps the evidence quote.", **common)
        self.reviewer = Agent(
            role="Accuracy Reviewer",
            goal="Reject any note or question that is not directly supported by its cited passage.",
            backstory="A strict fact-checker. If the passage does not state it, it is unsupported.", **common)

    # ------------------------------------------------------------------ helpers
    def _run(self, agents, tasks):
        from crewai import Crew, Process

        Crew(agents=agents, tasks=tasks, process=Process.sequential, verbose=False).kickoff()
        return [extract_json(t.output.raw) for t in tasks]

    def _task(self, desc, expected, agent, context=None):
        from crewai import Task

        return Task(description=desc, expected_output=expected, agent=agent, context=context or [])

    # ------------------------------------------------------------------ crews
    def generate(self, topics: list[str], passages: list[dict], n_questions: int, feedback: str = "") -> dict:
        """Crew 1: Analyst -> Creator (Creator receives the Analyst's notes as context)."""
        fb = f"\nTeacher feedback to address: {feedback}\n" if feedback else ""
        notes_t = self._task(
            f"Topics: {', '.join(topics)}.\n{RULES}{fb}\nPassages:\n{fmt_passages(passages)}\n\n"
            "Write 1-3 short study-note bullets per topic. Return ONLY JSON: "
            '{"notes":[{"topic":"...","text":"...","chunk_id":"c_...","quote":"..."}],"gaps":["topic not covered"]}',
            "JSON with notes and gaps", self.analyst)
        quiz_t = self._task(
            f"Write {n_questions} multiple-choice questions (4 options each, exactly one correct) covering the topics, "
            f"based on the passages and the analyst's notes.\n{RULES}{fb}\nPassages:\n{fmt_passages(passages)}\n\n"
            'Return ONLY JSON: {"questions":[{"topic":"...","question":"...","options":["A","B","C","D"],'
            '"answer_index":0,"explanation":"...","chunk_id":"c_...","quote":"..."}]}',
            "JSON with questions", self.creator, context=[notes_t])
        notes, quiz = self._run([self.analyst, self.creator], [notes_t, quiz_t])
        return {"notes": notes.get("notes", []), "gaps": notes.get("gaps", []), "questions": quiz.get("questions", [])}

    def review(self, notes: list[dict], questions: list[dict], passages_by_id: dict[str, dict]) -> dict:
        """Crew 2: Reviewer judges each item against ITS cited passage."""
        def block(items, kind):
            out = []
            for it in items:
                p = passages_by_id.get(it.get("chunk_id"), {})
                out.append({"id": it["id"], "kind": kind, "item": {k: it.get(k) for k in ("text", "question", "options", "answer_index", "quote")},
                            "cited_passage": p.get("text", "(passage id not found)")})
            return out
        payload = json.dumps(block(notes, "note") + block(questions, "question"), ensure_ascii=False)
        t = self._task(
            "For each item decide if it is directly supported by its cited passage. For a question, the option at "
            f"answer_index must be stated or clearly implied by the passage. Items:\n{payload}\n\n"
            'Return ONLY JSON: {"reviews":[{"id":"...","verdict":"supported|unsupported|ambiguous","reason":"...","fix_hint":"..."}]}',
            "JSON with reviews", self.reviewer)
        return self._run([self.reviewer], [t])[0]

    def revise(self, failing: list[dict], passages: list[dict], feedback: str = "") -> dict:
        """Crew 3: Analyst finds better evidence, Creator rewrites the failing items."""
        payload = json.dumps(failing, ensure_ascii=False)
        ev_t = self._task(
            f"These items failed fact-checking (with reasons). Find, in the passages, the sentence that best supports "
            f"each one, or say there is none.\n{RULES}\nFailing items:\n{payload}\n\nPassages:\n{fmt_passages(passages)}\n\n"
            'Return ONLY JSON: {"evidence":[{"id":"...","chunk_id":"c_... or null","quote":"..."}]}',
            "JSON with evidence", self.analyst)
        fix_t = self._task(
            f"Rewrite each failing item so it is fully supported by the evidence found (same id, same type). If an item has "
            f"no evidence, set \"drop\": true. {RULES} {feedback}\nFailing items:\n{payload}\n\n"
            'Return ONLY JSON: {"items":[{"id":"...","drop":false,"text":"(notes only)","question":"(questions only)",'
            '"options":["A","B","C","D"],"answer_index":0,"explanation":"...","chunk_id":"c_...","quote":"..."}]}',
            "JSON with revised items", self.creator, context=[ev_t])
        return self._run([self.analyst, self.creator], [ev_t, fix_t])[1]
