"""Thin client for Meta's official WhatsApp Cloud API."""
import json
import re

import requests

GRAPH = "https://graph.facebook.com"
VAR_RE = re.compile(r"{{\s*([A-Za-z0-9_]+)\s*}}")

# Errors that mean "stop the whole campaign, nothing will succeed until fixed".
FATAL_CODES = {0, 3, 10, 190, 200, 368, 131031, 132000, 132001, 132005, 132007, 132012, 132015, 132016}
# Errors that mean "slow down and try this message again later".
RETRY_CODES = {4, 80007, 130429, 131056, 131000, 2, 1}


class MetaError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _request(method, url, token, timeout=20, **kwargs):
    try:
        resp = requests.request(method, url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise MetaError(f"Could not reach Meta: {exc}", code=1) from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not resp.ok or "error" in data:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
        details = (err.get("error_data") or {}).get("details")
        if details and details not in msg:
            msg = f"{msg} — {details}"
        raise MetaError(msg[:500], code=err.get("code"))
    return data


# ---------------------------------------------------------------- templates

def template_slots(components):
    """List every value a template needs at send time.

    Returns a list of dicts: {key, label, kind} where kind is 'text' or 'media'.
    Keys: header:<var>, body:<var>, button:<index>, header_media.
    """
    slots = []
    for comp in components or []:
        ctype = (comp.get("type") or "").upper()
        if ctype == "HEADER":
            fmt = (comp.get("format") or "TEXT").upper()
            if fmt == "TEXT":
                for var in dict.fromkeys(VAR_RE.findall(comp.get("text") or "")):
                    slots.append({"key": f"header:{var}", "label": f"Header {{{{{var}}}}}", "kind": "text"})
            elif fmt in ("IMAGE", "VIDEO", "DOCUMENT"):
                slots.append({"key": "header_media", "label": f"Header {fmt.lower()} link", "kind": "media", "format": fmt})
        elif ctype == "BODY":
            for var in dict.fromkeys(VAR_RE.findall(comp.get("text") or "")):
                slots.append({"key": f"body:{var}", "label": f"Body {{{{{var}}}}}", "kind": "text"})
        elif ctype == "BUTTONS":
            for i, btn in enumerate(comp.get("buttons") or []):
                if (btn.get("type") or "").upper() == "URL" and VAR_RE.search(btn.get("url") or ""):
                    slots.append({"key": f"button:{i}", "label": f"Link button “{btn.get('text', '')}” ending", "kind": "text"})
    return slots


def template_preview(components):
    parts = {"header": "", "body": "", "footer": "", "buttons": []}
    for comp in components or []:
        ctype = (comp.get("type") or "").upper()
        if ctype == "HEADER":
            fmt = (comp.get("format") or "TEXT").upper()
            parts["header"] = comp.get("text", "") if fmt == "TEXT" else f"[{fmt.lower()}]"
        elif ctype == "BODY":
            parts["body"] = comp.get("text", "")
        elif ctype == "FOOTER":
            parts["footer"] = comp.get("text", "")
        elif ctype == "BUTTONS":
            parts["buttons"] = [b.get("text", "") for b in comp.get("buttons") or []]
    return parts


def resolve_value(mapping, contact):
    source = (mapping or {}).get("source", "text")
    name = (contact["name"] if contact else "") or ""
    if source == "name":
        return name or "Customer"
    if source == "first_name":
        return (name.split() or ["Customer"])[0]
    if source == "phone":
        return "+" + contact["phone"] if contact else ""
    return str((mapping or {}).get("value", "")).strip()


def build_components(template, var_map, contact, header_media_url=""):
    components = json.loads(template["components_json"]) if isinstance(template["components_json"], str) else template["components_json"]
    named = (template["parameter_format"] or "").upper() == "NAMED"
    header_params, body_params, out = [], [], []

    def param(var, key):
        p = {"type": "text", "text": resolve_value(var_map.get(key), contact) or "-"}
        if named and not var.isdigit():
            p["parameter_name"] = var
        return p

    for slot in template_slots(components):
        key = slot["key"]
        if key == "header_media":
            media = slot["format"].lower()
            header_params.append({"type": media, media: {"link": header_media_url}})
        elif key.startswith("header:"):
            header_params.append(param(key.split(":", 1)[1], key))
        elif key.startswith("body:"):
            body_params.append(param(key.split(":", 1)[1], key))
    if header_params:
        out.append({"type": "header", "parameters": header_params})
    if body_params:
        out.append({"type": "body", "parameters": body_params})
    for slot in template_slots(components):
        if slot["key"].startswith("button:"):
            idx = slot["key"].split(":", 1)[1]
            out.append({
                "type": "button", "sub_type": "url", "index": idx,
                "parameters": [{"type": "text", "text": resolve_value(var_map.get(slot["key"]), contact) or "-"}],
            })
    return out


# ---------------------------------------------------------------- API calls

def send_template(creds, to, template, var_map, contact, header_media_url=""):
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": {"name": template["name"], "language": {"code": template["language"]}},
    }
    comps = build_components(template, var_map, contact, header_media_url)
    if comps:
        payload["template"]["components"] = comps
    data = _request("POST", f"{GRAPH}/{creds['api_version']}/{creds['phone_number_id']}/messages", creds["token"], json=payload)
    msgs = data.get("messages") or []
    if not msgs:
        raise MetaError("Meta did not return a message id", code=None)
    return msgs[0].get("id")


def send_text(creds, to, body):
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": body, "preview_url": False}}
    data = _request("POST", f"{GRAPH}/{creds['api_version']}/{creds['phone_number_id']}/messages", creds["token"], json=payload)
    return (data.get("messages") or [{}])[0].get("id")


def check_number(creds):
    return _request("GET", f"{GRAPH}/{creds['api_version']}/{creds['phone_number_id']}", creds["token"],
                    params={"fields": "display_phone_number,verified_name,quality_rating,messaging_limit_tier"})


def fetch_templates(creds):
    url = f"{GRAPH}/{creds['api_version']}/{creds['waba_id']}/message_templates"
    params = {"fields": "name,language,status,category,components,parameter_format", "limit": 100}
    out = []
    for _ in range(50):  # up to 5,000 templates
        data = _request("GET", url, creds["token"], params=params)
        out.extend(data.get("data") or [])
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            break
        url, params = nxt, None
    return out


def create_template(creds, name, language, category, body, header="", footer="", stop_button=True, examples=None):
    body_vars = list(dict.fromkeys(VAR_RE.findall(body)))
    components = []
    if header:
        h = {"type": "HEADER", "format": "TEXT", "text": header}
        hv = list(dict.fromkeys(VAR_RE.findall(header)))
        if hv:
            h["example"] = {"header_text": ["Sample"] * len(hv)}
        components.append(h)
    b = {"type": "BODY", "text": body}
    if body_vars:
        ex = list(examples or [])
        ex += ["Sample"] * (len(body_vars) - len(ex))
        b["example"] = {"body_text": [ex[: len(body_vars)]]}
    components.append(b)
    if footer:
        components.append({"type": "FOOTER", "text": footer})
    if stop_button:
        components.append({"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Stop promotions"}]})
    payload = {"name": name, "language": language, "category": category, "components": components}
    return _request("POST", f"{GRAPH}/{creds['api_version']}/{creds['waba_id']}/message_templates", creds["token"], json=payload)
