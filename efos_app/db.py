"""PostgreSQL lifecycle, canonical schema bootstrap, and query helpers.

Startup follows the specification exactly:

1. read the connection profile;
2. open a maintenance connection to the server's ``postgres`` database;
3. check whether the target database exists;
4. create it outside a transaction when missing;
5. apply any supported row-preserving migration
   (2.0.0 → 2.1.0 → 2.2.0 → 2.3.0 → 2.4.0) when that predecessor is found;
6. reconnect to the target and execute the canonical schema byte-for-byte when
   the database is empty;
7. verify every table, index, trigger, enum, and required column;
8. abort with a detailed discrepancy report if a partial or mismatched schema
   is found. Destructive automatic recovery is never attempted.
"""
from __future__ import annotations
import logging
import re
from contextlib import contextmanager
from typing import Any, Iterator, Sequence
import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2 import pool, sql
from psycopg2.extras import RealDictCursor
from .config import AppConfig, DbProfile, SCHEMA_VERSION, resource_path
from .errors import (
    DatabaseConnectionError,
    ProvisioningRequiredError,
    ReadOnlyQueryError,
    SchemaValidationError,
)
from .models import ConnectionStatus

log = logging.getLogger(__name__)

EFOS_TABLES = frozenset(
    {
        "schema_meta",
        "conditions",
        "notes",
        "tasks",
        "recurrence_series",
        "recurrence_series_availability",
        "recurrence_series_preconditions",
        "recurrence_series_prerequisites",
        "projects",
        "task_preconditions",
        "project_preconditions",
        "task_prerequisites",
        "project_prerequisites",
        "task_notes",
        "project_notes",
        "condition_notes",
        "task_availability_windows",
        "events",
        "assistant_threads",
        "assistant_messages",
        "custom_queries",
        "calendar_accounts",
        "calendar_events",
    }
)

EFOS_ENUMS: dict[str, list[str]] = {
    "project_state": ["active", "stalled", "shelved", "resolved"],
    "task_state": ["ready", "blocked", "completed", "deferred"],
    "recurrence_frequency": ["daily", "weekly", "monthly", "yearly"],
}

EFOS_TRIGGERS = frozenset(
    {
        "auto_project_fsm_history",
        "auto_task_fsm_history",
        "refresh_note_timestamp",
        "touch_custom_query_timestamp",
        "touch_assistant_thread_timestamp",
        "touch_recurrence_series_timestamp",
        "events_immutable_update_delete",
        "validate_task_status_before_update",
        "validate_project_resolved_before_update",
        "project_preconditions_sync_flag",
        "project_prerequisites_sync_flag",
    }
)

EFOS_INDEXES = frozenset(
    {
        "idx_tasks_schedule",
        "idx_tasks_deadline",
        "idx_tasks_state",
        "idx_tasks_series",
        "idx_tasks_finalize",
        "idx_task_availability_task",
        "idx_projects_state",
        "idx_projects_deadline",
        "idx_recurrence_series_active",
        "idx_events_occurred",
        "idx_events_entity",
        "idx_assistant_messages_thread",
        "idx_assistant_threads_updated",
        "idx_custom_queries_sort",
        "idx_calendar_events_window",
        "idx_calendar_events_account",
        "project_prerequisites_project_source_uq",
        "project_prerequisites_task_source_uq",
        "task_prerequisites_project_source_uq",
        "task_prerequisites_task_source_uq",
        "recurrence_series_current_task_uq",
        "recurrence_template_prerequisites_project_source_uq",
        "recurrence_template_prerequisites_task_source_uq",
    }
)

EFOS_REQUIRED_COLUMNS: dict[str, set[str]] = {
    "tasks": {
        "id",
        "name",
        "current_state",
        "previous_state",
        "created_at",
        "scheduled_start",
        "scheduled_end",
        "recurrence_series_id",
        "recurrence_finalize_at",
        "deadline_date",
        "deadline_time",
    },
    "recurrence_series": {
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
    },
    "recurrence_series_availability": {"id", "series_id", "weekday", "start_minute", "end_minute"},
    "recurrence_series_preconditions": {"series_id", "condition_id"},
    "recurrence_series_prerequisites": {"id", "series_id", "source_task_id", "source_project_id"},
    "projects": {
        "id",
        "name",
        "current_state",
        "previous_state",
        "resolution_conditions_unknown",
        "created_at",
        "deadline_date",
        "deadline_time",
    },
    "conditions": {"id", "display_name", "evaluation_state", "created_at"},
    "task_preconditions": {"task_id", "condition_id"},
    "project_preconditions": {"project_id", "condition_id"},
    "task_prerequisites": {"task_id", "source_task_id", "source_project_id"},
    "project_prerequisites": {"project_id", "source_task_id", "source_project_id"},
    "task_availability_windows": {"id", "task_id", "weekday", "start_minute", "end_minute"},
    "notes": {"id", "content", "updated_at"},
    "events": {"id", "occurred_at", "event_type", "entity_type", "entity_id", "summary", "details"},
    "assistant_threads": {"id", "title", "created_at", "updated_at"},
    "assistant_messages": {"id", "thread_id", "role", "content", "metadata", "created_at"},
    "custom_queries": {"id", "label", "prompt", "favorite", "sort_index", "created_at", "updated_at"},
    "calendar_accounts": {"id", "calendar_id", "last_sync_at", "sync_token", "sync_status", "last_error"},
    "calendar_events": {
        "id",
        "account_id",
        "calendar_id",
        "summary",
        "description",
        "location",
        "start_at",
        "end_at",
        "all_day",
        "status",
    },
}

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Supported migration predecessors. The 2.2.0 migration retires
# task_recurrence_rules in favour of recurrence_series and its template tables;
# the 2.3.0 migration adds the optional Task/Project Deadline columns; the 2.4.0
# migration moves recurring Deadlines into the Series template and removes the
# old "no Deadline on a recurring Task" restriction.
EFOS_TABLES_V2_1 = frozenset(
    (EFOS_TABLES - {
        "recurrence_series",
        "recurrence_series_availability",
        "recurrence_series_preconditions",
        "recurrence_series_prerequisites",
    })
    | {"task_recurrence_rules"}
)
EFOS_TABLES_V2_0 = frozenset(EFOS_TABLES_V2_1 - {"task_availability_windows"})
# 2.2.0, 2.3.0, and 2.4.0 share the same tables; only columns/constraints differ.
EFOS_TABLES_V2_2 = frozenset(EFOS_TABLES)
EFOS_TABLES_V2_3 = frozenset(EFOS_TABLES)
SCHEMA_VERSION_V2_0 = "2.0.0"
SCHEMA_VERSION_V2_1 = "2.1.0"
SCHEMA_VERSION_V2_2 = "2.2.0"
SCHEMA_VERSION_V2_3 = "2.3.0"

MIGRATION_2_1_0_SQL = """
CREATE TABLE public.task_availability_windows (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    task_id uuid NOT NULL,
    weekday smallint NOT NULL,
    start_minute smallint NOT NULL,
    end_minute smallint NOT NULL,
    CONSTRAINT task_availability_windows_pkey PRIMARY KEY (id),
    CONSTRAINT task_availability_windows_unique UNIQUE (task_id, weekday, start_minute, end_minute),
    CONSTRAINT task_availability_valid_weekday CHECK (((weekday >= 0) AND (weekday <= 6))),
    CONSTRAINT task_availability_valid_start CHECK (((start_minute >= 0) AND (start_minute <= 1439))),
    CONSTRAINT task_availability_valid_end CHECK (((end_minute > 0) AND (end_minute <= 1440))),
    CONSTRAINT task_availability_valid_window CHECK ((end_minute > start_minute))
);

CREATE INDEX idx_task_availability_task ON public.task_availability_windows USING btree (task_id, weekday, start_minute);

ALTER TABLE ONLY public.task_availability_windows
    ADD CONSTRAINT task_availability_windows_task_fk
    FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;

COMMENT ON TABLE public.task_availability_windows IS 'Optional local-time windows when a Task can be performed. No rows = 24/7 default. Independent of Status, scheduled_start/scheduled_end, and recurrence.';
COMMENT ON COLUMN public.task_availability_windows.weekday IS '0 = Monday … 6 = Sunday, matching datetime.weekday().';
COMMENT ON COLUMN public.task_availability_windows.start_minute IS 'Minutes after local midnight; inclusive.';
COMMENT ON COLUMN public.task_availability_windows.end_minute IS 'Minutes after local midnight; exclusive, up to 1440 (midnight).';
"""

MIGRATION_2_2_0_SQL = """
CREATE TABLE public.recurrence_series (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    template_name character varying(255) NOT NULL,
    frequency public.recurrence_frequency NOT NULL,
    "interval" integer DEFAULT 1 NOT NULL,
    by_day character varying(50),
    by_month_day integer,
    occurrence_count integer,
    until_date timestamp without time zone,
    reset_hour smallint DEFAULT 18 NOT NULL,
    reset_minute smallint DEFAULT 0 NOT NULL,
    end_hour smallint DEFAULT 19 NOT NULL,
    end_minute smallint DEFAULT 0 NOT NULL,
    starts_on date NOT NULL,
    next_occurrence_at timestamp without time zone,
    occurrences_created integer DEFAULT 0 NOT NULL,
    current_task_id uuid,
    completed_count integer DEFAULT 0 NOT NULL,
    deferred_count integer DEFAULT 0 NOT NULL,
    active boolean DEFAULT true NOT NULL,
    template_note text,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT recurrence_series_pkey PRIMARY KEY (id),
    CONSTRAINT recurrence_series_interval_positive CHECK (("interval" > 0)),
    CONSTRAINT recurrence_series_month_day CHECK (((by_month_day IS NULL) OR ((by_month_day >= '-31'::integer) AND (by_month_day <= 31) AND (by_month_day <> 0)))),
    CONSTRAINT recurrence_series_occurrence_count CHECK (((occurrence_count IS NULL) OR (occurrence_count > 0))),
    CONSTRAINT recurrence_series_exclusive_end CHECK (((occurrence_count IS NULL) OR (until_date IS NULL))),
    CONSTRAINT recurrence_series_reset_hour CHECK (((reset_hour >= 0) AND (reset_hour <= 23))),
    CONSTRAINT recurrence_series_reset_minute CHECK (((reset_minute >= 0) AND (reset_minute <= 59))),
    CONSTRAINT recurrence_series_end_hour CHECK (((end_hour >= 0) AND (end_hour <= 23))),
    CONSTRAINT recurrence_series_end_minute CHECK (((end_minute >= 0) AND (end_minute <= 59))),
    CONSTRAINT recurrence_series_occurrences_created CHECK ((occurrences_created >= 0)),
    CONSTRAINT recurrence_series_completed_count CHECK ((completed_count >= 0)),
    CONSTRAINT recurrence_series_deferred_count CHECK ((deferred_count >= 0))
);

CREATE TABLE public.recurrence_series_availability (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    series_id uuid NOT NULL,
    weekday smallint NOT NULL,
    start_minute smallint NOT NULL,
    end_minute smallint NOT NULL,
    CONSTRAINT recurrence_series_availability_pkey PRIMARY KEY (id),
    CONSTRAINT recurrence_series_availability_unique UNIQUE (series_id, weekday, start_minute, end_minute),
    CONSTRAINT recurrence_series_availability_weekday CHECK (((weekday >= 0) AND (weekday <= 6))),
    CONSTRAINT recurrence_series_availability_start CHECK (((start_minute >= 0) AND (start_minute <= 1439))),
    CONSTRAINT recurrence_series_availability_end CHECK (((end_minute > 0) AND (end_minute <= 1440))),
    CONSTRAINT recurrence_series_availability_window CHECK ((end_minute > start_minute))
);

CREATE TABLE public.recurrence_series_preconditions (
    series_id uuid NOT NULL,
    condition_id uuid NOT NULL,
    CONSTRAINT recurrence_series_preconditions_pkey PRIMARY KEY (series_id, condition_id)
);

CREATE TABLE public.recurrence_series_prerequisites (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    series_id uuid NOT NULL,
    source_task_id uuid,
    source_project_id uuid,
    CONSTRAINT recurrence_series_prerequisites_pkey PRIMARY KEY (id),
    CONSTRAINT recurrence_series_prerequisites_exactly_one_source CHECK ((((source_task_id IS NOT NULL) AND (source_project_id IS NULL)) OR ((source_task_id IS NULL) AND (source_project_id IS NOT NULL))))
);

ALTER TABLE public.tasks ADD COLUMN recurrence_series_id uuid;
ALTER TABLE public.tasks ADD COLUMN recurrence_finalize_at timestamp without time zone;

-- Preserve a record of legacy recurrence flags that had no stored rule.
INSERT INTO public.events (event_type, entity_type, entity_id, summary, details)
SELECT 'migration.recurrence_flag_cleared', 'task', t.id,
       'Legacy is_recurring flag without a recurrence rule; retained as a one-shot Task',
       jsonb_build_object('name', t.name, 'schema_version', '2.1.0')
  FROM public.tasks t
 WHERE t.is_recurring = true
   AND NOT EXISTS (SELECT 1 FROM public.task_recurrence_rules r WHERE r.task_id = t.id);

-- Each legacy rule becomes a Series whose id reuses the Task id (distinct
-- tables, so no collision). The template is copied from the Task that owned
-- the rule; the Task becomes the first execution (current unless terminal).
INSERT INTO public.recurrence_series
    (id, template_name, frequency, "interval", by_day, by_month_day,
     occurrence_count, until_date, reset_hour, reset_minute, end_hour, end_minute,
     starts_on, next_occurrence_at, occurrences_created, current_task_id,
     completed_count, deferred_count, active, template_note, created_at, updated_at)
SELECT t.id, t.name, r.frequency, r."interval", r.by_day, r.by_month_day,
       r.occurrence_count, r.until_date, r.reset_hour, r.reset_minute,
       r.end_hour, r.end_minute,
       COALESCE(t.scheduled_start::date, r.created_at::date, CURRENT_DATE),
       NULL, 1,
       CASE WHEN t.current_state IN ('completed'::public.task_state, 'deferred'::public.task_state)
            THEN NULL ELSE t.id END,
       0, 0, true,
       (SELECT n.content
          FROM public.task_notes tn
          JOIN public.notes n ON n.id = tn.note_id
         WHERE tn.task_id = t.id),
       COALESCE(r.created_at, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP
  FROM public.task_recurrence_rules r
  JOIN public.tasks t ON t.id = r.task_id;

UPDATE public.tasks t
   SET recurrence_series_id = t.id,
       recurrence_finalize_at = CASE
           WHEN t.current_state IN ('completed'::public.task_state, 'deferred'::public.task_state)
           THEN CURRENT_TIMESTAMP + interval '7 days'
           ELSE NULL
       END
 WHERE EXISTS (SELECT 1 FROM public.task_recurrence_rules r WHERE r.task_id = t.id);

INSERT INTO public.recurrence_series_availability (series_id, weekday, start_minute, end_minute)
SELECT a.task_id, a.weekday, a.start_minute, a.end_minute
  FROM public.task_availability_windows a
  JOIN public.task_recurrence_rules r ON r.task_id = a.task_id;

INSERT INTO public.recurrence_series_preconditions (series_id, condition_id)
SELECT tp.task_id, tp.condition_id
  FROM public.task_preconditions tp
  JOIN public.task_recurrence_rules r ON r.task_id = tp.task_id;

INSERT INTO public.recurrence_series_prerequisites (series_id, source_task_id, source_project_id)
SELECT tp.task_id, tp.source_task_id, tp.source_project_id
  FROM public.task_prerequisites tp
  JOIN public.task_recurrence_rules r ON r.task_id = tp.task_id;

DROP TABLE public.task_recurrence_rules;
ALTER TABLE public.tasks DROP COLUMN is_recurring;

ALTER TABLE public.tasks DROP CONSTRAINT valid_task_transition;
ALTER TABLE public.tasks ADD CONSTRAINT valid_task_transition CHECK ((((previous_state IS NULL) AND (current_state = ANY (ARRAY['ready'::public.task_state, 'blocked'::public.task_state]))) OR ((previous_state = 'ready'::public.task_state) AND (current_state = 'blocked'::public.task_state)) OR ((previous_state = 'ready'::public.task_state) AND (current_state = 'completed'::public.task_state)) OR ((previous_state = 'ready'::public.task_state) AND (current_state = 'deferred'::public.task_state)) OR ((previous_state = 'blocked'::public.task_state) AND (current_state = 'ready'::public.task_state)) OR ((previous_state = 'blocked'::public.task_state) AND (current_state = 'deferred'::public.task_state)) OR ((previous_state = 'completed'::public.task_state) AND (current_state = 'ready'::public.task_state)) OR ((previous_state = 'completed'::public.task_state) AND (current_state = 'blocked'::public.task_state)) OR ((previous_state = 'deferred'::public.task_state) AND (current_state = 'ready'::public.task_state)) OR ((previous_state = 'deferred'::public.task_state) AND (current_state = 'blocked'::public.task_state)) OR ((previous_state = 'deferred'::public.task_state) AND (current_state = 'completed'::public.task_state))));

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_recurrence_series_fk
    FOREIGN KEY (recurrence_series_id) REFERENCES public.recurrence_series(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.recurrence_series
    ADD CONSTRAINT recurrence_series_current_task_fk
    FOREIGN KEY (current_task_id) REFERENCES public.tasks(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.recurrence_series_availability
    ADD CONSTRAINT recurrence_series_availability_series_fk
    FOREIGN KEY (series_id) REFERENCES public.recurrence_series(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.recurrence_series_preconditions
    ADD CONSTRAINT recurrence_series_preconditions_series_fk
    FOREIGN KEY (series_id) REFERENCES public.recurrence_series(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.recurrence_series_preconditions
    ADD CONSTRAINT recurrence_series_preconditions_condition_fk
    FOREIGN KEY (condition_id) REFERENCES public.conditions(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.recurrence_series_prerequisites
    ADD CONSTRAINT recurrence_series_prerequisites_series_fk
    FOREIGN KEY (series_id) REFERENCES public.recurrence_series(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.recurrence_series_prerequisites
    ADD CONSTRAINT recurrence_series_prerequisites_source_task_fk
    FOREIGN KEY (source_task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.recurrence_series_prerequisites
    ADD CONSTRAINT recurrence_series_prerequisites_source_project_fk
    FOREIGN KEY (source_project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

CREATE INDEX idx_tasks_series ON public.tasks USING btree (recurrence_series_id) WHERE (recurrence_series_id IS NOT NULL);
CREATE INDEX idx_tasks_finalize ON public.tasks USING btree (recurrence_finalize_at) WHERE (recurrence_finalize_at IS NOT NULL);
CREATE INDEX idx_recurrence_series_active ON public.recurrence_series USING btree (active);
CREATE UNIQUE INDEX recurrence_series_current_task_uq ON public.recurrence_series USING btree (current_task_id) WHERE (current_task_id IS NOT NULL);
CREATE UNIQUE INDEX recurrence_template_prerequisites_project_source_uq ON public.recurrence_series_prerequisites USING btree (series_id, source_project_id) WHERE (source_project_id IS NOT NULL);
CREATE UNIQUE INDEX recurrence_template_prerequisites_task_source_uq ON public.recurrence_series_prerequisites USING btree (series_id, source_task_id) WHERE (source_task_id IS NOT NULL);

CREATE TRIGGER touch_recurrence_series_timestamp BEFORE UPDATE ON public.recurrence_series FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();

COMMENT ON TABLE public.recurrence_series IS 'Internal structural Recurrence Series: recurrence rule, single mutable Task template, current execution reference, and finalization counters. Never a Registry entity, canvas node, or dependency target.';
COMMENT ON COLUMN public.recurrence_series.current_task_id IS 'The single open execution Task. Updated transactionally when a successor is created.';
COMMENT ON COLUMN public.recurrence_series.next_occurrence_at IS 'Candidate occurrence for the next execution; advanced past missed occurrences when succession occurs.';
COMMENT ON COLUMN public.recurrence_series.completed_count IS 'Finalized completed executions only; updated after the seven-day correction period.';
COMMENT ON COLUMN public.recurrence_series.deferred_count IS 'Finalized deferred executions only; updated after the seven-day correction period.';
COMMENT ON COLUMN public.tasks.recurrence_series_id IS 'Execution Task → owning Recurrence Series. NULL for one-shot Tasks.';
COMMENT ON COLUMN public.tasks.recurrence_finalize_at IS 'End of the seven-day correction period for a completed/deferred recurring execution.';
COMMENT ON TABLE public.recurrence_series_availability IS 'Template availability windows applied to each new recurring execution Task.';
COMMENT ON TABLE public.recurrence_series_preconditions IS 'Template preconditions materialized onto each new recurring execution Task.';
COMMENT ON TABLE public.recurrence_series_prerequisites IS 'Template prerequisites materialized onto each new recurring execution Task.';
"""

MIGRATION_2_3_0_SQL = """
ALTER TABLE public.tasks ADD COLUMN deadline_date date;
ALTER TABLE public.tasks ADD COLUMN deadline_time time without time zone;
ALTER TABLE public.projects ADD COLUMN deadline_date date;
ALTER TABLE public.projects ADD COLUMN deadline_time time without time zone;

ALTER TABLE public.tasks ADD CONSTRAINT valid_task_deadline
    CHECK (((deadline_date IS NOT NULL) OR (deadline_time IS NULL)));
ALTER TABLE public.tasks ADD CONSTRAINT tasks_deadline_not_recurring
    CHECK (((deadline_date IS NULL) OR (recurrence_series_id IS NULL)));
ALTER TABLE public.projects ADD CONSTRAINT valid_project_deadline
    CHECK (((deadline_date IS NOT NULL) OR (deadline_time IS NULL)));

CREATE INDEX idx_tasks_deadline ON public.tasks USING btree (deadline_date)
    WHERE (deadline_date IS NOT NULL);
CREATE INDEX idx_projects_deadline ON public.projects USING btree (deadline_date)
    WHERE (deadline_date IS NOT NULL);

COMMENT ON COLUMN public.tasks.deadline_date IS 'Optional declared completion target date for a non-recurring Task. Informational only: it never changes Status, scheduling, availability, or recurrence. NULL on recurring executions.';
COMMENT ON COLUMN public.tasks.deadline_time IS 'Optional local wall-clock time for the Task Deadline. NULL preserves a date-only Deadline.';
COMMENT ON COLUMN public.projects.deadline_date IS 'Optional declared resolution target date for a Project. Informational only: it never resolves, shelves, or otherwise transitions the Project.';
COMMENT ON COLUMN public.projects.deadline_time IS 'Optional local wall-clock time for the Project Deadline. NULL preserves a date-only Deadline.';
"""

MIGRATION_2_4_0_SQL = """
ALTER TABLE public.recurrence_series ADD COLUMN template_deadline_offset_days integer;
ALTER TABLE public.recurrence_series ADD COLUMN template_deadline_time time without time zone;

ALTER TABLE public.recurrence_series ADD CONSTRAINT recurrence_series_deadline_time
    CHECK (((template_deadline_time IS NULL) OR (template_deadline_offset_days IS NOT NULL)));

-- The 2.3.0 migration forbade Deadlines on recurring Tasks. Recurring Deadlines
-- are now part of the Series template, so the restriction is retired.
ALTER TABLE public.tasks DROP CONSTRAINT IF EXISTS tasks_deadline_not_recurring;

-- Defensive backfill: carry any Deadline already present on the current
-- execution into the Series template. Under 2.3.0 this is normally empty
-- because the dropped constraint prohibited it, but a manually-adjusted
-- database still upgrades cleanly.
UPDATE public.recurrence_series s
   SET template_deadline_offset_days = (t.deadline_date - t.scheduled_start::date),
       template_deadline_time = t.deadline_time
  FROM public.tasks t
 WHERE s.current_task_id = t.id
   AND t.deadline_date IS NOT NULL
   AND t.scheduled_start IS NOT NULL;

COMMENT ON COLUMN public.tasks.deadline_date IS 'Optional declared completion target date. Informational only: it never changes Status, scheduling, availability, or recurrence. On a recurring execution this absolute date is materialized from the Series Deadline template.';
COMMENT ON COLUMN public.recurrence_series.template_deadline_offset_days IS 'Deadline template offset in calendar days from each execution occurrence date. NULL means the Series has no Deadline.';
COMMENT ON COLUMN public.recurrence_series.template_deadline_time IS 'Optional local wall-clock Deadline time applied to each generated execution. NULL preserves a date-only Deadline.';
"""

def migrate_schema(cur: Any, existing_tables: set[str]) -> bool:
    """Apply any supported migration in the caller's transaction.

    The chain is 2.0.0 → 2.1.0 (temporal availability) → 2.2.0 (Recurrence
    Series) → 2.3.0 (Task/Project Deadlines) → 2.4.0 (recurring Deadlines in
    the Series template). Existing rows, notes, dependencies, deadlines, and the
    append-only event ledger are preserved. Returns True when at least one
    migration ran.
    """
    existing = set(existing_tables)
    cur.execute("SELECT value FROM public.schema_meta WHERE key = 'schema_version'")
    row = cur.fetchone()
    version = row[0] if row else None
    if version is None:
        if existing == set(EFOS_TABLES_V2_0): version = SCHEMA_VERSION_V2_0
        elif existing == set(EFOS_TABLES_V2_1): version = SCHEMA_VERSION_V2_1
        elif existing == set(EFOS_TABLES_V2_2): version = SCHEMA_VERSION_V2_2
        elif existing == set(EFOS_TABLES): return False
        else: return False
    applied = False
    if version == SCHEMA_VERSION_V2_0 and existing == set(EFOS_TABLES_V2_0):
        cur.execute(MIGRATION_2_1_0_SQL)
        cur.execute(
            "UPDATE public.schema_meta SET value = %s WHERE key = 'schema_version'",
            (SCHEMA_VERSION_V2_1,),
        )
        existing = set(EFOS_TABLES_V2_1)
        version = SCHEMA_VERSION_V2_1
        applied = True
    if version == SCHEMA_VERSION_V2_1 and existing == set(EFOS_TABLES_V2_1):
        cur.execute(MIGRATION_2_2_0_SQL)
        cur.execute(
            "UPDATE public.schema_meta SET value = %s WHERE key = 'schema_version'",
            (SCHEMA_VERSION_V2_2,),
        )
        existing = set(EFOS_TABLES_V2_2)
        version = SCHEMA_VERSION_V2_2
        applied = True
    if version == SCHEMA_VERSION_V2_2 and existing == set(EFOS_TABLES_V2_2):
        cur.execute(MIGRATION_2_3_0_SQL)
        cur.execute(
            "UPDATE public.schema_meta SET value = %s WHERE key = 'schema_version'",
            (SCHEMA_VERSION_V2_3,),
        )
        existing = set(EFOS_TABLES_V2_3)
        version = SCHEMA_VERSION_V2_3
        applied = True
    if version == SCHEMA_VERSION_V2_3 and existing == set(EFOS_TABLES_V2_3):
        cur.execute(MIGRATION_2_4_0_SQL)
        cur.execute(
            "UPDATE public.schema_meta SET value = %s WHERE key = 'schema_version'",
            (SCHEMA_VERSION,),
        )
        applied = True
    return applied

_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|call|do|"
    r"copy|merge|vacuum|analyze|refresh|reindex|cluster|comment|security|"
    r"set|reset|lock|listen|notify|unlisten|discard|prepare|execute|deallocate|"
    r"dblink|lo_import|lo_export|pg_read_file|pg_sleep)\b",
    re.IGNORECASE,
)
_ALLOWED_START = re.compile(r"^\s*(select|with)\b", re.IGNORECASE | re.DOTALL)
_LIMIT_RE = re.compile(r"\blimit\s+\d+\s*$", re.IGNORECASE)

def quote_identifier(name: str) -> str:
    if _IDENTIFIER.match(name): return name
    return '"' + name.replace('"', '""') + '"'

def _clean_db_error(exc: BaseException) -> str:
    text = str(exc).strip().replace("\n", " ")
    text = re.sub(r"password\s*=\s*\S+", "password=***", text, flags=re.IGNORECASE)
    text = re.sub(r"(postgres(?:ql)?://)[^\s]+", r"\1***", text)
    return text[:420]

def schema_sql_text() -> str:
    path = resource_path("efos_app/sql/schema.sql")
    if not path.is_file(): raise SchemaValidationError(f"Bundled schema was not found at {path}.")
    text = path.read_text(encoding="utf-8")
    # psql meta-commands are not SQL; the canonical file is pure SQL, but strip
    # defensively so a stray backslash line cannot break psycopg2.
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("\\")]
    return "\n".join(lines)


def connect_target(profile: DbProfile, timeout: int = 5) -> Any:
    try: return psycopg2.connect(profile.dsn(timeout=timeout))
    except psycopg2.Error as exc:
        raise DatabaseConnectionError(f"PostgreSQL at {profile.display} is unreachable: {_clean_db_error(exc)}") from exc


def test_connection(profile: DbProfile) -> tuple[bool, str]:
    try:
        conn = psycopg2.connect(profile.dsn(timeout=5))
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user, current_database()")
                user, database = cur.fetchone()
        finally: conn.close()
        return True, f"Connected as {user} to {database}."
    except psycopg2.Error as exc: return False, _clean_db_error(exc)

def provision_database(admin: DbProfile, target: DbProfile) -> None:
    """First-launch setup used by the guided onboarding wizard."""
    ensure_database(None, admin_profile=admin, target_profile=target)

def _migrate_existing_schema(profile: DbProfile, target: DbProfile) -> bool:
    """Run the supported row-preserving migration chain on an existing database."""
    conn = psycopg2.connect(profile.dsn(database=target.database))
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('efos_schema_bootstrap'))")
            cur.execute(
                """
                SELECT table_name
                  FROM information_schema.tables
                 WHERE table_schema = 'public'
                   AND table_name = ANY(%s)
                """,
                (sorted(EFOS_TABLES | {"task_recurrence_rules"}),),
            )
            existing = {row[0] for row in cur.fetchall()}
            migrated = migrate_schema(cur, existing)
        conn.commit()
        return migrated
    except Exception:
        try: conn.rollback()
        except psycopg2.Error: pass
        raise
    finally: conn.close()


def _verify_target(target: DbProfile) -> None:
    conn = psycopg2.connect(target.dsn())
    try:
        with conn.cursor() as cur: verify_schema(cur)
    finally: conn.close()

def ensure_database(
    config: AppConfig | None = None,
    *,
    admin_profile: DbProfile | None = None,
    target_profile: DbProfile | None = None,
) -> None:
    """Create, initialize, and verify the target database.

    Raises ProvisioningRequiredError when the admin role lacks CREATEDB and the
    target database does not exist. Raises SchemaValidationError when the target
    exists but its schema is partial or mismatched.
    """
    admin = admin_profile or (config.admin_profile if config else None)
    target = target_profile or (config.profile if config else None)
    if admin is None or target is None: raise DatabaseConnectionError("A database connection profile is required.")

    # Daily app-mode fast path: an initialized database is verified with the
    # low-privilege application role. Administrative credentials are only needed
    # for first-launch provisioning, schema creation, or privilege grants.
    empty_confirmed = False
    try: probe = psycopg2.connect(target.dsn())
    except pg_errors.InvalidCatalogName: probe = None
    except psycopg2.Error: probe = None
    if probe is not None:
        try:
            with probe.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name
                      FROM information_schema.tables
                     WHERE table_schema = 'public'
                       AND table_name = ANY(%s)
                    """,
                    (sorted(EFOS_TABLES | {"task_recurrence_rules"}),),
                )
                existing = {row[0] for row in cur.fetchall()}
                version: str | None = None
                if existing:
                    try:
                        cur.execute(
                            "SELECT value FROM public.schema_meta "
                            "WHERE key = 'schema_version'"
                        )
                        meta = cur.fetchone()
                        version = meta[0] if meta else None
                    except psycopg2.Error:
                        # A missing/opaque schema_meta must fall through to the
                        # discrepancy report, never an automatic migration.
                        probe.rollback()
                        version = None
            if existing == EFOS_TABLES and version == SCHEMA_VERSION:
                with probe.cursor() as cur: verify_schema(cur)
                probe.close()
                return
            migratable = (
                # 2.0.0 and 2.1.0 table sets are unambiguous, so a missing
                # schema_meta row still migrates; 2.2.0, 2.3.0, and 2.4.0 share
                # an identical table set, so those upgrades require an explicit
                # predecessor marker.
                (existing == EFOS_TABLES_V2_0 and version in (None, SCHEMA_VERSION_V2_0))
                or (existing == EFOS_TABLES_V2_1 and version in (None, SCHEMA_VERSION_V2_1))
                or (existing == EFOS_TABLES_V2_2 and version == SCHEMA_VERSION_V2_2)
                or (existing == EFOS_TABLES_V2_3 and version == SCHEMA_VERSION_V2_3)
            )
            if migratable:
                # A row-preserving upgrade is safe. Try the
                # runtime role first; fall back to the administrative role when
                # the runtime role is intentionally low-privilege.
                probe.close()
                profiles = [target]
                if (admin.user, admin.host, admin.port) != (target.user, target.host, target.port):
                    profiles.append(admin)
                last_error: str = ""
                migrated = False
                migration_profile: DbProfile | None = None
                for profile in profiles:
                    try:
                        migrated = _migrate_existing_schema(profile, target)
                        if migrated: migration_profile = profile
                        break
                    except pg_errors.InsufficientPrivilege as exc:
                        last_error = _clean_db_error(exc)
                        continue
                    except psycopg2.Error as exc:
                        last_error = _clean_db_error(exc)
                        break
                if not migrated:
                    raise SchemaValidationError(
                        "The target database uses an older EFOS schema and must be "
                        f"migrated to {SCHEMA_VERSION} before startup. The row-preserving "
                        "migration keeps Tasks, Projects, notes, dependencies, "
                        "recurrence configuration, deadlines, and the event ledger. "
                        "Provide administrative credentials or apply the migration "
                        "manually, then relaunch.",
                        [
                            f"Schema version: {version or 'older'} "
                            f"(expected {SCHEMA_VERSION})",
                            f"Migration error: {last_error or 'not permitted'}",
                        ],
                    )
                _verify_target(target)
                if (
                    migration_profile is not None
                    and migration_profile.user != target.user
                ):
                    _grant_application_role(migration_profile, target, created=False)
                return
            if existing:
                missing = sorted(EFOS_TABLES - existing)
                probe.close()
                raise SchemaValidationError(
                    "The target database contains a partial EFOS schema. Startup was "
                    "aborted and the database was not modified. Restore a clean "
                    "database or remove the partial EFOS objects, then relaunch.",
                    [f"Missing table: public.{name}" for name in missing],
                )
            probe.close()
            empty_confirmed = True
        except SchemaValidationError:
            probe.close()
            raise
        except psycopg2.Error:
            try: probe.close()
            except psycopg2.Error: pass

    # 1-2. Maintenance connection to the server default database.
    try: maintenance = psycopg2.connect(admin.maintenance_dsn())
    except psycopg2.Error as exc:
        if empty_confirmed:
            raise ProvisioningRequiredError(
                "The target database exists but contains no EFOS schema. "
                "Administrative credentials are required to initialize it; provide "
                "them in the database setup wizard."
            ) from exc
        raise DatabaseConnectionError(
            "PostgreSQL maintenance connection to "
            f"{admin.host}:{admin.port}/postgres failed: {_clean_db_error(exc)}"
        ) from exc
    maintenance.autocommit = True
    created = False
    try:
        with maintenance.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target.database,))
            exists = cur.fetchone() is not None
            if not exists:
                try: cur.execute(f"CREATE DATABASE {quote_identifier(target.database)}")
                except pg_errors.InsufficientPrivilege as exc:
                    raise ProvisioningRequiredError(
                        "The configured PostgreSQL role does not have CREATEDB "
                        "privilege. Complete the database setup wizard with an "
                        "administrative role, then save a low-privilege application "
                        "role for daily use."
                    ) from exc
                created = True
    finally: maintenance.close()

    # 5. Reconnect to the target and inspect/initialize the schema.
    try: conn = psycopg2.connect(admin.dsn(database=target.database))
    except pg_errors.InvalidCatalogName as exc:
        raise DatabaseConnectionError(f"The target database {target.database!r} could not be opened.") from exc
    except psycopg2.Error as exc:
        raise DatabaseConnectionError(f"PostgreSQL at {target.display} refused the connection: {_clean_db_error(exc)}") from exc

    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('efos_schema_bootstrap'))")
            cur.execute(
                """
                SELECT table_name
                  FROM information_schema.tables
                 WHERE table_schema = 'public'
                   AND table_name = ANY(%s)
                """,
                (sorted(EFOS_TABLES | {"task_recurrence_rules"}),),
            )
            existing = {row[0] for row in cur.fetchall()}
            if not existing:
                ddl = schema_sql_text()
                cur.execute(ddl)
                log.info("Initialized EFOS schema in %s", target.display)
            else:
                migrated = migrate_schema(cur, existing)
                if not migrated and existing != EFOS_TABLES:
                    missing = sorted(EFOS_TABLES - existing)
                    raise SchemaValidationError(
                        "The target database contains a partial EFOS schema. Startup was "
                        "aborted and the database was not modified. Restore a clean "
                        "database or remove the partial EFOS objects, then relaunch.",
                        [f"Missing table: public.{name}" for name in missing],
                    )
                if migrated:
                    log.info("Migrated EFOS schema in %s to %s", target.display, SCHEMA_VERSION)
            verify_schema(cur)
        conn.commit()
    except SchemaValidationError:
        conn.rollback()
        raise
    except psycopg2.Error as exc:
        conn.rollback()
        raise DatabaseConnectionError(f"Schema initialization failed at {target.display}: {_clean_db_error(exc)}") from exc
    finally: conn.close()

    # 10.3 Mode B: grant only routine DML to the low-privilege application role.
    if target.user != admin.user: _grant_application_role(admin, target, created=created)

def _grant_application_role(admin: DbProfile, target: DbProfile, *, created: bool) -> None:
    try: conn = psycopg2.connect(admin.dsn(database=target.database))
    except psycopg2.Error as exc: raise DatabaseConnectionError(_clean_db_error(exc)) from exc
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (target.user,))
            if cur.fetchone() is None:
                if not target.password:
                    raise ProvisioningRequiredError(
                        f"The application role {target.user!r} does not exist and no "
                        "password was supplied to create it."
                    )
                cur.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(target.user), sql.Literal(target.password)
                    )
                )
            elif target.password:
                # The wizard owns the application role password; align it so the
                # saved runtime credentials are usable immediately.
                cur.execute(
                    sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                        sql.Identifier(target.user), sql.Literal(target.password)
                    )
                )
            role = quote_identifier(target.user)
            cur.execute(f"GRANT CONNECT ON DATABASE {quote_identifier(target.database)} TO {role}")
            cur.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
            cur.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
            cur.execute(
                f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}"
            )
            cur.execute(
                f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                f"GRANT USAGE, SELECT ON SEQUENCES TO {role}"
            )
    except ProvisioningRequiredError: raise
    except psycopg2.Error as exc:
        raise DatabaseConnectionError(
            "Could not grant routine privileges to the application role: "
            f"{_clean_db_error(exc)}"
        ) from exc
    finally: conn.close()

def verify_schema(cur: Any) -> None:
    discrepancies: list[str] = []
    cur.execute(
        """
        SELECT table_name
          FROM information_schema.tables
         WHERE table_schema = 'public'
           AND table_name = ANY(%s)
        """,
        (sorted(EFOS_TABLES),),
    )
    found = {row[0] for row in cur.fetchall()}
    for table in sorted(EFOS_TABLES - found): discrepancies.append(f"Missing table: public.{table}")

    if not discrepancies:
        cur.execute(
            """
            SELECT typname, array_agg(enumlabel ORDER BY enumsortorder) AS labels
              FROM pg_type t
              JOIN pg_enum e ON e.enumtypid = t.oid
             WHERE typname = ANY(%s)
             GROUP BY typname
            """,
            (sorted(EFOS_ENUMS),),
        )
        enums = {row[0]: list(row[1]) for row in cur.fetchall()}
        for name, labels in EFOS_ENUMS.items():
            if enums.get(name) != labels: discrepancies.append(f"Enum public.{name} is {enums.get(name)!r}; expected {labels!r}")

        cur.execute(
            """
            SELECT c.table_name, c.column_name
              FROM information_schema.columns c
             WHERE c.table_schema = 'public'
               AND c.table_name = ANY(%s)
            """,
            (sorted(EFOS_REQUIRED_COLUMNS),),
        )
        columns: dict[str, set[str]] = {}
        for table, column in cur.fetchall(): columns.setdefault(table, set()).add(column)
        for table, required in EFOS_REQUIRED_COLUMNS.items():
            if table not in found: continue
            missing = sorted(required - columns.get(table, set()))
            for column in missing: discrepancies.append(f"Missing column: public.{table}.{column}")

        cur.execute("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
        triggers = {row[0] for row in cur.fetchall()}
        for trigger in sorted(EFOS_TRIGGERS - triggers): discrepancies.append(f"Missing trigger: {trigger}")

        cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        indexes = {row[0] for row in cur.fetchall()}
        for index in sorted(EFOS_INDEXES - indexes): discrepancies.append(f"Missing index: {index}")

        try:
            cur.execute("SELECT value FROM public.schema_meta WHERE key = 'schema_version'")
            row = cur.fetchone()
            if not row or row[0] != SCHEMA_VERSION:
                discrepancies.append(
                    "Schema version mismatch: "
                    f"{row[0] if row else 'missing'} (expected {SCHEMA_VERSION})"
                )
        except psycopg2.Error:
            cur.connection.rollback()
            discrepancies.append("public.schema_meta is unreadable")

    if discrepancies:
        raise SchemaValidationError(
            "The target database exists but its EFOS schema is corrupted, partial, "
            "or mismatched. Startup was aborted and no destructive recovery was "
            "attempted. The validation report is below.",
            discrepancies,
        )

class Database:
    """Thread-safe pool with explicit startup validation."""

    def __init__(
        self,
        config: AppConfig,
        *,
        profile: DbProfile | None = None,
        minconn: int = 1,
        maxconn: int = 8,
    ):
        self.config = config
        self.profile = profile or config.profile
        self._pool: pool.ThreadedConnectionPool | None = None
        self._minconn = minconn
        self._maxconn = maxconn
        self._bootstrapped = False

    @property
    def display(self) -> str: return self.profile.display

    def connect(self) -> None:
        if self._pool is not None: return
        self.bootstrap()
        try: self._pool = pool.ThreadedConnectionPool(self._minconn, self._maxconn, dsn=self.profile.dsn())
        except psycopg2.Error as exc:
            raise DatabaseConnectionError(
                f"PostgreSQL at {self.profile.display} is unreachable: "
                f"{_clean_db_error(exc)}"
            ) from exc

    def bootstrap(self) -> None:
        if self._bootstrapped: return
        ensure_database(self.config, admin_profile=self.config.admin_profile, target_profile=self.profile)
        self._bootstrapped = True

    @contextmanager
    def connection(self) -> Iterator[Any]:
        if self._pool is None: self.connect()
        assert self._pool is not None
        try: conn = self._pool.getconn()
        except psycopg2.Error as exc:
            raise DatabaseConnectionError(
                f"PostgreSQL at {self.profile.display} is unreachable: "
                f"{_clean_db_error(exc)}"
            ) from exc
        try:
            conn.autocommit = False
            yield conn
            conn.commit()
        except Exception:
            try: conn.rollback()
            except psycopg2.Error: pass
            raise
        finally:
            try: self._pool.putconn(conn)
            except psycopg2.Error: pass

    def fetch_all(self, sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
        with self.connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                return [dict(row) for row in cur.fetchall()]

    def fetch_one(self, sql: str, params: Sequence[Any] | None = None) -> dict[str, Any] | None:
        with self.connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
                return dict(row) if row else None

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> int:
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.rowcount

    def execute_returning(self, sql: str, params: Sequence[Any] | None = None) -> dict[str, Any] | None:
        with self.connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
                return dict(row) if row else None

    def schema_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in sorted(EFOS_TABLES):
            row = self.fetch_one(f"SELECT count(*) AS n FROM public.{table}")
            counts[table] = int(row["n"]) if row else 0
        return counts

    def probe(self) -> ConnectionStatus:
        """Live connectivity check. No repository or UI state is stored here."""
        try:
            conn = psycopg2.connect(self.profile.dsn(timeout=4))
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            finally: conn.close()
            return ConnectionStatus(True, self.profile.host, self.profile.port, self.profile.database)
        except psycopg2.Error as exc:
            return ConnectionStatus(
                False,
                self.profile.host,
                self.profile.port,
                self.profile.database,
                _clean_db_error(exc),
            )

    def run_readonly_query(
        self, sql: str, *, max_rows: int = 200, timeout_ms: int = 8000
    ) -> tuple[list[str], list[dict[str, Any]]]:
        validated = validate_readonly_sql(sql)
        limited = _LIMIT_RE.sub("", validated).rstrip().rstrip(";")
        wrapped = (f"SELECT * FROM (\n{limited}\n) AS efos_rag_result LIMIT {int(max_rows)}")
        with self.connection() as conn:
            previous = conn.autocommit
            conn.autocommit = False
            try:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
                    cur.execute(wrapped)
                    rows = [dict(row) for row in cur.fetchall()]
                    columns = [d.name for d in cur.description or []]
                    conn.rollback()
                    return columns, rows
            except psycopg2.Error:
                conn.rollback()
                raise
            finally: conn.autocommit = previous

    def close(self) -> None:
        if self._pool is not None:
            try: self._pool.closeall()
            except Exception: pass
            self._pool = None
            self._bootstrapped = False

def validate_readonly_sql(sql: str) -> str:
    if not isinstance(sql, str): raise ReadOnlyQueryError("Generated SQL was not text.")
    cleaned = sql.strip()
    if not cleaned: raise ReadOnlyQueryError("Generated SQL was empty.")
    if len(cleaned) > 12000: raise ReadOnlyQueryError("Generated SQL exceeded the safety size limit.")
    without_block = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    without_line = re.sub(r"--[^\n]*", " ", without_block)
    if "/*" in without_line or "*/" in without_line: raise ReadOnlyQueryError("Malformed SQL comments were rejected.")
    normalized = without_line.strip()
    if ";" in normalized.rstrip(";"): raise ReadOnlyQueryError("Only a single SQL statement is permitted.")
    normalized = normalized.rstrip(";").strip()
    if not _ALLOWED_START.match(normalized): raise ReadOnlyQueryError("Only SELECT or WITH queries are permitted.")
    forbidden = _FORBIDDEN_SQL.search(normalized)
    if forbidden: raise ReadOnlyQueryError(f"The token “{forbidden.group(0).upper()}” is not permitted in a read-only query.")
    lower = normalized.lower()
    if any(
        token in lower
        for token in (
            "information_schema",
            "pg_catalog",
            "pg_",
            "current_setting(",
            "set_config(",
            "dblink",
        )
    ):
        raise ReadOnlyQueryError("System catalogs are outside the EFOS query surface.")
    return normalized
