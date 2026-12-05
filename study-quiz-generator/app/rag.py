"""RAG over supplied course documents.

* Loads PDF (per page), Markdown / TXT (per heading) and DOCX (per heading).
* Every chunk keeps source file + page and/or section so answers can cite it.
* Retrieval is BM25 (pure Python) with a query-term coverage score, which the
  graph uses to decide whether evidence is sufficient.
* Chunk ids are deterministic, so separate processes (the A2A specialist) that
  index the same folder agree on ids.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, asdict
from pathlib import Path

STOP = set(
    "a an the and or of to in on for with by is are was were be been being as at from that this these those it its "
    "into than then so such can could should would may might will shall do does did not no nor but if else which who "
    "whom what when where why how also their there they them we you your our us has have had about over under between "
    "each other more most some any all both only own same very".split()
)
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-']*")
MAX_WORDS = 170


def tokens(text: str) -> list[str]:
    return [w.lower() for w in WORD.findall(text)]


def content_terms(text: str) -> list[str]:
    return [t for t in tokens(text) if t not in STOP and len(t) > 1]


def normalize(text: str) -> str:
    return " ".join(tokens(text))


@dataclass
class Chunk:
    id: str
    source: str
    page: int | None
    section: str | None
    text: str

    def cite(self) -> str:
        bits = [self.source]
        if self.page is not None:
            bits.append(f"p.{self.page}")
        if self.section:
            bits.append(f"§ {self.section}")
        return ", ".join(bits)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["cite"] = self.cite()
        return d


def _make_id(source: str, page, section, idx: int, text: str) -> str:
    h = hashlib.sha1(f"{source}|{page}|{section}|{idx}|{text[:60]}".encode()).hexdigest()
    return "c_" + h[:8]


def _split_paragraphs(text: str, max_words: int = MAX_WORDS) -> list[str]:
    """Pack paragraphs into windows of <= max_words, splitting long paragraphs by sentence."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces: list[str] = []
    for p in paras:
        p = re.sub(r"\s+", " ", p)
        if len(p.split()) <= max_words:
            pieces.append(p)
        else:
            cur: list[str] = []
            for s in re.split(r"(?<=[.!?])\s+", p):
                if cur and len(" ".join(cur + [s]).split()) > max_words:
                    pieces.append(" ".join(cur))
                    cur = []
                cur.append(s)
            if cur:
                pieces.append(" ".join(cur))
    out: list[str] = []
    cur = ""
    for p in pieces:
        if cur and len((cur + " " + p).split()) > max_words:
            out.append(cur)
            cur = p
        else:
            cur = (cur + " " + p).strip()
    if cur:
        out.append(cur)
    return out


HEADING_MD = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
HEADING_TXT = re.compile(r"^(?:\d+(?:\.\d+)*[.)]?\s+[A-Z][^\n]{2,80}|[A-Z][A-Z0-9 ,:&\-]{3,60})$")


def _load_text_like(path: Path, text: str) -> list[Chunk]:
    chunks: list[Chunk] = []
    stack: list[tuple[int, str]] = []
    buf: list[str] = []
    section: str | None = None

    def flush():
        body = "\n".join(buf).strip()
        buf.clear()
        if not body:
            return
        for piece in _split_paragraphs(body):
            chunks.append(Chunk(_make_id(path.name, None, section, len(chunks), piece), path.name, None, section, piece))

    for line in text.splitlines():
        m = HEADING_MD.match(line)
        if m:
            flush()
            level, title = len(m.group(1)), m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            section = " > ".join(t for _, t in stack)
        elif path.suffix.lower() == ".txt" and HEADING_TXT.match(line.strip()) and len(line.split()) <= 12:
            flush()
            section = line.strip()
        else:
            buf.append(line)
    flush()
    return chunks


def _load_pdf(path: Path) -> list[Chunk]:
    from pypdf import PdfReader

    chunks: list[Chunk] = []
    for pno, page in enumerate(PdfReader(str(path)).pages, start=1):
        text = (page.extract_text() or "").strip()
        if not text:
            continue
        # section = first short heading-like line on the page, if any
        first = next((l.strip() for l in text.splitlines() if l.strip()), "")
        section = first if 2 <= len(first.split()) <= 10 and not first.endswith(".") else None
        for piece in _split_paragraphs(text.replace("\r", "")):
            chunks.append(Chunk(_make_id(path.name, pno, section, len(chunks), piece), path.name, pno, section, piece))
    return chunks


def _load_docx(path: Path) -> list[Chunk]:
    from docx import Document

    md_lines = []
    for p in Document(str(path)).paragraphs:
        style = (p.style.name or "").lower()
        if style.startswith("heading"):
            lvl = int(re.sub(r"\D", "", style) or 1)
            md_lines.append("#" * lvl + " " + p.text)
        else:
            md_lines.append(p.text + "\n")
    fake = Path(path.name + ".md")
    chunks = _load_text_like(fake, "\n".join(md_lines))
    for c in chunks:
        c.source = path.name
        c.id = _make_id(path.name, None, c.section, 0, c.text)
    return chunks


SUPPORTED = {".pdf", ".md", ".txt", ".docx"}


def load_file(path: Path) -> list[Chunk]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return _load_pdf(path)
    if ext == ".docx":
        return _load_docx(path)
    if ext in (".md", ".txt"):
        return _load_text_like(path, path.read_text(encoding="utf-8", errors="ignore"))
    return []


class Index:
    """BM25 index over all chunks in a folder. Reloads itself when the folder changes."""

    def __init__(self, docs_dir: Path):
        self.docs_dir = Path(docs_dir)
        self.chunks: list[Chunk] = []
        self._by_id: dict[str, Chunk] = {}
        self._sig = None
        self.reload_if_changed()

    # -- loading -----------------------------------------------------------
    def _signature(self):
        files = sorted(p for p in self.docs_dir.glob("**/*") if p.suffix.lower() in SUPPORTED and p.is_file())
        return tuple((str(p.relative_to(self.docs_dir)), p.stat().st_mtime_ns, p.stat().st_size) for p in files)

    def reload_if_changed(self) -> bool:
        sig = self._signature()
        if sig == self._sig:
            return False
        chunks: list[Chunk] = []
        for rel, _, _ in sig:
            chunks.extend(load_file(self.docs_dir / rel))
        self.chunks = chunks
        self._by_id = {c.id: c for c in chunks}
        self._tf = [Counter(content_terms(c.text)) for c in chunks]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._avg = (sum(self._len) / len(self._len)) if self._len else 0.0
        df: Counter = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = len(chunks)
        self._idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
        self._sig = sig
        return True

    # -- access ------------------------------------------------------------
    def get(self, chunk_id: str) -> Chunk | None:
        return self._by_id.get(chunk_id)

    def documents(self) -> list[dict]:
        per: Counter = Counter(c.source for c in self.chunks)
        return [{"source": s, "chunks": n} for s, n in sorted(per.items())]

    # -- retrieval ---------------------------------------------------------
    def coverage(self, query: str, chunk: Chunk) -> float:
        q = set(content_terms(query))
        if not q:
            return 0.0
        return len(q & set(content_terms(chunk.text))) / len(q)

    def search(self, query: str, k: int = 4) -> list[dict]:
        """Return top-k hits as dicts: chunk fields + score + coverage."""
        self.reload_if_changed()
        q_terms = content_terms(query)
        if not q_terms or not self.chunks:
            return []
        scores = []
        for i, tf in enumerate(self._tf):
            s = 0.0
            for t in set(q_terms):
                f = tf.get(t, 0)
                if not f:
                    continue
                denom = f + 1.5 * (1 - 0.75 + 0.75 * self._len[i] / (self._avg or 1))
                s += self._idf.get(t, 0.0) * f * 2.5 / denom
            if s > 0:
                scores.append((s, i))
        scores.sort(reverse=True)
        out = []
        for s, i in scores[:k]:
            c = self.chunks[i]
            d = c.to_dict()
            d["score"] = round(s, 3)
            d["coverage"] = round(self.coverage(query, c), 3)
            out.append(d)
        return out

    def outline_topics(self, n: int = 6) -> list[str]:
        """Topics from section headings; falls back to top keywords of a chunk."""
        seen: dict[str, int] = {}
        for c in self.chunks:
            key = (c.section or "").split(" > ")[-1].strip()
            if not key:
                top = [t for t, _ in Counter(content_terms(c.text)).most_common(3)]
                key = " ".join(top)
            if key:
                seen[key] = seen.get(key, 0) + len(c.text.split())
        return [k for k, _ in sorted(seen.items(), key=lambda kv: -kv[1])[:n]]
