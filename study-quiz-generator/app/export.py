"""Render the approved output (Markdown for storage, HTML + text for the email)."""
from __future__ import annotations

import html


def _cite(i: dict) -> str:
    return i.get("citation") or "no citation"


def to_markdown(f: dict) -> str:
    L = [f"# Study notes and quiz: {f.get('course') or 'Course'}",
         f"_Run {f['run_id']} · approved by {f['approved_by']} at {f['approved_at']}_", "", "## Study notes"]
    for n in f["notes"]:
        L.append(f"- {n['text']}  \n  _Source: {_cite(n)}_")
    L += ["", "## Quiz"]
    for k, q in enumerate(f["questions"], 1):
        L.append(f"**Q{k}. {q['question']}**")
        for j, o in enumerate(q["options"]):
            L.append(f"  {'ABCDEFGH'[j]}. {o}")
        L.append("")
    L += ["## Answer key"]
    for k, q in enumerate(f["questions"], 1):
        L.append(f"{k}. **{'ABCDEFGH'[q['answer_index']]}** – {q.get('explanation', '')}  \n   _Source: {_cite(q)}_ — “{q.get('quote', '')}”")
    if f.get("evidence_gaps"):
        L += ["", "## Not covered by the supplied material", *[f"- {g}" for g in f["evidence_gaps"]]]
    L += ["", f"content-hash: {f['content_sha256'][:16]}"]
    return "\n".join(L)


def to_html(f: dict) -> str:
    e = html.escape
    parts = [f"<h2>Study notes and quiz: {e(f.get('course') or 'Course')}</h2>",
             f"<p><small>Run {e(f['run_id'])} · approved by {e(f['approved_by'])} at {e(f['approved_at'])}</small></p>",
             "<h3>Study notes</h3><ul>"]
    parts += [f"<li>{e(n['text'])} <em>[{e(_cite(n))}]</em></li>" for n in f["notes"]]
    parts.append("</ul><h3>Quiz</h3><ol>")
    for q in f["questions"]:
        opts = "".join(f"<li>{e(o)}</li>" for o in q["options"])
        parts.append(f"<li><strong>{e(q['question'])}</strong><ol type='A'>{opts}</ol></li>")
    parts.append("</ol><h3>Answer key</h3><ol>")
    for q in f["questions"]:
        parts.append(f"<li><strong>{'ABCDEFGH'[q['answer_index']]}</strong> – {e(q.get('explanation', ''))} "
                     f"<em>[{e(_cite(q))}]</em></li>")
    parts.append("</ol>")
    if f.get("evidence_gaps"):
        parts.append("<h3>Not covered by the supplied material</h3><ul>" + "".join(f"<li>{e(g)}</li>" for g in f["evidence_gaps"]) + "</ul>")
    parts.append(f"<hr><small>content-hash: {f['content_sha256'][:16]}</small>")
    return "\n".join(parts)
