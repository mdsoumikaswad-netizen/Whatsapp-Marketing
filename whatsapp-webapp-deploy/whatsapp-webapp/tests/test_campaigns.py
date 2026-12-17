import hashlib
import hmac
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

database = tempfile.TemporaryDirectory()
os.environ.update(
    DATABASE_PATH=os.path.join(database.name, "test.db"),
    ADMIN_PASSWORD="test-password",
    SESSION_SECRET="x" * 40,
    COOKIE_SECURE="false",
    WHATSAPP_ACCESS_TOKEN="test",
    WHATSAPP_PHONE_NUMBER_ID="123",
    WHATSAPP_BUSINESS_ACCOUNT_ID="456",
    WHATSAPP_VERIFY_TOKEN="test-verify",
    META_APP_SECRET="test-secret",
)
from app import app, db, process_message


class CampaignTest(unittest.TestCase):
    def test_import_queue_and_delivery(self):
        client = TestClient(app, follow_redirects=False)
        self.assertEqual(client.post("/login", data={"password": "test-password"}).status_code, 303)
        import re
        dashboard = client.get("/").text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', dashboard)[1]
        submission = re.search(r'name="submission" value="([^"]+)"', dashboard)[1]
        csv = "name,phone,consent_at,consent_source,opted_in\n"
        csv += "Ayesha,+8801712345678,2020-01-01T10:00:00+06:00,Web form,yes\n"
        csv += "Other,+8801712345679,2020-01-01T10:00:00+06:00,Web form,no\n"
        result = client.post("/contacts/import", data={"csrf_token": csrf}, files={"upload": ("contacts.csv", csv)})
        self.assertEqual(result.status_code, 303)
        fields = dict(csrf_token=csrf, submission=submission, name="Test", template="offer|en",
                      dry_run="no", confirm_live="true")
        template = dict(name="offer", language="en", status="APPROVED", category="MARKETING",
                        components=[dict(type="BODY", text="Hello {{1}}")])
        with patch("app.requests.get", return_value=Mock(json=lambda: {"data": [template]})):
            first = client.post("/campaigns/send", data=fields)
            second = client.post("/campaigns/send", data=fields)
        self.assertEqual(first.status_code, 303)
        self.assertEqual(first.headers["location"], second.headers["location"])
        with db() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM messages WHERE status='queued'").fetchone()[0], 1)
        with patch("app.requests.post", return_value=Mock(ok=True, json=lambda: {"messages": [{"id": "wamid.test"}]})) as send:
            process_message()
            self.assertEqual(send.call_args.kwargs["json"]["to"], "8801712345678")
        for status in ("read", "delivered"):
            value = dict(metadata={"phone_number_id": "123"}, statuses=[{"id": "wamid.test", "status": status}])
            raw = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
            signature = "sha256=" + hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
            self.assertEqual(client.post("/webhook", content=raw, headers={"x-hub-signature-256": signature}).status_code, 200)
        self.assertIn(">read<", client.get(first.headers["location"]).text)
