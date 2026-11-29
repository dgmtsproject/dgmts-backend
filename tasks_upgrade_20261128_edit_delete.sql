-- ======================================================================
-- Task Manager module: UPGRADE 20261128000900 (generated file).
-- Source: dgmts-task-manager/db/migrations/core. Run as the database owner/superuser on dgmts_static_db,
-- on an install that already has tasks_schema.sql applied. Run it once.
-- ======================================================================
SET search_path = tasks, public;

-- ---------- 20261128000900_edit_delete.sql ----------
-- Edit a task (due date, description, reference) and delete a task.
-- Deleting keeps a copy in deleted_tasks so admins can still look it up.

create table if not exists deleted_tasks (
  id uuid primary key default gen_random_uuid(),
  task_id uuid not null,
  task_no bigint,
  snapshot jsonb not null,
  events jsonb not null default '[]'::jsonb,
  deleted_by text,
  deleted_by_email text,
  deleted_at timestamptz not null default now()
);

create or replace function fn_edit_task(
  p_actor text,
  p_task_id uuid,
  p_due_date date,
  p_description text,
  p_reference text
)
returns jsonb
language plpgsql
security definer
set search_path = tasks, public
as $fn$
declare
  actor v_employees%rowtype;
  v_task tasks%rowtype;
  v_desc text := trim(coalesce(p_description, ''));
  v_ref text := nullif(trim(coalesce(p_reference, '')), '');
  v_changes text[] := '{}';
  v_event uuid;
  v_note text;
  v_cc text;
begin
  actor := fn_require_actor(p_actor);
  select * into v_task from tasks where id = p_task_id for update;
  if not found then
    raise exception 'VALIDATION: Task not found';
  end if;
  if v_task.created_by <> actor.id and not fn_is_admin(actor.id) then
    raise exception 'NOT_ALLOWED: Only the person who created the task (or an admin) can edit it';
  end if;
  if v_task.status not in ('pending', 'in_progress', 'denied') then
    raise exception 'INVALID_TRANSITION: A completed or cancelled task cannot be edited';
  end if;
  if v_desc = '' then
    raise exception 'VALIDATION: Task description is required';
  end if;
  if p_due_date is null then
    raise exception 'VALIDATION: Due date is required';
  end if;
  if p_due_date <> v_task.due_date and p_due_date < fn_company_today() then
    raise exception 'VALIDATION: Due date cannot be before today';
  end if;

  if p_due_date <> v_task.due_date then
    v_changes := v_changes || format(
      'Due date changed from %s to %s',
      to_char(v_task.due_date, 'MM/DD/YYYY'),
      to_char(p_due_date, 'MM/DD/YYYY')
    );
  end if;
  if v_desc <> v_task.description then
    v_changes := v_changes || 'Description updated'::text;
  end if;
  if v_ref is distinct from v_task.reference then
    v_changes := v_changes || 'Reference updated'::text;
  end if;
  if array_length(v_changes, 1) is null then
    raise exception 'VALIDATION: Nothing was changed';
  end if;
  v_note := array_to_string(v_changes, '. ');

  update tasks
  set due_date = p_due_date,
      description = v_desc,
      reference = v_ref
  where id = v_task.id
  returning * into v_task;

  v_event := fn_add_event(v_task.id, 'edited', actor.id, actor.email, null, null, v_note);
  if v_task.assigned_to <> actor.id then
    perform fn_enqueue(
      v_event, 'task_edited', fn_email_for(v_task.assigned_to, v_task.assigned_to_email),
      v_task, v_note, 'assignee'
    );
  end if;
  -- The sender hears about an edit made by someone else (an admin), not about their own.
  if v_task.created_by <> actor.id then
    perform fn_enqueue(
      v_event, 'cc_notice', fn_email_for(v_task.created_by, v_task.created_by_email),
      v_task, v_note, 'creator'
    );
  end if;
  foreach v_cc in array coalesce(v_task.cc_emails, '{}'::text[]) loop
    if v_cc is not null and length(trim(v_cc)) > 0 then
      perform fn_enqueue(v_event, 'cc_notice', v_cc, v_task, v_note, 'cc');
    end if;
  end loop;
  return fn_task_json(v_task);
end;
$fn$;

create or replace function fn_delete_task(p_actor text, p_task_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = tasks, public
as $fn$
declare
  actor v_employees%rowtype;
  v_task tasks%rowtype;
begin
  actor := fn_require_actor(p_actor);
  select * into v_task from tasks where id = p_task_id for update;
  if not found then
    raise exception 'VALIDATION: Task not found';
  end if;
  if not (fn_is_admin(actor.id) or (v_task.created_by = actor.id and v_task.is_self_assigned)) then
    raise exception 'NOT_ALLOWED: Only the person who created a self-assigned task (or an admin) can delete it';
  end if;

  insert into deleted_tasks (task_id, task_no, snapshot, events, deleted_by, deleted_by_email)
  values (
    v_task.id,
    v_task.task_no,
    fn_task_json(v_task),
    coalesce((select jsonb_agg(to_jsonb(e) order by e.created_at) from task_events e where e.task_id = v_task.id), '[]'::jsonb),
    actor.id,
    actor.email
  );

  -- Events, queued emails and email links go with it (they are tied to the task).
  delete from tasks where id = v_task.id;
  return jsonb_build_object('ok', true, 'task_no', v_task.task_no);
end;
$fn$;

revoke all on function fn_edit_task(text, uuid, date, text, text) from public;
revoke all on function fn_delete_task(text, uuid) from public;

-- Make sure the module's role can use the new objects.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dgmts_tasks_user') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA tasks TO dgmts_tasks_user;
    GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA tasks TO dgmts_tasks_user;
  END IF;
END $$;
