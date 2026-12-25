"""
SharePoint documents API (isolated module): directories of projects, proposals and other areas, the files
inside them, their extracted text, and full-text search.

Everything is data-driven: areas, columns and fields are described by the database, so new areas and new
extracted fields show up in the frontend without any code change. Only areas listed in
SHAREPOINT_PUBLIC_AREAS are ever exposed.

Auth: the same company-login token and per-person flags as the Projects module
(Projects access to browse and search; DGMTS Ask access is checked by the chat endpoints).
"""

import re
import uuid
from datetime import date, datetime, time as dt_time
from decimal import Decimal

from flask import Blueprint, jsonify, request

from config import Config
from models.sharepoint_db import sharepoint_db as db
from projects.ms_auth import access_required

sharepoint_bp = Blueprint("sharepoint", __name__, url_prefix="/api/sharepoint")

AREA_LABELS = {
    "projects": "Projects", "proposals": "Proposals", "drilling": "Drilling", "laboratory": "Laboratory",
    "business_opportunities": "Business Opportunities", "lib_support": "Support", "lib_lab": "Lab library",
}
TEXT_CHUNK_MAX = 60000
CANDIDATES = 600    # most matches ranked per search (keeps common phrases fast on a small server)


def _jsonable(o):
    if o is None or isinstance(o, (bool, int, float, str)):
        return o
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (datetime, date, dt_time)):
        return o.isoformat()
    if isinstance(o, uuid.UUID):
        return str(o)
    if isinstance(o, Decimal):
        return float(o)
    return str(o)


def _ok(data, status=200):
    return jsonify(_jsonable(data)), status


def _areas():
    return list(Config.SHAREPOINT_PUBLIC_AREAS)


def _label(area: str) -> str:
    return AREA_LABELS.get(area) or area.replace("lib_", "").replace("_", " ").title()


def _public_area_or_404(area: str):
    if area not in _areas():
        return jsonify({"error": "Unknown area."}), 404
    return None


@sharepoint_bp.route("/health", methods=["GET"])
def health():
    ok, err = True, None
    try:
        db.query_one("SELECT 1 AS ok")
    except Exception as e:  # noqa: BLE001
        ok, err = False, str(e)
    return jsonify({"module": "sharepoint", "status": "ok", "db": ok, "error": err})


# --------------------------------------------------------------------------
# Overview: what is in the system and how far the reading of documents has got
# --------------------------------------------------------------------------
@sharepoint_bp.route("/overview", methods=["GET"])
@access_required("can_projects")
def overview():
    """Reads totals that sp_entities.py precomputes every few minutes, so this stays instant."""
    areas = _areas()
    stats = {r["area"]: r for r in db.query("SELECT * FROM area_stats WHERE area = ANY(%s)", [areas])}
    ents = {r["area"]: r for r in db.query(
        "SELECT area, count(*) AS entities, min(year) AS first_year, max(year) AS last_year "
        "FROM entities WHERE area = ANY(%s) GROUP BY area", [areas])}
    out = []
    for a in areas:  # keep the configured order
        r, e = stats.get(a, {}), ents.get(a, {})
        out.append({
            "area": a, "label": _label(a), "files": r.get("files", 0), "size_bytes": r.get("size_bytes", 0),
            "readable": r.get("readable", 0), "read": r.get("read_done", 0), "read_earlier": r.get("read_earlier", 0),
            "scans": r.get("scans", 0), "entities": e.get("entities", 0),
            "first_year": e.get("first_year"), "last_year": e.get("last_year"), "last_modified": r.get("last_modified"),
        })
    hub = {r["key"]: r for r in db.query("SELECT key, value, updated_at FROM hub_stats")}
    sync = db.query_one("SELECT max(last_sync_at) AS last_sync FROM drives")
    refreshed = max((r["updated_at"] for r in stats.values()), default=None)
    return _ok({"areas": out, "last_sync": (sync or {}).get("last_sync"), "refreshed_at": refreshed,
                "documents_read": hub.get("documents_read", {}).get("value", 0),
                "characters_read": hub.get("characters_read", {}).get("value", 0),
                "documents_searchable": hub.get("documents_searchable", {}).get("value", 0)})


# --------------------------------------------------------------------------
# Directory of one area
# --------------------------------------------------------------------------
BASE_COLUMNS = [
    {"key": "entity_key", "label": "Number", "kind": "text", "sort": "entity_key"},
    {"key": "name", "label": "Name", "kind": "name", "sort": "name"},
    {"key": "year", "label": "Year", "kind": "text", "sort": "year"},
    {"key": "files", "label": "Files", "kind": "number", "sort": "files"},
    {"key": "text_files", "label": "Read", "kind": "number", "sort": "text_files"},
    {"key": "size_bytes", "label": "Size", "kind": "bytes", "sort": "size_bytes"},
    {"key": "last_modified", "label": "Last activity", "kind": "date", "sort": "last_modified"},
]
SORTABLE = {c["sort"] for c in BASE_COLUMNS}
HIDDEN_FACTS = {"has_our_proposal", "outcome_source", "file_types"}
FILTER_FACTS = ("outcome", "client_type", "project_type", "fee_type", "our_role")   # offered as dropdowns when present
NUMERIC_FACTS = {"fee_total"}


@sharepoint_bp.route("/areas/<area>/schema", methods=["GET"])
@access_required("can_projects")
def area_schema(area):
    bad = _public_area_or_404(area)
    if bad:
        return bad
    defs = db.query("SELECT key, label, kind, in_list, position FROM field_defs WHERE area IN ('*', %s) ORDER BY position, key", [area])
    seen = {d["key"] for d in defs}
    # Any fact present in the data but not described yet is still offered (with a readable label).
    keys = db.query("SELECT DISTINCT jsonb_object_keys(facts) AS k FROM entities WHERE area = %s", [area])
    extra = [{"key": r["k"], "label": r["k"].replace("_", " ").capitalize(), "kind": "text", "in_list": False, "position": 999}
             for r in keys if r["k"] not in seen and r["k"] not in HIDDEN_FACTS and not r["k"].startswith("ai_")]
    defs = [d for d in defs if d["key"] not in HIDDEN_FACTS]
    filters = {}
    for fk in FILTER_FACTS:
        vals = db.query("SELECT facts->>%s AS v, count(*) AS n FROM entities WHERE area = %s AND facts ? %s GROUP BY 1 ORDER BY 2 DESC LIMIT 25", [fk, area, fk])
        if vals:
            filters[fk] = [{"value": v["v"], "count": v["n"]} for v in vals if v["v"]]
    years = [r["year"] for r in db.query("SELECT DISTINCT year FROM entities WHERE area = %s AND year IS NOT NULL ORDER BY year DESC", [area])]
    return _ok({"area": area, "label": _label(area), "columns": BASE_COLUMNS, "facts": defs + extra, "years": years, "filters": filters})


@sharepoint_bp.route("/areas/<area>/entities", methods=["GET"])
@access_required("can_projects")
def list_entities(area):
    bad = _public_area_or_404(area)
    if bad:
        return bad
    q = (request.args.get("q") or "").strip()
    year = request.args.get("year")
    sort = request.args.get("sort") if request.args.get("sort") in SORTABLE else "last_modified"
    fsort = request.args.get("sort", "")
    if fsort.startswith("fact:") and re.fullmatch(r"[a-z_]{1,40}", fsort[5:]):
        k = fsort[5:]
        sort = f"(NULLIF(facts->>'{k}','')::numeric)" if k in NUMERIC_FACTS else f"(facts->>'{k}')"
    direction = "ASC" if request.args.get("dir") == "asc" else "DESC"
    page = max(int(request.args.get("page", 1) or 1), 1)
    per = min(max(int(request.args.get("per_page", 50) or 50), 1), 200)

    where, params = ["area = %s"], [area]
    if year and year.isdigit():
        where.append("year = %s"); params.append(int(year))
    if q:
        like = f"%{q}%"
        where.append("(name ILIKE %s OR folder ILIKE %s OR coalesce(entity_key,'') ILIKE %s OR facts::text ILIKE %s)")
        params += [like, like, like, like]
    for key, val in request.args.items():            # f_<fact>=value narrows by an extracted detail
        if key.startswith("f_") and re.fullmatch(r"[a-z_]{1,40}", key[2:]) and val:
            where.append("facts->>%s ILIKE %s"); params += [key[2:], f"%{val}%"]
    if request.args.get("proposal") == "1":
        where.append("coalesce((facts->>'has_our_proposal')::boolean, false)")
    w = " AND ".join(where)
    total = db.query_one(f"SELECT count(*) AS n FROM entities WHERE {w}", params)["n"]
    rows = db.query(
        f"SELECT id, entity_key, name, folder, year, lib_label, files, text_files, scans, size_bytes, last_modified, facts "
        f"FROM entities WHERE {w} ORDER BY {sort} {direction} NULLS LAST, id LIMIT %s OFFSET %s",
        params + [per, (page - 1) * per])
    return _ok({"total": total, "page": page, "per_page": per, "rows": rows})


# --------------------------------------------------------------------------
# One entity and its files
# --------------------------------------------------------------------------
@sharepoint_bp.route("/areas/<area>/keys", methods=["GET"])
@access_required("can_projects")
def area_keys(area):
    """Light list (id, number, folder name, counts) of every folder in an area, for joining with other data."""
    bad = _public_area_or_404(area)
    if bad:
        return bad
    rows = db.query("SELECT id, entity_key, name, files, text_files, size_bytes FROM entities WHERE area = %s AND entity_key IS NOT NULL", [area])
    return _ok({"rows": rows})


def _norm_key(k):
    return re.sub(r"^P", "", (k or "").strip().upper()).replace("-", ".")


@sharepoint_bp.route("/entities/<int:entity_id>", methods=["GET"])
@access_required("can_projects")
def get_entity(entity_id):
    e = db.query_one("SELECT * FROM entities WHERE id = %s AND area = ANY(%s)", [entity_id, _areas()])
    if not e:
        return jsonify({"error": "Not found."}), 404
    files = db.query(
        """
        SELECT drive_id, item_id, rel_path, name, ext, kind, size_bytes, modified_at, web_url, text_status, needs_ocr,
               coalesce(text_chars, 0) AS chars
        FROM items WHERE lib_label = %s AND area = %s AND entity_folder = %s AND NOT is_folder AND deleted_at IS NULL
        ORDER BY rel_path LIMIT 5000
        """, [e["lib_label"], e["area"], e["folder"]])
    e["label"] = _label(e["area"])
    related = []
    if e["entity_key"]:
        other = {"proposals": "projects", "projects": "proposals"}.get(e["area"])
        if other in _areas():
            nk = _norm_key(e["entity_key"])
            for r in db.query("SELECT id, entity_key, name, year FROM entities WHERE area = %s AND entity_key IS NOT NULL "
                              "AND replace(regexp_replace(upper(entity_key), '^P', ''), '-', '.') = %s", [other, nk]):
                r["area"] = other; r["label"] = _label(other); related.append(r)
    e["related"] = related
    e["defs"] = db.query("SELECT key, label, kind, position FROM field_defs WHERE area IN ('*', %s) ORDER BY position, key", [e["area"]])
    return _ok({"entity": e, "files": files, "files_truncated": e["files"] > len(files)})


@sharepoint_bp.route("/files/text", methods=["GET"])
@access_required("can_projects")
def file_text():
    drive, item = request.args.get("drive", ""), request.args.get("item", "")
    offset = max(int(request.args.get("offset", 0) or 0), 0)
    limit = min(max(int(request.args.get("limit", 20000) or 20000), 1), TEXT_CHUNK_MAX)
    f = db.query_one(
        "SELECT i.name, i.path, i.area, i.web_url, i.lib_label, i.entity_folder, t.chars, t.method, t.pages, "
        "substr(t.text, %s, %s) AS chunk "
        "FROM items i JOIN doc_text t USING (drive_id, item_id) WHERE i.drive_id = %s AND i.item_id = %s "
        "AND i.area = ANY(%s) AND i.deleted_at IS NULL", [offset + 1, limit, drive, item, _areas()])
    if not f:
        return jsonify({"error": "No text for this file (it may not have been read yet)."}), 404
    f["offset"] = offset
    f["end"] = min(offset + limit, f["chars"])
    return _ok(f)


# --------------------------------------------------------------------------
# Full-text search over everything that has been read
# --------------------------------------------------------------------------
@sharepoint_bp.route("/search", methods=["GET"])
@access_required("can_projects")
def search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return _ok({"total": 0, "results": []})
    area = request.args.get("area")
    year = request.args.get("year")
    limit = min(max(int(request.args.get("limit", 20) or 20), 1), 50)
    offset = max(int(request.args.get("offset", 0) or 0), 0)
    areas = [area] if area in _areas() else _areas()
    where, params = ["s.tsv @@ q.q", "i.area = ANY(%s)", "i.deleted_at IS NULL"], [areas]
    if year and year.isdigit():
        where.append("i.lib_label LIKE %s"); params.append(f"{year}%")
    w = " AND ".join(where)
    # Take a bounded set of matches from the index first, then rank only those: fast even for common words.
    cand = f"""
        SELECT s.drive_id, s.item_id, s.tsv FROM doc_search s
        JOIN items i ON i.drive_id = s.drive_id AND i.item_id = s.item_id
        WHERE s.tsv @@ websearch_to_tsquery('english', %s) AND {w.replace("s.tsv @@ q.q AND ", "")} LIMIT {CANDIDATES}"""
    rows = db.query(
        f"""WITH q AS (SELECT websearch_to_tsquery('english', %s) AS q),
                 cand AS ({cand}),
                 top AS (
                   SELECT c.drive_id, c.item_id, ts_rank_cd(c.tsv, q.q) AS rank, count(*) OVER () AS n
                   FROM cand c, q ORDER BY rank DESC LIMIT %s OFFSET %s)
            SELECT i.drive_id, i.item_id, i.name, i.rel_path, i.area, i.lib_label, i.entity_folder, i.web_url,
                   i.size_bytes, i.modified_at, top.rank, top.n AS candidates,
                   e.id AS entity_id, e.name AS entity_name, e.entity_key,
                   ts_headline('english', left(t.text, 25000), websearch_to_tsquery('english', %s),
                               'MaxFragments=2, MaxWords=40, MinWords=15, FragmentDelimiter= … ') AS snippet
            FROM top
            JOIN items i ON i.drive_id = top.drive_id AND i.item_id = top.item_id
            JOIN doc_text t ON t.drive_id = top.drive_id AND t.item_id = top.item_id
            LEFT JOIN entities e ON e.lib_label = i.lib_label AND e.area = i.area AND e.folder = i.entity_folder
            ORDER BY top.rank DESC""",
        [q, q] + params + [limit, offset, q])
    total = rows[0]["candidates"] if rows else 0
    for r in rows:
        r["area_label"] = _label(r["area"])
    return _ok({"total": total, "capped": total >= CANDIDATES, "results": rows})


# --------------------------------------------------------------------------
# Proposal knowledge base: past proposals ranked for writing a new one
# --------------------------------------------------------------------------
OUTCOME_WEIGHT = "CASE k.outcome WHEN 'won' THEN 3.0 WHEN 'lost' THEN 0.7 ELSE 1.0 END"


def _or_query(text: str) -> str:
    """Turn free text into a safe OR query for to_tsquery (any matching term counts; more matches rank higher)."""
    words = []
    for w in re.findall(r"[A-Za-z0-9]{3,}", text or ""):
        w = w.lower()
        if w not in words:
            words.append(w)
    return " | ".join(words[:14])


def _proposals_enabled():
    return "proposals" in _areas()


@sharepoint_bp.route("/proposals/similar", methods=["GET"])
@access_required("can_projects")
def proposals_similar():
    """Past proposals most like a description of new work. Won proposals count 3x, lost 0.7x, and proposals that
    really contain DGMTS's own scope and fees outrank folders that only hold the client's bid documents."""
    if not _proposals_enabled():
        return jsonify({"error": "Unknown area."}), 404
    tq = _or_query(request.args.get("q", ""))
    if not tq:
        return _ok({"results": []})
    limit = min(max(int(request.args.get("limit", 8) or 8), 1), 25)
    outcome = request.args.get("outcome")
    where = ["k.tsv @@ q.q", "e.area = 'proposals'"]
    params = [tq]
    if outcome in ("won", "lost", "pending", "unknown"):
        where.append("k.outcome = %s"); params.append(outcome)
    if request.args.get("with_scope") in ("1", "true"):
        where.append("(k.data->>'has_our_proposal')::boolean")
    rows = db.query(
        f"""WITH q AS (SELECT to_tsquery('english', %s) AS q),
                 m AS (
                   SELECT e.id, e.folder, e.name, e.year, e.web_url, e.facts, k.outcome, k.outcome_src,
                          (k.data->>'has_our_proposal')::boolean AS has_our_proposal,
                          jsonb_array_length(k.data->'scope_tasks') AS scope_tasks, jsonb_array_length(k.data->'fee_items') AS fee_items,
                          ts_rank(k.tsv, q.q, 1) AS rel
                   FROM proposal_kb k JOIN entities e ON e.id = k.entity_id, q
                   WHERE {" AND ".join(where)})
            -- relevance first (squared, scaled to the best match), then won/lost and "has our own scope" as weights
            SELECT m.*, power(m.rel / nullif(max(m.rel) OVER (), 0), 2)
                     * {OUTCOME_WEIGHT.replace("k.outcome", "m.outcome")}
                     * (CASE WHEN m.has_our_proposal THEN 1.5 ELSE 0.4 END) AS score
            FROM m ORDER BY score DESC LIMIT %s""", params + [limit])
    return _ok({"results": rows})


@sharepoint_bp.route("/proposals/<int:entity_id>/kb", methods=["GET"])
@access_required("can_projects")
def proposal_kb(entity_id):
    """Everything extracted from one past proposal: scope tasks, fee items, assumptions/exclusions/terms, outcome."""
    if not _proposals_enabled():
        return jsonify({"error": "Unknown area."}), 404
    r = db.query_one(
        """SELECT e.id, e.folder, e.name, e.year, e.web_url, e.facts, k.outcome, k.outcome_src, k.data, k.updated_at
           FROM proposal_kb k JOIN entities e ON e.id = k.entity_id WHERE e.id = %s AND e.area = 'proposals'""", [entity_id])
    if not r:
        return jsonify({"error": "This proposal has not been analysed yet."}), 404
    return _ok(r)


@sharepoint_bp.route("/proposals/stats", methods=["GET"])
@access_required("can_projects")
def proposals_stats():
    if not _proposals_enabled():
        return jsonify({"error": "Unknown area."}), 404
    r = db.query_one(
        """SELECT count(*) AS analysed, count(*) FILTER (WHERE (data->>'has_our_proposal')::boolean) AS with_our_proposal,
                  count(*) FILTER (WHERE outcome = 'won') AS won, count(*) FILTER (WHERE outcome = 'lost') AS lost,
                  count(*) FILTER (WHERE outcome IN ('pending','unknown')) AS undecided
           FROM proposal_kb""")
    r["total"] = (db.query_one("SELECT count(*) AS n FROM entities WHERE area = 'proposals'") or {}).get("n", 0)
    return _ok(r)


# --------------------------------------------------------------------------
# Proposals overview (numbers shown above the Proposals directory)
# --------------------------------------------------------------------------
@sharepoint_bp.route("/proposals/summary", methods=["GET"])
@access_required("can_projects")
def proposals_summary():
    if not _proposals_enabled():
        return jsonify({"error": "Unknown area."}), 404
    tot = db.query_one(
        """SELECT count(*) AS folders,
                  count(*) FILTER (WHERE facts ? 'ai_version') AS analysed,
                  count(*) FILTER (WHERE coalesce((facts->>'has_our_proposal')::boolean, false)) AS own_scope,
                  count(*) FILTER (WHERE facts->>'outcome' = 'won') AS won,
                  count(*) FILTER (WHERE facts->>'outcome' = 'lost') AS lost,
                  coalesce(sum((facts->>'fee_total')::numeric) FILTER (WHERE facts->>'outcome' = 'won'), 0) AS won_fees,
                  coalesce(sum((facts->>'fee_total')::numeric), 0) AS all_fees,
                  count(*) FILTER (WHERE facts ? 'fee_total') AS with_fee
           FROM entities WHERE area = 'proposals'""")
    by_year = db.query(
        """SELECT year, count(*) AS folders, count(*) FILTER (WHERE facts->>'outcome' = 'won') AS won,
                  coalesce(sum((facts->>'fee_total')::numeric) FILTER (WHERE facts->>'outcome' = 'won'), 0) AS won_fees
           FROM entities WHERE area = 'proposals' AND year IS NOT NULL GROUP BY year ORDER BY year""")
    clients = db.query(
        """SELECT facts->>'client' AS client, count(*) AS proposals, count(*) FILTER (WHERE facts->>'outcome' = 'won') AS won,
                  coalesce(sum((facts->>'fee_total')::numeric), 0) AS fees
           FROM entities WHERE area = 'proposals' AND facts ? 'client' GROUP BY 1 ORDER BY 2 DESC LIMIT 8""")
    return _ok({"totals": tot, "by_year": by_year, "top_clients": clients})


# --------------------------------------------------------------------------
# Sync control (Settings page). Everyone with Projects access can look; only admins can change.
# The sync itself is started by sp_poller.py on the server, which reads these tables every minute.
# --------------------------------------------------------------------------
def _who():
    u = getattr(request, "projects_user", {}) or {}
    return u.get("email") or u.get("preferred_username") or u.get("name") or "unknown"


@sharepoint_bp.route("/sync/status", methods=["GET"])
@access_required("can_projects")
def sync_status():
    settings = db.query_one("SELECT mode, auto_time, updated_at, updated_by FROM sync_settings WHERE id = 1")
    current = db.query_one("SELECT id, kind, requested_by, started_at, note FROM sync_requests WHERE status = 'running' ORDER BY id DESC LIMIT 1")
    pending = db.query("SELECT id, kind, run_at, requested_by, requested_at FROM sync_requests WHERE status = 'pending' ORDER BY run_at")
    history = db.query(
        """SELECT id, kind, requested_by, started_at, finished_at, status, added, changed, deleted, note
           FROM sync_requests WHERE status IN ('done', 'failed', 'cancelled') ORDER BY id DESC LIMIT 12""")
    waiting = db.query_one("SELECT count(*) AS n FROM work_queue WHERE area = ANY(%s)", [["projects", "proposals"]])["n"]
    scans = db.query_one("SELECT count(*) AS n FROM items WHERE needs_ocr AND deleted_at IS NULL AND area = ANY(%s)", [["projects", "proposals"]])["n"]
    last_meta = db.query_one("SELECT max(finished_at) AS t FROM sync_runs WHERE status = 'ok'")["t"]
    return _ok({"settings": settings, "current": current, "pending": pending, "history": history,
                "files_waiting_to_be_read": waiting, "scans_waiting": scans, "last_metadata_check": last_meta,
                "timezone": "America/New_York", "can_change": bool((getattr(request, "projects_access", {}) or {}).get("is_admin"))})


@sharepoint_bp.route("/sync/settings", methods=["PUT"])
@access_required("is_admin")
def sync_settings():
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode not in ("auto", "manual"):
        return jsonify({"error": "Mode must be 'auto' or 'manual'."}), 400
    t = str(body.get("auto_time") or "")
    if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        return jsonify({"error": "Time must look like 21:00."}), 400
    db.execute("UPDATE sync_settings SET mode = %s, auto_time = coalesce(NULLIF(%s, '')::time, auto_time), updated_at = now(), updated_by = %s WHERE id = 1",
               [mode, t, _who()])
    if mode == "manual":      # leaving automatic mode: drop any run it had queued but not started
        db.execute("UPDATE sync_requests SET status = 'cancelled', note = 'Switched to manual' WHERE status = 'pending' AND kind = 'auto'")
    return sync_status()


def _busy():
    return db.query_one("SELECT count(*) AS n FROM sync_requests WHERE status IN ('pending', 'running')")["n"]


@sharepoint_bp.route("/sync/run", methods=["POST"])
@access_required("is_admin")
def sync_run():
    if _busy():
        return jsonify({"error": "A sync is already running or waiting to run."}), 409
    db.execute("INSERT INTO sync_requests (kind, requested_by) VALUES ('now', %s)", [_who()])
    return sync_status()


@sharepoint_bp.route("/sync/schedule", methods=["POST"])
@access_required("is_admin")
def sync_schedule():
    body = request.get_json(silent=True) or {}
    try:
        when = datetime.fromisoformat(str(body.get("run_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return jsonify({"error": "Pick a valid date and time."}), 400
    if when.tzinfo is None:
        return jsonify({"error": "The time needs a time zone."}), 400
    delta = (when - datetime.now(when.tzinfo)).total_seconds()
    if delta < 30:
        return jsonify({"error": "Pick a time in the future."}), 400
    if delta > 30 * 86400:
        return jsonify({"error": "Pick a time within the next 30 days."}), 400
    if _busy():
        return jsonify({"error": "A sync is already running or scheduled. Cancel it first."}), 409
    db.execute("INSERT INTO sync_requests (kind, run_at, requested_by) VALUES ('scheduled', %s, %s)", [when, _who()])
    return sync_status()


@sharepoint_bp.route("/sync/requests/<int:rid>/cancel", methods=["POST"])
@access_required("is_admin")
def sync_cancel(rid):
    n = db.execute("UPDATE sync_requests SET status = 'cancelled', finished_at = now(), note = 'Cancelled by ' || %s WHERE id = %s AND status = 'pending'", [_who(), rid])
    if not n:
        return jsonify({"error": "Only a waiting sync can be cancelled."}), 409
    return sync_status()
