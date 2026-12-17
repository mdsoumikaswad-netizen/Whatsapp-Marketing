"""Background sender. Runs in one thread inside the web process.

Every few seconds it:
  1. starts campaigns whose scheduled time has arrived (builds the recipient list),
  2. sends queued messages for running campaigns at the company's send rate,
  3. marks campaigns completed when nothing is left.
Everything lives in the database, so a restart simply resumes where it stopped.
"""
import json
import logging
import threading
import time

from . import db as dbm
from . import whatsapp as wa
from .util import decrypt

log = logging.getLogger("campaignstudio.worker")
BATCH = 60


def company_creds(company):
    return {
        "phone_number_id": company["phone_number_id"],
        "waba_id": company["waba_id"],
        "token": decrypt(company["access_token_enc"]),
        "api_version": company["api_version"] or "v23.0",
    }


def start_due_campaigns(conn):
    now = dbm.utcnow()
    due = conn.execute("SELECT * FROM campaigns WHERE status='scheduled' AND scheduled_at<=?", (now,)).fetchall()
    for camp in due:
        params = [camp["company_id"]]
        where = "company_id=? AND opted_in=1"
        if camp["audience_tag"]:
            where += " AND (','||tags||',') LIKE ?"
            params.append(f"%,{camp['audience_tag']},%")
        contacts = conn.execute(f"SELECT id, phone FROM contacts WHERE {where} ORDER BY id", params).fetchall()
        conn.executemany(
            "INSERT OR IGNORE INTO messages(campaign_id,company_id,contact_id,phone,status,updated_at) VALUES(?,?,?,?, 'queued', ?)",
            [(camp["id"], camp["company_id"], c["id"], c["phone"], now) for c in contacts],
        )
        status = "sending" if contacts else "completed"
        conn.execute(
            "UPDATE campaigns SET status=?, started_at=?, finished_at=CASE WHEN ?='completed' THEN ? ELSE NULL END, error=? WHERE id=?",
            (status, now, status, now, "" if contacts else "No opted-in contacts matched this audience.", camp["id"]),
        )
        conn.commit()


def send_batch(conn, sleep=time.sleep):
    """Send one batch per running campaign. Returns number of API calls made."""
    calls = 0
    running = conn.execute("SELECT * FROM campaigns WHERE status='sending' ORDER BY id").fetchall()
    for camp in running:
        company = conn.execute("SELECT * FROM companies WHERE id=?", (camp["company_id"],)).fetchone()
        template = conn.execute("SELECT * FROM templates WHERE id=?", (camp["template_id"],)).fetchone()
        creds = company_creds(company)
        if not (creds["token"] and creds["phone_number_id"]) or template is None:
            conn.execute("UPDATE campaigns SET status='paused', error=? WHERE id=?",
                         ("WhatsApp connection is not set up (Settings) or the template was removed.", camp["id"]))
            conn.commit()
            continue
        var_map = json.loads(camp["var_map_json"] or "{}")
        delay = 1.0 / max(1, min(int(company["send_rate"] or 10), 80))
        queued = conn.execute(
            "SELECT m.id, m.phone, c.name, c.phone AS cphone, c.opted_in FROM messages m JOIN contacts c ON c.id=m.contact_id "
            "WHERE m.campaign_id=? AND m.status='queued' ORDER BY m.id LIMIT ?", (camp["id"], BATCH)).fetchall()
        if not queued:
            conn.execute("UPDATE campaigns SET status='completed', finished_at=? WHERE id=?", (dbm.utcnow(), camp["id"]))
            conn.commit()
            continue
        for row in queued:
            # Re-read campaign state so Pause / Cancel take effect within a batch.
            state = conn.execute("SELECT status FROM campaigns WHERE id=?", (camp["id"],)).fetchone()["status"]
            if state != "sending":
                break
            if not row["opted_in"]:
                conn.execute("UPDATE messages SET status='skipped', error='Contact opted out', updated_at=? WHERE id=?", (dbm.utcnow(), row["id"]))
                conn.commit()
                continue
            contact = {"name": row["name"], "phone": row["cphone"]}
            calls += 1
            try:
                wamid = wa.send_template(creds, row["phone"], template, var_map, contact, camp["header_media_url"])
                conn.execute("UPDATE messages SET status='accepted', wa_message_id=?, error='', updated_at=? WHERE id=?",
                             (wamid, dbm.utcnow(), row["id"]))
            except wa.MetaError as exc:
                if exc.code in wa.RETRY_CODES:
                    conn.execute("UPDATE messages SET attempts=attempts+1, error=?, updated_at=? WHERE id=?",
                                 (f"Retrying: {exc}"[:400], dbm.utcnow(), row["id"]))
                    conn.execute("UPDATE messages SET status='failed' WHERE id=? AND attempts>=5", (row["id"],))
                    conn.commit()
                    sleep(5)
                    break  # leave it queued; try again on the next pass
                if exc.code in wa.FATAL_CODES:
                    conn.execute("UPDATE campaigns SET status='paused', error=? WHERE id=?",
                                 (f"Paused automatically: {exc} (Meta code {exc.code}). Fix and press Resume.", camp["id"]))
                    conn.commit()
                    break
                conn.execute("UPDATE messages SET status='failed', error=?, updated_at=? WHERE id=?",
                             (f"{exc} (code {exc.code})"[:400], dbm.utcnow(), row["id"]))
            conn.commit()
            sleep(delay)
    return calls


def tick(conn, sleep=time.sleep):
    start_due_campaigns(conn)
    return send_batch(conn, sleep=sleep)


def run_forever(app, interval=3):
    with app.app_context():
        while True:
            conn = None
            try:
                conn = dbm.connect()
                busy = tick(conn)
            except Exception:  # never let the thread die
                log.exception("worker tick failed")
                busy = 0
            finally:
                if conn is not None:
                    conn.close()
            if not busy:
                time.sleep(interval)


_started = False
_lock = threading.Lock()


def start(app):
    global _started
    with _lock:
        if _started:
            return
        _started = True
    t = threading.Thread(target=run_forever, args=(app,), name="campaign-sender", daemon=True)
    t.start()
