"""Small helpers: encryption of stored secrets, phone numbers, time zones, tags."""
import base64
import hashlib
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app


def _fernet():
    key = hashlib.sha256(current_app.config["SECRET_KEY"].encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(value):
    return _fernet().encrypt(value.encode()).decode() if value else ""


def decrypt(value):
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


def normalize_phone(raw, country_code="880"):
    """Return digits-only international number, or raise ValueError.

    Accepts +8801712345678, 008801712345678, 8801712345678 and local
    forms such as 01712345678 (the company's country code is added).
    """
    v = re.sub(r"[\s().\-]", "", str(raw or "").strip())
    if v.endswith(".0"):  # numbers read from Excel as floats
        v = v[:-2]
    if v.startswith("+"):
        v = v[1:]
    elif v.startswith("00"):
        v = v[2:]
    elif v.startswith("0"):
        v = country_code + v[1:]
    elif country_code and not v.startswith(country_code) and len(v) <= 10:
        v = country_code + v
    if not re.fullmatch(r"[1-9]\d{7,14}", v):
        raise ValueError("Invalid phone number")
    return v


def clean_tags(raw):
    parts = re.split(r"[,;]", str(raw or ""))
    seen = []
    for p in parts:
        t = re.sub(r"\s+", " ", p.strip().lower())[:40]
        if t and t not in seen:
            seen.append(t)
    return ",".join(seen)


def merge_tags(a, b):
    return clean_tags(",".join([a or "", b or ""]))


def to_local(iso_value, tz="Asia/Dhaka", fmt="%d %b %Y, %I:%M %p"):
    if not iso_value:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_value).replace("Z", "+00:00"))
    except ValueError:
        return str(iso_value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(ZoneInfo(tz)).strftime(fmt)
    except Exception:
        return dt.strftime(fmt)


def local_input_to_utc(value, tz="Asia/Dhaka"):
    """Convert a datetime-local form value (company time) to UTC ISO."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def slugify_template_name(name):
    s = re.sub(r"[^a-z0-9_]+", "_", str(name or "").strip().lower())
    return re.sub(r"_+", "_", s).strip("_")[:512]


def parse_consent_date(value):
    v = str(value or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    except ValueError:
        return None
