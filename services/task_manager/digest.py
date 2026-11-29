"""
Daily 8am (company time) due-date emails:

  * a reminder, one day before the due date, for every open task due tomorrow
    - to the assignee ("due_reminder")
    - to the person who created it, when that is someone else ("due_reminder_creator")
  * one digest per assignee listing their overdue tasks ("due_digest")

Runs once per day (guarded in SQL by reminder_runs).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg2.extras import Json

from config import Config
from models.tasks_db import tasks_db


def _queue(kind: str, email: str, payload: dict) -> None:
    tasks_db.execute(
        "INSERT INTO notification_outbox (kind, recipient_email, payload) VALUES (%s, %s, %s::jsonb)",
        [kind, email.strip().lower(), Json({**payload, "kind": kind})],
    )


def _due_tomorrow(tomorrow: str) -> list[dict]:
    return tasks_db.query(
        """
        SELECT t.id, t.task_no, t.description, t.reference, t.due_date, t.status,
               t.assigned_to, t.created_by,
               a.full_name AS assignee_name, a.email AS assignee_email,
               c.full_name AS creator_name, c.email AS creator_email
        FROM tasks t
        JOIN v_employees a ON a.id = t.assigned_to
        LEFT JOIN v_employees c ON c.id = t.created_by
        WHERE t.status IN ('pending', 'in_progress') AND t.due_date = %s::date
        ORDER BY t.task_no
        """,
        [tomorrow],
    )


def run_due_digest(now: datetime | None = None) -> dict:
    zone = ZoneInfo(Config.TASKS_COMPANY_TIMEZONE)
    local = (now or datetime.now(zone)).astimezone(zone)
    if local.hour != 8:
        return {"skipped": "not-8am"}
    day = local.date().isoformat()
    if not tasks_db.call("SELECT fn_try_start_reminder_run(%s::date)", [day]):
        return {"skipped": "already-ran"}

    # 1) one reminder per task due tomorrow
    tomorrow = (local.date() + timedelta(days=1)).isoformat()
    reminders = 0
    for t in _due_tomorrow(tomorrow):
        base = {
            "task_id": str(t["id"]), "task_no": t["task_no"], "description": t["description"],
            "reference": t["reference"] or "", "due_date": str(t["due_date"]), "status": t["status"],
            "assignee_name": t["assignee_name"] or "", "assigner_name": t["creator_name"] or "",
        }
        if t["assignee_email"]:
            _queue("due_reminder", t["assignee_email"], base)
            reminders += 1
        if t["created_by"] != t["assigned_to"] and t["creator_email"]:
            _queue("due_reminder_creator", t["creator_email"], base)
            reminders += 1

    # 2) one digest per assignee for overdue tasks
    rows = tasks_db.call("SELECT fn_digest_candidates(%s::date)", [day]) or []
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("bucket") == "overdue":
            grouped.setdefault(row["assignee_email"], []).append(row)
    for email, tasks in grouped.items():
        payload = {"kind": "due_digest", "assignee_name": tasks[0]["assignee_name"], "tasks": tasks}
        tasks_db.call("SELECT fn_enqueue_digest(%s, %s::jsonb)", [email, Json(payload)])
    return {"queued": len(grouped), "reminders": reminders}
