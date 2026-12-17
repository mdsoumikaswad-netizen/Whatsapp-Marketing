import csv
import functools
import hashlib
import hmac
import io
import json
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import whatsapp as wa
from .db import get_db, get_setting, set_setting, utcnow
from .util import (clean_tags, decrypt, encrypt, local_input_to_utc, merge_tags,
                   normalize_phone, parse_consent_date, slugify_template_name)
from .worker import company_creds

bp = Blueprint("main", __name__)

OPT_OUT_WORDS = {"stop", "stop promotions", "unsubscribe", "opt out", "optout", "cancel", "end", "quit",
                 "বন্ধ", "বন্ধ করুন", "আর না", "stop all"}
OPT_IN_WORDS = {"start", "subscribe", "চালু", "চালু করুন"}
_login_attempts = defaultdict(list)


# ---------------------------------------------------------------- helpers

def login_required(role=None):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            uid = session.get("uid")
            if not uid:
                return redirect(url_for("main.login", next=request.path))
            conn = get_db()
            user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not user:
                session.clear()
                return redirect(url_for("main.login"))
            g.user = user
            if user["role"] == "owner":
                g.companies = conn.execute("SELECT * FROM companies ORDER BY name").fetchall()
            else:
                g.companies = conn.execute("SELECT * FROM companies WHERE id=?", (user["company_id"],)).fetchall()
            cid = session.get("company_id")
            g.company = next((c for c in g.companies if c["id"] == cid), min(g.companies, key=lambda c: c["id"]) if g.companies else None)
            if g.company is None and request.endpoint not in ("main.companies", "main.company_add", "main.logout"):
                return redirect(url_for("main.companies"))
            if role == "owner" and user["role"] != "owner":
                abort(403)
            if role == "admin" and user["role"] not in ("owner", "admin"):
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def cid():
    return g.company["id"]


def back(default="main.dashboard", **kw):
    return redirect(request.form.get("next") or url_for(default, **kw))


def own_row(table, row_id):
    row = get_db().execute(f"SELECT * FROM {table} WHERE id=? AND company_id=?", (row_id, cid())).fetchone()
    if not row:
        abort(404)
    return row


def creds_ready(company):
    return bool(company["phone_number_id"] and company["waba_id"] and company["access_token_enc"])


def site_url():
    return request.url_root.rstrip("/").replace("http://", "https://") if not request.host.startswith(("127.", "localhost")) else request.url_root.rstrip("/")


# ---------------------------------------------------------------- setup & auth

@bp.get("/health")
def health():
    return {"status": "ok"}


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    conn = get_db()
    if conn.execute("SELECT count(*) FROM users").fetchone()[0]:
        return redirect(url_for("main.login"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:200]
        password = request.form.get("password", "")
        company = request.form.get("company", "").strip()[:80]
        if not (name and company and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
            flash("Fill in every field with a valid email.", "error")
        elif len(password) < 10:
            flash("Use a password of at least 10 characters.", "error")
        else:
            now = utcnow()
            cur = conn.execute("INSERT INTO companies(name, created_at) VALUES(?,?)", (company, now))
            conn.execute("INSERT INTO users(email,name,password_hash,role,company_id,created_at) VALUES(?,?,?,?,?,?)",
                         (email, name, generate_password_hash(password), "owner", None, now))
            if not get_setting(conn, "verify_token"):
                set_setting(conn, "verify_token", secrets.token_urlsafe(24))
            conn.commit()
            session.clear()
            session["uid"] = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"]
            session["company_id"] = cur.lastrowid
            session.permanent = True
            flash("Welcome! Next step: connect WhatsApp in Settings.", "ok")
            return redirect(url_for("main.dashboard"))
    return render_template("setup.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    conn = get_db()
    if not conn.execute("SELECT count(*) FROM users").fetchone()[0]:
        return redirect(url_for("main.setup"))
    if request.method == "POST":
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        recent = [t for t in _login_attempts[ip] if t > time.time() - 900]
        _login_attempts[ip] = recent
        if len(recent) >= 10:
            flash("Too many attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html"), 429
        email = request.form.get("email", "").strip().lower()
        user = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear()
            session["uid"] = user["id"]
            session["company_id"] = user["company_id"]
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("main.dashboard"))
        _login_attempts[ip].append(time.time())
        flash("Email or password is incorrect.", "error")
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("main.login"))


@bp.post("/company/switch")
@login_required()
def company_switch():
    wanted = request.form.get("company_id", type=int)
    if any(c["id"] == wanted for c in g.companies):
        session["company_id"] = wanted
    return redirect(url_for("main.dashboard"))


# ---------------------------------------------------------------- dashboard

@bp.get("/")
@login_required()
def dashboard():
    conn = get_db()
    c = g.company
    stats = conn.execute(
        "SELECT sum(opted_in=1) AS active, sum(opted_in=0) AS optedout, count(*) AS total FROM contacts WHERE company_id=?",
        (cid(),)).fetchone()
    since = datetime.now(timezone.utc).timestamp() - 30 * 86400
    since_iso = datetime.fromtimestamp(since, timezone.utc).replace(microsecond=0).isoformat()
    msg = conn.execute(
        "SELECT count(*) AS total, sum(status IN ('accepted','sent','delivered','read')) AS sent, "
        "sum(status IN ('delivered','read')) AS delivered, sum(status='read') AS read, sum(status='failed') AS failed "
        "FROM messages WHERE company_id=? AND updated_at>=? AND status NOT IN ('queued','skipped')", (cid(), since_iso)).fetchone()
    templates_ok = conn.execute("SELECT count(*) FROM templates WHERE company_id=? AND status='APPROVED'", (cid(),)).fetchone()[0]
    campaigns = conn.execute(
        "SELECT ca.*, t.name AS template_name FROM campaigns ca JOIN templates t ON t.id=ca.template_id "
        "WHERE ca.company_id=? ORDER BY ca.id DESC LIMIT 5", (cid(),)).fetchall()
    checklist = [
        ("Connect your WhatsApp Business number", creds_ready(c), url_for("main.settings")),
        ("Get an approved message template", templates_ok > 0, url_for("main.templates")),
        ("Add customers who agreed to receive WhatsApp messages", (stats["active"] or 0) > 0, url_for("main.contacts")),
        ("Turn on delivery tracking and auto-unsubscribe (webhook)", bool(get_setting(get_db(), "app_secret_enc")) and bool(get_setting(get_db(), "webhook_seen")), url_for("main.settings") + "#webhook"),
        ("Send your first campaign", bool(campaigns), url_for("main.campaign_new")),
    ]
    return render_template("dashboard.html", stats=stats, msg=msg, campaigns=campaigns, checklist=checklist)


# ---------------------------------------------------------------- contacts

@bp.get("/contacts")
@login_required()
def contacts():
    conn = get_db()
    q = request.args.get("q", "").strip()
    tag = request.args.get("tag", "").strip().lower()
    state = request.args.get("state", "active")
    page = max(1, request.args.get("page", 1, type=int))
    where, params = ["company_id=?"], [cid()]
    if q:
        where.append("(name LIKE ? OR phone LIKE ?)")
        params += [f"%{q}%", f"%{q.lstrip('+')}%"]
    if tag:
        where.append("(','||tags||',') LIKE ?")
        params.append(f"%,{tag},%")
    if state == "active":
        where.append("opted_in=1")
    elif state == "optedout":
        where.append("opted_in=0")
    w = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) FROM contacts WHERE {w}", params).fetchone()[0]
    rows = conn.execute(f"SELECT * FROM contacts WHERE {w} ORDER BY id DESC LIMIT 100 OFFSET ?", params + [(page - 1) * 100]).fetchall()
    return render_template("contacts.html", rows=rows, total=total, page=page, q=q, tag=tag, state=state, tags=all_tags())


def all_tags():
    tags = set()
    for r in get_db().execute("SELECT DISTINCT tags FROM contacts WHERE company_id=? AND tags!=''", (cid(),)):
        tags.update(t for t in r["tags"].split(",") if t)
    return sorted(tags)


def upsert_contact(conn, name, phone, tags, consent_at, consent_source):
    existing = conn.execute("SELECT id, tags, opted_in FROM contacts WHERE company_id=? AND phone=?", (cid(), phone)).fetchone()
    if existing:
        conn.execute("UPDATE contacts SET name=?, tags=? WHERE id=?", (name, merge_tags(existing["tags"], tags), existing["id"]))
        return "updated"
    conn.execute("INSERT INTO contacts(company_id,name,phone,tags,consent_at,consent_source,created_at) VALUES(?,?,?,?,?,?,?)",
                 (cid(), name, phone, tags, consent_at, consent_source, utcnow()))
    return "added"


@bp.post("/contacts/add")
@login_required()
def contact_add():
    if request.form.get("consent") != "yes":
        flash("Only add people who agreed to receive WhatsApp messages from you. Tick the box to confirm.", "error")
        return redirect(url_for("main.contacts"))
    try:
        phone = normalize_phone(request.form.get("phone"), g.company["country_code"])
    except ValueError:
        flash("That phone number doesn't look right. Example: 01712345678 or +8801712345678.", "error")
        return redirect(url_for("main.contacts"))
    name = request.form.get("name", "").strip()[:100] or "Customer"
    source = request.form.get("consent_source", "").strip()[:200] or f"Added manually by {g.user['name']}"
    result = upsert_contact(get_db(), name, phone, clean_tags(request.form.get("tags")), utcnow(), source)
    flash(f"Contact {result}.", "ok")
    return redirect(url_for("main.contacts"))


def read_rows(upload):
    filename = (upload.filename or "").lower()
    raw = upload.read()
    if filename.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        header = [str(h or "").strip().lower() for h in next(it, [])]
        for values in it:
            yield {header[i]: ("" if v is None else str(v)) for i, v in enumerate(values) if i < len(header)}
        return
    text = None
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("Could not read the file. Save it as CSV (UTF-8) or Excel (.xlsx).")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    for row in csv.DictReader(io.StringIO(text), dialect=dialect):
        yield {str(k or "").strip().lower(): (v or "") for k, v in row.items()}


def pick(row, *names):
    for n in names:
        for k, v in row.items():
            if k == n or k.replace(" ", "_") == n:
                if str(v).strip():
                    return str(v).strip()
    return ""


@bp.post("/contacts/import")
@login_required()
def contact_import():
    if request.form.get("consent") != "yes":
        flash("Tick the box to confirm everyone in the file agreed to receive WhatsApp messages from you.", "error")
        return redirect(url_for("main.contacts"))
    upload = request.files.get("file")
    if not upload or not upload.filename:
        flash("Choose a CSV or Excel file first.", "error")
        return redirect(url_for("main.contacts"))
    default_source = request.form.get("consent_source", "").strip()[:200] or "Imported list (consent confirmed by uploader)"
    extra_tags = clean_tags(request.form.get("tags"))
    conn = get_db()
    counts = {"added": 0, "updated": 0, "skipped": 0}
    try:
        for i, row in enumerate(read_rows(upload)):
            if i >= 50000:
                break
            raw_phone = pick(row, "phone", "mobile", "number", "whatsapp", "phone_number", "mobile_number", "contact", "cell")
            try:
                phone = normalize_phone(raw_phone, g.company["country_code"])
            except ValueError:
                counts["skipped"] += 1
                continue
            optin = pick(row, "opted_in", "opt_in", "consent").lower()
            if optin and optin in ("no", "false", "0", "n"):
                counts["skipped"] += 1
                continue
            name = (pick(row, "name", "full_name", "customer", "customer_name", "first_name") or "Customer")[:100]
            consent_at = parse_consent_date(pick(row, "consent_at", "consent_date", "opt_in_date")) or utcnow()
            source = pick(row, "consent_source", "source")[:200] or default_source
            tags = merge_tags(clean_tags(pick(row, "tags", "tag", "group", "segment")), extra_tags)
            counts[upsert_contact(conn, name, phone, tags, consent_at, source)] += 1
    except Exception as exc:  # bad file
        conn.rollback()
        flash(f"Could not import that file: {exc}", "error")
        return redirect(url_for("main.contacts"))
    flash(f"Import finished: {counts['added']} added, {counts['updated']} updated, {counts['skipped']} skipped (missing/invalid number or marked as not opted in).", "ok")
    return redirect(url_for("main.contacts"))


@bp.post("/contacts/<int:contact_id>/optout")
@login_required()
def contact_optout(contact_id):
    own_row("contacts", contact_id)
    get_db().execute("UPDATE contacts SET opted_in=0, opted_out_at=? WHERE id=?", (utcnow(), contact_id))
    flash("Contact unsubscribed. They won't receive campaigns.", "ok")
    return back("main.contacts")


@bp.post("/contacts/<int:contact_id>/delete")
@login_required("admin")
def contact_delete(contact_id):
    own_row("contacts", contact_id)
    get_db().execute("DELETE FROM contacts WHERE id=?", (contact_id,))
    flash("Contact deleted.", "ok")
    return back("main.contacts")


@bp.get("/contacts/export")
@login_required()
def contacts_export():
    rows = get_db().execute("SELECT name, phone, tags, opted_in, consent_at, consent_source, opted_out_at, created_at FROM contacts WHERE company_id=? ORDER BY id", (cid(),)).fetchall()
    return csv_response("contacts.csv", ["name", "phone", "tags", "opted_in", "consent_at", "consent_source", "opted_out_at", "created_at"],
                        [["\t" + r[0] if r[0][:1] in "=+-@" else r[0], "+" + r[1], r[2], "yes" if r[3] else "no", r[4], r[5], r[6] or "", r[7]] for r in rows])


@bp.get("/contacts/sample.csv")
@login_required()
def contacts_sample():
    return csv_response("contacts-sample.csv", ["name", "phone", "tags", "consent_source"],
                        [["Ayesha Rahman", "01712345678", "dhaka,vip", "Signed up at pharmacy counter"],
                         ["Tanvir Hasan", "+8801812345678", "chattogram", "Website form"]])


def csv_response(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


# ---------------------------------------------------------------- templates

@bp.get("/templates")
@login_required()
def templates():
    rows = get_db().execute("SELECT * FROM templates WHERE company_id=? ORDER BY status!='APPROVED', name", (cid(),)).fetchall()
    items = [dict(r, preview=wa.template_preview(json.loads(r["components_json"]))) for r in rows]
    return render_template("templates.html", items=items, ready=creds_ready(g.company))


def sync_templates(company):
    data = wa.fetch_templates(company_creds(company))
    conn = get_db()
    now = utcnow()
    seen = set()
    for t in data:
        key = (t.get("name"), t.get("language"))
        seen.add(key)
        conn.execute(
            "INSERT INTO templates(company_id,name,language,category,status,parameter_format,components_json,synced_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(company_id,name,language) DO UPDATE SET category=excluded.category, status=excluded.status, "
            "parameter_format=excluded.parameter_format, components_json=excluded.components_json, synced_at=excluded.synced_at",
            (company["id"], t.get("name"), t.get("language"), t.get("category", ""), t.get("status", ""),
             t.get("parameter_format") or "POSITIONAL", json.dumps(t.get("components") or []), now))
    for r in conn.execute("SELECT id, name, language FROM templates WHERE company_id=?", (company["id"],)).fetchall():
        if (r["name"], r["language"]) not in seen:
            conn.execute("UPDATE templates SET status='DELETED' WHERE id=?", (r["id"],))
    return len(data)


@bp.post("/templates/sync")
@login_required()
def templates_sync():
    if not creds_ready(g.company):
        flash("Connect WhatsApp in Settings first.", "error")
        return redirect(url_for("main.settings"))
    try:
        n = sync_templates(g.company)
        flash(f"Fetched {n} templates from WhatsApp.", "ok")
    except wa.MetaError as exc:
        flash(f"WhatsApp said: {exc}", "error")
    return redirect(url_for("main.templates"))


@bp.route("/templates/new", methods=["GET", "POST"])
@login_required()
def template_new():
    if request.method == "POST":
        if not creds_ready(g.company):
            flash("Connect WhatsApp in Settings first.", "error")
            return redirect(url_for("main.settings"))
        name = slugify_template_name(request.form.get("name"))
        body = request.form.get("body", "").strip()
        header = request.form.get("header", "").strip()
        footer = request.form.get("footer", "").strip()
        language = request.form.get("language", "en")
        category = request.form.get("category", "MARKETING")
        examples = [e.strip() for e in request.form.get("examples", "").split("|") if e.strip()]
        named = [v for v in wa.VAR_RE.findall(body + header) if not v.isdigit()]
        errors = []
        if not name:
            errors.append("Give the template a name.")
        if not body or len(body) > 1024:
            errors.append("Message text is required (max 1024 characters).")
        if named:
            errors.append("Use numbered placeholders like {{1}} and {{2}} for personalised parts.")
        if len(header) > 60 or len(footer) > 60:
            errors.append("Header and footer can be at most 60 characters.")
        if category not in ("MARKETING", "UTILITY") or not re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", language):
            errors.append("Pick a valid category and language.")
        if body.startswith("{{") or body.endswith("}}"):
            errors.append("Meta rejects messages that start or end with a placeholder. Add some words before/after it.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("template_new.html", form=request.form)
        try:
            res = wa.create_template(company_creds(g.company), name, language, category, body, header, footer,
                                     request.form.get("stop_button") == "yes", examples)
            try:
                sync_templates(g.company)
            except wa.MetaError:
                pass
            flash(f"Template “{name}” submitted to Meta (status: {res.get('status', 'PENDING')}). Approval usually takes minutes to a few hours — press “Refresh from WhatsApp” to check.", "ok")
            return redirect(url_for("main.templates"))
        except wa.MetaError as exc:
            flash(f"WhatsApp rejected the template: {exc}", "error")
            return render_template("template_new.html", form=request.form)
    return render_template("template_new.html", form={})


# ---------------------------------------------------------------- campaigns

@bp.get("/campaigns")
@login_required()
def campaigns():
    rows = get_db().execute(
        "SELECT ca.*, t.name AS template_name, "
        "(SELECT count(*) FROM messages m WHERE m.campaign_id=ca.id) AS total, "
        "(SELECT count(*) FROM messages m WHERE m.campaign_id=ca.id AND m.status IN ('accepted','sent','delivered','read')) AS sent, "
        "(SELECT count(*) FROM messages m WHERE m.campaign_id=ca.id AND m.status IN ('delivered','read')) AS delivered, "
        "(SELECT count(*) FROM messages m WHERE m.campaign_id=ca.id AND m.status='read') AS read, "
        "(SELECT count(*) FROM messages m WHERE m.campaign_id=ca.id AND m.status='failed') AS failed "
        "FROM campaigns ca JOIN templates t ON t.id=ca.template_id WHERE ca.company_id=? ORDER BY ca.id DESC", (cid(),)).fetchall()
    return render_template("campaigns.html", rows=rows)


def approved_templates():
    rows = get_db().execute("SELECT * FROM templates WHERE company_id=? AND status='APPROVED' ORDER BY name", (cid(),)).fetchall()
    out = []
    for r in rows:
        comps = json.loads(r["components_json"])
        out.append(dict(r, slots=wa.template_slots(comps), preview=wa.template_preview(comps)))
    return out


def audience_count(tag):
    sql = "SELECT count(*) FROM contacts WHERE company_id=? AND opted_in=1"
    params = [cid()]
    if tag:
        sql += " AND (','||tags||',') LIKE ?"
        params.append(f"%,{tag},%")
    return get_db().execute(sql, params).fetchone()[0]


def read_var_map(template):
    var_map = {}
    for slot in template["slots"]:
        if slot["kind"] != "text":
            continue
        src = request.form.get(f"src__{slot['key']}", "text")
        if src not in ("name", "first_name", "phone", "text"):
            src = "text"
        var_map[slot["key"]] = {"source": src, "value": request.form.get(f"val__{slot['key']}", "").strip()[:500]}
    return var_map


@bp.route("/campaigns/new", methods=["GET", "POST"])
@login_required()
def campaign_new():
    tpls = approved_templates()
    tags = all_tags()
    counts = {"": audience_count("")}
    counts.update({t: audience_count(t) for t in tags})
    if request.method == "POST":
        tid = request.form.get("template_id", type=int)
        template = next((t for t in tpls if t["id"] == tid), None)
        name = request.form.get("name", "").strip()[:100]
        tag = request.form.get("audience_tag", "").strip().lower()
        media = request.form.get("header_media_url", "").strip()
        when = request.form.get("when", "now")
        errors = []
        if not template:
            errors.append("Choose an approved template.")
        if not name:
            errors.append("Give the campaign a name.")
        if tag and tag not in tags:
            errors.append("That audience group doesn't exist.")
        var_map = read_var_map(template) if template else {}
        if template:
            for slot in template["slots"]:
                if slot["kind"] == "media" and not re.match(r"https://\S+$", media):
                    errors.append("This template needs a public https:// link to the header image/video/document.")
                if slot["kind"] == "text" and var_map[slot["key"]]["source"] == "text" and not var_map[slot["key"]]["value"]:
                    errors.append(f"Fill in {slot['label']}.")
        scheduled = utcnow()
        if when == "later":
            try:
                scheduled = local_input_to_utc(request.form.get("scheduled_at", ""), g.company["timezone"])
            except ValueError:
                errors.append("Pick a valid date and time for scheduling.")
        if request.form.get("action") == "test":
            if errors:
                for e in errors:
                    flash(e, "error")
            else:
                test_send(template, var_map, media)
            return render_template("campaign_new.html", templates=tpls, tags=tags, counts=counts, form=request.form.to_dict())
        if not errors and audience_count(tag) == 0:
            errors.append("No opted-in contacts in this audience yet. Add contacts first.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("campaign_new.html", templates=tpls, tags=tags, counts=counts, form=request.form.to_dict())
        cur = get_db().execute(
            "INSERT INTO campaigns(company_id,name,template_id,audience_tag,var_map_json,header_media_url,status,scheduled_at,created_by,created_at) "
            "VALUES(?,?,?,?,?,?, 'scheduled', ?,?,?)",
            (cid(), name, template["id"], tag, json.dumps(var_map), media, scheduled, g.user["id"], utcnow()))
        flash("Campaign scheduled." if when == "later" else "Campaign started. Messages are going out now — this page updates as they are delivered.", "ok")
        return redirect(url_for("main.campaign_detail", campaign_id=cur.lastrowid))
    if not tpls:
        flash("You need at least one approved template before sending. Create or refresh templates first.", "error")
    return render_template("campaign_new.html", templates=tpls, tags=tags, counts=counts, form={})


def test_send(template, var_map, media):
    if not creds_ready(g.company):
        flash("Connect WhatsApp in Settings first.", "error")
        return
    try:
        to = normalize_phone(request.form.get("test_phone"), g.company["country_code"])
    except ValueError:
        flash("Enter a valid phone number for the test message.", "error")
        return
    try:
        wa.send_template(company_creds(g.company), to, template, var_map, {"name": g.user["name"], "phone": to}, media)
        flash(f"Test message sent to +{to}. Check that phone's WhatsApp.", "ok")
    except wa.MetaError as exc:
        flash(f"Test failed — WhatsApp said: {exc} (code {exc.code})", "error")


@bp.get("/campaigns/<int:campaign_id>")
@login_required()
def campaign_detail(campaign_id):
    camp = own_row("campaigns", campaign_id)
    conn = get_db()
    template = conn.execute("SELECT * FROM templates WHERE id=?", (camp["template_id"],)).fetchone()
    counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) AS n FROM messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
    status_filter = request.args.get("status", "")
    sql = "SELECT m.*, c.name FROM messages m JOIN contacts c ON c.id=m.contact_id WHERE m.campaign_id=?"
    params = [campaign_id]
    if status_filter:
        sql += " AND m.status=?"
        params.append(status_filter)
    logs = conn.execute(sql + " ORDER BY m.id LIMIT 500", params).fetchall()
    return render_template("campaign_detail.html", camp=camp, template=template, counts=counts, logs=logs,
                           status_filter=status_filter, preview=filled_preview(template, json.loads(camp["var_map_json"] or "{}")))


def filled_preview(template, var_map):
    labels = {"name": "[customer name]", "first_name": "[first name]", "phone": "[customer number]"}
    comps = json.loads(template["components_json"])
    p = wa.template_preview(comps)

    def fill(text, prefix):
        def rep(m):
            mp = var_map.get(f"{prefix}:{m.group(1)}") or {}
            return labels.get(mp.get("source")) or mp.get("value") or m.group(0)
        return wa.VAR_RE.sub(rep, text or "")
    p["header"] = fill(p["header"], "header")
    p["body"] = fill(p["body"], "body")
    return p


@bp.post("/campaigns/<int:campaign_id>/action")
@login_required()
def campaign_action(campaign_id):
    camp = own_row("campaigns", campaign_id)
    action = request.form.get("action")
    conn = get_db()
    if action == "pause" and camp["status"] in ("sending", "scheduled"):
        conn.execute("UPDATE campaigns SET status='paused' WHERE id=?", (campaign_id,))
    elif action == "resume" and camp["status"] == "paused":
        conn.execute("UPDATE campaigns SET status=?, error='' WHERE id=?", ("sending" if camp["started_at"] else "scheduled", campaign_id))
    elif action == "cancel" and camp["status"] in ("sending", "scheduled", "paused"):
        conn.execute("UPDATE campaigns SET status='cancelled', finished_at=? WHERE id=?", (utcnow(), campaign_id))
        conn.execute("UPDATE messages SET status='skipped', error='Campaign cancelled', updated_at=? WHERE campaign_id=? AND status='queued'", (utcnow(), campaign_id))
    elif action == "retry_failed" and camp["status"] in ("completed", "paused", "cancelled"):
        n = conn.execute("UPDATE messages SET status='queued', error='', attempts=0 WHERE campaign_id=? AND status='failed'", (campaign_id,)).rowcount
        if n:
            conn.execute("UPDATE campaigns SET status='sending', finished_at=NULL, error='' WHERE id=?", (campaign_id,))
    return redirect(url_for("main.campaign_detail", campaign_id=campaign_id))


@bp.get("/campaigns/<int:campaign_id>/export")
@login_required()
def campaign_export(campaign_id):
    own_row("campaigns", campaign_id)
    rows = get_db().execute("SELECT c.name, m.phone, m.status, m.error, m.updated_at FROM messages m JOIN contacts c ON c.id=m.contact_id WHERE m.campaign_id=? ORDER BY m.id", (campaign_id,)).fetchall()
    return csv_response(f"campaign-{campaign_id}.csv", ["name", "phone", "status", "error", "updated_at"],
                        [[r[0], "+" + r[1], r[2], r[3], r[4]] for r in rows])


@bp.get("/campaigns/<int:campaign_id>/progress")
@login_required()
def campaign_progress(campaign_id):
    camp = own_row("campaigns", campaign_id)
    counts = {r["status"]: r["n"] for r in get_db().execute("SELECT status, count(*) AS n FROM messages WHERE campaign_id=? GROUP BY status", (campaign_id,))}
    return {"status": camp["status"], "counts": counts, "error": camp["error"]}


# ---------------------------------------------------------------- inbox

@bp.get("/inbox")
@login_required()
def inbox():
    conn = get_db()
    threads = conn.execute(
        "SELECT i.phone, max(i.created_at) AS last_at, c.name, c.opted_in, "
        "(SELECT body FROM inbound j WHERE j.company_id=i.company_id AND j.phone=i.phone ORDER BY j.id DESC LIMIT 1) AS last_body "
        "FROM inbound i LEFT JOIN contacts c ON c.company_id=i.company_id AND c.phone=i.phone "
        "WHERE i.company_id=? GROUP BY i.phone ORDER BY last_at DESC LIMIT 200", (cid(),)).fetchall()
    phone = request.args.get("phone", "")
    convo = []
    last_in = None
    if phone:
        convo = conn.execute("SELECT * FROM inbound WHERE company_id=? AND phone=? ORDER BY id", (cid(), phone)).fetchall()
        ins = [m for m in convo if m["direction"] == "in"]
        last_in = ins[-1]["created_at"] if ins else None
    window_open = False
    if last_in:
        window_open = (datetime.now(timezone.utc) - datetime.fromisoformat(last_in)).total_seconds() < 24 * 3600
    return render_template("inbox.html", threads=threads, phone=phone, convo=convo, window_open=window_open)


@bp.post("/inbox/reply")
@login_required()
def inbox_reply():
    phone = request.form.get("phone", "")
    body = request.form.get("body", "").strip()[:4000]
    if not body or not re.fullmatch(r"\d{8,15}", phone):
        return redirect(url_for("main.inbox", phone=phone))
    try:
        wamid = wa.send_text(company_creds(g.company), phone, body)
        get_db().execute("INSERT INTO inbound(company_id,phone,direction,body,wa_message_id,created_at) VALUES(?,?,?,?,?,?)",
                         (cid(), phone, "out", body, wamid, utcnow()))
    except wa.MetaError as exc:
        flash(f"Reply not sent — WhatsApp said: {exc}", "error")
    return redirect(url_for("main.inbox", phone=phone))


# ---------------------------------------------------------------- settings / team / companies

TIMEZONES = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")))


@bp.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings():
    conn = get_db()
    c = g.company
    if request.method == "POST":
        section = request.form.get("section")
        if section == "whatsapp":
            phone_id = re.sub(r"\D", "", request.form.get("phone_number_id", ""))
            waba_id = re.sub(r"\D", "", request.form.get("waba_id", ""))
            token = request.form.get("access_token", "").strip()
            api_version = request.form.get("api_version", "v23.0").strip()
            if not re.fullmatch(r"v\d{2}\.0", api_version):
                api_version = "v23.0"
            conn.execute("UPDATE companies SET phone_number_id=?, waba_id=?, api_version=? WHERE id=?", (phone_id, waba_id, api_version, c["id"]))
            if token:
                conn.execute("UPDATE companies SET access_token_enc=? WHERE id=?", (encrypt(token), c["id"]))
            conn.commit()
            company = conn.execute("SELECT * FROM companies WHERE id=?", (c["id"],)).fetchone()
            if creds_ready(company):
                try:
                    info = wa.check_number(company_creds(company))
                    n = sync_templates(company)
                    flash(f"Connected to {info.get('verified_name', 'your number')} ({info.get('display_phone_number', '')}). Fetched {n} templates.", "ok")
                except wa.MetaError as exc:
                    flash(f"Saved, but WhatsApp rejected the connection: {exc}", "error")
            else:
                flash("Saved. Fill in all three fields to connect.", "ok")
        elif section == "general":
            name = request.form.get("name", "").strip()[:80] or c["name"]
            cc = re.sub(r"\D", "", request.form.get("country_code", "880"))[:4] or "880"
            tz = request.form.get("timezone", "Asia/Dhaka")
            tz = tz if tz in TIMEZONES else "Asia/Dhaka"
            rate = max(1, min(request.form.get("send_rate", 10, type=int) or 10, 80))
            try:
                conn.execute("UPDATE companies SET name=?, country_code=?, timezone=?, send_rate=? WHERE id=?", (name, cc, tz, rate, c["id"]))
                flash("Saved.", "ok")
            except Exception:
                flash("Another company already uses that name.", "error")
        elif section == "webhook" and g.user["role"] == "owner":
            secret = request.form.get("app_secret", "").strip()
            if secret:
                set_setting(conn, "app_secret_enc", encrypt(secret))
                flash("App secret saved. Delivery tracking will start once Meta sends the first event.", "ok")
        return redirect(url_for("main.settings"))
    if not get_setting(conn, "verify_token"):
        set_setting(conn, "verify_token", secrets.token_urlsafe(24))
    return render_template("settings.html", c=c, has_token=bool(c["access_token_enc"]),
                           verify_token=get_setting(conn, "verify_token"), webhook_url=site_url() + url_for("main.webhook_receive"),
                           has_secret=bool(get_setting(conn, "app_secret_enc")), webhook_seen=get_setting(conn, "webhook_seen"),
                           timezones=TIMEZONES)


@bp.get("/team")
@login_required("admin")
def team():
    conn = get_db()
    if g.user["role"] == "owner":
        users = conn.execute("SELECT u.*, c.name AS company_name FROM users u LEFT JOIN companies c ON c.id=u.company_id ORDER BY u.role, u.name").fetchall()
    else:
        users = conn.execute("SELECT u.*, c.name AS company_name FROM users u LEFT JOIN companies c ON c.id=u.company_id WHERE u.company_id=? ORDER BY u.name", (cid(),)).fetchall()
    return render_template("team.html", users=users)


@bp.post("/team/add")
@login_required("admin")
def team_add():
    email = request.form.get("email", "").strip().lower()
    name = request.form.get("name", "").strip()[:80]
    password = request.form.get("password", "")
    role = request.form.get("role", "staff")
    company_id = request.form.get("company_id", type=int) if g.user["role"] == "owner" else cid()
    if role not in ("admin", "staff") or not any(c["id"] == company_id for c in g.companies):
        abort(400)
    if not (name and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)) or len(password) < 10:
        flash("Enter a name, valid email and a password of at least 10 characters.", "error")
        return redirect(url_for("main.team"))
    try:
        get_db().execute("INSERT INTO users(email,name,password_hash,role,company_id,created_at) VALUES(?,?,?,?,?,?)",
                         (email, name, generate_password_hash(password), role, company_id, utcnow()))
        flash(f"{name} can now sign in with {email}. Share the password with them privately.", "ok")
    except Exception:
        flash("Someone already uses that email.", "error")
    return redirect(url_for("main.team"))


@bp.post("/team/<int:user_id>/delete")
@login_required("admin")
def team_delete(user_id):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user or user["role"] == "owner" or (g.user["role"] != "owner" and user["company_id"] != cid()):
        abort(403)
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    flash("User removed.", "ok")
    return redirect(url_for("main.team"))


@bp.post("/team/password")
@login_required()
def change_password():
    if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
        flash("Current password is incorrect.", "error")
    elif len(request.form.get("new", "")) < 10:
        flash("New password must be at least 10 characters.", "error")
    else:
        get_db().execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(request.form["new"]), g.user["id"]))
        flash("Password changed.", "ok")
    return redirect(url_for("main.team") if g.user["role"] != "staff" else url_for("main.dashboard"))


@bp.get("/companies")
@login_required("owner")
def companies():
    rows = get_db().execute(
        "SELECT co.*, (SELECT count(*) FROM contacts WHERE company_id=co.id AND opted_in=1) AS contacts, "
        "(SELECT count(*) FROM campaigns WHERE company_id=co.id) AS campaigns FROM companies co ORDER BY name").fetchall()
    return render_template("companies.html", rows=rows)


@bp.post("/companies/add")
@login_required("owner")
def company_add():
    name = request.form.get("name", "").strip()[:80]
    if not name:
        flash("Enter a company name.", "error")
        return redirect(url_for("main.companies"))
    conn = get_db()
    try:
        cur = conn.execute("INSERT INTO companies(name, created_at) VALUES(?,?)", (name, utcnow()))
    except Exception:
        flash("A company with that name already exists.", "error")
        return redirect(url_for("main.companies"))
    copy_from = request.form.get("copy_whatsapp_from", type=int)
    if copy_from:
        src = conn.execute("SELECT * FROM companies WHERE id=?", (copy_from,)).fetchone()
        if src:
            conn.execute("UPDATE companies SET phone_number_id=?, waba_id=?, access_token_enc=?, api_version=? WHERE id=?",
                         (src["phone_number_id"], src["waba_id"], src["access_token_enc"], src["api_version"], cur.lastrowid))
    session["company_id"] = cur.lastrowid
    flash(f"Company “{name}” created and selected. Its contacts and campaigns are kept separate.", "ok")
    return redirect(url_for("main.dashboard"))


# ---------------------------------------------------------------- Meta webhook

@bp.get("/webhook")
def webhook_verify():
    token = get_setting(get_db(), "verify_token")
    if request.args.get("hub.mode") == "subscribe" and token and secrets.compare_digest(request.args.get("hub.verify_token", ""), token):
        return request.args.get("hub.challenge", ""), 200, {"Content-Type": "text/plain"}
    abort(403)


@bp.post("/webhook")
def webhook_receive():
    conn = get_db()
    app_secret = decrypt(get_setting(conn, "app_secret_enc"))
    if not app_secret:
        abort(503)
    raw = request.get_data()
    expected = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("X-Hub-Signature-256", ""), expected):
        abort(403)
    data = json.loads(raw or b"{}")
    set_setting(conn, "webhook_seen", utcnow())
    rank = {"accepted": 0, "sent": 1, "delivered": 2, "read": 3}
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            pnid = (value.get("metadata") or {}).get("phone_number_id", "")
            companies = conn.execute("SELECT * FROM companies WHERE phone_number_id=?", (pnid,)).fetchall()
            for s in value.get("statuses", []):
                st = s.get("status")
                msg = conn.execute("SELECT id, status FROM messages WHERE wa_message_id=?", (s.get("id"),)).fetchone()
                if not msg:
                    continue
                if st == "failed":
                    err = "; ".join(f"{e.get('title', '')} {e.get('error_data', {}).get('details', '')} (code {e.get('code')})".strip() for e in s.get("errors", []))
                    conn.execute("UPDATE messages SET status='failed', error=?, updated_at=? WHERE id=?", (err[:400], utcnow(), msg["id"]))
                elif st in rank and rank.get(msg["status"], -1) < rank[st]:
                    conn.execute("UPDATE messages SET status=?, updated_at=? WHERE id=?", (st, utcnow(), msg["id"]))
            for m in value.get("messages", []):
                phone = re.sub(r"\D", "", m.get("from", ""))
                mtype = m.get("type")
                if mtype == "text":
                    body = (m.get("text") or {}).get("body", "")
                elif mtype == "button":
                    body = (m.get("button") or {}).get("text") or (m.get("button") or {}).get("payload", "")
                elif mtype == "interactive":
                    inter = m.get("interactive") or {}
                    body = (inter.get("button_reply") or inter.get("list_reply") or {}).get("title", "")
                else:
                    body = f"[{mtype}]"
                word = re.sub(r"[^\w\s\u0980-\u09FF]", "", body).strip().lower()
                for company in companies:
                    contact = conn.execute("SELECT * FROM contacts WHERE company_id=? AND phone=?", (company["id"], phone)).fetchone()
                    conn.execute("INSERT INTO inbound(company_id,phone,contact_id,direction,body,wa_message_id,created_at) VALUES(?,?,?,?,?,?,?)",
                                 (company["id"], phone, contact["id"] if contact else None, "in", body[:4000], m.get("id"), utcnow()))
                    if word in OPT_OUT_WORDS and contact:
                        conn.execute("UPDATE contacts SET opted_in=0, opted_out_at=? WHERE id=?", (utcnow(), contact["id"]))
                    elif word in OPT_IN_WORDS:
                        if contact:
                            conn.execute("UPDATE contacts SET opted_in=1, opted_out_at=NULL, consent_at=?, consent_source='Replied START on WhatsApp' WHERE id=?", (utcnow(), contact["id"]))
                        else:
                            name = ((value.get("contacts") or [{}])[0].get("profile") or {}).get("name") or "Customer"
                            conn.execute("INSERT INTO contacts(company_id,name,phone,consent_at,consent_source,created_at) VALUES(?,?,?,?,?,?)",
                                         (company["id"], name[:100], phone, utcnow(), "Sent START on WhatsApp", utcnow()))
    return {"ok": True}
