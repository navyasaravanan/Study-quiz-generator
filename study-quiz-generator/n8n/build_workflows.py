"""Generates the two n8n workflow exports (run: python n8n/build_workflows.py)."""
import json
from pathlib import Path

API = "http://localhost:8000"
HDR_CRED = {"httpHeaderAuth": {"id": "", "name": "Quiz API key"}}
WH_CRED = {"httpHeaderAuth": {"id": "", "name": "Quiz webhook secret"}}


def http(name, method, url, pos, body=None, timeout=None):
    p = {"method": method, "url": url, "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth",
         "options": {"timeout": timeout} if timeout else {}}
    if body is not None:
        p.update({"sendBody": True, "specifyBody": "json", "jsonBody": body})
    return {"name": name, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": pos,
            "parameters": p, "credentials": HDR_CRED}


def wait(name, secs, pos):
    return {"name": name, "type": "n8n-nodes-base.wait", "typeVersion": 1.1, "position": pos,
            "parameters": {"resume": "timeInterval", "amount": secs, "unit": "seconds"}}


def if_node(name, left, right, pos, op="equals"):
    return {"name": name, "type": "n8n-nodes-base.if", "typeVersion": 2, "position": pos, "parameters": {"conditions": {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose"},
        "conditions": [{"id": "c1", "leftValue": left, "rightValue": right, "operator": {"type": "string", "operation": op}}],
        "combinator": "and"}}}


def link(a, b, out=0):
    return (a, out, b)


def build(name, nodes, links):
    conns = {}
    for a, out, b in links:
        conns.setdefault(a, {"main": []})
        while len(conns[a]["main"]) <= out:
            conns[a]["main"].append([])
        conns[a]["main"][out].append({"node": b, "type": "main", "index": 0})
    return {"name": name, "nodes": nodes, "connections": conns, "active": False, "settings": {"executionOrder": "v1"}}


# ---------------------------------------------------------------- WF-1: trigger generation, record result
wf1_nodes = [
    {"name": "Trigger (webhook)", "type": "n8n-nodes-base.webhook", "typeVersion": 2, "position": [0, 0],
     "webhookId": "quiz-generate-hook",
     "parameters": {"httpMethod": "POST", "path": "quiz-generate", "authentication": "headerAuth", "responseMode": "responseNode"},
     "credentials": WH_CRED},
    http("Start generation", "POST", f"{API}/runs", [240, 0],
         "={{ JSON.stringify({course: $json.body.course || '', topics: $json.body.topics || [], num_questions: $json.body.num_questions || 5}) }}"),
    {"name": "Reply with run id", "type": "n8n-nodes-base.respondToWebhook", "typeVersion": 1.1, "position": [480, 0],
     "parameters": {"respondWith": "json", "responseBody": "={{ JSON.stringify({run_id: $json.run_id, status: $json.status}) }}"}},
    wait("Wait 10s", 10, [720, 0]),
    http("Poll run", "GET", f"={API}/runs/{{{{ $('Start generation').item.json.run_id }}}}", [960, 0]),
    if_node("Still running?", "={{ $json.status }}", "running", [1200, 0]),
    http("Record generation result", "POST", f"{API}/records", [1440, 100],
         "={{ JSON.stringify({kind: 'generation_result', run_id: $json.run_id, payload: {status: $json.status, "
         "needs_attention: $json.packet ? $json.packet.needs_attention : null, "
         "escalations: $json.packet ? $json.packet.escalations.length : 0, error: $json.error}}) }}"),
]
wf1_links = [link("Trigger (webhook)", "Start generation"), link("Start generation", "Reply with run id"),
             link("Reply with run id", "Wait 10s"), link("Wait 10s", "Poll run"), link("Poll run", "Still running?"),
             link("Still running?", "Wait 10s", 0), link("Still running?", "Record generation result", 1)]

# ---------------------------------------------------------------- WF-2: approved -> store -> real email -> verify receipt
wf2_nodes = [
    {"name": "Approved (webhook)", "type": "n8n-nodes-base.webhook", "typeVersion": 2, "position": [0, 0],
     "webhookId": "quiz-approved-hook",
     "parameters": {"httpMethod": "POST", "path": "quiz-approved", "authentication": "headerAuth", "responseMode": "onReceived"},
     "credentials": WH_CRED},
    http("Store approved output", "POST", f"{API}/records", [240, 0],
         "={{ JSON.stringify({kind: 'approved_output', run_id: $('Approved (webhook)').item.json.body.run_id, payload: {}}) }}"),
    {"name": "Send email (REAL, test inbox)", "type": "n8n-nodes-base.emailSend", "typeVersion": 2.1, "position": [480, 0],
     "parameters": {"fromEmail": "={{ $('Approved (webhook)').item.json.body.to }}",
                    "toEmail": "={{ $('Approved (webhook)').item.json.body.to }}",
                    "subject": "={{ $('Approved (webhook)').item.json.body.subject }}",
                    "emailFormat": "both",
                    "text": "={{ $('Approved (webhook)').item.json.body.text }}",
                    "html": "={{ $('Approved (webhook)').item.json.body.html }}", "options": {}},
     "credentials": {"smtp": {"id": "", "name": "Test inbox SMTP"}}},
    http("Report send status (n8n's claim)", "POST",
         f"={API}/runs/{{{{ $('Approved (webhook)').item.json.body.run_id }}}}/email-status", [720, 0],
         "={{ JSON.stringify({node_status: 'send node completed', accepted: $json.accepted || null, messageId: $json.messageId || null}) }}"),
    wait("Wait 20s for delivery", 20, [960, 0]),
    http("Verify receipt in inbox (IMAP)", "POST",
         f"={API}/runs/{{{{ $('Approved (webhook)').item.json.body.run_id }}}}/verify-receipt", [1200, 0], "={{ '{}' }}", timeout=300000),
    if_node("Received and hash matches?", "={{ String($json.verified) }}", "true", [1440, 0]),
    {"name": "FAIL: not received", "type": "n8n-nodes-base.stopAndError", "typeVersion": 1, "position": [1680, 120],
     "parameters": {"errorMessage": "={{ 'Email NOT verified in test inbox: ' + JSON.stringify($json) }}"}},
    http("Record verified delivery", "POST", f"{API}/records", [1680, -60],
         "={{ JSON.stringify({kind: 'delivery_verified', run_id: $('Approved (webhook)').item.json.body.run_id, payload: $json}) }}"),
]
wf2_links = [link("Approved (webhook)", "Store approved output"), link("Store approved output", "Send email (REAL, test inbox)"),
             link("Send email (REAL, test inbox)", "Report send status (n8n's claim)"),
             link("Report send status (n8n's claim)", "Wait 20s for delivery"),
             link("Wait 20s for delivery", "Verify receipt in inbox (IMAP)"),
             link("Verify receipt in inbox (IMAP)", "Received and hash matches?"),
             link("Received and hash matches?", "Record verified delivery", 0),
             link("Received and hash matches?", "FAIL: not received", 1)]

out = Path(__file__).parent
(out / "wf1_generate.json").write_text(json.dumps(build("Quiz: trigger generation + record result", wf1_nodes, wf1_links), indent=2))
(out / "wf2_approved_email.json").write_text(json.dumps(build("Quiz: store approved output + email + verify receipt", wf2_nodes, wf2_links), indent=2))
print("wrote", [p.name for p in out.glob("wf*.json")])
