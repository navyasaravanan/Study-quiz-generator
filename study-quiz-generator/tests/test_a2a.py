import threading
from http.server import ThreadingHTTPServer

import pytest

from app import a2a_server
from app.a2a_client import A2AError, GroundingVerifierClient


@pytest.fixture()
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), a2a_server.Handler)
    a2a_server.PORT, a2a_server.HOST = srv.server_port, "127.0.0.1"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_agent_card_and_verify_over_a2a(server):
    cli = GroundingVerifierClient(server)
    assert cli.discover()["skills"][0]["id"] == "verify_grounding"
    chunk = next(c for c in a2a_server.INDEX.chunks if "stroma" in c.text)
    res = cli.verify([{"id": "q1", "kind": "question", "chunk_id": chunk.id,
                       "quote": "The Calvin cycle takes place in the stroma of the chloroplast",
                       "claim": "Where does the Calvin cycle take place?", "answer": "stroma of the chloroplast"},
                      {"id": "q2", "kind": "note", "chunk_id": "c_nope", "quote": "made up", "claim": "made up claim"}])
    assert res["agent"] == "Grounding Verifier"
    assert res["results"]["q1"]["verdict"] == "supported"
    assert res["results"]["q2"]["verdict"] == "unsupported"


def test_unreachable_specialist_raises():
    with pytest.raises(A2AError):
        GroundingVerifierClient("http://127.0.0.1:9").verify([])
