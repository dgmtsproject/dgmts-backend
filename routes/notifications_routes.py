"""
Admin view of the notification mailer (Microsoft Graph, certificate login):
  GET  /api/notifications/health   - is it enabled, certificate expiry, can it sign in, recent sends
  POST /api/notifications/test     - send one test email to an address you give
Company-login admins only (the same is_admin flag as the Projects Access page).
"""

import re

from flask import Blueprint, jsonify, request

from projects.ms_auth import access_required
from services import graph_mailer
from config import Config

notifications_bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")


def _jsonable(rows):
    return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()} for r in rows]


@notifications_bp.route("/health", methods=["GET"])
@access_required("is_admin")
def health():
    out = {"enabled": graph_mailer.is_enabled(), "configured_flag": bool(Config.GRAPH_MAIL_ENABLED),
           "sender": Config.GRAPH_MAIL_SENDER, "fallback_to_smtp": bool(Config.GRAPH_MAIL_FALLBACK_SMTP),
           "tenant_id_set": bool(Config.GRAPH_MAIL_TENANT_ID), "client_id_set": bool(Config.GRAPH_MAIL_CLIENT_ID)}
    out["certificate"] = graph_mailer.certificate_status()
    if graph_mailer.is_enabled():
        try:
            graph_mailer.get_token(force=True)
            out["sign_in"] = "ok"
        except graph_mailer.MailError as e:
            out["sign_in"] = f"failed: {e}"
    else:
        out["sign_in"] = "not enabled yet"
    try:
        out["recent"] = _jsonable(graph_mailer.recent_log(15))
    except Exception as e:  # noqa: BLE001
        out["recent"] = []
        out["recent_error"] = str(e)
    return jsonify(out)


@notifications_bp.route("/test", methods=["POST"])
@access_required("is_admin")
def test():
    to = ((request.get_json(silent=True) or {}).get("to") or "").strip()
    if not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", to):
        return jsonify({"error": "Give one valid email address in 'to'."}), 400
    if not graph_mailer.is_enabled():
        return jsonify({"error": "Graph mail is not enabled yet (GRAPH_MAIL_ENABLED and the Entra details are not set)."}), 409
    res = graph_mailer.send(to=to, subject="DGMTS notification test",
                            html="<p>This is a test of the DGMTS notification mailbox.</p><p>If you can read it, certificate-based sending works.</p>",
                            app="test")
    return jsonify({"ok": res.ok, "attempts": res.attempts, "error": res.error, "sender": Config.GRAPH_MAIL_SENDER}), (200 if res.ok else 502)
