import hashlib
import hmac
import io
import json
import re

import pytest

TEMPLATES = [
    {"name": "winter_offer", "language": "en", "status": "APPROVED", "category": "MARKETING", "parameter_format": "POSITIONAL",
     "components": [{"type": "HEADER", "format": "TEXT", "text": "Hello {{1}}"},
                    {"type": "BODY", "text": "Hi {{1}}, get {{2}} off this week."},
                    {"type": "FOOTER", "text": "Reply STOP to unsubscribe"},
                    {"type": "BUTTONS", "buttons": [{"type": "URL", "text": "Shop", "url": "https://x.com/{{1}}"},
                                                    {"type": "QUICK_REPLY", "text": "Stop promotions"}]}]},
    {"name": "named_tpl", "language": "bn", "status": "APPROVED", "category": "MARKETING", "parameter_format": "NAMED",
     "components": [{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Dear {{customer}}, new arrivals!"}]},
    {"name": "pending_one", "language": "en", "status": "PENDING", "category": "MARKETING", "components": [{"type": "BODY", "text": "x"}]},
]


class FakeResp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status
        self.ok = status < 400

    def json(self):
        return self._d


@pytest.fixture
def meta(monkeypatch):
    calls = []
    state = {"fail_codes": {}}

    def fake(method, url, headers=None, timeout=None, json=None, params=None):
        calls.append({"method": method, "url": url, "json": json, "params": params, "auth": headers["Authorization"]})
        if url.endswith("/messages"):
            to = json["to"]
            if to in state["fail_codes"]:
                code = state["fail_codes"][to]
                return FakeResp({"error": {"message": "nope", "code": code}}, 400)
            return FakeResp({"messages": [{"id": f"wamid.{to}"}]})
        if "message_templates" in url and method == "GET":
            return FakeResp({"data": TEMPLATES})
        if "message_templates" in url and method == "POST":
            return FakeResp({"id": "1", "status": "PENDING"})
        return FakeResp({"display_phone_number": "+880 1700-000000", "verified_name": "The Remedist"})

    monkeypatch.setattr("campaignstudio.whatsapp.requests.request", fake)
    return calls, state


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789-abcdefghijkl")
    from campaignstudio import create_app
    return create_app({"START_WORKER": False, "TESTING": True, "SESSION_COOKIE_SECURE": False})


def csrf(client, path="/"):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def post(client, path, data, page="/", **kw):
    data = dict(data, csrf_token=csrf(client, page))
    return client.post(path, data=data, **kw)


@pytest.fixture
def owner(app, meta):
    c = app.test_client()
    assert c.get("/").status_code == 302
    assert c.get("/login").headers["Location"].endswith("/setup")
    r = post(c, "/setup", {"name": "Soumik", "email": "s@example.com", "password": "longpassword1", "company": "The Remedist"}, page="/setup")
    assert r.status_code == 302
    r = post(c, "/settings", {"section": "whatsapp", "phone_number_id": "111", "waba_id": "222", "access_token": "EAAtoken"}, page="/settings", follow_redirects=True)
    assert "Connected to The Remedist" in r.get_data(as_text=True)
    return c


def tick(app):
    from campaignstudio import worker, db
    with app.app_context():
        conn = db.connect()
        worker.tick(conn, sleep=lambda s: None)
        conn.close()


def test_pages_render(owner):
    for path in ["/", "/contacts", "/templates", "/templates/new", "/campaigns", "/campaigns/new", "/inbox", "/settings", "/team", "/companies"]:
        r = owner.get(path)
        assert r.status_code == 200, path


def test_csrf_required(owner):
    assert owner.post("/contacts/add", data={"phone": "01712345678", "consent": "yes"}).status_code == 400


def test_token_encrypted_at_rest(app, owner):
    from campaignstudio import db
    conn = db.connect()
    row = conn.execute("SELECT access_token_enc FROM companies").fetchone()
    assert row[0] and "EAAtoken" not in row[0]


def test_full_campaign_flow(app, owner, meta):
    calls, state = meta
    csv_data = "Name,Mobile,Tags\nAyesha Rahman,01712345678,VIP\nTanvir,+8801812345678,\nBad,123,\nDup,8801712345678,dhaka\n"
    r = post(owner, "/contacts/import", {"consent": "yes", "tags": "winter", "file": (io.BytesIO(csv_data.encode()), "c.csv")},
             page="/contacts", content_type="multipart/form-data", follow_redirects=True)
    body = r.get_data(as_text=True)
    assert "2 added, 1 updated, 1 skipped" in body
    # import without consent tick is refused
    r = post(owner, "/contacts/import", {"file": (io.BytesIO(csv_data.encode()), "c.csv")}, page="/contacts",
             content_type="multipart/form-data", follow_redirects=True)
    assert "Tick the box" in r.get_data(as_text=True)

    from campaignstudio import db
    conn = db.connect()
    tid = conn.execute("SELECT id FROM templates WHERE name='winter_offer'").fetchone()[0]
    a = conn.execute("SELECT * FROM contacts WHERE phone='8801712345678'").fetchone()
    assert a["name"] == "Dup" and set(a["tags"].split(",")) == {"vip", "winter", "dhaka"}

    # test send
    r = post(owner, "/campaigns/new", {"action": "test", "template_id": tid, "name": "x", "src__header:1": "first_name",
                                        "src__body:1": "name", "src__body:2": "text", "val__body:2": "15%",
                                        "src__button:0": "text", "val__button:0": "dec", "test_phone": "01900000000"},
             page="/campaigns/new", follow_redirects=True)
    assert "Test message sent to +8801900000000" in r.get_data(as_text=True)
    payload = calls[-1]["json"]
    assert payload["to"] == "8801900000000"
    comps = {c["type"]: c for c in payload["template"]["components"]}
    assert comps["body"]["parameters"][1]["text"] == "15%"
    assert comps["button"]["parameters"][0]["text"] == "dec"
    assert calls[-1]["auth"] == "Bearer EAAtoken"

    # real campaign to group "winter"
    state["fail_codes"]["8801812345678"] = 131026  # undeliverable -> per-message failure
    r = post(owner, "/campaigns/new", {"action": "send", "when": "now", "template_id": tid, "name": "Dec offer", "audience_tag": "winter",
                                        "src__header:1": "first_name", "src__body:1": "name", "src__body:2": "text", "val__body:2": "15%",
                                        "src__button:0": "text", "val__button:0": "dec"}, page="/campaigns/new")
    assert r.status_code == 302
    cid = int(r.headers["Location"].rsplit("/", 1)[1])
    tick(app)
    tick(app)
    rows = {m["phone"]: m for m in conn.execute("SELECT * FROM messages WHERE campaign_id=?", (cid,))}
    assert rows["8801712345678"]["status"] == "accepted"
    assert rows["8801812345678"]["status"] == "failed"
    assert conn.execute("SELECT status FROM campaigns WHERE id=?", (cid,)).fetchone()[0] == "completed"
    sent = [c for c in calls if c["url"].endswith("/messages") and c["json"]["to"] == "8801712345678"][-1]
    hdr = sent["json"]["template"]["components"][0]
    assert hdr["type"] == "header" and hdr["parameters"][0]["text"] == "Dup"

    detail = owner.get(f"/campaigns/{cid}").get_data(as_text=True)
    assert "Dec offer" in detail and "nope" in detail
    assert owner.get(f"/campaigns/{cid}/export").status_code == 200

    # webhook: needs app secret
    assert owner.post("/webhook", data=b"{}").status_code == 503
    post(owner, "/settings", {"section": "webhook", "app_secret": "shh"}, page="/settings")
    vt = conn.execute("SELECT value FROM settings WHERE key='verify_token'").fetchone()[0]
    r = owner.get(f"/webhook?hub.mode=subscribe&hub.verify_token={vt}&hub.challenge=42")
    assert r.get_data(as_text=True) == "42"
    assert owner.get("/webhook?hub.mode=subscribe&hub.verify_token=bad&hub.challenge=42").status_code == 403

    def hook(payload, secret="shh"):
        raw = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return owner.post("/webhook", data=raw, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})

    assert hook({}, secret="wrong").status_code == 403
    value = {"metadata": {"phone_number_id": "111"},
             "statuses": [{"id": "wamid.8801712345678", "status": "read"}, {"id": "wamid.8801712345678", "status": "delivered"}],
             "messages": [{"from": "8801712345678", "type": "button", "button": {"text": "Stop promotions"}, "id": "in1"}]}
    assert hook({"entry": [{"changes": [{"value": value}]}]}).status_code == 200
    assert conn.execute("SELECT status FROM messages WHERE wa_message_id='wamid.8801712345678'").fetchone()[0] == "read"
    assert conn.execute("SELECT opted_in FROM contacts WHERE phone='8801712345678'").fetchone()[0] == 0
    inbox = owner.get("/inbox?phone=8801712345678").get_data(as_text=True)
    assert "Stop promotions" in inbox and "Type a reply" in inbox

    # START re-subscribes; unknown sender START creates contact
    value = {"metadata": {"phone_number_id": "111"}, "contacts": [{"profile": {"name": "New Person"}}],
             "messages": [{"from": "8801712345678", "type": "text", "text": {"body": "START"}},
                          {"from": "8801555555555", "type": "text", "text": {"body": "বন্ধ"}}]}
    hook({"entry": [{"changes": [{"value": value}]}]})
    assert conn.execute("SELECT opted_in FROM contacts WHERE phone='8801712345678'").fetchone()[0] == 1

    # inbox reply within 24h window
    r = post(owner, "/inbox/reply", {"phone": "8801712345678", "body": "Thanks!"}, page="/inbox?phone=8801712345678")
    assert calls[-1]["json"]["type"] == "text"
    assert owner.get("/").status_code == 200


def test_fatal_error_pauses_and_retry(app, owner, meta):
    calls, state = meta
    post(owner, "/contacts/add", {"name": "A", "phone": "01711111111", "consent": "yes"}, page="/contacts")
    post(owner, "/contacts/add", {"name": "B", "phone": "01722222222", "consent": "yes"}, page="/contacts")
    from campaignstudio import db
    conn = db.connect()
    tid = conn.execute("SELECT id FROM templates WHERE name='named_tpl'").fetchone()[0]
    # media header requires link
    r = post(owner, "/campaigns/new", {"action": "send", "template_id": tid, "name": "N", "src__body:customer": "name"}, page="/campaigns/new")
    assert "needs a public https" in r.get_data(as_text=True)
    state["fail_codes"]["8801711111111"] = 190  # expired token
    r = post(owner, "/campaigns/new", {"action": "send", "template_id": tid, "name": "N", "src__body:customer": "name",
                                        "header_media_url": "https://example.com/a.jpg"}, page="/campaigns/new")
    cid = int(r.headers["Location"].rsplit("/", 1)[1])
    tick(app)
    camp = conn.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
    assert camp["status"] == "paused" and "190" in camp["error"]
    state["fail_codes"].clear()
    post(owner, f"/campaigns/{cid}/action", {"action": "resume"}, page=f"/campaigns/{cid}")
    tick(app)
    tick(app)
    assert conn.execute("SELECT status FROM campaigns WHERE id=?", (cid,)).fetchone()[0] == "completed"
    msg = [c for c in calls if c["url"].endswith("/messages")][-1]["json"]
    comps = msg["template"]["components"]
    assert comps[0]["parameters"][0] == {"type": "image", "image": {"link": "https://example.com/a.jpg"}}
    assert comps[1]["parameters"][0]["parameter_name"] == "customer"


def test_schedule_and_optout_skip(app, owner, meta):
    post(owner, "/contacts/add", {"name": "A", "phone": "01711111111", "consent": "yes"}, page="/contacts")
    from campaignstudio import db
    conn = db.connect()
    tid = conn.execute("SELECT id FROM templates WHERE name='winter_offer'").fetchone()[0]
    r = post(owner, "/campaigns/new", {"action": "send", "when": "later", "scheduled_at": "2099-01-01T10:00", "template_id": tid, "name": "Later",
                                        "src__header:1": "name", "src__body:1": "name", "src__body:2": "text", "val__body:2": "5%",
                                        "src__button:0": "text", "val__button:0": "x"}, page="/campaigns/new")
    cid = int(r.headers["Location"].rsplit("/", 1)[1])
    camp = conn.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
    assert camp["scheduled_at"].startswith("2099-01-01T04:00")  # Dhaka is UTC+6
    tick(app)
    assert conn.execute("SELECT status FROM campaigns WHERE id=?", (cid,)).fetchone()[0] == "scheduled"
    conn.execute("UPDATE campaigns SET scheduled_at='2000-01-01T00:00:00+00:00' WHERE id=?", (cid,))
    conn.commit()
    from campaignstudio.worker import start_due_campaigns
    start_due_campaigns(conn)
    conn.execute("UPDATE contacts SET opted_in=0")
    conn.commit()
    tick(app)
    assert conn.execute("SELECT status FROM messages WHERE campaign_id=?", (cid,)).fetchone()[0] == "skipped"


def test_companies_isolated_and_roles(app, owner, meta):
    post(owner, "/contacts/add", {"name": "A", "phone": "01711111111", "consent": "yes"}, page="/contacts")
    r = post(owner, "/companies/add", {"name": "Aesthetic Hub", "copy_whatsapp_from": "1"}, page="/companies")
    assert r.status_code == 302
    assert "01711111111" not in owner.get("/contacts").get_data(as_text=True)
    assert "+8801711111111" not in owner.get("/contacts").get_data(as_text=True)
    post(owner, "/team/add", {"name": "Staffer", "email": "st@example.com", "password": "longpassword2", "role": "staff", "company_id": "2"}, page="/team")
    c2 = app.test_client()
    post(c2, "/login", {"email": "st@example.com", "password": "longpassword2"}, page="/login")
    assert c2.get("/settings").status_code == 403
    assert c2.get("/companies").status_code == 403
    assert c2.get("/contacts").status_code == 200
    assert c2.get("/contacts/1/optout").status_code == 405
    r = post(c2, "/contacts/1/optout", {}, page="/contacts")
    assert r.status_code == 404  # contact belongs to the other company


def test_template_create_and_xlsx(app, owner, meta):
    calls, _ = meta
    r = post(owner, "/templates/new", {"name": "New Year Offer!", "category": "MARKETING", "language": "en",
                                        "body": "Hi {{1}}, happy new year from us.", "examples": "Ayesha", "stop_button": "yes",
                                        "footer": "Reply STOP"}, page="/templates/new", follow_redirects=True)
    assert "submitted to Meta" in r.get_data(as_text=True)
    created = [c for c in calls if c["method"] == "POST" and "message_templates" in c["url"]][-1]["json"]
    assert created["name"] == "new_year_offer"
    assert created["components"][0]["example"] == {"body_text": [["Ayesha"]]}
    r = post(owner, "/templates/new", {"name": "x", "body": "{{name}} hi", "category": "MARKETING", "language": "en"}, page="/templates/new")
    assert "numbered placeholders" in r.get_data(as_text=True)

    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer Name", "WhatsApp"])
    ws.append(["Rina", 1711000111])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    r = post(owner, "/contacts/import", {"consent": "yes", "file": (buf, "list.xlsx")}, page="/contacts",
             content_type="multipart/form-data", follow_redirects=True)
    assert "1 added" in r.get_data(as_text=True)


def test_phone_normalisation():
    from campaignstudio.util import normalize_phone
    assert normalize_phone("01712-345678") == "8801712345678"
    assert normalize_phone("+880 1712 345678") == "8801712345678"
    assert normalize_phone("008801712345678") == "8801712345678"
    assert normalize_phone("1712345678") == "8801712345678"
    assert normalize_phone("+447911123456") == "447911123456"
    with pytest.raises(ValueError):
        normalize_phone("12")
