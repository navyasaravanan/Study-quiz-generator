"""Deterministic grounding checks. Used by the A2A specialist (separate process).

The specialist indexes the documents itself and resolves chunk ids against ITS
index, so it never trusts passage text sent by the caller.
"""
from __future__ import annotations

from difflib import SequenceMatcher

from .rag import Index, content_terms, normalize

QUOTE_MIN = 0.90      # share of the quote that must appear contiguously in the chunk
ANSWER_MIN = 0.60     # share of answer content-terms present in the chunk
CLAIM_MIN = 0.50      # share of note/question content-terms present in the chunk


def _quote_score(quote: str, text: str) -> float:
    q, t = normalize(quote), normalize(text)
    if not q:
        return 0.0
    if q in t:
        return 1.0
    m = SequenceMatcher(None, t, q, autojunk=False).find_longest_match(0, len(t), 0, len(q))
    return m.size / len(q)


def _coverage(terms: list[str], text: str) -> float:
    if not terms:
        return 0.0
    have = set(content_terms(text))
    return sum(1 for t in set(terms) if t in have) / len(set(terms))


def _numbers_ok(answer: str, text: str) -> bool:
    nums = [t for t in content_terms(answer) if any(ch.isdigit() for ch in t)]
    have = set(content_terms(text))
    return all(n in have for n in nums)


def _best_other_chunk(index: Index, quote: str, exclude: str | None):
    best, best_s = None, 0.0
    for c in index.chunks:
        if c.id == exclude:
            continue
        s = _quote_score(quote, c.text)
        if s > best_s:
            best, best_s = c, s
    return best, best_s


def verify_item(index: Index, item: dict) -> dict:
    """item: {id, kind: 'question'|'note', chunk_id, quote, claim, answer?}"""
    iid = item.get("id", "?")
    reasons: list[str] = []
    chunk = index.get(item.get("chunk_id", ""))
    quote = (item.get("quote") or "").strip()
    suggested = None

    if not quote:
        reasons.append("no supporting quote given")
    if chunk is None:
        reasons.append(f"unknown chunk id '{item.get('chunk_id')}'")
        if quote:
            alt, s = _best_other_chunk(index, quote, None)
            if alt and s >= QUOTE_MIN:
                suggested = alt.id
        return _result(iid, False, 0.0, 0.0, reasons, suggested, None)

    qs = _quote_score(quote, chunk.text) if quote else 0.0
    if quote and qs < QUOTE_MIN:
        reasons.append(f"quote not found in cited passage (match {qs:.2f})")
        alt, s = _best_other_chunk(index, quote, chunk.id)
        if alt and s >= QUOTE_MIN:
            suggested = alt.id
            reasons.append(f"quote does appear in {alt.id} ({alt.cite()})")

    if item.get("kind") == "question":
        ans = item.get("answer", "")
        cov = _coverage(content_terms(ans), chunk.text)
        if cov < ANSWER_MIN or not _numbers_ok(ans, chunk.text):
            reasons.append(f"correct answer not supported by passage (coverage {cov:.2f})")
        claim_cov = _coverage(content_terms(item.get("claim", "")), chunk.text)
        if claim_cov < 0.35:
            reasons.append(f"question topic barely covered by passage ({claim_cov:.2f})")
    else:
        cov = _coverage(content_terms(item.get("claim", "")), chunk.text)
        claim_cov = cov
        if cov < CLAIM_MIN:
            reasons.append(f"note text weakly supported by passage (coverage {cov:.2f})")

    return _result(iid, not reasons, qs, cov, reasons, suggested, chunk.cite())


def _result(iid, ok, qs, cov, reasons, suggested, cite):
    return {
        "id": iid,
        "verdict": "supported" if ok else "unsupported",
        "quote_match": round(qs, 3),
        "term_coverage": round(cov, 3),
        "reasons": reasons,
        "suggested_chunk_id": suggested,
        "citation": cite,
    }


def verify_batch(index: Index, items: list[dict]) -> list[dict]:
    index.reload_if_changed()
    return [verify_item(index, it) for it in items]
