from app import config
from app.rag import Index
from app.verifier import verify_item


def idx():
    return Index(config.DOCS_DIR)


def test_loads_all_formats_with_citations():
    i = idx()
    srcs = {c.source for c in i.chunks}
    assert {"photosynthesis.md", "networks_notes.txt", "cell_biology.pdf"} <= srcs
    pdf = [c for c in i.chunks if c.source == "cell_biology.pdf"]
    assert {c.page for c in pdf} == {1, 2}
    assert "p.1" in pdf[0].cite()
    md = [c for c in i.chunks if c.source == "photosynthesis.md"]
    assert any(c.section and "Calvin cycle" in c.section for c in md)


def test_retrieval_finds_right_passage_and_flags_missing_topic():
    i = idx()
    hit = i.search("Where does the Calvin cycle take place", k=3)[0]
    assert "stroma" in hit["text"]
    assert i.search("quantum chromodynamics gluons", k=3) == []


def test_chunk_ids_are_deterministic_across_indexes():
    assert [c.id for c in idx().chunks] == [c.id for c in idx().chunks]


def test_verifier_accepts_supported_and_rejects_fabricated():
    i = idx()
    c = next(c for c in i.chunks if "stroma" in c.text)
    ok = verify_item(i, {"id": "q1", "kind": "question", "chunk_id": c.id,
                         "quote": "The Calvin cycle takes place in the stroma of the chloroplast",
                         "claim": "Where does the Calvin cycle take place?", "answer": "In the stroma of the chloroplast"})
    assert ok["verdict"] == "supported", ok
    bad = verify_item(i, {"id": "q2", "kind": "question", "chunk_id": c.id,
                          "quote": "The Calvin cycle occurs in the nucleus of the cell",
                          "claim": "Where does the Calvin cycle take place?", "answer": "In the nucleus"})
    assert bad["verdict"] == "unsupported"


def test_verifier_suggests_correct_chunk_when_citation_wrong():
    i = idx()
    stroma = next(c for c in i.chunks if "stroma" in c.text)
    wrong = next(c for c in i.chunks if c.source == "networks_notes.txt")
    r = verify_item(i, {"id": "q3", "kind": "question", "chunk_id": wrong.id,
                        "quote": "The Calvin cycle takes place in the stroma of the chloroplast",
                        "claim": "Where does the Calvin cycle take place?", "answer": "stroma chloroplast"})
    assert r["verdict"] == "unsupported" and r["suggested_chunk_id"] == stroma.id


def test_numeric_answers_must_match():
    i = idx()
    c = next(c for c in i.chunks if "26 to 28" in c.text)
    r = verify_item(i, {"id": "q4", "kind": "question", "chunk_id": c.id, "quote": "around 26 to 28 molecules per glucose",
                        "claim": "How much ATP does the electron transport chain produce per glucose?", "answer": "36 molecules"})
    assert r["verdict"] == "unsupported"
