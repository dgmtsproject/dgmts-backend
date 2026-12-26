"""
Microsoft Graph mailer: sends every backend email as the DGMTS notifications mailbox using
OAuth 2.0 client credentials with a CERTIFICATE (no mailbox password, no MFA prompts, no SMTP).

Side by side with the older SMTP senders: nothing changes until GRAPH_MAIL_ENABLED=true and the
settings below are filled in. When enabled, every sender in the backend routes through here
(see the small `if graph_mailer.is_enabled()` branches in the legacy modules).

Settings (env / Config): GRAPH_MAIL_ENABLED, GRAPH_MAIL_TENANT_ID, GRAPH_MAIL_CLIENT_ID,
GRAPH_MAIL_SENDER (the authorized mailbox), GRAPH_MAIL_SENDER_NAME, GRAPH_MAIL_KEY_PATH,
GRAPH_MAIL_CERT_PATH, GRAPH_MAIL_CERT_THUMBPRINT (optional: computed from the .crt when empty),
GRAPH_MAIL_SAVE_TO_SENT, GRAPH_MAIL_FALLBACK_SMTP (default false: never send from the old mailbox),
GRAPH_MAIL_ALERT_EMAILS (who is warned about expiry/failures), GRAPH_MAIL_MAX_ATTEMPTS.

Signing uses the `openssl` command, so no extra Python packages are needed and the private key is never
loaded into the application's memory. Every send is logged (python logging + table mail_send_log), retried on
temporary failures (429/5xx/network) with backoff, and the certificate's expiry is checked daily.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import random
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from config import Config

log = logging.getLogger("dgmts.mail")

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
SIMPLE_ATTACHMENT_LIMIT = 2_500_000        # total raw bytes sent inline; more goes through a draft + upload sessions
UPLOAD_SESSION_THRESHOLD = 3_000_000       # a single attachment above this uses an upload session
CHUNK = 3_276_800                          # must be a multiple of 320 KiB
RETRY_STATUS = {429, 500, 502, 503, 504}
EXPIRY_ALERT_DAYS = (60, 30, 14, 7, 3, 2, 1)

_token_lock = threading.Lock()
_token: dict = {"value": None, "expires": 0.0}
_tables_ready = False
_tables_lock = threading.Lock()


# --------------------------------------------------------------------------- settings
def _cfg(name: str, default=None):
    return getattr(Config, name, default)


def is_enabled() -> bool:
    """True only when switched on AND fully configured, so a half-filled .env can never break sending."""
    return bool(_cfg("GRAPH_MAIL_ENABLED") and _cfg("GRAPH_MAIL_TENANT_ID") and _cfg("GRAPH_MAIL_CLIENT_ID")
                and _cfg("GRAPH_MAIL_SENDER"))


def fallback_to_smtp() -> bool:
    return bool(_cfg("GRAPH_MAIL_FALLBACK_SMTP"))


def sender_address() -> str:
    return _cfg("GRAPH_MAIL_SENDER") or ""


class MailError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


@dataclass
class SendResult:
    ok: bool
    error: str | None = None
    attempts: int = 0
    status: int | None = None


# --------------------------------------------------------------------------- certificate and token
def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _openssl(args: list[str], data: bytes | None = None) -> bytes:
    p = subprocess.run(["openssl", *args], input=data, capture_output=True, timeout=20)
    if p.returncode != 0:
        raise MailError(f"openssl failed: {p.stderr.decode(errors='replace')[:200]}")
    return p.stdout


def cert_thumbprint_bytes() -> bytes:
    """SHA-1 of the certificate (what Entra shows as the thumbprint). The configured value wins."""
    configured = re.sub(r"[^0-9A-Fa-f]", "", _cfg("GRAPH_MAIL_CERT_THUMBPRINT") or "")
    if configured:
        try:
            return binascii.unhexlify(configured)
        except binascii.Error as e:
            raise MailError(f"GRAPH_MAIL_CERT_THUMBPRINT is not valid hex: {e}")
    der = _openssl(["x509", "-in", _cfg("GRAPH_MAIL_CERT_PATH"), "-outform", "DER"])
    return hashlib.sha1(der).digest()


def _client_assertion() -> str:
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT", "x5t": _b64url(cert_thumbprint_bytes())}
    payload = {"aud": TOKEN_URL.format(tenant=_cfg("GRAPH_MAIL_TENANT_ID")), "iss": _cfg("GRAPH_MAIL_CLIENT_ID"),
               "sub": _cfg("GRAPH_MAIL_CLIENT_ID"), "jti": str(uuid.uuid4()), "nbf": now - 30, "exp": now + 600}
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}.{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    sig = _openssl(["dgst", "-sha256", "-sign", _cfg("GRAPH_MAIL_KEY_PATH")], signing_input.encode())
    return f"{signing_input}.{_b64url(sig)}"


def get_token(force: bool = False) -> str:
    with _token_lock:
        if not force and _token["value"] and time.time() < _token["expires"] - 300:
            return _token["value"]
        try:
            r = requests.post(TOKEN_URL.format(tenant=_cfg("GRAPH_MAIL_TENANT_ID")), timeout=20, data={
                "client_id": _cfg("GRAPH_MAIL_CLIENT_ID"), "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": _client_assertion()})
        except requests.RequestException as e:
            raise MailError(f"Could not reach Microsoft sign-in: {e}", retryable=True)
        if r.status_code != 200:
            try:
                j = r.json()
                msg = f"{j.get('error')}: {(j.get('error_description') or '').splitlines()[0]}"
            except ValueError:
                msg = r.text[:200]
            # 5xx / throttling is temporary; a rejected certificate or unknown app is not
            raise MailError(f"Token request failed ({r.status_code}) {msg}", retryable=r.status_code in RETRY_STATUS, status=r.status_code)
        j = r.json()
        _token["value"] = j["access_token"]
        _token["expires"] = time.time() + int(j.get("expires_in", 3600))
        return _token["value"]


def _graph(method: str, path: str, **kw) -> requests.Response:
    """One Graph call with a valid token; a 401 gets one token refresh."""
    for attempt in (1, 2):
        headers = {"Authorization": f"Bearer {get_token(force=attempt == 2)}", **kw.pop("headers", {})}
        try:
            r = requests.request(method, path if path.startswith("http") else f"{GRAPH}{path}", headers=headers, timeout=60, **kw)
        except requests.RequestException as e:
            raise MailError(f"Network error talking to Microsoft Graph: {e}", retryable=True)
        if r.status_code == 401 and attempt == 1:
            continue
        return r
    return r


def _graph_error(r: requests.Response) -> MailError:
    try:
        e = r.json().get("error", {})
        msg = f"{e.get('code')}: {e.get('message')}"
    except ValueError:
        msg = r.text[:200]
    hint = ""
    if r.status_code == 403:
        hint = " (the app lacks Mail.Send permission, or Exchange blocks it from this mailbox)"
    elif r.status_code == 404:
        hint = " (the sender mailbox was not found)"
    retry_after = r.headers.get("Retry-After")
    err = MailError(f"Graph {r.status_code} {msg}{hint}", retryable=r.status_code in RETRY_STATUS, status=r.status_code)
    err.retry_after = float(retry_after) if retry_after and retry_after.isdigit() else None  # type: ignore[attr-defined]
    return err


# --------------------------------------------------------------------------- building the message
def _addresses(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        value = re.split(r"[;,]", value)
    out, seen = [], set()
    for v in value:
        a = re.sub(r"^.*<([^>]+)>.*$", r"\1", str(v)).strip()          # "Name <a@b.com>" -> a@b.com
        if a and re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", a) and a.lower() not in seen:
            seen.add(a.lower()); out.append(a)
    return out


def _recips(addrs: list[str]) -> list[dict]:
    return [{"emailAddress": {"address": a}} for a in addrs]


def _load_attachment(att: dict) -> tuple[str, str, bytes] | None:
    name = att.get("name") or att.get("filename") or "attachment"
    mime = att.get("type") or att.get("content_type") or "application/octet-stream"
    if att.get("content_bytes") is not None:
        return name, mime, att["content_bytes"]
    if att.get("url"):
        try:
            r = requests.get(att["url"], timeout=20)
            if r.status_code == 200:
                return name, mime, r.content
            log.warning("attachment %s: HTTP %s", att["url"], r.status_code)
        except requests.RequestException as e:
            log.warning("attachment fetch failed: %s", e)
        return None
    if att.get("data"):
        s = att["data"].split(",", 1)[1] if "," in att["data"] else att["data"]
        return name, mime, base64.b64decode(s)
    return None


def _build_message(*, to, subject, html=None, text=None, cc=None, bcc=None, reply_to=None, from_name=None,
                   attachments=None, inline_images=None) -> tuple[dict, list[tuple[str, str, bytes, str | None]]]:
    to_l, cc_l, bcc_l = _addresses(to), _addresses(cc), _addresses(bcc)
    if not (to_l or cc_l or bcc_l):
        raise MailError("No valid recipients")
    msg: dict = {"subject": re.sub(r"[\r\n]+", " ", subject or "").strip() or "(no subject)",
                 "body": {"contentType": "HTML" if html else "Text", "content": html or text or ""},
                 "toRecipients": _recips(to_l)}
    if cc_l:
        msg["ccRecipients"] = _recips(cc_l)
    if bcc_l:
        msg["bccRecipients"] = _recips(bcc_l)
    rt = _addresses(reply_to)
    if rt:
        msg["replyTo"] = _recips(rt)
    name = from_name or _cfg("GRAPH_MAIL_SENDER_NAME")
    if name:
        msg["from"] = {"emailAddress": {"address": sender_address(), "name": name}}
    files: list[tuple[str, str, bytes, str | None]] = []       # name, mime, bytes, content id (inline) or None
    for img in inline_images or []:
        got = _load_attachment({"name": img.get("name", "image.png"), "type": img.get("type", "image/png"), "data": img.get("data", "")})
        if got:
            files.append((got[0], got[1], got[2], img.get("cid")))
    for att in attachments or []:
        got = _load_attachment(att)
        if got:
            files.append((got[0], got[1], got[2], None))
    return msg, files


def _file_attachment(name, mime, data: bytes, cid):
    a = {"@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": mime,
         "contentBytes": base64.b64encode(data).decode()}
    if cid:
        a["contentId"] = cid
        a["isInline"] = True
    return a


# --------------------------------------------------------------------------- sending
def _send_once(msg: dict, files) -> None:
    sender = sender_address()
    save = bool(_cfg("GRAPH_MAIL_SAVE_TO_SENT"))
    total = sum(len(f[2]) for f in files)
    if total <= SIMPLE_ATTACHMENT_LIMIT:
        body = dict(msg)
        if files:
            body["attachments"] = [_file_attachment(*f) for f in files]
        r = _graph("POST", f"/users/{sender}/sendMail", json={"message": body, "saveToSentItems": save})
        if r.status_code != 202:
            raise _graph_error(r)
        return
    # Large attachments: build a draft, add the files (upload sessions for big ones), then send it.
    r = _graph("POST", f"/users/{sender}/messages", json=msg)
    if r.status_code not in (200, 201):
        raise _graph_error(r)
    mid = r.json()["id"]
    try:
        for name, mime, data, cid in files:
            if len(data) <= UPLOAD_SESSION_THRESHOLD:
                ra = _graph("POST", f"/users/{sender}/messages/{mid}/attachments", json=_file_attachment(name, mime, data, cid))
                if ra.status_code not in (200, 201):
                    raise _graph_error(ra)
                continue
            item = {"AttachmentItem": {"attachmentType": "file", "name": name, "size": len(data), "contentType": mime,
                                       **({"contentId": cid, "isInline": True} if cid else {})}}
            rs = _graph("POST", f"/users/{sender}/messages/{mid}/attachments/createUploadSession", json=item)
            if rs.status_code not in (200, 201):
                raise _graph_error(rs)
            url = rs.json()["uploadUrl"]
            for start in range(0, len(data), CHUNK):
                part = data[start:start + CHUNK]
                ru = requests.put(url, data=part, timeout=120, headers={
                    "Content-Length": str(len(part)), "Content-Range": f"bytes {start}-{start + len(part) - 1}/{len(data)}"})
                if ru.status_code not in (200, 201, 202):
                    raise MailError(f"Attachment upload failed ({ru.status_code})", retryable=ru.status_code in RETRY_STATUS, status=ru.status_code)
        rsend = _graph("POST", f"/users/{sender}/messages/{mid}/send")
        if rsend.status_code != 202:
            raise _graph_error(rsend)
        mid = None
    finally:
        if mid:                                    # never leave a half-built draft behind
            try:
                _graph("DELETE", f"/users/{sender}/messages/{mid}")
            except Exception:  # noqa: BLE001
                pass


def send(*, to, subject, html=None, text=None, cc=None, bcc=None, reply_to=None, from_name=None,
         attachments=None, inline_images=None, app: str = "backend", max_attempts: int | None = None) -> SendResult:
    """Send one email. Never raises: returns SendResult. Retries temporary failures with backoff."""
    started = time.time()
    attempts = max_attempts or int(_cfg("GRAPH_MAIL_MAX_ATTEMPTS", 3) or 3)
    res = SendResult(False)
    to_for_log = ", ".join(_addresses(to) + _addresses(bcc))[:500]
    try:
        msg, files = _build_message(to=to, subject=subject, html=html, text=text, cc=cc, bcc=bcc, reply_to=reply_to,
                                    from_name=from_name, attachments=attachments, inline_images=inline_images)
    except Exception as e:  # noqa: BLE001
        res.error = str(e)
        _record(app, to_for_log, subject, res, started)
        return res
    for n in range(1, attempts + 1):
        res.attempts = n
        try:
            _send_once(msg, files)
            res.ok, res.error = True, None
            break
        except MailError as e:
            res.error, res.status = str(e), e.status
            if not e.retryable or n == attempts:
                break
            wait = getattr(e, "retry_after", None) or min(2 ** n * 2, 30) * (0.75 + random.random() / 2)
            log.warning("mail attempt %s/%s failed (%s); retrying in %.0fs", n, attempts, e, wait)
            time.sleep(min(wait, 60))
        except Exception as e:  # noqa: BLE001
            res.error = f"{type(e).__name__}: {e}"
            break
    if res.ok:
        log.info("mail sent app=%s to=%s subject=%r attempts=%s", app, to_for_log, subject, res.attempts)
    else:
        log.error("mail FAILED app=%s to=%s subject=%r attempts=%s error=%s", app, to_for_log, subject, res.attempts, res.error)
    _record(app, to_for_log, subject, res, started)
    return res


def send_mail_options(mail_options: dict, app: str = "backend") -> None:
    """Same dict the legacy SMTP code builds (from/to/bcc/subject/text/html/reply_to/attachments/embedded_images).
    Raises MailError on failure so callers that already retry (the payment outbox) keep working."""
    r = send(to=mail_options.get("to"), bcc=mail_options.get("bcc"), cc=mail_options.get("cc"), subject=mail_options.get("subject", ""),
             html=mail_options.get("html"), text=mail_options.get("text"), reply_to=mail_options.get("reply_to"),
             attachments=mail_options.get("attachments"), inline_images=mail_options.get("embedded_images"), app=app)
    if not r.ok:
        raise MailError(r.error or "send failed", status=r.status)


# --------------------------------------------------------------------------- send log
def _ensure_tables() -> bool:
    global _tables_ready
    if _tables_ready:
        return True
    with _tables_lock:
        if _tables_ready:
            return True
        try:
            from models.static_db import static_db
            static_db.execute("""CREATE TABLE IF NOT EXISTS mail_send_log (
                id BIGSERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), app TEXT, sender TEXT,
                recipients TEXT, subject TEXT, status TEXT NOT NULL, attempts INT, http_status INT, error TEXT, duration_ms INT)""")
            static_db.execute("CREATE INDEX IF NOT EXISTS idx_mail_send_log_created ON mail_send_log (created_at DESC)")
            static_db.execute("CREATE TABLE IF NOT EXISTS mail_monitor_state (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
            _tables_ready = True
        except Exception as e:  # noqa: BLE001
            log.warning("mail log table not available: %s", e)
    return _tables_ready


def _record(app, recipients, subject, res: SendResult, started: float) -> None:
    """Best effort: a logging problem must never turn a delivered email into a failure."""
    try:
        if not _ensure_tables():
            return
        from models.static_db import static_db
        static_db.execute(
            "INSERT INTO mail_send_log (app, sender, recipients, subject, status, attempts, http_status, error, duration_ms) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (app, sender_address(), recipients, (subject or "")[:300], "sent" if res.ok else "failed", res.attempts, res.status,
             (res.error or "")[:1000] or None, int((time.time() - started) * 1000)))
    except Exception as e:  # noqa: BLE001
        log.warning("could not write mail log: %s", e)


def recent_log(limit: int = 20) -> list[dict]:
    if not _ensure_tables():
        return []
    from models.static_db import static_db
    return static_db.query("SELECT created_at, app, recipients, subject, status, attempts, http_status, error, duration_ms FROM mail_send_log ORDER BY id DESC LIMIT %s", (limit,))


# --------------------------------------------------------------------------- certificate monitoring
def certificate_status() -> dict:
    path = _cfg("GRAPH_MAIL_CERT_PATH")
    try:
        out = _openssl(["x509", "-in", path, "-noout", "-enddate", "-subject"]).decode()
        end = re.search(r"notAfter=(.+)", out).group(1).strip()
        expires = datetime.strptime(end, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        days = (expires - datetime.now(timezone.utc)).days
        return {"ok": True, "expires": expires.isoformat(), "days_left": days,
                "thumbprint": cert_thumbprint_bytes().hex().upper(), "subject": (re.search(r"subject=(.+)", out) or [None, ""])[1].strip()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def _state(key: str, value: str | None = None):
    from models.static_db import static_db
    if value is None:
        row = static_db.query_one("SELECT value FROM mail_monitor_state WHERE key = %s", (key,))
        return row["value"] if row else None
    static_db.execute("INSERT INTO mail_monitor_state (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()", (key, value))


def _alert(subject: str, body: str) -> None:
    """Warn the admins. Prefers Graph; if Graph itself is the problem, the old SMTP sender (if configured) is the way out."""
    to = _addresses(_cfg("GRAPH_MAIL_ALERT_EMAILS") or _cfg("ADMIN_EMAIL"))
    html = f"<div style='font-family:Arial,sans-serif'><h3>{subject}</h3><p>{body}</p><p style='color:#64748b'>DGMTS backend mail monitor</p></div>"
    r = send(to=to, subject=subject, html=html, app="mail-monitor", max_attempts=2) if to else SendResult(False, "no alert recipients")
    if not r.ok:
        log.error("monitor alert could not be sent through Graph: %s", r.error)
        try:
            from services.email_service import send_smtp_email
            send_smtp_email(",".join(to), subject, html)
        except Exception as e:  # noqa: BLE001
            log.error("monitor alert could not be sent by SMTP either: %s", e)


def run_monitor() -> dict:
    """Daily: warn before the certificate expires (60/30/14/7/3/2/1 days, once each) and check that sign-in works."""
    if not is_enabled():
        return {"enabled": False}
    out = {"enabled": True}
    cs = certificate_status()
    out["certificate"] = cs
    try:
        _ensure_tables()
        if not cs.get("ok"):
            if _state("cert_unreadable_alert") != datetime.now(timezone.utc).date().isoformat():
                _alert("DGMTS notification certificate cannot be read", f"The mail certificate could not be read: {cs.get('error')}. Email sending will stop until this is fixed.")
                _state("cert_unreadable_alert", datetime.now(timezone.utc).date().isoformat())
        else:
            days = cs["days_left"]
            tier = min((d for d in EXPIRY_ALERT_DAYS if days <= d), default=None) if days >= 0 else 0
            last = _state("cert_alert_tier")
            if tier is not None and (last is None or int(last) > tier):
                when = "has EXPIRED" if days < 0 else f"expires in {days} day(s) on {cs['expires'][:10]}"
                _alert(f"DGMTS notification certificate {when.split(' on ')[0]}",
                       f"The certificate used to send DGMTS notification emails {when}. Generate a new certificate on the server, upload it in "
                       f"Microsoft Entra (app 'DGMTS Application Notifications'), and update GRAPH_MAIL_CERT_THUMBPRINT. Email stops when it expires.")
                _state("cert_alert_tier", str(tier))
            elif tier is None and last is not None:      # renewed: allow the warnings again next time
                _state("cert_alert_tier", "999")
        try:
            get_token(force=True)
            out["token"] = "ok"
            _state("token_failure_alert", "")
        except MailError as e:
            out["token"] = f"failed: {e}"
            today = datetime.now(timezone.utc).date().isoformat()
            if _state("token_failure_alert") != today:
                _alert("DGMTS notification email cannot sign in to Microsoft", f"Getting a Graph token failed: {e}. Emails will not be sent until this is fixed.")
                _state("token_failure_alert", today)
    except Exception as e:  # noqa: BLE001
        log.error("mail monitor error: %s", e)
        out["error"] = str(e)
    return out
