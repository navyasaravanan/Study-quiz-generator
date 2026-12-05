"""Teacher UI.  Run:  streamlit run ui/streamlit_app.py"""
import sys
import time
from pathlib import Path

import requests
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402

API = f"http://{config.get('API_HOST', '127.0.0.1')}:{config.get_int('API_PORT', 8000)}"
H = {"X-API-Key": config.get("API_KEY")}

st.set_page_config(page_title="Study Quiz Generator", layout="wide")
st.title("Study Material and Quiz Generator")


def api(method, path, **kw):
    r = requests.request(method, API + path, headers=H, timeout=kw.pop("timeout", 30), **kw)
    r.raise_for_status()
    return r.json()


try:
    docs = api("GET", "/documents")
except Exception as e:
    st.error(f"Backend not reachable at {API}: {e}")
    st.stop()

tab_new, tab_review = st.tabs(["1. Generate", "2. Teacher review and approval"])

with tab_new:
    st.subheader("Course material")
    up = st.file_uploader("Upload PDF / DOCX / MD / TXT", type=["pdf", "docx", "md", "txt"], accept_multiple_files=True)
    if up and st.button("Save uploads"):
        config.DOCS_DIR.mkdir(parents=True, exist_ok=True)
        for f in up:
            (config.DOCS_DIR / Path(f.name).name).write_bytes(f.getbuffer())
        st.success(f"Saved {len(up)} file(s). They are indexed automatically.")
        st.rerun()
    st.caption(f"Indexed: {docs['chunks']} passages from " + ", ".join(f"{d['source']} ({d['chunks']})" for d in docs["documents"]))

    course = st.text_input("Course / unit name", "Biology 101")
    topics = st.text_input("Topics (comma separated, leave empty to use the document headings)")
    n = st.slider("Number of questions", 1, 15, 5)
    direct = st.checkbox("Bypass n8n (development only; the real flow starts the run through n8n)", value=False)
    if st.button("Generate", type="primary"):
        body = {"course": course, "topics": [t.strip() for t in topics.split(",") if t.strip()], "num_questions": n}
        try:
            if direct:
                rid = api("POST", "/runs", json=body)["run_id"]
            else:
                r = requests.post(config.get("N8N_GENERATE_WEBHOOK"), json=body, timeout=30,
                                  headers={"X-Webhook-Secret": config.get("N8N_WEBHOOK_SECRET")})
                r.raise_for_status()
                rid = r.json()["run_id"]
            st.session_state["run_id"] = rid
            st.success(f"Run {rid} started. Open the review tab when it reaches 'pending_approval'.")
        except Exception as e:
            st.error(f"Could not start the run: {e}")

    runs = api("GET", "/runs")["runs"]
    st.subheader("Runs")
    st.dataframe([{"run": r["run_id"], "status": r["status"], "course": r["request"].get("course")} for r in runs],
                 use_container_width=True)

with tab_review:
    rids = [r["run_id"] for r in api("GET", "/runs")["runs"]]
    if not rids:
        st.info("No runs yet.")
        st.stop()
    default = rids.index(st.session_state["run_id"]) if st.session_state.get("run_id") in rids else 0
    rid = st.selectbox("Run", rids, index=default)
    run = api("GET", f"/runs/{rid}")
    st.write(f"**Status:** `{run['status']}`")
    if run["status"] == "running":
        st.info("Agents are working. Refreshing every few seconds...")
        time.sleep(4)
        st.rerun()
    if run.get("error"):
        st.error(run["error"])

    with st.expander("Agent activity log"):
        for e in run["log"]:
            st.text(f"{e['t']}  {e['agent']}: {e['msg']}")

    pk = run.get("packet")
    if pk and run["status"] == "pending_approval":
        if pk["escalations"]:
            st.warning(f"{len(pk['escalations'])} item(s) need your decision (missing evidence or unresolved conflicts).")
            for e in pk["escalations"]:
                st.write(f"- **{e['type']}** {e.get('item_id', '')}: {e['detail']}")
        st.subheader("Study notes")
        for n_ in pk["notes"]:
            ok = n_["status"] == "accepted"
            st.write(f"{'✅' if ok else '⚠️'} **{n_['id']}** {n_['text']}  \n*Source: {n_.get('citation')}*")
        st.subheader("Quiz")
        for q in pk["questions"]:
            ok = q["status"] == "accepted"
            st.markdown(f"{'✅' if ok else '⚠️'} **{q['id']}. {q['question']}**")
            for j, o in enumerate(q["options"]):
                st.write(f"{'ABCD'[j]}. {o}" + ("  ← correct" if j == q["answer_index"] else ""))
            st.caption(f"Source: {q.get('citation')} — “{q.get('quote')}”" + ("" if ok else f"  |  {q.get('why')}"))

        flagged = [i["id"] for i in pk["notes"] + pk["questions"] if i["status"] != "accepted"]
        excluded = st.multiselect("Exclude these items", [i["id"] for i in pk["notes"] + pk["questions"]])
        override = st.multiselect("Include flagged items anyway (teacher override)", flagged)
        approver = st.text_input("Your name (recorded with the approval)", "Teacher")
        feedback = st.text_area("Feedback for regeneration (used when you request changes)")
        st.error("Approving sends a REAL email to the configured TEST inbox via n8n.")
        c1, c2 = st.columns(2)
        if c1.button("Approve and finalize", type="primary"):
            api("POST", f"/runs/{rid}/approval", json={"decision": "approve", "approver": approver,
                                                       "excluded_ids": excluded, "override_ids": override})
            st.rerun()
        if c2.button("Request changes"):
            api("POST", f"/runs/{rid}/approval", json={"decision": "reject", "approver": approver, "feedback": feedback})
            st.rerun()

    if run["status"] == "approved":
        st.success(f"Approved by {run['final']['approved_by']}. {len(run['final']['questions'])} questions finalized.")
        em = run.get("email", {})
        st.write("**Hand-off to n8n:**", em.get("publish"))
        st.write("**n8n says (not proof):**", em.get("n8n_reported"))
        st.write("**Inbox verification (IMAP):**", em.get("receipt") or "pending")
        if st.button("Re-trigger n8n hand-off"):
            st.write(api("POST", f"/runs/{rid}/publish"))
        if st.button("Verify receipt now"):
            with st.spinner("Checking the test inbox..."):
                st.write(api("POST", f"/runs/{rid}/verify-receipt", timeout=400))
            st.rerun()
