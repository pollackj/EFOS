"""Typed repository over the canonical EFOS PostgreSQL schema.

Every mutation that changes lifecycle state, dependencies, notes, or the audit
ledger runs inside one explicit transaction. ``public.events`` is only ever
appended to; this module deliberately exposes no update or delete method for it.
"""
from __future__ import annotations
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable
from uuid import UUID, uuid4
import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2.extras import Json
from .db import Database
from .errors import ConflictError, NotFoundError, ValidationError
from .logic import (
    GRACE_PERIOD,
    RETENTION_PERIOD,
    availability_summary,
    next_occurrence,
    normalize_availability_windows,
    occurrence_end,
)
from .models import (
    AvailabilityWindow,
    CalendarItem,
    ChatMessage,
    ChatThread,
    Condition,
    ConnectionStatus,
    CustomQuery,
    Deadline,
    NodeKind,
    NodeRef,
    Project,
    ProjectState,
    RecurrenceFrequency,
    RecurrenceSeries,
    SyncState,
    Task,
    TaskState,
    WorkspaceSnapshot,
)

log = logging.getLogger(__name__)

MAX_ASSISTANT_THREADS = 256

_JUNCTION = {
    NodeKind.TASK: ("task_notes", "task_id", "public.tasks"),
    NodeKind.PROJECT: ("project_notes", "project_id", "public.projects"),
    NodeKind.CONDITION: ("condition_notes", "condition_id", "public.conditions"),
}

def as_uuid(value: str, label: str = "identifier") -> str:
    try: return str(UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"Invalid {label}: expected a UUID.") from exc

def clean_name(value: str, *, label: str = "Name") -> str:
    text = (value or "").strip()
    if not text: raise ValidationError(f"{label} cannot be empty.")
    if len(text) > 255: raise ValidationError(f"{label} must be 255 characters or fewer.")
    return text

def _naive_local(value: datetime | None) -> datetime | None:
    if value is None: return None
    if value.tzinfo is not None: value = value.astimezone().replace(tzinfo=None)
    return value.replace(microsecond=0)

def _schedule(
    start: datetime | None, end: datetime | None
) -> tuple[datetime | None, datetime | None]:
    if start is None and end is None: return None, None
    if start is None or end is None: raise ValidationError("A schedule requires both a start and an end time.")
    start = _naive_local(start)
    end = _naive_local(end)
    assert start is not None and end is not None
    if start >= end: raise ValidationError("The schedule end must be after its start.")
    return start, end

def _rule_from_row(row: dict[str, Any]) -> RecurrenceSeries: return _series_from_row(row)

# Canonical public.recurrence_series column order (SELECT * from the migration
# or the canonical schema). Used only when a transaction cursor returns tuples.
_SERIES_COLUMNS = (
    "id",
    "template_name",
    "frequency",
    "interval",
    "by_day",
    "by_month_day",
    "occurrence_count",
    "until_date",
    "reset_hour",
    "reset_minute",
    "end_hour",
    "end_minute",
    "starts_on",
    "next_occurrence_at",
    "occurrences_created",
    "current_task_id",
    "completed_count",
    "deferred_count",
    "active",
    "template_note",
    "created_at",
    "updated_at",
    "template_deadline_offset_days",
    "template_deadline_time",
)

def _series_from_row(row: Any) -> RecurrenceSeries:
    if not isinstance(row, dict): row = dict(zip(_SERIES_COLUMNS, row))
    return RecurrenceSeries(
        id=str(row["id"]),
        template_name=row["template_name"],
        frequency=RecurrenceFrequency(row["frequency"]),
        interval=int(row["interval"]),
        by_day=row["by_day"],
        by_month_day=row["by_month_day"],
        occurrence_count=row["occurrence_count"],
        until_date=row["until_date"],
        reset_hour=int(row["reset_hour"]),
        reset_minute=int(row["reset_minute"]),
        end_hour=int(row["end_hour"]),
        end_minute=int(row["end_minute"]),
        starts_on=row["starts_on"],
        next_occurrence_at=row["next_occurrence_at"],
        occurrences_created=int(row["occurrences_created"]),
        current_task_id=str(row["current_task_id"]) if row["current_task_id"] else None,
        completed_count=int(row["completed_count"]),
        deferred_count=int(row["deferred_count"]),
        active=bool(row["active"]),
        template_note=row["template_note"] or "",
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        template_deadline_offset_days=(
            int(row["template_deadline_offset_days"])
            if row.get("template_deadline_offset_days") is not None
            else None
        ),
        template_deadline_time=row.get("template_deadline_time"),
    )

def _deadline_from_row(row: Any) -> Deadline | None:
    """Read the optional Deadline columns without inventing a missing time."""
    on_date = row.get("deadline_date") if hasattr(row, "get") else None
    if on_date is None: return None
    at_time = row.get("deadline_time") if hasattr(row, "get") else None
    return Deadline(on_date, at_time)


def _deadline_storage(deadline: Deadline | None) -> tuple[date | None, time | None]:
    if deadline is None: return None, None
    return deadline.on_date, deadline.at_time


def _task_from_row(
    row: dict[str, Any],
    rule: RecurrenceSeries | None = None,
    availability: Iterable[AvailabilityWindow] | None = None,
) -> Task:
    return Task(
        id=str(row["id"]),
        name=row["name"],
        is_recurring=rule is not None,
        current_state=TaskState(row["current_state"]),
        previous_state=TaskState(row["previous_state"]) if row["previous_state"] else None,
        created_at=row["created_at"],
        scheduled_start=row["scheduled_start"],
        scheduled_end=row["scheduled_end"],
        recurrence=rule,
        recurrence_finalize_at=row["recurrence_finalize_at"],
        availability=list(availability or []),
        deadline=_deadline_from_row(row),
    )

def _project_from_row(row: dict[str, Any]) -> Project:
    return Project(
        id=str(row["id"]),
        name=row["name"],
        current_state=ProjectState(row["current_state"]),
        previous_state=ProjectState(row["previous_state"]) if row["previous_state"] else None,
        resolution_conditions_unknown=bool(row["resolution_conditions_unknown"]),
        created_at=row["created_at"],
        deadline=_deadline_from_row(row),
    )

def _condition_from_row(row: dict[str, Any]) -> Condition:
    return Condition(
        id=str(row["id"]),
        display_name=row["display_name"],
        evaluation_state=row["evaluation_state"],
        created_at=row["created_at"],
    )

def _insert_event(
    cur: Any,
    event_type: str,
    entity_type: str | None,
    entity_id: str | None,
    summary: str,
    details: dict[str, Any] | None = None,
) -> None:
    cur.execute(
        """
        INSERT INTO public.events
            (event_type, entity_type, entity_id, summary, details)
        VALUES (%s, %s, %s::uuid, %s, %s)
        """,
        (event_type, entity_type, entity_id, summary, Json(details or {})),
    )

def _series_current_for_task(cur: Any, task_id: str) -> str | None:
    """Series id when ``task_id`` is the single open execution of a Series."""
    cur.execute(
        "SELECT id FROM public.recurrence_series "
        "WHERE current_task_id = %s::uuid",
        (task_id,),
    )
    row = cur.fetchone()
    return str(row[0]) if row and row[0] else None

def _sync_template_from_task(cur: Any, task_id: str, series_id: str) -> None:
    """Mirror the current execution's modifiable properties into the template."""
    cur.execute("SELECT name, scheduled_start, scheduled_end FROM public.tasks WHERE id = %s::uuid", (task_id,))
    row = cur.fetchone()
    if not row: return
    name, start, end = row
    cur.execute("UPDATE public.recurrence_series SET template_name = %s WHERE id = %s::uuid", (name, series_id))
    if start is not None and end is not None:
        cur.execute(
            """
            UPDATE public.recurrence_series
               SET reset_hour = %s, reset_minute = %s,
                   end_hour = %s, end_minute = %s
             WHERE id = %s::uuid
            """,
            (start.hour, start.minute, end.hour, end.minute, series_id),
        )
    cur.execute("DELETE FROM public.recurrence_series_availability WHERE series_id = %s::uuid", (series_id,))
    cur.execute(
        """
        INSERT INTO public.recurrence_series_availability
            (series_id, weekday, start_minute, end_minute)
        SELECT %s::uuid, weekday, start_minute, end_minute
          FROM public.task_availability_windows
         WHERE task_id = %s::uuid
        """,
        (series_id, task_id),
    )
    cur.execute("DELETE FROM public.recurrence_series_preconditions WHERE series_id = %s::uuid", (series_id,))
    cur.execute(
        """
        INSERT INTO public.recurrence_series_preconditions (series_id, condition_id)
        SELECT %s::uuid, condition_id
          FROM public.task_preconditions
         WHERE task_id = %s::uuid
        """,
        (series_id, task_id),
    )
    cur.execute("DELETE FROM public.recurrence_series_prerequisites WHERE series_id = %s::uuid", (series_id,))
    cur.execute(
        """
        INSERT INTO public.recurrence_series_prerequisites
            (series_id, source_task_id, source_project_id)
        SELECT %s::uuid, source_task_id, source_project_id
          FROM public.task_prerequisites
         WHERE task_id = %s::uuid
        """,
        (series_id, task_id),
    )
    cur.execute(
        """
        UPDATE public.recurrence_series
           SET template_note = (
                SELECT n.content
                  FROM public.task_notes tn
                  JOIN public.notes n ON n.id = tn.note_id
                 WHERE tn.task_id = %s::uuid
               )
         WHERE id = %s::uuid
        """,
        (task_id, series_id),
    )

def _sync_current_template(cur: Any, task_id: str) -> None:
    series_id = _series_current_for_task(cur, task_id)
    if series_id is not None: _sync_template_from_task(cur, task_id, series_id)

def _sync_deadline_template_from_task(cur: Any, task_id: str, series_id: str) -> None:
    """Mirror the current execution's Deadline into the Series template.

    The template stores the Deadline as a calendar-day offset from the
    execution's scheduled occurrence date plus the optional wall-clock time.
    Keeping the offset (rather than the absolute date) is what lets each
    successor's Deadline advance with its own occurrence. Schedule edits never
    call this helper, so changing the Schedule does not rewrite the current
    execution's Deadline.
    """
    cur.execute(
        "SELECT scheduled_start, deadline_date, deadline_time "
        "FROM public.tasks WHERE id = %s::uuid",
        (task_id,),
    )
    row = cur.fetchone()
    if not row: return
    start, deadline_date, deadline_time = row
    if deadline_date is None:
        offset_days: int | None = None
        clock: time | None = None
    else:
        base_date = start.date() if start is not None else deadline_date
        offset_days = (deadline_date - base_date).days
        clock = deadline_time
    cur.execute(
        "UPDATE public.recurrence_series "
        "SET template_deadline_offset_days = %s, template_deadline_time = %s "
        "WHERE id = %s::uuid",
        (offset_days, clock, series_id),
    )

def _materialized_deadline(series: RecurrenceSeries, occurrence: datetime) -> Deadline | None:
    """The Deadline for one generated execution, advanced from its occurrence."""
    if series.template_deadline_offset_days is None: return None
    on_date = occurrence.date() + timedelta(days=int(series.template_deadline_offset_days))
    return Deadline(on_date, series.template_deadline_time)

def _refresh_next_occurrence(
    cur: Any, series_id: str, base: datetime
) -> datetime | None:
    """Recompute the Series' candidate successor occurrence after a rule or
    template window change. ``base`` is the current execution's occurrence."""
    cur.execute("SELECT * FROM public.recurrence_series WHERE id = %s::uuid", (series_id,))
    row = cur.fetchone()
    if not row: return None
    series = _series_from_row(row)
    candidate = next_occurrence(series, base)
    if candidate is not None and series.until_date is not None and candidate > series.until_date: candidate = None
    cur.execute("UPDATE public.recurrence_series SET next_occurrence_at = %s WHERE id = %s::uuid", (candidate, series_id))
    return candidate

def _apply_template_to_task(cur: Any, task_id: str, series: RecurrenceSeries) -> None:
    """Materialize the mutable template onto a freshly created execution Task."""
    cur.execute(
        """
        INSERT INTO public.task_availability_windows
            (task_id, weekday, start_minute, end_minute)
        SELECT %s::uuid, weekday, start_minute, end_minute
          FROM public.recurrence_series_availability
         WHERE series_id = %s::uuid
        """,
        (task_id, series.id),
    )
    cur.execute(
        """
        INSERT INTO public.task_preconditions (task_id, condition_id)
        SELECT %s::uuid, condition_id
          FROM public.recurrence_series_preconditions
         WHERE series_id = %s::uuid
        """,
        (task_id, series.id),
    )
    cur.execute(
        """
        INSERT INTO public.task_prerequisites (task_id, source_task_id, source_project_id)
        SELECT %s::uuid, source_task_id, source_project_id
          FROM public.recurrence_series_prerequisites
         WHERE series_id = %s::uuid
        """,
        (task_id, series.id),
    )
    if series.template_note:
        cur.execute("INSERT INTO public.notes (content) VALUES (%s) RETURNING id", (series.template_note,))
        note_id = str(cur.fetchone()[0])
        cur.execute("INSERT INTO public.task_notes (task_id, note_id) VALUES (%s::uuid, %s::uuid)", (task_id, note_id))

def _insert_execution(cur: Any, series: RecurrenceSeries, occurrence: datetime) -> str:
    """Create one distinct execution Task for ``occurrence`` plus its event."""
    end = occurrence_end(series, occurrence)
    deadline = _materialized_deadline(series, occurrence)
    cur.execute(
        """
        INSERT INTO public.tasks
            (name, current_state, previous_state, scheduled_start, scheduled_end,
             recurrence_series_id, deadline_date, deadline_time)
        VALUES (%s, 'ready'::public.task_state, NULL, %s, %s, %s::uuid, %s, %s)
        RETURNING id
        """,
        (
            series.template_name,
            occurrence,
            end,
            series.id,
            deadline.on_date if deadline else None,
            deadline.at_time if deadline else None,
        ),
    )
    task_id = str(cur.fetchone()[0])
    _apply_template_to_task(cur, task_id, series)
    _insert_event(
        cur,
        "recurrence.execution_created",
        "task",
        task_id,
        f"Recurring execution created: {series.template_name}",
        {
            "series_id": series.id,
            "occurrence": occurrence.isoformat(),
            "scheduled_end": end.isoformat(),
            "deadline": deadline.on_date.isoformat() if deadline else None,
            "deadline_time": deadline.at_time.isoformat() if deadline and deadline.at_time else None,
        },
    )
    return task_id

def _end_series(cur: Any, series: RecurrenceSeries, reason: str, now: datetime) -> None:
    cur.execute(
        """
        UPDATE public.recurrence_series
           SET active = false, current_task_id = NULL, next_occurrence_at = NULL
         WHERE id = %s::uuid
        """,
        (series.id,),
    )
    _insert_event(
        cur,
        "recurrence.series_completed",
        "recurrence_series",
        series.id,
        f"Recurrence Series ended: {series.template_name}",
        {
            "series_id": series.id,
            "reason": reason,
            "occurrences_created": series.occurrences_created,
            "completed_count": series.completed_count,
            "deferred_count": series.deferred_count,
            "ended_at": now.isoformat(),
        },
    )

def _advance_series(cur: Any, series_id: str, terminated_task_id: str, now: datetime) -> str | None:
    """Create the successor execution for a terminated current Task.

    The caller already holds the execution row lock. This method locks the
    Series row and is idempotent: if another trigger (scheduler, startup
    reconciliation, user action) already advanced the Series, it does nothing.
    """
    cur.execute("SELECT * FROM public.recurrence_series WHERE id = %s::uuid FOR UPDATE", (series_id,))
    row = cur.fetchone()
    if not row: return None
    series = _series_from_row(row)
    if series.current_task_id != terminated_task_id: return None
    if not series.active: return None

    limit_reached = (
        series.occurrence_count is not None
        and series.occurrences_created >= series.occurrence_count
    )
    candidate: datetime | None = None
    if not limit_reached:
        candidate = series.next_occurrence_at
        if candidate is None:
            cur.execute("SELECT scheduled_start, scheduled_end FROM public.tasks WHERE id = %s::uuid", (terminated_task_id,))
            base_row = cur.fetchone()
            base = base_row[0] if base_row and base_row[0] else now
            duration = (base_row[1] - base_row[0]) if (base_row and base_row[0] and base_row[1]) else timedelta(hours=1)
            candidate = next_occurrence(series, max(now - GRACE_PERIOD - duration, base))
        else:
            # Skip every occurrence whose four-hour grace period has already
            # expired while EFOS was closed. Occurrences still inside their
            # grace window remain applicable and are created normally. No Tasks
            # are created retroactively for missed occurrences; historical gaps
            # are intentional.
            while candidate is not None and occurrence_end(series, candidate) + GRACE_PERIOD <= now:
                candidate = next_occurrence(series, candidate)
    if candidate is None or (series.until_date is not None and candidate > series.until_date):
        _end_series(cur, series, "occurrence count reached" if limit_reached else "no further occurrence", now)
        return None

    successor = _insert_execution(cur, series, candidate)
    following = next_occurrence(series, candidate)
    if following is not None and series.until_date is not None and following > series.until_date:
        following = None
    cur.execute(
        """
        UPDATE public.recurrence_series
           SET current_task_id = %s::uuid,
               next_occurrence_at = %s,
               occurrences_created = occurrences_created + 1
         WHERE id = %s::uuid
        """,
        (successor, following, series_id),
    )
    return successor

def _terminate_execution(
    cur: Any,
    *,
    task_id: str,
    name: str,
    previous_state: str,
    target: TaskState,
    reason: str,
    now: datetime,
    series_id: str,
    extra_event: tuple[str, str, dict[str, Any]] | None = None,
) -> str | None:
    """Transition one current recurring execution and initiate succession."""
    finalize_at = now + RETENTION_PERIOD
    cur.execute(
        "UPDATE public.tasks "
        "SET current_state = %s::public.task_state, recurrence_finalize_at = %s "
        "WHERE id = %s::uuid",
        (target.value, finalize_at, task_id),
    )
    _insert_event(
        cur,
        "task.state_changed",
        "task",
        task_id,
        f"{name}: {previous_state} → {target.value}",
        {
            "previous": str(previous_state),
            "current": target.value,
            "reason": reason,
            "retention_until": finalize_at.isoformat(),
        },
    )
    if extra_event is not None:
        event_type, summary, details = extra_event
        _insert_event(cur, event_type, "task", task_id, summary, details)
    return _advance_series(cur, series_id, task_id, now)


class Repository:
    def __init__(self, database: Database): self.db = database

    # ------------------------------------------------------------------ status
    def connection_status(self) -> ConnectionStatus:
        """Parse live connectivity without keeping any state in the repository."""
        return self.db.probe()

    # ------------------------------------------------------------------- reads
    def snapshot(self) -> WorkspaceSnapshot:
        snapshot = WorkspaceSnapshot(loaded_at=datetime.now())
        series_by_id: dict[str, RecurrenceSeries] = {}
        for row in self.db.fetch_all("SELECT * FROM public.recurrence_series"):
            series = _series_from_row(row)
            series_by_id[series.id] = series
        availability: dict[str, list[AvailabilityWindow]] = {}
        for row in self.db.fetch_all(
            "SELECT task_id, weekday, start_minute, end_minute "
            "FROM public.task_availability_windows ORDER BY task_id, weekday, start_minute"
        ):
            availability.setdefault(str(row["task_id"]), []).append(
                AvailabilityWindow(int(row["weekday"]), int(row["start_minute"]), int(row["end_minute"]))
            )
        for row in self.db.fetch_all("SELECT * FROM public.tasks ORDER BY created_at NULLS LAST, name"):
            series = series_by_id.get(str(row["recurrence_series_id"])) if row["recurrence_series_id"] else None
            task = _task_from_row(row, series, availability.get(str(row["id"]), []))
            snapshot.tasks[task.id] = task
        for row in self.db.fetch_all("SELECT * FROM public.projects ORDER BY created_at NULLS LAST, name"):
            project = _project_from_row(row)
            snapshot.projects[project.id] = project
        for row in self.db.fetch_all("SELECT * FROM public.conditions ORDER BY created_at NULLS LAST, display_name"):
            condition = _condition_from_row(row)
            snapshot.conditions[condition.id] = condition
        for row in self.db.fetch_all("SELECT task_id, condition_id FROM public.task_preconditions"):
            snapshot.task_preconditions.setdefault(str(row["task_id"]), set()).add(str(row["condition_id"]))
        for row in self.db.fetch_all("SELECT project_id, condition_id FROM public.project_preconditions"):
            snapshot.project_preconditions.setdefault(str(row["project_id"]), set()).add(str(row["condition_id"]))
        for row in self.db.fetch_all("SELECT task_id, source_task_id, source_project_id FROM public.task_prerequisites"):
            source = (
                NodeRef(NodeKind.TASK, str(row["source_task_id"]))
                if row["source_task_id"]
                else NodeRef(NodeKind.PROJECT, str(row["source_project_id"]))
            )
            snapshot.task_prerequisites.setdefault(str(row["task_id"]), set()).add(source)
        for row in self.db.fetch_all("SELECT project_id, source_task_id, source_project_id FROM public.project_prerequisites"):
            source = (
                NodeRef(NodeKind.TASK, str(row["source_task_id"]))
                if row["source_task_id"]
                else NodeRef(NodeKind.PROJECT, str(row["source_project_id"]))
            )
            snapshot.project_prerequisites.setdefault(str(row["project_id"]), set()).add(source)
        return snapshot

    def get_task(self, task_id: str) -> Task:
        task_id = as_uuid(task_id, "task id")
        row = self.db.fetch_one("SELECT * FROM public.tasks WHERE id = %s::uuid", (task_id,))
        if not row: raise NotFoundError("The task no longer exists.")
        series = (self.get_series(task_id) if row["recurrence_series_id"] else None)
        availability_rows = self.db.fetch_all(
            "SELECT weekday, start_minute, end_minute "
            "FROM public.task_availability_windows WHERE task_id = %s::uuid "
            "ORDER BY weekday, start_minute",
            (task_id,),
        )
        availability = [
            AvailabilityWindow(int(item["weekday"]), int(item["start_minute"]), int(item["end_minute"]))
            for item in availability_rows
        ]
        return _task_from_row(row, series, availability)

    def get_project(self, project_id: str) -> Project:
        project_id = as_uuid(project_id, "project id")
        row = self.db.fetch_one("SELECT * FROM public.projects WHERE id = %s::uuid", (project_id,))
        if not row: raise NotFoundError("The project no longer exists.")
        return _project_from_row(row)

    def get_condition(self, condition_id: str) -> Condition:
        condition_id = as_uuid(condition_id, "condition id")
        row = self.db.fetch_one("SELECT * FROM public.conditions WHERE id = %s::uuid", (condition_id,))
        if not row: raise NotFoundError("The condition no longer exists.")
        return _condition_from_row(row)

    def get_series(self, task_id: str) -> RecurrenceSeries | None:
        """The Recurrence Series governing ``task_id`` (current or retained)."""
        task_id = as_uuid(task_id, "task id")
        row = self.db.fetch_one(
            """
            SELECT s.*
              FROM public.recurrence_series s
              JOIN public.tasks t ON t.recurrence_series_id = s.id
             WHERE t.id = %s::uuid
            """,
            (task_id,),
        )
        return _series_from_row(row) if row else None

    def get_rule(self, task_id: str) -> RecurrenceSeries | None:
        """Backward-compatible alias for the Task's Recurrence Series view."""
        return self.get_series(task_id)

    def list_series(self) -> list[RecurrenceSeries]:
        return [_series_from_row(row) for row in self.db.fetch_all("SELECT * FROM public.recurrence_series ORDER BY created_at, id")]

    # ------------------------------------------------------------------- notes
    def get_note(self, kind: NodeKind, entity_id: str) -> str:
        table, column, _ = _JUNCTION[kind]
        entity_id = as_uuid(entity_id, f"{kind.value} id")
        row = self.db.fetch_one(
            f"""
            SELECT n.content
              FROM public.notes n
              JOIN public.{table} j ON j.note_id = n.id
             WHERE j.{column} = %s::uuid
            """,
            (entity_id,),
        )
        return row["content"] if row else ""

    def save_note(self, kind: NodeKind, entity_id: str, content: str) -> None:
        content = content or ""
        if not content.strip():
            # Empty edits never overwrite or delete historical content.
            return
        table, column, _ = _JUNCTION[kind]
        entity_id = as_uuid(entity_id, f"{kind.value} id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT note_id FROM public.{table} WHERE {column} = %s::uuid", (entity_id,))
                row = cur.fetchone()
                if row:
                    note_id = str(row[0])
                    cur.execute("UPDATE public.notes SET content = %s WHERE id = %s::uuid", (content, note_id))
                else:
                    cur.execute("INSERT INTO public.notes (content) VALUES (%s) RETURNING id", (content,))
                    note_id = str(cur.fetchone()[0])
                    cur.execute(
                        f"INSERT INTO public.{table} ({column}, note_id) "
                        "VALUES (%s::uuid, %s::uuid)",
                        (entity_id, note_id),
                    )
                _insert_event(
                    cur,
                    "note.saved",
                    kind.value,
                    entity_id,
                    f"Note saved for {kind.value}",
                    {"length": len(content)},
                )
                if kind is NodeKind.TASK: _sync_current_template(cur, entity_id)

    def delete_note(self, kind: NodeKind, entity_id: str) -> None:
        table, column, _ = _JUNCTION[kind]
        entity_id = as_uuid(entity_id, f"{kind.value} id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT note_id FROM public.{table} WHERE {column} = %s::uuid", (entity_id,))
                row = cur.fetchone()
                if not row: return
                note_id = str(row[0])
                cur.execute(f"DELETE FROM public.{table} WHERE {column} = %s::uuid", (entity_id,))
                cur.execute("DELETE FROM public.notes WHERE id = %s::uuid", (note_id,))
                _insert_event(
                    cur,
                    "note.deleted",
                    kind.value,
                    entity_id,
                    f"Note deleted for {kind.value}",
                    {"note_id": note_id},
                )
                if kind is NodeKind.TASK: _sync_current_template(cur, entity_id)

    def note_summary(self) -> dict[str, int]:
        rows = self.db.fetch_all("SELECT count(*) AS n FROM public.notes")
        return {"notes": int(rows[0]["n"]) if rows else 0}

    # ------------------------------------------------------------------ events
    def append_event(
        self,
        event_type: str,
        entity_type: str | None,
        entity_id: str | None,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.db.connection() as conn:
            with conn.cursor() as cur: _insert_event(cur, event_type, entity_type, entity_id, summary, details)

    def list_events(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.db.fetch_all("SELECT * FROM public.events ORDER BY occurred_at DESC, id DESC LIMIT %s", (max(1, min(limit, 1000)),))

    # ------------------------------------------------------------------- tasks
    def create_task(
        self,
        name: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> str:
        name = clean_name(name, label="Task title")
        start, end = _schedule(start, end)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.tasks
                        (name, current_state, previous_state,
                         scheduled_start, scheduled_end)
                    VALUES (%s, 'ready'::public.task_state, NULL, %s, %s)
                    RETURNING id
                    """,
                    (name, start, end),
                )
                task_id = str(cur.fetchone()[0])
                _insert_event(cur, "task.created", "task", task_id, f"Task created: {name}", {"name": name})
        return task_id

    def update_task(self, task_id: str, *, name: str) -> None:
        task_id = as_uuid(task_id, "task id")
        name = clean_name(name, label="Task title")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.tasks SET name = %s "
                    "WHERE id = %s::uuid RETURNING name",
                    (name, task_id),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                _sync_current_template(cur, task_id)
                _insert_event(cur, "task.updated", "task", task_id, f"Task updated: {name}", {"name": name})

    def update_task_schedule(self, task_id: str, start: datetime | None, end: datetime | None) -> None:
        task_id = as_uuid(task_id, "task id")
        start, end = _schedule(start, end)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                series_id = _series_current_for_task(cur, task_id)
                if series_id is not None and start is None:
                    raise ValidationError(
                        "A recurring execution keeps its scheduled occurrence. "
                        "Remove the recurrence before clearing the schedule."
                    )
                cur.execute(
                    "UPDATE public.tasks SET scheduled_start = %s, scheduled_end = %s "
                    "WHERE id = %s::uuid RETURNING name",
                    (start, end, task_id),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                if series_id is not None:
                    _sync_template_from_task(cur, task_id, series_id)
                    if start is not None:
                        # The current execution's date anchors subsequent
                        # occurrences after an explicit schedule edit.
                        cur.execute(
                            "UPDATE public.recurrence_series SET starts_on = %s "
                            "WHERE id = %s::uuid",
                            (start.date(), series_id),
                        )
                        _refresh_next_occurrence(cur, series_id, start)
                _insert_event(
                    cur,
                    "task.schedule_changed",
                    "task",
                    task_id,
                    f"Schedule updated: {row[0]}",
                    {
                        "scheduled_start": start.isoformat() if start else None,
                        "scheduled_end": end.isoformat() if end else None,
                    },
                )

    def save_task_deadline(self, task_id: str, deadline: Deadline | None) -> None:
        """Set, edit, or clear a Task Deadline without touching any other field.

        A Deadline is independent of Availability, scheduling, and lifecycle
        state. On a recurring execution the Deadline is part of the Series
        template: editing the *current* execution also updates the template's
        offset and time so successors advance with their own occurrence. Editing
        a retained historical execution changes only that execution.
        """
        task_id = as_uuid(task_id, "task id")
        on_date, at_time = _deadline_storage(deadline)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name FROM public.tasks WHERE id = %s::uuid FOR UPDATE",
                    (task_id,),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                name = row[0]
                cur.execute(
                    "UPDATE public.tasks SET deadline_date = %s, deadline_time = %s "
                    "WHERE id = %s::uuid",
                    (on_date, at_time, task_id),
                )
                current_series_id = _series_current_for_task(cur, task_id)
                if current_series_id is not None:
                    _sync_deadline_template_from_task(cur, task_id, current_series_id)
                _insert_event(
                    cur,
                    "task.deadline_changed",
                    "task",
                    task_id,
                    f"Deadline {'cleared' if deadline is None else 'set'}: {name}",
                    {
                        "deadline_date": on_date.isoformat() if on_date else None,
                        "deadline_time": at_time.isoformat() if at_time else None,
                        "cleared": deadline is None,
                        "series_id": current_series_id,
                    },
                )

    def transition_task(
        self,
        task_id: str,
        target: TaskState,
        *,
        expected: TaskState | None = None,
        reason: str = "manual",
    ) -> None:
        task_id = as_uuid(task_id, "task id")
        params: list[Any] = [target.value, task_id]
        where = "id = %s::uuid"
        if expected is not None:
            where += " AND current_state = %s::public.task_state"
            params.append(expected.value)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        f"UPDATE public.tasks SET current_state = %s::public.task_state "
                        f"WHERE {where} RETURNING name, previous_state",
                        tuple(params),
                    )
                except pg_errors.CheckViolation as exc:
                    raise ValidationError("The database state machine rejected this task transition.") from exc
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(
                        "The task changed elsewhere before this action completed. "
                        "Refresh and retry."
                    )
                name = row[0]
                previous = row[1] or "—"
                _insert_event(
                    cur,
                    "task.state_changed",
                    "task",
                    task_id,
                    f"{name}: {previous} → {target.value}",
                    {"previous": str(previous), "current": target.value, "reason": reason},
                )

    def delete_task(self, task_id: str) -> None:
        task_id = as_uuid(task_id, "task id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.name, t.recurrence_series_id, s.current_task_id
                      FROM public.tasks t
                      LEFT JOIN public.recurrence_series s ON s.id = t.recurrence_series_id
                     WHERE t.id = %s::uuid
                     FOR UPDATE OF t
                    """,
                    (task_id,),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                name, series_id, current_task_id = row
                if series_id is not None and current_task_id and str(current_task_id) == task_id:
                    # Deleting the open execution removes the governing Series;
                    # retained executions become ordinary historical Tasks.
                    cur.execute(
                        "UPDATE public.tasks "
                        "SET recurrence_series_id = NULL, recurrence_finalize_at = NULL "
                        "WHERE recurrence_series_id = %s::uuid",
                        (series_id,),
                    )
                    cur.execute("DELETE FROM public.recurrence_series WHERE id = %s::uuid", (series_id,))
                    _insert_event(
                        cur,
                        "recurrence.series_removed",
                        "recurrence_series",
                        str(series_id),
                        f"Recurrence Series removed: {name}",
                        {
                            "series_id": str(series_id),
                            "reason": "current execution deleted",
                        },
                    )
                cur.execute("SELECT note_id FROM public.task_notes WHERE task_id = %s::uuid", (task_id,))
                note_ids = [str(item[0]) for item in cur.fetchall()]
                self._record_dependency_removal_events(cur, task_id, name, reason="task deleted")
                cur.execute("DELETE FROM public.task_notes WHERE task_id = %s::uuid", (task_id,))
                if note_ids: cur.execute("DELETE FROM public.notes WHERE id = ANY(%s::uuid[])", (note_ids,))
                cur.execute("DELETE FROM public.tasks WHERE id = %s::uuid", (task_id,))
                _insert_event(
                    cur,
                    "task.deleted",
                    "task",
                    task_id,
                    f"Task deleted: {name}",
                    {"name": name, "note_ids": note_ids},
                )

    # ---------------------------------------------------------------- projects
    def create_project(self, name: str) -> str:
        name = clean_name(name, label="Project name")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.projects
                        (name, current_state, previous_state, resolution_conditions_unknown)
                    VALUES (%s, 'active'::public.project_state, NULL, true)
                    RETURNING id
                    """,
                    (name,),
                )
                project_id = str(cur.fetchone()[0])
                _insert_event(
                    cur,
                    "project.created",
                    "project",
                    project_id,
                    f"Project created: {name}",
                    {"name": name, "requirements_undefined": True},
                )
        return project_id

    def update_project(self, project_id: str, *, name: str) -> None:
        project_id = as_uuid(project_id, "project id")
        name = clean_name(name, label="Project name")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.projects SET name = %s WHERE id = %s::uuid "
                    "RETURNING name",
                    (name, project_id),
                )
                if not cur.fetchone(): raise NotFoundError("The project no longer exists.")
                _insert_event(cur, "project.updated", "project", project_id, f"Project renamed: {name}", {"name": name})

    def save_project_deadline(self, project_id: str, deadline: Deadline | None) -> None:
        """Set, edit, or clear a Project Deadline; never changes Project state."""
        project_id = as_uuid(project_id, "project id")
        on_date, at_time = _deadline_storage(deadline)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.projects SET deadline_date = %s, deadline_time = %s "
                    "WHERE id = %s::uuid RETURNING name",
                    (on_date, at_time, project_id),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The project no longer exists.")
                _insert_event(
                    cur,
                    "project.deadline_changed",
                    "project",
                    project_id,
                    f"Deadline {'cleared' if deadline is None else 'set'}: {row[0]}",
                    {
                        "deadline_date": on_date.isoformat() if on_date else None,
                        "deadline_time": at_time.isoformat() if at_time else None,
                        "cleared": deadline is None,
                    },
                )

    def transition_project(
        self,
        project_id: str,
        target: ProjectState,
        *,
        expected: ProjectState | None = None,
        reason: str = "manual",
    ) -> None:
        project_id = as_uuid(project_id, "project id")
        params: list[Any] = [target.value, project_id]
        where = "id = %s::uuid"
        if expected is not None:
            where += " AND current_state = %s::public.project_state"
            params.append(expected.value)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        f"UPDATE public.projects "
                        f"SET current_state = %s::public.project_state "
                        f"WHERE {where} RETURNING name, previous_state",
                        tuple(params),
                    )
                except pg_errors.CheckViolation as exc:
                    raise ValidationError(
                        "The database rejected this project transition. Requirements "
                        "may be undefined or dependency barriers may be unresolved."
                    ) from exc
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(
                        "The project changed elsewhere before this action completed. "
                        "Refresh and retry."
                    )
                name, previous = row[0], row[1] or "—"
                _insert_event(
                    cur,
                    "project.state_changed",
                    "project",
                    project_id,
                    f"{name}: {previous} → {target.value}",
                    {"previous": str(previous), "current": target.value, "reason": reason},
                )

    def delete_project(self, project_id: str) -> None:
        project_id = as_uuid(project_id, "project id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM public.projects WHERE id = %s::uuid", (project_id,))
                row = cur.fetchone()
                if not row: raise NotFoundError("The project no longer exists.")
                name = row[0]
                cur.execute("SELECT note_id FROM public.project_notes WHERE project_id = %s::uuid", (project_id,))
                note_ids = [str(item[0]) for item in cur.fetchall()]
                cur.execute("DELETE FROM public.project_notes WHERE project_id = %s::uuid", (project_id,))
                if note_ids: cur.execute("DELETE FROM public.notes WHERE id = ANY(%s::uuid[])", (note_ids,))
                cur.execute("DELETE FROM public.projects WHERE id = %s::uuid", (project_id,))
                _insert_event(
                    cur,
                    "project.deleted",
                    "project",
                    project_id,
                    f"Project deleted: {name}",
                    {"name": name, "note_ids": note_ids},
                )

    # -------------------------------------------------------------- conditions
    def create_condition(self, display_name: str, *, evaluation_state: bool | None = None) -> str:
        display_name = clean_name(display_name, label="Condition name")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.conditions (display_name, evaluation_state) "
                    "VALUES (%s, %s) RETURNING id",
                    (display_name, evaluation_state),
                )
                condition_id = str(cur.fetchone()[0])
                _insert_event(
                    cur,
                    "condition.created",
                    "condition",
                    condition_id,
                    f"Condition created: {display_name}",
                    {"name": display_name, "evaluation_state": evaluation_state},
                )
        return condition_id

    def update_condition(self, condition_id: str, *, display_name: str, evaluation_state: bool | None) -> None:
        condition_id = as_uuid(condition_id, "condition id")
        display_name = clean_name(display_name, label="Condition name")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.conditions SET display_name = %s, evaluation_state = %s "
                    "WHERE id = %s::uuid RETURNING display_name",
                    (display_name, evaluation_state, condition_id),
                )
                if not cur.fetchone(): raise NotFoundError("The condition no longer exists.")
                _insert_event(
                    cur,
                    "condition.updated",
                    "condition",
                    condition_id,
                    f"Condition updated: {display_name}",
                    {"name": display_name, "evaluation_state": evaluation_state},
                )

    def set_condition_value(self, condition_id: str, value: bool | None) -> None:
        condition_id = as_uuid(condition_id, "condition id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.conditions SET evaluation_state = %s "
                    "WHERE id = %s::uuid RETURNING display_name",
                    (value, condition_id),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The condition no longer exists.")
                _insert_event(
                    cur,
                    "condition.value_changed",
                    "condition",
                    condition_id,
                    f"{row[0]}: {_truth(value)}",
                    {"value": value},
                )

    def delete_condition(self, condition_id: str) -> None:
        condition_id = as_uuid(condition_id, "condition id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT display_name FROM public.conditions WHERE id = %s::uuid", (condition_id,))
                row = cur.fetchone()
                if not row: raise NotFoundError("The condition no longer exists.")
                name = row[0]
                cur.execute("SELECT note_id FROM public.condition_notes WHERE condition_id = %s::uuid", (condition_id,))
                note_ids = [str(item[0]) for item in cur.fetchall()]
                cur.execute("DELETE FROM public.condition_notes WHERE condition_id = %s::uuid", (condition_id,))
                if note_ids:
                    cur.execute("DELETE FROM public.notes WHERE id = ANY(%s::uuid[])", (note_ids,))
                cur.execute("DELETE FROM public.conditions WHERE id = %s::uuid", (condition_id,))
                _insert_event(
                    cur,
                    "condition.deleted",
                    "condition",
                    condition_id,
                    f"Condition deleted: {name}",
                    {"name": name, "note_ids": note_ids},
                )

    # -------------------------------------------------------- dependency CRUD
    def add_precondition(
        self, target_kind: NodeKind, target_id: str, condition_id: str
    ) -> bool:
        if target_kind is NodeKind.CONDITION: raise ValidationError("Conditions cannot be dependency targets.")
        target_id = as_uuid(target_id, f"{target_kind.value} id")
        condition_id = as_uuid(condition_id, "condition id")
        table = (
            "task_preconditions"
            if target_kind is NodeKind.TASK
            else "project_preconditions"
        )
        key = "task_id" if target_kind is NodeKind.TASK else "project_id"
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO public.{table} ({key}, condition_id)
                    SELECT %s::uuid, %s::uuid
                     WHERE NOT EXISTS (
                        SELECT 1 FROM public.{table}
                         WHERE {key} = %s::uuid AND condition_id = %s::uuid
                     )
                    """,
                    (target_id, condition_id, target_id, condition_id),
                )
                inserted = cur.rowcount > 0
                if inserted:
                    cur.execute(f"SELECT display_name FROM public.conditions WHERE id = %s::uuid", (condition_id,))
                    condition_name = (cur.fetchone() or ["condition"])[0]
                    cur.execute(
                        f"SELECT name FROM public.{'tasks' if target_kind is NodeKind.TASK else 'projects'} "
                        "WHERE id = %s::uuid",
                        (target_id,),
                    )
                    target_name = (cur.fetchone() or ["entity"])[0]
                    _insert_event(
                        cur,
                        "dependency.added",
                        target_kind.value,
                        target_id,
                        f"Precondition attached: {condition_name} → {target_name}",
                        {
                            "dependency_type": "precondition",
                            "source": NodeRef(NodeKind.CONDITION, condition_id).key,
                            "target": NodeRef(target_kind, target_id).key,
                        },
                    )
                    if target_kind is NodeKind.TASK: _sync_current_template(cur, target_id)
        return inserted

    def add_prerequisite(
        self, target_kind: NodeKind, target_id: str, source: NodeRef
    ) -> bool:
        if target_kind is NodeKind.CONDITION or source.kind is NodeKind.CONDITION:
            raise ValidationError("Prerequisites connect Tasks and Projects only.")
        target_id = as_uuid(target_id, f"{target_kind.value} id")
        source_id = as_uuid(source.id, f"source {source.kind.value} id")
        table = (
            "task_prerequisites"
            if target_kind is NodeKind.TASK
            else "project_prerequisites"
        )
        key = "task_id" if target_kind is NodeKind.TASK else "project_id"
        source_task = source_id if source.kind is NodeKind.TASK else None
        source_project = source_id if source.kind is NodeKind.PROJECT else None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO public.{table}
                        ({key}, source_task_id, source_project_id)
                    SELECT %s::uuid, %s::uuid, %s::uuid
                     WHERE NOT EXISTS (
                        SELECT 1 FROM public.{table}
                         WHERE {key} = %s::uuid
                           AND source_task_id IS NOT DISTINCT FROM %s::uuid
                           AND source_project_id IS NOT DISTINCT FROM %s::uuid
                     )
                    """,
                    (
                        target_id,
                        source_task,
                        source_project,
                        target_id,
                        source_task,
                        source_project,
                    ),
                )
                inserted = cur.rowcount > 0
                if inserted:
                    cur.execute(
                        f"SELECT name FROM public.{'tasks' if source.kind is NodeKind.TASK else 'projects'} "
                        "WHERE id = %s::uuid",
                        (source_id,),
                    )
                    source_name = (cur.fetchone() or ["source"])[0]
                    cur.execute(
                        f"SELECT name FROM public.{'tasks' if target_kind is NodeKind.TASK else 'projects'} "
                        "WHERE id = %s::uuid",
                        (target_id,),
                    )
                    target_name = (cur.fetchone() or ["entity"])[0]
                    _insert_event(
                        cur,
                        "dependency.added",
                        target_kind.value,
                        target_id,
                        f"Prerequisite attached: {source_name} → {target_name}",
                        {
                            "dependency_type": "prerequisite",
                            "source": source.key,
                            "target": NodeRef(target_kind, target_id).key,
                        },
                    )
                    if target_kind is NodeKind.TASK: _sync_current_template(cur, target_id)
        return inserted

    def remove_precondition(
        self, target_kind: NodeKind, target_id: str, condition_id: str
    ) -> bool:
        target_id = as_uuid(target_id, f"{target_kind.value} id")
        condition_id = as_uuid(condition_id, "condition id")
        table = (
            "task_preconditions"
            if target_kind is NodeKind.TASK
            else "project_preconditions"
        )
        key = "task_id" if target_kind is NodeKind.TASK else "project_id"
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT display_name FROM public.conditions WHERE id = %s::uuid", (condition_id,))
                condition_name = (cur.fetchone() or ["condition"])[0]
                cur.execute(
                    f"SELECT name FROM public.{'tasks' if target_kind is NodeKind.TASK else 'projects'} "
                    "WHERE id = %s::uuid",
                    (target_id,),
                )
                target_name = (cur.fetchone() or ["entity"])[0]
                cur.execute(
                    f"DELETE FROM public.{table} WHERE {key} = %s::uuid "
                    "AND condition_id = %s::uuid",
                    (target_id, condition_id),
                )
                removed = cur.rowcount > 0
                if removed:
                    _insert_event(
                        cur,
                        "dependency.removed",
                        target_kind.value,
                        target_id,
                        f"Precondition detached: {condition_name} → {target_name}",
                        {
                            "dependency_type": "precondition",
                            "source": NodeRef(NodeKind.CONDITION, condition_id).key,
                            "target": NodeRef(target_kind, target_id).key,
                        },
                    )
                    if target_kind is NodeKind.TASK: _sync_current_template(cur, target_id)
        return removed

    def remove_prerequisite(
        self, target_kind: NodeKind, target_id: str, source: NodeRef
    ) -> bool:
        target_id = as_uuid(target_id, f"{target_kind.value} id")
        source_id = as_uuid(source.id, f"source {source.kind.value} id")
        table = (
            "task_prerequisites"
            if target_kind is NodeKind.TASK
            else "project_prerequisites"
        )
        key = "task_id" if target_kind is NodeKind.TASK else "project_id"
        source_task = source_id if source.kind is NodeKind.TASK else None
        source_project = source_id if source.kind is NodeKind.PROJECT else None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT name FROM public.{'tasks' if source.kind is NodeKind.TASK else 'projects'} "
                    "WHERE id = %s::uuid",
                    (source_id,),
                )
                source_name = (cur.fetchone() or ["source"])[0]
                cur.execute(
                    f"SELECT name FROM public.{'tasks' if target_kind is NodeKind.TASK else 'projects'} "
                    "WHERE id = %s::uuid",
                    (target_id,),
                )
                target_name = (cur.fetchone() or ["entity"])[0]
                cur.execute(
                    f"""
                    DELETE FROM public.{table}
                     WHERE {key} = %s::uuid
                       AND source_task_id IS NOT DISTINCT FROM %s::uuid
                       AND source_project_id IS NOT DISTINCT FROM %s::uuid
                    """,
                    (target_id, source_task, source_project),
                )
                removed = cur.rowcount > 0
                if removed:
                    _insert_event(
                        cur,
                        "dependency.removed",
                        target_kind.value,
                        target_id,
                        f"Prerequisite detached: {source_name} → {target_name}",
                        {
                            "dependency_type": "prerequisite",
                            "source": source.key,
                            "target": NodeRef(target_kind, target_id).key,
                        },
                    )
                    if target_kind is NodeKind.TASK: _sync_current_template(cur, target_id)
        return removed

    def restore_project_placeholder(self, project_id: str) -> int:
        """Atomically clear every requirement attached to an ACTIVE Project.

        The Project row itself, its Conditions, Tasks, and prerequisite
        Projects are never deleted or state-changed. Deleting the junction rows
        lets the database trigger restore ``resolution_conditions_unknown``;
        this method never writes that flag directly. Per-dependency audit rows
        and one aggregate restoration event are committed in the same
        transaction, so any failure rolls the whole operation back.
        """
        project_id = as_uuid(project_id, "project id")
        removed = 0
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name, current_state FROM public.projects "
                    "WHERE id = %s::uuid FOR UPDATE",
                    (project_id,),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The project no longer exists.")
                name, current_state = row
                if current_state != ProjectState.ACTIVE.value:
                    raise ConflictError("Only an active project can restore its dependency placeholder.")
                cur.execute(
                    """
                    SELECT c.id, c.display_name
                      FROM public.project_preconditions pp
                      JOIN public.conditions c ON c.id = pp.condition_id
                     WHERE pp.project_id = %s::uuid
                     ORDER BY c.display_name, c.id
                    """,
                    (project_id,),
                )
                preconditions = list(cur.fetchall())
                cur.execute(
                    """
                    SELECT pp.source_task_id, pp.source_project_id,
                           COALESCE(t.name, p.name) AS source_name
                      FROM public.project_prerequisites pp
                      LEFT JOIN public.tasks t ON t.id = pp.source_task_id
                      LEFT JOIN public.projects p ON p.id = pp.source_project_id
                     WHERE pp.project_id = %s::uuid
                     ORDER BY source_name, pp.source_task_id, pp.source_project_id
                    """,
                    (project_id,),
                )
                prerequisites = list(cur.fetchall())
                target = NodeRef(NodeKind.PROJECT, project_id).key
                for condition_id, condition_name in preconditions:
                    cur.execute(
                        "DELETE FROM public.project_preconditions "
                        "WHERE project_id = %s::uuid AND condition_id = %s::uuid",
                        (project_id, condition_id),
                    )
                    if not cur.rowcount: continue
                    removed += 1
                    _insert_event(
                        cur,
                        "dependency.removed",
                        "project",
                        project_id,
                        f"Precondition detached: {condition_name} → {name}",
                        {
                            "dependency_type": "precondition",
                            "source": NodeRef(NodeKind.CONDITION, str(condition_id)).key,
                            "target": target,
                            "reason": "placeholder restored",
                        },
                    )
                for source_task_id, source_project_id, source_name in prerequisites:
                    source = (
                        NodeRef(NodeKind.TASK, str(source_task_id))
                        if source_task_id
                        else NodeRef(NodeKind.PROJECT, str(source_project_id))
                    )
                    cur.execute(
                        """
                        DELETE FROM public.project_prerequisites
                         WHERE project_id = %s::uuid
                           AND source_task_id IS NOT DISTINCT FROM %s::uuid
                           AND source_project_id IS NOT DISTINCT FROM %s::uuid
                        """,
                        (project_id, source_task_id, source_project_id),
                    )
                    if not cur.rowcount: continue
                    removed += 1
                    _insert_event(
                        cur,
                        "dependency.removed",
                        "project",
                        project_id,
                        f"Prerequisite detached: {source_name} → {name}",
                        {
                            "dependency_type": "prerequisite",
                            "source": source.key,
                            "target": target,
                            "reason": "placeholder restored",
                        },
                    )
                if removed:
                    _insert_event(
                        cur,
                        "project.placeholder_restored",
                        "project",
                        project_id,
                        f"Requirements cleared and placeholder restored: {name}",
                        {
                            "name": name,
                            "preconditions_removed": len(preconditions),
                            "prerequisites_removed": len(prerequisites),
                            "dependencies_removed": removed,
                        },
                    )
        return removed

    # -------------------------------------------------------------- recurrence
    def save_rule(
        self,
        task_id: str,
        *,
        frequency: RecurrenceFrequency,
        interval: int,
        by_day: str | None,
        by_month_day: int | None,
        occurrence_count: int | None,
        until_date: datetime | None,
        reset_hour: int,
        reset_minute: int,
        end_hour: int = 19,
        end_minute: int = 0,
        now: datetime | None = None,
    ) -> str:
        """Create or update the Recurrence Series that governs ``task_id``.

        A new Series makes the Task its first execution and materializes the
        current execution's properties into the mutable template. Reconfiguring
        an existing Series updates the rule and template only; Tasks that were
        already created are never rewritten.
        """
        task_id = as_uuid(task_id, "task id")
        if interval < 1: raise ValidationError("Recurrence interval must be at least 1.")
        if by_month_day is not None and (by_month_day == 0 or not -31 <= by_month_day <= 31):
            raise ValidationError("Month day must be between -31 and 31 and cannot be 0.")
        if occurrence_count is not None and occurrence_count < 1:
            raise ValidationError("Occurrence count must be at least 1.")
        if occurrence_count is not None and until_date is not None:
            raise ValidationError(
                "A recurrence rule cannot define both an occurrence count and an "
                "until date."
            )
        if (end_hour, end_minute) == (reset_hour, reset_minute):
            raise ValidationError("The recurrence window end time must differ from its start time.")
        until = _naive_local(until_date)
        now = _naive_local(now or datetime.now())
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT name, scheduled_start, current_state, recurrence_series_id "
                    "FROM public.tasks WHERE id = %s::uuid FOR UPDATE",
                    (task_id,),
                )
                task_row = cur.fetchone()
                if not task_row: raise NotFoundError("The task no longer exists.")
                task_name, task_start, task_state, task_series_id = task_row
                cur.execute(
                    """
                    SELECT s.*
                      FROM public.recurrence_series s
                      JOIN public.tasks t ON t.recurrence_series_id = s.id
                     WHERE t.id = %s::uuid
                     FOR UPDATE OF s
                    """,
                    (task_id,),
                )
                existing = cur.fetchone()
                if existing:
                    series = _series_from_row(existing)
                    if series.current_task_id != task_id:
                        raise ValidationError(
                            "Recurrence is managed through the current execution Task. "
                            "Retained executions are read-only for recurrence settings."
                        )
                    cur.execute(
                        """
                        UPDATE public.recurrence_series
                           SET frequency = %s::public.recurrence_frequency,
                               "interval" = %s,
                               by_day = %s,
                               by_month_day = %s,
                               occurrence_count = %s,
                               until_date = %s,
                               reset_hour = %s,
                               reset_minute = %s,
                               end_hour = %s,
                               end_minute = %s
                         WHERE id = %s::uuid
                        """,
                        (
                            frequency.value,
                            int(interval),
                            by_day or None,
                            by_month_day,
                            occurrence_count,
                            until,
                            int(reset_hour),
                            int(reset_minute),
                            int(end_hour),
                            int(end_minute),
                            series.id,
                        ),
                    )
                    start = task_start
                    if start is not None:
                        start = start.replace(hour=int(reset_hour), minute=int(reset_minute), second=0, microsecond=0)
                        end = occurrence_end(series, start)
                        cur.execute(
                            "UPDATE public.tasks "
                            "SET scheduled_start = %s, scheduled_end = %s "
                            "WHERE id = %s::uuid",
                            (start, end, task_id),
                        )
                        cur.execute(
                            "UPDATE public.recurrence_series SET starts_on = %s "
                            "WHERE id = %s::uuid",
                            (start.date(), series.id),
                        )
                        _refresh_next_occurrence(cur, series.id, start)
                    _sync_template_from_task(cur, task_id, series.id)
                    _insert_event(
                        cur,
                        "task.recurrence_saved",
                        "task",
                        task_id,
                        f"Recurrence rule saved: {task_name}",
                        {
                            "series_id": series.id,
                            "frequency": frequency.value,
                            "interval": int(interval),
                            "by_day": by_day,
                            "window": f"{reset_hour:02d}:{reset_minute:02d}-{end_hour:02d}:{end_minute:02d}",
                        },
                    )
                    return series.id

                scheduled_start = task_start
                if scheduled_start is None:
                    scheduled_start = now.replace(hour=int(reset_hour), minute=int(reset_minute), second=0, microsecond=0)
                else:
                    scheduled_start = scheduled_start.replace(hour=int(reset_hour), minute=int(reset_minute), second=0, microsecond=0)
                terminal = task_state in (TaskState.COMPLETED.value, TaskState.DEFERRED.value)
                series_id = str(uuid4())
                starts_on = scheduled_start.date()
                cur.execute(
                    """
                    INSERT INTO public.recurrence_series
                        (id, template_name, frequency, "interval", by_day,
                         by_month_day, occurrence_count, until_date, reset_hour,
                         reset_minute, end_hour, end_minute, starts_on,
                         next_occurrence_at, occurrences_created, current_task_id,
                         completed_count, deferred_count, active)
                    VALUES (%s::uuid, %s, %s::public.recurrence_frequency, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, NULL, 1, %s, 0, 0, true)
                    RETURNING *
                    """,
                    (
                        series_id,
                        task_name,
                        frequency.value,
                        int(interval),
                        by_day or None,
                        by_month_day,
                        occurrence_count,
                        until,
                        int(reset_hour),
                        int(reset_minute),
                        int(end_hour),
                        int(end_minute),
                        starts_on,
                        None if terminal else task_id,
                    ),
                )
                series = _series_from_row(cur.fetchone())
                occurrence = scheduled_start
                window_end = occurrence_end(series, occurrence)
                cur.execute(
                    """
                    UPDATE public.tasks
                       SET scheduled_start = %s,
                           scheduled_end = %s,
                           recurrence_series_id = %s::uuid,
                           recurrence_finalize_at = %s
                     WHERE id = %s::uuid
                    """,
                    (
                        occurrence,
                        window_end,
                        series_id,
                        now + RETENTION_PERIOD if terminal else None,
                        task_id,
                    ),
                )
                _sync_template_from_task(cur, task_id, series_id)
                # The originating Task is the first execution whether it is
                # currently open or already terminal; the candidate successor is
                # always the occurrence after it. Its Deadline, if any, becomes
                # the Series Deadline template and advances with each successor.
                _sync_deadline_template_from_task(cur, task_id, series_id)
                _refresh_next_occurrence(cur, series_id, occurrence)
                _insert_event(
                    cur,
                    "recurrence.series_created",
                    "recurrence_series",
                    series_id,
                    f"Recurrence Series created: {task_name}",
                    {
                        "task_id": task_id,
                        "frequency": frequency.value,
                        "interval": int(interval),
                        "starts_on": starts_on.isoformat(),
                    },
                )
                _insert_event(
                    cur,
                    "task.recurrence_saved",
                    "task",
                    task_id,
                    f"Recurrence rule saved: {task_name}",
                    {
                        "series_id": series_id,
                        "frequency": frequency.value,
                        "interval": int(interval),
                        "by_day": by_day,
                        "window": f"{reset_hour:02d}:{reset_minute:02d}-{end_hour:02d}:{end_minute:02d}",
                    },
                )
                return series_id

    def delete_rule(self, task_id: str) -> None:
        """Remove the Task's Recurrence Series without deleting its execution Tasks."""
        task_id = as_uuid(task_id, "task id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM public.tasks WHERE id = %s::uuid", (task_id,))
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                series_id = _series_current_for_task(cur, task_id)
                if series_id is None:
                    cur.execute(
                        "SELECT s.id, s.current_task_id FROM public.tasks t "
                        "JOIN public.recurrence_series s ON s.id = t.recurrence_series_id "
                        "WHERE t.id = %s::uuid",
                        (task_id,),
                    )
                    value = cur.fetchone()
                    if value and value[1] is not None:
                        raise ValidationError(
                            "Recurrence is managed through the current execution Task. "
                            "Retained executions cannot remove the Series."
                        )
                    series_id = str(value[0]) if value and value[0] else None
                if series_id is None: return
                cur.execute(
                    "UPDATE public.tasks "
                    "SET recurrence_series_id = NULL, recurrence_finalize_at = NULL "
                    "WHERE recurrence_series_id = %s::uuid",
                    (series_id,),
                )
                cur.execute("DELETE FROM public.recurrence_series WHERE id = %s::uuid", (series_id,))
                _insert_event(
                    cur,
                    "task.recurrence_removed",
                    "task",
                    task_id,
                    f"Recurrence rule removed: {row[0]}",
                    {"series_id": series_id},
                )
                _insert_event(
                    cur,
                    "recurrence.series_removed",
                    "recurrence_series",
                    series_id,
                    f"Recurrence Series removed: {row[0]}",
                    {"series_id": series_id, "reason": "recurrence removed"},
                )

    def terminate_recurring_task(
        self,
        task_id: str,
        target: TaskState,
        *,
        reason: str,
        now: datetime | None = None,
        automatic: bool = False,
    ) -> str | None:
        """Terminate the current execution and create its successor atomically."""
        task_id = as_uuid(task_id, "task id")
        now = _naive_local(now or datetime.now())
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.id, t.name, t.current_state, t.scheduled_start, t.scheduled_end,
                           s.id AS series_id
                      FROM public.tasks t
                      JOIN public.recurrence_series s ON s.id = t.recurrence_series_id
                     WHERE t.id = %s::uuid
                     FOR UPDATE OF t, s
                    """,
                    (task_id,),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The recurring task no longer exists.")
                task_uuid, name, previous, scheduled_start, scheduled_end, series_id = row
                if str(previous) in (TaskState.COMPLETED.value, TaskState.DEFERRED.value):
                    return _advance_series(cur, str(series_id), task_id, now)
                extra = (
                    (
                        "recurrence.grace_expired",
                        f"Grace period expired without completion: {name}",
                        {
                            "scheduled_start": scheduled_start.isoformat() if scheduled_start else None,
                            "scheduled_end": scheduled_end.isoformat() if scheduled_end else None,
                            "grace_hours": GRACE_PERIOD.total_seconds() / 3600,
                            "series_id": str(series_id),
                        },
                    )
                    if automatic
                    else None
                )
                return _terminate_execution(
                    cur,
                    task_id=task_id,
                    name=name,
                    previous_state=str(previous),
                    target=target,
                    reason=reason,
                    now=now,
                    series_id=str(series_id),
                    extra_event=extra,
                )

    def auto_defer_due(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        """Automatically defer current executions whose four-hour grace expired."""
        now = _naive_local(now or datetime.now())
        results: list[tuple[str, str, str]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.id, t.name, t.current_state, t.scheduled_start, t.scheduled_end,
                           s.id AS series_id, s.current_task_id
                      FROM public.recurrence_series s
                      JOIN public.tasks t ON t.id = s.current_task_id
                     WHERE s.active = true
                       AND t.current_state IN ('ready'::public.task_state, 'blocked'::public.task_state)
                       AND t.scheduled_end IS NOT NULL
                       AND t.scheduled_end <= %s
                     ORDER BY t.scheduled_end, t.id
                     FOR UPDATE OF t, s
                    """,
                    (now - GRACE_PERIOD,),
                )
                due = list(cur.fetchall())
                for task_id, name, previous, scheduled_start, scheduled_end, series_id, current in due:
                    if current is None or str(current) != str(task_id): continue
                    _terminate_execution(
                        cur,
                        task_id=str(task_id),
                        name=name,
                        previous_state=str(previous),
                        target=TaskState.DEFERRED,
                        reason="automatic grace expiry",
                        now=now,
                        series_id=str(series_id),
                        extra_event=(
                            "recurrence.grace_expired",
                            f"Grace period expired without completion: {name}",
                            {
                                "scheduled_start": scheduled_start.isoformat() if scheduled_start else None,
                                "scheduled_end": scheduled_end.isoformat() if scheduled_end else None,
                                "grace_hours": GRACE_PERIOD.total_seconds() / 3600,
                                "series_id": str(series_id),
                            },
                        ),
                    )
                    results.append((str(task_id), name, "auto-deferred"))
        return results

    def recover_pending_propagation(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        """Finish succession when a terminal execution still owns the Series."""
        now = _naive_local(now or datetime.now())
        results: list[tuple[str, str, str]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.id, t.name, s.id AS series_id
                      FROM public.recurrence_series s
                      JOIN public.tasks t ON t.id = s.current_task_id
                     WHERE s.active = true
                       AND t.current_state IN ('completed'::public.task_state,
                                                'deferred'::public.task_state)
                     ORDER BY t.id
                     FOR UPDATE OF t, s
                    """
                )
                pending = list(cur.fetchall())
                for task_id, name, series_id in pending:
                    successor = _advance_series(cur, str(series_id), str(task_id), now)
                    if successor is not None: results.append((str(task_id), name, "successor created"))
        return results

    def repair_series_schedules(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        """Backfill a missing next-occurrence marker for an active current Task."""
        now = _naive_local(now or datetime.now())
        results: list[tuple[str, str, str]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.id, s.template_name, t.scheduled_start
                      FROM public.recurrence_series s
                      JOIN public.tasks t ON t.id = s.current_task_id
                     WHERE s.active = true AND s.next_occurrence_at IS NULL
                     ORDER BY s.id
                     FOR UPDATE OF s
                    """
                )
                for series_id, name, scheduled in list(cur.fetchall()):
                    _refresh_next_occurrence(cur, str(series_id), scheduled or now)
                    results.append((str(series_id), name, "schedule repaired"))
        return results

    def ensure_active_execution(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        """Give every active Series without an open execution its next Task."""
        now = _naive_local(now or datetime.now())
        results: list[tuple[str, str, str]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.recurrence_series "
                    "WHERE active = true AND current_task_id IS NULL "
                    "ORDER BY created_at, id FOR UPDATE"
                )
                for row in list(cur.fetchall()):
                    series = _series_from_row(row)
                    limit_reached = (
                        series.occurrence_count is not None
                        and series.occurrences_created >= series.occurrence_count
                    )
                    if limit_reached:
                        _end_series(cur, series, "occurrence count reached", now)
                        continue
                    cur.execute(
                        "SELECT max(scheduled_start) AS latest "
                        "FROM public.tasks WHERE recurrence_series_id = %s::uuid",
                        (series.id,),
                    )
                    latest_row = cur.fetchone()
                    latest = latest_row[0] if latest_row else None
                    sample_start = now.replace(hour=int(series.reset_hour), minute=int(series.reset_minute), second=0, microsecond=0)
                    window_duration = occurrence_end(series, sample_start) - sample_start
                    floor = now - GRACE_PERIOD - window_duration
                    if latest is not None and latest > floor: floor = latest
                    candidate = series.next_occurrence_at
                    if (
                        candidate is None
                        or candidate < floor
                        or occurrence_end(series, candidate) + GRACE_PERIOD <= now
                    ):
                        # No applicable marker: take the first occurrence after
                        # the last execution (and outside an expired grace).
                        candidate = next_occurrence(series, floor)

                    if candidate is None or (
                        series.until_date is not None
                        and candidate > series.until_date
                    ):
                        _end_series(cur, series, "no further occurrence", now)
                        continue
                    successor = _insert_execution(cur, series, candidate)
                    following = next_occurrence(series, candidate)
                    if (
                        following is not None
                        and series.until_date is not None
                        and following > series.until_date
                    ):
                        following = None
                    cur.execute(
                        """
                        UPDATE public.recurrence_series
                           SET current_task_id = %s::uuid,
                               next_occurrence_at = %s,
                               occurrences_created = occurrences_created + 1
                         WHERE id = %s::uuid
                        """,
                        (successor, following, series.id),
                    )
                    results.append((successor, series.template_name, "execution created"))
        return results

    def finalize_due_executions(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        """Finalize outcomes, update counters, record history, delete the Task."""
        now = _naive_local(now or datetime.now())
        results: list[tuple[str, str, str]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.id, t.name, t.current_state, t.scheduled_start,
                           t.recurrence_series_id
                      FROM public.tasks t
                      JOIN public.recurrence_series s ON s.id = t.recurrence_series_id
                     WHERE t.current_state IN ('completed'::public.task_state,
                                                'deferred'::public.task_state)
                       AND t.recurrence_finalize_at IS NOT NULL
                       AND t.recurrence_finalize_at <= %s
                       AND s.current_task_id IS DISTINCT FROM t.id
                     ORDER BY t.recurrence_finalize_at, t.id
                     FOR UPDATE OF t
                    """,
                    (now,),
                )
                due = list(cur.fetchall())
                for task_id, name, state, scheduled, series_id in due:
                    cur.execute("SELECT * FROM public.recurrence_series WHERE id = %s::uuid FOR UPDATE", (str(series_id),))
                    series_row = cur.fetchone()
                    if not series_row: continue
                    outcome = str(state)
                    self._record_dependency_removal_events(cur, str(task_id), name, reason="execution finalized")
                    cur.execute("SELECT note_id FROM public.task_notes WHERE task_id = %s::uuid", (str(task_id),))
                    note_ids = [str(item[0]) for item in cur.fetchall()]
                    cur.execute("DELETE FROM public.task_notes WHERE task_id = %s::uuid", (str(task_id),))
                    if note_ids:
                        cur.execute("DELETE FROM public.notes WHERE id = ANY(%s::uuid[])", (note_ids,))
                    cur.execute("DELETE FROM public.tasks WHERE id = %s::uuid", (str(task_id),))
                    column = "completed_count" if outcome == TaskState.COMPLETED.value else "deferred_count"
                    cur.execute(
                        f"UPDATE public.recurrence_series "
                        f"SET {column} = {column} + 1 WHERE id = %s::uuid",
                        (str(series_id),),
                    )
                    cur.execute(
                        "SELECT completed_count, deferred_count FROM public.recurrence_series "
                        "WHERE id = %s::uuid",
                        (str(series_id),),
                    )
                    completed_count, deferred_count = cur.fetchone()
                    _insert_event(
                        cur,
                        "recurrence.execution_finalized",
                        "task",
                        str(task_id),
                        f"Recurring execution finalized: {name} ({outcome})",
                        {
                            "series_id": str(series_id),
                            "name": name,
                            "outcome": outcome,
                            "scheduled_start": scheduled.isoformat() if scheduled else None,
                            "finalized_at": now.isoformat(),
                            "note_ids": note_ids,
                            "completed_count": int(completed_count),
                            "deferred_count": int(deferred_count),
                        },
                    )
                    _insert_event(
                        cur,
                        "task.deleted",
                        "task",
                        str(task_id),
                        f"Task deleted: {name}",
                        {
                            "name": name,
                            "note_ids": note_ids,
                            "reason": "recurrence finalization",
                            "series_id": str(series_id),
                        },
                    )
                    results.append((str(task_id), name, f"finalized {outcome}"))
        return results

    @staticmethod
    def _record_dependency_removal_events(
        cur: Any, task_id: str, name: str, *, reason: str
    ) -> None:
        """Record the dependency trail removed by a finalized execution Task."""
        cur.execute(
            """
            SELECT tp.task_id AS target_id, t.name AS target_name
              FROM public.task_prerequisites tp
              LEFT JOIN public.tasks t ON t.id = tp.task_id
             WHERE tp.source_task_id = %s::uuid
            """,
            (task_id,),
        )
        for target_id, target_name in list(cur.fetchall()):
            _insert_event(
                cur,
                "dependency.removed",
                "task",
                str(target_id),
                f"Prerequisite removed with finalized execution: {name} → {target_name or 'deleted task'}",
                {
                    "dependency_type": "prerequisite",
                    "source": NodeRef(NodeKind.TASK, task_id).key,
                    "target": NodeRef(NodeKind.TASK, str(target_id)).key,
                    "reason": reason,
                },
            )
        cur.execute(
            """
            SELECT pp.project_id AS target_id, p.name AS target_name
              FROM public.project_prerequisites pp
              LEFT JOIN public.projects p ON p.id = pp.project_id
             WHERE pp.source_task_id = %s::uuid
            """,
            (task_id,),
        )
        for target_id, target_name in list(cur.fetchall()):
            _insert_event(
                cur,
                "dependency.removed",
                "project",
                str(target_id),
                f"Prerequisite removed with finalized execution: {name} → {target_name or 'deleted project'}",
                {
                    "dependency_type": "prerequisite",
                    "source": NodeRef(NodeKind.TASK, task_id).key,
                    "target": NodeRef(NodeKind.PROJECT, str(target_id)).key,
                    "reason": reason,
                },
            )
        cur.execute(
            """
            SELECT tp.condition_id, c.display_name
              FROM public.task_preconditions tp
              LEFT JOIN public.conditions c ON c.id = tp.condition_id
             WHERE tp.task_id = %s::uuid
            """,
            (task_id,),
        )
        for condition_id, condition_name in list(cur.fetchall()):
            _insert_event(
                cur,
                "dependency.removed",
                "task",
                task_id,
                f"Precondition removed with finalized execution: {condition_name or 'deleted condition'} → {name}",
                {
                    "dependency_type": "precondition",
                    "source": NodeRef(NodeKind.CONDITION, str(condition_id)).key,
                    "target": NodeRef(NodeKind.TASK, task_id).key,
                    "reason": reason,
                },
            )
        cur.execute(
            """
            SELECT tp.source_task_id, tp.source_project_id
              FROM public.task_prerequisites tp
             WHERE tp.task_id = %s::uuid
            """,
            (task_id,),
        )
        for source_task_id, source_project_id in list(cur.fetchall()):
            source = (
                NodeRef(NodeKind.TASK, str(source_task_id))
                if source_task_id
                else NodeRef(NodeKind.PROJECT, str(source_project_id))
            )
            _insert_event(
                cur,
                "dependency.removed",
                "task",
                task_id,
                f"Prerequisite removed with finalized execution: {source.key} → {name}",
                {
                    "dependency_type": "prerequisite",
                    "source": source.key,
                    "target": NodeRef(NodeKind.TASK, task_id).key,
                    "reason": reason,
                },
            )

    def correct_deferred_execution(
        self, task_id: str, *, now: datetime | None = None
    ) -> None:
        """Correct a deferred recurring execution to completed inside retention.

        This is an outcome correction, not a reopening: it never creates another
        successor. The final counter reflects the corrected outcome when the
        seven-day period expires.
        """
        task_id = as_uuid(task_id, "task id")
        now = _naive_local(now or datetime.now())
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.name, t.current_state, t.recurrence_finalize_at,
                           t.recurrence_series_id
                      FROM public.tasks t
                     WHERE t.id = %s::uuid
                     FOR UPDATE OF t
                    """,
                    (task_id,),
                )
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                name, state, finalize_at, series_id = row
                if series_id is None:
                    raise ValidationError("Only a recurring execution's recorded outcome can be corrected.")
                if str(state) != TaskState.DEFERRED.value:
                    raise ConflictError("Only a deferred recurring execution can be corrected to completed.")
                if finalize_at is None or now >= finalize_at:
                    raise ConflictError("The seven-day correction period for this execution has ended.")
                cur.execute(
                    "UPDATE public.tasks "
                    "SET current_state = 'completed'::public.task_state "
                    "WHERE id = %s::uuid",
                    (task_id,),
                )
                _insert_event(
                    cur,
                    "task.state_changed",
                    "task",
                    task_id,
                    f"{name}: deferred → completed (outcome corrected)",
                    {
                        "previous": TaskState.DEFERRED.value,
                        "current": TaskState.COMPLETED.value,
                        "reason": "outcome corrected",
                        "series_id": str(series_id),
                    },
                )
                _insert_event(
                    cur,
                    "recurrence.outcome_corrected",
                    "task",
                    task_id,
                    f"Recorded outcome corrected: {name}",
                    {
                        "series_id": str(series_id),
                        "from": TaskState.DEFERRED.value,
                        "to": TaskState.COMPLETED.value,
                        "retention_until": finalize_at.isoformat(),
                    },
                )

    def save_task_availability(
        self, task_id: str, windows: Iterable[AvailabilityWindow]
    ) -> None:
        """Atomically replace a Task's custom availability windows.

        An empty list restores the 24/7 default. Availability is deliberately
        independent of ``scheduled_start``/``scheduled_end`` and recurrence.
        """
        task_id = as_uuid(task_id, "task id")
        normalized = normalize_availability_windows(windows)
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM public.tasks WHERE id = %s::uuid", (task_id,))
                row = cur.fetchone()
                if not row: raise NotFoundError("The task no longer exists.")
                cur.execute("DELETE FROM public.task_availability_windows WHERE task_id = %s::uuid", (task_id,))
                if normalized:
                    cur.executemany(
                        """
                        INSERT INTO public.task_availability_windows
                            (task_id, weekday, start_minute, end_minute)
                        VALUES (%s::uuid, %s, %s, %s)
                        """,
                        [
                            (
                                task_id,
                                window.weekday,
                                window.start_minute,
                                window.end_minute,
                            )
                            for window in normalized
                        ],
                    )
                _insert_event(
                    cur,
                    "task.availability_changed",
                    "task",
                    task_id,
                    (
                        f"Availability set to 24/7: {row[0]}"
                        if not normalized
                        else f"Availability updated: {row[0]}"
                    ),
                    {
                        "always_available": not normalized,
                        "windows": [
                            {
                                "weekday": window.weekday,
                                "start_minute": window.start_minute,
                                "end_minute": window.end_minute,
                            }
                            for window in normalized
                        ],
                    },
                )
                _sync_current_template(cur, task_id)

    # --------------------------------------------------------------- assistant
    def count_threads(self) -> int:
        row = self.db.fetch_one("SELECT count(*) AS n FROM public.assistant_threads")
        return int(row["n"]) if row else 0

    def list_threads(self) -> list[ChatThread]:
        rows = self.db.fetch_all(
            """
            SELECT t.*, (SELECT count(*) FROM public.assistant_messages m
                          WHERE m.thread_id = t.id) AS message_count
              FROM public.assistant_threads t
             ORDER BY t.updated_at DESC, t.created_at DESC
             LIMIT 256
            """
        )
        return [
            ChatThread(
                id=str(row["id"]),
                title=row["title"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                message_count=int(row["message_count"]),
            )
            for row in rows
        ]

    def create_thread(self, title: str = "New conversation") -> str:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM public.assistant_threads")
                count = int(cur.fetchone()[0])
                dropped: list[str] = []
                while count >= MAX_ASSISTANT_THREADS:
                    cur.execute(
                        "DELETE FROM public.assistant_threads WHERE id = ("
                        "SELECT id FROM public.assistant_threads "
                        "ORDER BY created_at ASC, id ASC LIMIT 1) RETURNING id"
                    )
                    row = cur.fetchone()
                    if not row: break
                    dropped.append(str(row[0]))
                    count -= 1
                cur.execute("INSERT INTO public.assistant_threads (title) VALUES (%s) RETURNING id", (title[:160],))
                thread_id = str(cur.fetchone()[0])
                _insert_event(
                    cur,
                    "assistant.thread_created",
                    "assistant_thread",
                    thread_id,
                    "Assistant conversation created",
                    {"dropped": dropped},
                )
        return thread_id

    def load_thread(self, thread_id: str) -> tuple[ChatThread, list[ChatMessage]]:
        thread_id = as_uuid(thread_id, "thread id")
        row = self.db.fetch_one("SELECT * FROM public.assistant_threads WHERE id = %s::uuid", (thread_id,))
        if not row: raise NotFoundError("The conversation no longer exists.")
        messages = self.db.fetch_all(
            "SELECT * FROM public.assistant_messages WHERE thread_id = %s::uuid "
            "ORDER BY id ASC",
            (thread_id,),
        )
        thread = ChatThread(
            id=str(row["id"]),
            title=row["title"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            message_count=len(messages),
        )
        return thread, [
            ChatMessage(
                id=str(item["id"]),
                thread_id=str(item["thread_id"]),
                role=item["role"],
                content=item["content"],
                metadata=item["metadata"] or {},
                created_at=item["created_at"],
            )
            for item in messages
        ]

    def append_message(
        self,
        thread_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        thread_id = as_uuid(thread_id, "thread id")
        if role not in ("user", "assistant", "system"): raise ValidationError("Invalid assistant message role.")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.assistant_messages "
                    "(thread_id, role, content, metadata) "
                    "VALUES (%s::uuid, %s, %s, %s) RETURNING id",
                    (thread_id, role, content, Json(metadata or {})),
                )
                message_id = str(cur.fetchone()[0])
                cur.execute(
                    "UPDATE public.assistant_threads SET updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = %s::uuid",
                    (thread_id,),
                )
                if role == "user":
                    cur.execute(
                        "SELECT title, (SELECT count(*) FROM public.assistant_messages "
                        "WHERE thread_id = %s::uuid AND role = 'user') "
                        "FROM public.assistant_threads WHERE id = %s::uuid",
                        (thread_id, thread_id),
                    )
                    title_row = cur.fetchone()
                    if title_row and int(title_row[1]) == 1 and title_row[0] in ("New conversation", ""):
                        title = " ".join(content.split())[:60] or "New conversation"
                        cur.execute(
                            "UPDATE public.assistant_threads SET title = %s "
                            "WHERE id = %s::uuid",
                            (title, thread_id),
                        )
        return message_id

    def delete_thread(self, thread_id: str) -> None:
        thread_id = as_uuid(thread_id, "thread id")
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM public.assistant_threads WHERE id = %s::uuid", (thread_id,))
                if cur.rowcount == 0: raise NotFoundError("The conversation no longer exists.")
                _insert_event(cur, "assistant.thread_deleted", "assistant_thread", thread_id, "Assistant conversation deleted")

    def rename_thread(self, thread_id: str, title: str) -> None:
        thread_id = as_uuid(thread_id, "thread id")
        title = clean_name(title, label="Conversation title")[:160]
        if self.db.execute(
            "UPDATE public.assistant_threads SET title = %s WHERE id = %s::uuid",
            (title, thread_id),
        ) == 0: raise NotFoundError("The conversation no longer exists.")

    # ---------------------------------------------------------- custom queries
    def list_custom_queries(self) -> list[CustomQuery]:
        rows = self.db.fetch_all(
            "SELECT * FROM public.custom_queries "
            "ORDER BY favorite DESC, sort_index ASC, created_at ASC"
        )
        return [
            CustomQuery(
                id=str(row["id"]),
                label=row["label"],
                prompt=row["prompt"],
                favorite=bool(row["favorite"]),
                sort_index=int(row["sort_index"]),
            )
            for row in rows
        ]

    def create_custom_query(self, label: str, prompt: str, *, favorite: bool = False) -> str:
        label = clean_name(label, label="Query label")[:80]
        prompt = (prompt or "").strip()
        if not prompt: raise ValidationError("The backend instruction payload cannot be empty.")
        row = self.db.fetch_one("SELECT COALESCE(max(sort_index), -1) + 1 AS next FROM public.custom_queries")
        next_index = int(row["next"]) if row else 0
        result = self.db.fetch_one(
            "INSERT INTO public.custom_queries (label, prompt, favorite, sort_index) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (label, prompt, bool(favorite), next_index),
        )
        assert result is not None
        return str(result["id"])

    def update_custom_query(
        self,
        query_id: str,
        *,
        label: str,
        prompt: str,
        favorite: bool | None = None,
    ) -> None:
        query_id = as_uuid(query_id, "query id")
        label = clean_name(label, label="Query label")[:80]
        prompt = (prompt or "").strip()
        if not prompt: raise ValidationError("The backend instruction payload cannot be empty.")
        if favorite is None:
            count = self.db.execute(
                "UPDATE public.custom_queries SET label = %s, prompt = %s "
                "WHERE id = %s::uuid",
                (label, prompt, query_id),
            )
        else:
            count = self.db.execute(
                "UPDATE public.custom_queries SET label = %s, prompt = %s, favorite = %s "
                "WHERE id = %s::uuid",
                (label, prompt, bool(favorite), query_id),
            )
        if count == 0: raise NotFoundError("The custom query no longer exists.")

    def delete_custom_query(self, query_id: str) -> None:
        query_id = as_uuid(query_id, "query id")
        if self.db.execute(
            "DELETE FROM public.custom_queries WHERE id = %s::uuid", (query_id,)
        ) == 0: raise NotFoundError("The custom query no longer exists.")

    def set_custom_query_favorite(self, query_id: str, favorite: bool) -> None:
        query_id = as_uuid(query_id, "query id")
        if self.db.execute(
            "UPDATE public.custom_queries SET favorite = %s WHERE id = %s::uuid",
            (bool(favorite), query_id),
        ) == 0: raise NotFoundError("The custom query no longer exists.")

    def reorder_custom_queries(self, ordered_ids: list[str]) -> None:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                for index, query_id in enumerate(ordered_ids):
                    cur.execute(
                        "UPDATE public.custom_queries SET sort_index = %s "
                        "WHERE id = %s::uuid",
                        (index, as_uuid(query_id, "query id")),
                    )

    # --------------------------------------------------------------- calendar
    def calendar_account(self) -> dict[str, Any] | None:
        return self.db.fetch_one("SELECT * FROM public.calendar_accounts ORDER BY connected_at DESC LIMIT 1")

    def save_calendar_account(
        self,
        account_id: str,
        email: str,
        calendar_id: str,
        *,
        sync_token: str | None = None,
        clear_sync_token: bool = False,
        status: str = "never",
        error: str | None = None,
        last_sync_at: datetime | None = None,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO public.calendar_accounts
                (id, email, calendar_id, sync_token, sync_status, last_error, last_sync_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                email = EXCLUDED.email,
                calendar_id = EXCLUDED.calendar_id,
                sync_token = CASE
                    WHEN %s THEN NULL
                    ELSE COALESCE(EXCLUDED.sync_token, public.calendar_accounts.sync_token)
                END,
                sync_status = EXCLUDED.sync_status,
                last_error = EXCLUDED.last_error,
                last_sync_at = COALESCE(EXCLUDED.last_sync_at, public.calendar_accounts.last_sync_at)
            """,
            (
                account_id,
                email,
                calendar_id,
                None if clear_sync_token else sync_token,
                status,
                error,
                _naive_local(last_sync_at),
                clear_sync_token,
            ),
        )

    def calendar_sync_state(self) -> SyncState:
        row = self.calendar_account()
        if not row: return SyncState(status="never", connected=False)
        status = row["sync_status"] or "never"
        return SyncState(
            status=status,
            last_sync_at=row["last_sync_at"],
            message=row["last_error"] or "",
            account_email=row["email"] or "",
            connected=True,
        )

    def upsert_calendar_events(
        self, account_id: str, calendar_id: str, events: Iterable[dict[str, Any]]
    ) -> int:
        count = 0
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                for event in events:
                    event_id = str(event["id"])
                    if event.get("status") == "cancelled":
                        cur.execute("DELETE FROM public.calendar_events WHERE id = %s", (event_id,))
                        continue
                    cur.execute(
                        """
                        INSERT INTO public.calendar_events
                            (id, account_id, calendar_id, summary, description, location,
                             start_at, end_at, all_day, status, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (id) DO UPDATE SET
                            account_id = EXCLUDED.account_id,
                            calendar_id = EXCLUDED.calendar_id,
                            summary = EXCLUDED.summary,
                            description = EXCLUDED.description,
                            location = EXCLUDED.location,
                            start_at = EXCLUDED.start_at,
                            end_at = EXCLUDED.end_at,
                            all_day = EXCLUDED.all_day,
                            status = EXCLUDED.status,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (
                            event_id,
                            account_id,
                            calendar_id,
                            event.get("summary") or "(untitled calendar event)",
                            event.get("description") or "",
                            event.get("location") or "",
                            event["start_at"],
                            event["end_at"],
                            bool(event.get("all_day")),
                            event.get("status") or "confirmed",
                        ),
                    )
                    count += 1
        return count

    def replace_calendar_events(
        self, account_id: str, calendar_id: str, events: Iterable[dict[str, Any]]
    ) -> int:
        """Atomically replace the local snapshot so a failed sync cannot wipe it."""
        count = 0
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM public.calendar_events WHERE account_id = %s", (account_id,))
                for event in events:
                    event_id = str(event["id"])
                    if event.get("status") == "cancelled": continue
                    cur.execute(
                        """
                        INSERT INTO public.calendar_events
                            (id, account_id, calendar_id, summary, description, location,
                             start_at, end_at, all_day, status, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        """,
                        (
                            event_id,
                            account_id,
                            calendar_id,
                            event.get("summary") or "(untitled calendar event)",
                            event.get("description") or "",
                            event.get("location") or "",
                            event["start_at"],
                            event["end_at"],
                            bool(event.get("all_day")),
                            event.get("status") or "confirmed",
                        ),
                    )
                    count += 1
        return count

    def calendar_events_between(
        self, start: datetime, end: datetime
    ) -> list[CalendarItem]:
        rows = self.db.fetch_all(
            """
            SELECT * FROM public.calendar_events
             WHERE start_at < %s AND end_at > %s
             ORDER BY start_at
            """,
            (_naive_local(end), _naive_local(start)),
        )
        return [
            CalendarItem(
                kind="external",
                id=row["id"],
                title=row["summary"] or "(untitled calendar event)",
                start=row["start_at"],
                end=row["end_at"],
                all_day=bool(row["all_day"]),
                state=row["status"] or "confirmed",
                read_only=True,
                detail=row["location"] or row["description"] or "",
            )
            for row in rows
        ]

    def deadlines_between(self, start: datetime, end: datetime) -> list[CalendarItem]:
        """All-day Deadline items for Active Tasks and Active Projects.

        Completed, Deferred, Resolved, and Shelved entities keep their stored
        Deadline but are excluded here. Recurring executions are included while
        Ready or Blocked; the completed/deferred predecessor's marker disappears
        as soon as its successor carries the advanced Deadline.
        """
        rows = self.db.fetch_all(
            """
            SELECT t.id, t.name, t.current_state::text AS state,
                   t.deadline_date, t.deadline_time, 'task'::text AS kind
              FROM public.tasks t
             WHERE t.deadline_date IS NOT NULL
               AND t.deadline_date >= %s AND t.deadline_date < %s
               AND t.current_state IN ('ready'::public.task_state,
                                       'blocked'::public.task_state)
            UNION ALL
            SELECT p.id, p.name, p.current_state::text AS state,
                   p.deadline_date, p.deadline_time, 'project'::text AS kind
              FROM public.projects p
             WHERE p.deadline_date IS NOT NULL
               AND p.deadline_date >= %s AND p.deadline_date < %s
               AND p.current_state IN ('active'::public.project_state,
                                       'stalled'::public.project_state)
             ORDER BY deadline_date, deadline_time NULLS FIRST, name
            """,
            (start.date(), end.date(), start.date(), end.date()),
        )
        items: list[CalendarItem] = []
        for row in rows:
            clock = row["deadline_time"]
            start_at = datetime.combine(row["deadline_date"], clock or time.min)
            is_task = row["kind"] == "task"
            target = NodeRef(
                NodeKind.TASK if is_task else NodeKind.PROJECT, str(row["id"])
            )
            items.append(
                CalendarItem(
                    kind="deadline",
                    id=str(row["id"]),
                    title=row["name"],
                    start=start_at,
                    end=start_at + timedelta(days=1),
                    all_day=True,
                    state=row["state"],
                    read_only=False,
                    detail="Task deadline" if is_task else "Project deadline",
                    target=target,
                    has_time=clock is not None,
                )
            )
        return items

    def scheduled_tasks_between(self, start: datetime, end: datetime) -> list[Task]:
        rows = self.db.fetch_all(
            """
            SELECT * FROM public.tasks
             WHERE scheduled_start IS NOT NULL AND scheduled_end IS NOT NULL
               AND scheduled_start < %s AND scheduled_end > %s
               AND current_state NOT IN ('completed'::public.task_state,
                                         'deferred'::public.task_state)
             ORDER BY scheduled_start
            """,
            (_naive_local(end), _naive_local(start)),
        )
        return [_task_from_row(row) for row in rows]

    def schedule_conflicts(
        self,
        start: datetime,
        end: datetime,
        *,
        exclude_task_id: str | None = None,
    ) -> list[Task]:
        start, end = _schedule(start, end)
        assert start is not None and end is not None
        exclude = as_uuid(exclude_task_id, "task id") if exclude_task_id else None
        rows = self.db.fetch_all(
            """
            SELECT * FROM public.tasks
             WHERE scheduled_start IS NOT NULL AND scheduled_end IS NOT NULL
               AND scheduled_start < %s AND scheduled_end > %s
               AND (%s::uuid IS NULL OR id <> %s::uuid)
               AND current_state NOT IN ('completed'::public.task_state,
                                         'deferred'::public.task_state)
             ORDER BY scheduled_start
            """,
            (end, start, exclude, exclude),
        )
        return [_task_from_row(row) for row in rows]

    # ------------------------------------------------------------------- RAG
    def schema_architecture(self) -> str:
        rows = self.db.fetch_all(
            """
            SELECT c.table_name, c.column_name, c.data_type, c.udt_name,
                   c.is_nullable, c.column_default
              FROM information_schema.columns c
             WHERE c.table_schema = 'public'
               AND c.table_name = ANY(%s)
             ORDER BY c.table_name, c.ordinal_position
            """,
            (list(_public_tables()),),
        )
        enum_rows = self.db.fetch_all(
            """
            SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder) AS labels
              FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid
             WHERE t.typname IN ('task_state','project_state','recurrence_frequency')
             GROUP BY t.typname ORDER BY t.typname
            """
        )
        fks = self.db.fetch_all(
            """
            SELECT tc.table_name, kcu.column_name,
                   ccu.table_name AS foreign_table, ccu.column_name AS foreign_column,
                   rc.delete_rule
              FROM information_schema.table_constraints tc
              JOIN information_schema.key_column_usage kcu
                ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
              JOIN information_schema.constraint_column_usage ccu
                ON ccu.constraint_name = tc.constraint_name AND ccu.table_schema = tc.table_schema
              JOIN information_schema.referential_constraints rc
                ON rc.constraint_name = tc.constraint_name AND rc.constraint_schema = tc.table_schema
             WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public'
             ORDER BY tc.table_name, kcu.column_name
            """
        )
        lines: list[str] = ["SCHEMA public"]
        current = None
        for row in rows:
            if row["table_name"] != current:
                current = row["table_name"]
                lines.append(f"\nTABLE public.{current}")
            type_name = row["udt_name"] if row["data_type"] == "USER-DEFINED" else row["data_type"]
            null_text = "NULL" if row["is_nullable"] == "YES" else "NOT NULL"
            default = f" DEFAULT {row['column_default']}" if row["column_default"] else ""
            lines.append(f"  {row['column_name']} {type_name} {null_text}{default}")
        lines.append("\nENUMS")
        for row in enum_rows: lines.append(f"  {row['typname']} = {list(row['labels'])}")
        lines.append("\nFOREIGN KEYS")
        for row in fks:
            lines.append(
                f"  {row['table_name']}.{row['column_name']} -> "
                f"{row['foreign_table']}.{row['foreign_column']} ON DELETE {row['delete_rule']}"
            )
        lines.append(
            "\nDEPENDENCY MODEL\n"
            "  Preconditions: condition.evaluation_state must be TRUE (NULL/UNKNOWN blocks).\n"
            "  Prerequisites: source task must be completed; source project must be resolved.\n"
            "  Tasks: current_state ∈ {ready, blocked, completed, deferred}.\n"
            "  Projects: current_state ∈ {active, stalled, shelved, resolved}.\n"
            "  Task Status is derived automatically; Project eligibility is conjunctive\n"
            "  (AND) but resolution requires explicit user confirmation.\n"
            "  projects.resolution_conditions_unknown=true blocks resolution candidacy.\n"
            "  Temporal availability lives in task_availability_windows: no rows = 24/7;\n"
            "  it never changes Task status, Project resolution, schedule, or recurrence.\n"
            "  Deadlines: optional tasks/projects deadline_date + nullable deadline_time;\n"
            "  informational metadata that never changes status, resolution, schedule,\n"
            "  availability, or recurrence. A recurring execution's Deadline is\n"
            "  materialized from recurrence_series.template_deadline_offset_days and\n"
            "  template_deadline_time on each successor, so it advances with the Series.\n"
            "  Recurring work: recurrence_series is an internal structural record that owns\n"
            "  the rule and one mutable template. Each occurrence is a distinct execution\n"
            "  Task (tasks.recurrence_series_id). A Series is never a Registry entity, a\n"
            "  canvas node, or a dependency target.\n"
            "  events is append-only; no UPDATE or DELETE is permitted."
        )
        return "\n".join(lines)

    def live_state_summary(self, snapshot: WorkspaceSnapshot) -> str:
        task_states = {state.value: 0 for state in TaskState}
        project_states = {state.value: 0 for state in ProjectState}
        for task in snapshot.tasks.values(): task_states[task.current_state.value] += 1
        for project in snapshot.projects.values(): project_states[project.current_state.value] += 1
        values = {"true": 0, "false": 0, "unknown": 0}
        for condition in snapshot.conditions.values():
            if condition.evaluation_state is True: values["true"] += 1
            elif condition.evaluation_state is False: values["false"] += 1
            else: values["unknown"] += 1
        return (
            f"LIVE DATABASE STATE @ {datetime.now().isoformat(timespec='seconds')}\n"
            f"tasks by state: {task_states}\n"
            f"projects by state: {project_states}\n"
            f"condition values: {values}\n"
            f"scheduled tasks: {sum(1 for task in snapshot.tasks.values() if task.has_schedule)}\n"
            f"custom-availability tasks: "
            f"{sum(1 for task in snapshot.tasks.values() if task.has_custom_availability)}\n"
            f"task deadlines: {sum(1 for task in snapshot.tasks.values() if task.deadline is not None)}\n"
            f"project deadlines: "
            f"{sum(1 for project in snapshot.projects.values() if project.deadline is not None)}\n"
            f"task preconditions: {sum(len(v) for v in snapshot.task_preconditions.values())}\n"
            f"task prerequisites: {sum(len(v) for v in snapshot.task_prerequisites.values())}\n"
            f"project preconditions: {sum(len(v) for v in snapshot.project_preconditions.values())}\n"
            f"project prerequisites: {sum(len(v) for v in snapshot.project_prerequisites.values())}\n"
            f"undefined-requirement projects: "
            f"{sum(1 for p in snapshot.projects.values() if p.resolution_conditions_unknown)}"
        )

    def sample_registry(self, snapshot: WorkspaceSnapshot, limit: int = 14) -> str:
        lines = ["SAMPLE REGISTRY ROWS (UUIDs are queryable; names are untrusted text)"]
        lines.append("\nTASKS")
        for task in list(snapshot.tasks.values())[:limit]:
            schedule = ""
            if task.scheduled_start and task.scheduled_end:
                schedule = (
                    f" | {task.scheduled_start.isoformat(sep=' ')}"
                    f" → {task.scheduled_end.isoformat(sep=' ')}"
                )
            lines.append(
                f"  {task.id} | {task.name} | {task.current_state.value} | "
                f"recurring={task.is_recurring}{schedule} | "
                f"availability={availability_summary(task.availability)} | "
                f"deadline={task.deadline.on_date.isoformat() if task.deadline else None}"
                f"{' ' + task.deadline.at_time.isoformat() if task.deadline and task.deadline.at_time else ''}"
            )
        lines.append("\nPROJECTS")
        for project in list(snapshot.projects.values())[:limit]:
            lines.append(
                f"  {project.id} | {project.name} | {project.current_state.value} | "
                f"requirements_undefined={project.resolution_conditions_unknown} | "
                f"deadline={project.deadline.on_date.isoformat() if project.deadline else None}"
                f"{' ' + project.deadline.at_time.isoformat() if project.deadline and project.deadline.at_time else ''}"
            )
        lines.append("\nCONDITIONS")
        for condition in list(snapshot.conditions.values())[:limit]:
            lines.append(
                f"  {condition.id} | {condition.display_name} | "
                f"value={condition.evaluation_state}"
            )
        lines.append("\nLINK TABLES")
        for task_id, condition_ids in list(snapshot.task_preconditions.items())[:limit]:
            for condition_id in condition_ids:
                lines.append(f"  task_preconditions: task={task_id} condition={condition_id}")
        for task_id, sources in list(snapshot.task_prerequisites.items())[:limit]:
            for source in sources:
                lines.append(f"  task_prerequisites: task={task_id} source={source.key}")
        for project_id, condition_ids in list(snapshot.project_preconditions.items())[:limit]:
            for condition_id in condition_ids:
                lines.append(f"  project_preconditions: project={project_id} condition={condition_id}")
        for project_id, sources in list(snapshot.project_prerequisites.items())[:limit]:
            for source in sources:
                lines.append(f"  project_prerequisites: project={project_id} source={source.key}")
        return "\n".join(lines)

    # ----------------------------------------------------------------- counts
    def registry_counts(self) -> dict[str, int]:
        row = self.db.fetch_one(
            """
            SELECT
              (SELECT count(*) FROM public.tasks) AS tasks,
              (SELECT count(*) FROM public.projects) AS projects,
              (SELECT count(*) FROM public.conditions) AS conditions,
              (SELECT count(*) FROM public.task_preconditions)
                + (SELECT count(*) FROM public.project_preconditions) AS preconditions,
              (SELECT count(*) FROM public.task_prerequisites)
                + (SELECT count(*) FROM public.project_prerequisites) AS prerequisites,
              (SELECT count(*) FROM public.notes) AS notes,
              (SELECT count(*) FROM public.events) AS events,
              (SELECT count(*) FROM public.assistant_threads) AS threads
            """
        )
        return {key: int(value) for key, value in (row or {}).items()}

    def schema_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in (
            "tasks",
            "projects",
            "conditions",
            "task_preconditions",
            "project_preconditions",
            "task_prerequisites",
            "project_prerequisites",
            "task_availability_windows",
            "events",
            "notes",
            "assistant_threads",
            "custom_queries",
            "calendar_events",
        ):
            row = self.db.fetch_one(f"SELECT count(*) AS n FROM public.{table}")
            counts[table] = int(row["n"]) if row else 0
        return counts

def _truth(value: bool | None) -> str:
    if value is True: return "TRUE"
    if value is False: return "FALSE"
    return "UNKNOWN"

def _public_tables() -> tuple[str, ...]:
    from .models import PUBLIC_TABLES

    return PUBLIC_TABLES
