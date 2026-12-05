"""Integration tests against a disposable PostgreSQL database."""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import psycopg2
import pytest
from psycopg2 import errors as pg_errors

from efos_app.config import AppConfig
from efos_app.db import validate_readonly_sql
from efos_app.errors import (
    ConflictError,
    EFOSError,
    NotFoundError,
    ReadOnlyQueryError,
    SchemaValidationError,
    ValidationError,
)
from efos_app.models import (
    AvailabilityWindow,
    Deadline,
    Edge,
    EdgeKind,
    NodeKind,
    NodeRef,
    ProjectState,
    RecurrenceFrequency,
    TaskState,
)
from efos_app.service import EFOSService

def test_schema_bootstrap_and_connection(service):
    counts = service.repo.schema_counts()
    assert set(counts) == {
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
    }
    status = service.connection_status()
    assert status.connected
    assert status.metadata == service.config.db_display

def test_conjunctive_status_and_bypass_prevention(service):
    first = service.create_condition("First", evaluation_state=True)
    second = service.create_condition("Second", evaluation_state=False)
    task = service.create_task("Gated work")
    service.connect(NodeRef(NodeKind.CONDITION, first), NodeRef(NodeKind.TASK, task))
    service.connect(NodeRef(NodeKind.CONDITION, second), NodeRef(NodeKind.TASK, task))
    view = service.load_view()
    assert view.snapshot.tasks[task].current_state is TaskState.BLOCKED
    assert not view.gate_for_task(task)

    with pytest.raises(ConflictError): service.complete_task(task)
    # The database itself refuses an unearned transition into ready.
    with pytest.raises(pg_errors.CheckViolation):
        with service.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.tasks SET current_state = 'ready'::public.task_state "
                    "WHERE id = %s::uuid",
                    (task,),
                )

    service.set_condition_value(second, True)
    view = service.load_view()
    assert view.snapshot.tasks[task].current_state is TaskState.READY
    assert view.gate_for_task(task)
    service.set_condition_value(first, None)
    assert (service.load_view().snapshot.tasks[task].current_state is TaskState.BLOCKED)

def test_prerequisite_source_states(service):
    source = service.create_task("Source")
    target = service.create_task("Target")
    service.connect(NodeRef(NodeKind.TASK, source), NodeRef(NodeKind.TASK, target))
    view = service.load_view()
    assert view.snapshot.tasks[target].current_state is TaskState.BLOCKED
    service.complete_task(source)
    view = service.load_view()
    assert view.snapshot.tasks[source].current_state is TaskState.COMPLETED
    assert view.snapshot.tasks[target].current_state is TaskState.READY

    service.reopen_task(source)
    view = service.load_view()
    assert view.snapshot.tasks[source].current_state is TaskState.READY
    assert view.snapshot.tasks[target].current_state is TaskState.BLOCKED

def _eligible_project(service, name: str = "Eligible") -> tuple[str, str]:
    """Create an ACTIVE Project with one satisfied precondition."""
    project = service.create_project(name)
    condition = service.create_condition(f"{name} requirement", evaluation_state=True)
    service.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.PROJECT, project))
    return project, condition

def test_project_unknown_flag_and_resolution_candidate(service):
    project = service.create_project("Launch")
    view = service.load_view()
    assert view.snapshot.projects[project].resolution_conditions_unknown is True
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert view.project_resolution_candidates == []

    condition = service.create_condition("Approved", evaluation_state=False)
    service.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.PROJECT, project))
    view = service.load_view()
    assert view.snapshot.projects[project].resolution_conditions_unknown is False
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert view.project_resolution_candidates == []

    service.set_condition_value(condition, True)
    view = service.load_view()
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert [candidate.id for candidate in view.project_resolution_candidates] == [project]
    assert view.evaluation.project_status(project).ready is True

def test_shelved_and_stalled_projects_are_candidates_only_when_active(service):
    condition = service.create_condition("Ready", evaluation_state=True)
    shelved = service.create_project("Shelved")
    service.shelve_project(shelved)
    service.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.PROJECT, shelved))
    view = service.load_view()
    assert view.snapshot.projects[shelved].current_state is ProjectState.SHELVED
    assert view.project_resolution_candidates == []

    service.unshelve_project(shelved)
    view = service.load_view()
    assert view.snapshot.projects[shelved].current_state is ProjectState.ACTIVE
    assert [candidate.id for candidate in view.project_resolution_candidates] == [shelved]

    second = service.create_condition("Second", evaluation_state=True)
    stalled = service.create_project("Stalled")
    service.stall_project(stalled)
    service.connect(NodeRef(NodeKind.CONDITION, second), NodeRef(NodeKind.PROJECT, stalled))
    view = service.load_view()
    assert view.snapshot.projects[stalled].current_state is ProjectState.STALLED
    assert all(candidate.id != stalled for candidate in view.project_resolution_candidates)
    service.reactivate_project(stalled)
    view = service.load_view()
    assert view.snapshot.projects[stalled].current_state is ProjectState.ACTIVE
    assert {candidate.id for candidate in view.project_resolution_candidates} == {shelved, stalled}

def test_confirm_project_resolution_transitions_and_reevaluates_downstream(service):
    project, _ = _eligible_project(service, "Upstream project")
    downstream = service.create_project("Downstream project")
    service.connect(NodeRef(NodeKind.PROJECT, project), NodeRef(NodeKind.PROJECT, downstream))
    task = service.create_task("After upstream")
    service.connect(NodeRef(NodeKind.PROJECT, project), NodeRef(NodeKind.TASK, task))

    view = service.load_view()
    assert [candidate.id for candidate in view.project_resolution_candidates] == [project]
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert view.snapshot.tasks[task].current_state is TaskState.BLOCKED

    service.confirm_project_resolution(project)
    view = service.load_view()
    assert view.snapshot.projects[project].current_state is ProjectState.RESOLVED
    assert view.snapshot.tasks[task].current_state is TaskState.READY
    assert [candidate.id for candidate in view.project_resolution_candidates] == [downstream]

    events = service.repo.list_events(limit=1000)
    assert any(
        event["event_type"] == "project.state_changed"
        and str(event["entity_id"]) == project
        and event["details"].get("reason") == "confirmed resolution"
        for event in events
    )

def test_decline_project_resolution_restores_placeholder_without_touching_entities(service):
    project, condition = _eligible_project(service, "Home Maintenance")
    source_task = service.create_task("Clean refrigerator")
    service.complete_task(source_task)
    service.connect(NodeRef(NodeKind.TASK, source_task), NodeRef(NodeKind.PROJECT, project))
    upstream, _ = _eligible_project(service, "Upstream requirement")
    service.confirm_project_resolution(upstream)
    service.connect(NodeRef(NodeKind.PROJECT, upstream), NodeRef(NodeKind.PROJECT, project))

    view = service.load_view()
    assert [candidate.id for candidate in view.project_resolution_candidates] == [project]

    service.decline_project_resolution(project)
    view = service.load_view()
    stored = view.snapshot.projects[project]
    assert stored.current_state is ProjectState.ACTIVE
    assert stored.resolution_conditions_unknown is True
    assert view.snapshot.preconditions_for(NodeRef(NodeKind.PROJECT, project)) == set()
    assert view.snapshot.prerequisites_for(NodeRef(NodeKind.PROJECT, project)) == set()
    assert all(candidate.id != project for candidate in view.project_resolution_candidates)

    # The underlying entities survive with their states and names intact.
    assert service.repo.get_condition(condition).evaluation_state is True
    assert service.repo.get_condition(condition).display_name == "Home Maintenance requirement"
    assert service.repo.get_task(source_task).current_state is TaskState.COMPLETED
    assert service.repo.get_task(source_task).name == "Clean refrigerator"
    assert service.repo.get_project(upstream).current_state is ProjectState.RESOLVED
    assert service.repo.get_project(upstream).name == "Upstream requirement"

def test_decline_project_resolution_records_dependency_and_aggregate_events(service):
    project, _ = _eligible_project(service, "Event project")
    task = service.create_task("Completed prerequisite")
    service.complete_task(task)
    service.connect(NodeRef(NodeKind.TASK, task), NodeRef(NodeKind.PROJECT, project))

    service.decline_project_resolution(project)
    events = service.repo.list_events(limit=1000)
    removed = [
        event
        for event in events
        if event["event_type"] == "dependency.removed"
        and str(event["entity_id"]) == project
    ]
    assert len(removed) == 2
    assert {event["details"]["dependency_type"] for event in removed} == {"precondition", "prerequisite"}
    aggregate = [
        event
        for event in events
        if event["event_type"] == "project.placeholder_restored"
        and str(event["entity_id"]) == project
    ]
    assert len(aggregate) == 1
    assert aggregate[0]["details"]["dependencies_removed"] == 2
    assert aggregate[0]["details"]["preconditions_removed"] == 1
    assert aggregate[0]["details"]["prerequisites_removed"] == 1

def test_restore_project_placeholder_rolls_back_completely(service, monkeypatch):
    import efos_app.repository as repository_module

    project, condition = _eligible_project(service, "Atomic project")
    task = service.create_task("Atomic prerequisite")
    service.complete_task(task)
    service.connect(NodeRef(NodeKind.TASK, task), NodeRef(NodeKind.PROJECT, project))

    original = repository_module._insert_event

    def fail_on_aggregate(cur, event_type, *args, **kwargs):
        if event_type == "project.placeholder_restored": raise RuntimeError("forced aggregate event failure")
        return original(cur, event_type, *args, **kwargs)

    monkeypatch.setattr(repository_module, "_insert_event", fail_on_aggregate)
    with pytest.raises(RuntimeError): service.repo.restore_project_placeholder(project)

    # The junction deletes, trigger updates, and per-dependency events all
    # rolled back; no partial placeholder state remains.
    stored = service.repo.get_project(project)
    assert stored.current_state is ProjectState.ACTIVE
    assert stored.resolution_conditions_unknown is False
    view = service.load_view(reconcile=False)
    assert view.snapshot.preconditions_for(NodeRef(NodeKind.PROJECT, project)) == {condition}
    assert view.snapshot.prerequisites_for(NodeRef(NodeKind.PROJECT, project)) == {NodeRef(NodeKind.TASK, task)}
    assert [candidate.id for candidate in view.project_resolution_candidates] == [project]
    events = service.repo.list_events(limit=1000)
    assert not any(
        event["event_type"] == "project.placeholder_restored"
        and str(event["entity_id"]) == project
        for event in events
    )

def test_resolution_operations_require_an_eligible_candidate(service):
    project = service.create_project("Undefined project")
    with pytest.raises(ConflictError): service.confirm_project_resolution(project)
    with pytest.raises(ConflictError): service.decline_project_resolution(project)

    condition = service.create_condition("Gate", evaluation_state=False)
    service.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.PROJECT, project))
    with pytest.raises(ConflictError): service.confirm_project_resolution(project)
    with pytest.raises(ConflictError): service.decline_project_resolution(project)

    service.set_condition_value(condition, True)
    service.confirm_project_resolution(project)
    assert service.repo.get_project(project).current_state is ProjectState.RESOLVED
    with pytest.raises(ConflictError): service.decline_project_resolution(project)

    missing = str(uuid.uuid4())
    with pytest.raises(NotFoundError): service.confirm_project_resolution(missing)
    with pytest.raises(NotFoundError): service.decline_project_resolution(missing)

def test_multiple_project_candidates_remain_independent(service):
    first, _ = _eligible_project(service, "Alpha project")
    second, _ = _eligible_project(service, "Beta project")
    view = service.load_view()
    assert [candidate.id for candidate in view.project_resolution_candidates] == [first, second]
    service.decline_project_resolution(first)
    view = service.load_view()
    assert [candidate.id for candidate in view.project_resolution_candidates] == [second]
    assert service.repo.get_project(first).current_state is ProjectState.ACTIVE
    service.confirm_project_resolution(second)
    assert service.repo.get_project(second).current_state is ProjectState.RESOLVED

def test_placeholder_restoration_reevaluates_the_workspace(service):
    project, _ = _eligible_project(service, "Declined project")
    remaining, _ = _eligible_project(service, "Remaining project")
    dependent = service.create_task("Depends on declined project")
    service.connect(NodeRef(NodeKind.PROJECT, project), NodeRef(NodeKind.TASK, dependent))
    view = service.load_view()
    assert view.snapshot.tasks[dependent].current_state is TaskState.BLOCKED

    service.decline_project_resolution(project)
    view = service.load_view()
    stored = view.snapshot.projects[project]
    assert stored.current_state is ProjectState.ACTIVE
    assert stored.resolution_conditions_unknown is True
    assert view.evaluation.project_status(project).total == 0
    assert view.snapshot.tasks[dependent].current_state is TaskState.BLOCKED
    assert [candidate.id for candidate in view.project_resolution_candidates] == [remaining]

def test_database_rejects_forced_resolution(service):
    project = service.create_project("Blocked")
    with pytest.raises(pg_errors.CheckViolation):
        with service.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.projects SET current_state = 'resolved'::public.project_state "
                    "WHERE id = %s::uuid",
                    (project,),
                )

def test_dependency_removal_cascade_and_event(service):
    source = service.create_task("Source")
    target = service.create_task("Target")
    edge = Edge(NodeRef(NodeKind.TASK, source), NodeRef(NodeKind.TASK, target), EdgeKind.PREREQUISITE)
    service.connect(edge.source, edge.target)
    assert service.load_view().snapshot.tasks[target].current_state is TaskState.BLOCKED
    service.disconnect(edge)
    view = service.load_view()
    assert view.snapshot.tasks[target].current_state is TaskState.READY
    events = service.repo.list_events()
    assert any(event["event_type"] == "dependency.removed" for event in events)
    # The source record is untouched.
    assert view.snapshot.tasks[source].current_state is TaskState.READY

def test_notes_blur_semantics_and_atomic_cascade(service):
    task = service.create_task("Note target")
    ref = NodeRef(NodeKind.TASK, task)
    assert service.save_note(ref, "First content") is True
    assert service.get_note(ref) == "First content"
    assert service.save_note(ref, "   ") is False
    assert service.get_note(ref) == "First content"
    service.save_note(ref, "Updated content")
    assert service.get_note(ref) == "Updated content"
    note_ids = service.db.fetch_all("SELECT note_id FROM public.task_notes WHERE task_id = %s::uuid", (task,))
    assert len(note_ids) == 1
    service.delete_task(task)
    assert service.db.fetch_one("SELECT 1 FROM public.notes WHERE id = %s::uuid", (note_ids[0]["note_id"],)) is None
    assert service.db.fetch_one("SELECT 1 FROM public.task_notes WHERE task_id = %s::uuid", (task,)) is None

def test_events_are_append_only_and_survive_deletion(service):
    task = service.create_task("Audited")
    events = service.repo.list_events()
    event_id = events[0]["id"]
    with pytest.raises(pg_errors.CheckViolation):
        with service.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE public.events SET summary = 'tampered' WHERE id = %s", (event_id,))
    with pytest.raises(pg_errors.CheckViolation):
        with service.db.connection() as conn:
            with conn.cursor() as cur: cur.execute("DELETE FROM public.events WHERE id = %s", (event_id,))
    service.delete_task(task)
    remaining = service.repo.list_events(limit=1000)
    assert any(event["event_type"] == "task.deleted" for event in remaining)
    assert not hasattr(service.repo, "update_event")
    assert not hasattr(service.repo, "delete_event")

def test_assistant_thread_fifo(service, monkeypatch):
    import efos_app.repository as repository_module

    monkeypatch.setattr(repository_module, "MAX_ASSISTANT_THREADS", 3)
    threads = [service.create_thread(f"Thread {index}") for index in range(4)]
    assert service.repo.count_threads() == 3
    with pytest.raises(NotFoundError): service.load_thread(threads[0])
    service.append_message(threads[-1], "user", "hello")
    service.append_message(threads[-1], "assistant", "world")
    thread, messages = service.load_thread(threads[-1])
    assert thread.message_count == 2
    assert messages[0].content == "hello"

def test_custom_query_metadata_disconnect(service):
    query_id = service.create_custom_query("Overdue Audit", "A much longer backend prompt")
    queries = service.custom_queries()
    assert queries[0].label == "Overdue Audit"
    assert queries[0].prompt == "A much longer backend prompt"
    service.update_custom_query(query_id, label="Audit", prompt="Prompt two", favorite=True)
    queries = service.custom_queries()
    assert queries[0].label == "Audit"
    assert queries[0].favorite is True
    service.set_custom_query_favorite(query_id, False)
    assert service.custom_queries()[0].favorite is False
    service.delete_custom_query(query_id)
    assert service.custom_queries() == []

def test_calendar_cache_collision_and_stale_state(service):
    start = datetime.now().replace(microsecond=0) + timedelta(hours=1)
    end = start + timedelta(hours=1)
    task = service.create_task("Local block", start=start, end=end)
    service.repo.save_calendar_account("google", "user@example.com", "primary", status="ok", last_sync_at=start)
    service.repo.upsert_calendar_events(
        "google",
        "primary",
        [
            {
                "id": "evt-1",
                "summary": "External meeting",
                "description": "",
                "location": "",
                "status": "confirmed",
                "start_at": start + timedelta(minutes=30),
                "end_at": end + timedelta(minutes=30),
                "all_day": False,
            }
        ],
    )
    collisions = service.schedule_collisions(start, end, exclude_task_id=None)
    kinds = {item.kind for item in collisions}
    assert "external" in kinds
    items = service.calendar_items(start - timedelta(hours=1), end + timedelta(hours=1))
    assert {item.kind for item in items} == {"task", "external"}
    service.repo.save_calendar_account("google", "user@example.com", "primary", status="stale", error="offline")
    state = service.calendar_sync_state()
    assert state.status == "stale"
    assert state.warning.startswith("Sync Unavailable — Data Stale as of")

def test_google_datetime_local_mapping():
    from efos_app.calendar_service import parse_google_event

    parsed = parse_google_event(
        {
            "id": "x",
            "summary": "Timed",
            "start": {"dateTime": "2026-11-09T15:00:00-06:00"},
            "end": {"dateTime": "2026-11-09T16:00:00-06:00"},
        }
    )
    assert parsed is not None
    assert parsed["start_at"].tzinfo is None
    expected = datetime.fromisoformat("2026-11-09T15:00:00-06:00").astimezone().replace(tzinfo=None)
    assert parsed["start_at"] == expected
    all_day = parse_google_event(
        {
            "id": "y",
            "summary": "Holiday",
            "start": {"date": "2026-11-09"},
            "end": {"date": "2026-11-10"},
        }
    )
    assert all_day is not None and all_day["all_day"] is True

def test_readonly_sql_guard(service):
    assert (
        validate_readonly_sql("select count(*) from public.tasks")
        == "select count(*) from public.tasks"
    )
    for sql in (
        "delete from public.tasks",
        "select 1; drop table public.tasks",
        "select * from pg_catalog.pg_tables",
        "update public.tasks set name='x'",
        "with x as (delete from public.tasks returning *) select * from x",
    ):
        with pytest.raises(ReadOnlyQueryError): validate_readonly_sql(sql)
    service.create_task("Query me")
    columns, rows = service.run_readonly_query("select name, current_state from public.tasks order by name")
    assert columns == ["name", "current_state"]
    assert rows[0]["name"] == "Query me"

def test_partial_schema_aborts_without_modification(test_database):
    base = AppConfig.load()
    name = "efos_bad_" + uuid.uuid4().hex[:8]
    password = base.db_password
    admin = psycopg2.connect(
        host=base.db_host,
        port=base.db_port,
        user=base.admin_user,
        password=password,
        dbname="postgres",
    )
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    try:
        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.admin_user,
            password=password,
            dbname=name,
        )
        conn.autocommit = True
        with conn.cursor() as cur: cur.execute("CREATE TABLE public.tasks (id uuid PRIMARY KEY)")
        conn.close()
        config = replace(base, db_name=name)
        service = EFOSService(config)
        with pytest.raises(SchemaValidationError) as info: service.start()
        assert any("Missing table" in item for item in info.value.discrepancies)
        # The partial table was not modified or replaced.
        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.admin_user,
            password=password,
            dbname=name,
        )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='tasks'"
            )
            assert cur.fetchone()[0] == 1
        conn.close()
    finally:
        with admin.cursor() as cur: cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()

def test_task_availability_defaults_persistence_and_edit(service):
    task = service.create_task("Call a business")
    view = service.load_view()
    stored = view.snapshot.tasks[task]
    assert stored.availability == []
    assert stored.has_custom_availability is False

    service.save_task_availability(
        task,
        [
            AvailabilityWindow(0, 9 * 60, 17 * 60),
            AvailabilityWindow(1, 9 * 60, 17 * 60),
            AvailabilityWindow(2, 9 * 60, 12 * 60),
            AvailabilityWindow(2, 13 * 60, 17 * 60),
        ],
    )
    stored = service.load_view().snapshot.tasks[task]
    assert stored.has_custom_availability is True
    assert len(stored.availability) == 4
    rows = service.db.fetch_all(
        "SELECT weekday, start_minute, end_minute "
        "FROM public.task_availability_windows WHERE task_id = %s::uuid "
        "ORDER BY weekday, start_minute",
        (task,),
    )
    assert rows[0]["weekday"] == 0 and rows[0]["start_minute"] == 540
    assert any(
        event["event_type"] == "task.availability_changed"
        for event in service.repo.list_events(limit=1000)
    )

    # Editing replaces the previous set atomically.
    service.save_task_availability(task, [AvailabilityWindow(5, 8 * 60, 12 * 60)])
    stored = service.load_view().snapshot.tasks[task]
    assert len(stored.availability) == 1
    assert stored.availability[0].weekday == 5
    assert stored.availability[0].start_minute == 480

    # Clearing restores the 24/7 default.
    service.save_task_availability(task, [])
    stored = service.load_view().snapshot.tasks[task]
    assert stored.availability == []
    assert (
        service.db.fetch_one(
            "SELECT count(*) AS n FROM public.task_availability_windows "
            "WHERE task_id = %s::uuid",
            (task,),
        )["n"]
        == 0
    )

def test_availability_cross_midnight_is_persisted_as_two_windows(service):
    task = service.create_task("Late shift")
    service.save_task_availability(task, [AvailabilityWindow(4, 22 * 60, 2 * 60)])
    stored = service.load_view().snapshot.tasks[task]
    assert AvailabilityWindow(4, 22 * 60, 24 * 60) in stored.availability
    assert AvailabilityWindow(5, 0, 2 * 60) in stored.availability

def test_availability_does_not_change_status_completion_or_resolution(service):
    gate = service.create_condition("Gate", evaluation_state=False)
    task = service.create_task("Blocked but available")
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.TASK, task))
    # Open availability does not make a dependency-blocked Task Ready.
    service.save_task_availability(task, [AvailabilityWindow(0, 0, 24 * 60)])
    assert service.load_view().snapshot.tasks[task].current_state is TaskState.BLOCKED
    service.set_condition_value(gate, True)
    # Closed availability does not make a dependency-ready Task Blocked.
    service.save_task_availability(task, [AvailabilityWindow(6, 0, 60)])
    view = service.load_view()
    assert view.snapshot.tasks[task].current_state is TaskState.READY
    assert view.evaluation.task_status(task).ready is True
    # Availability also never prevents completion.
    service.complete_task(task)
    assert service.load_view().snapshot.tasks[task].current_state is TaskState.COMPLETED
    # ...or Project resolution through a prerequisite Task. Availability does
    # not prevent the Project from becoming a confirmation candidate, and it
    # does not prevent confirmed resolution.
    project = service.create_project("Resolve despite closed hours")
    source = service.create_task("Source task with closed hours")
    service.save_task_availability(source, [AvailabilityWindow(6, 0, 60)])
    service.connect(NodeRef(NodeKind.TASK, source), NodeRef(NodeKind.PROJECT, project))
    service.complete_task(source)
    view = service.load_view()
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert [candidate.id for candidate in view.project_resolution_candidates] == [project]
    service.confirm_project_resolution(project)
    assert (
        service.load_view().snapshot.projects[project].current_state
        is ProjectState.RESOLVED
    )

LEGACY_RULE_TABLE_SQL = """
CREATE TABLE public.task_recurrence_rules (
    task_id uuid NOT NULL,
    frequency public.recurrence_frequency NOT NULL,
    "interval" integer DEFAULT 1 NOT NULL,
    by_day character varying(50),
    by_month_day integer,
    occurrence_count integer,
    until_date timestamp without time zone,
    reset_hour smallint DEFAULT 18 NOT NULL,
    reset_minute smallint DEFAULT 0 NOT NULL,
    last_reset_window timestamp without time zone,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    end_hour smallint DEFAULT 19 NOT NULL,
    end_minute smallint DEFAULT 0 NOT NULL,
    CONSTRAINT task_recurrence_rules_pkey PRIMARY KEY (task_id)
);
"""

def _drop_deadline_template_schema(cur) -> None:
    """Remove the 2.4.0 Series Deadline-template columns/constraint."""
    cur.execute(
        "ALTER TABLE public.recurrence_series "
        "DROP CONSTRAINT IF EXISTS recurrence_series_deadline_time"
    )
    cur.execute(
        "ALTER TABLE public.recurrence_series "
        "DROP COLUMN IF EXISTS template_deadline_offset_days"
    )
    cur.execute(
        "ALTER TABLE public.recurrence_series "
        "DROP COLUMN IF EXISTS template_deadline_time"
    )

def _drop_deadline_schema(cur) -> None:
    """Remove the 2.3.0 Deadline columns/constraints/indexes."""
    _drop_deadline_template_schema(cur)
    cur.execute("ALTER TABLE public.tasks DROP CONSTRAINT IF EXISTS valid_task_deadline")
    cur.execute("ALTER TABLE public.tasks DROP CONSTRAINT IF EXISTS tasks_deadline_not_recurring")
    cur.execute("ALTER TABLE public.projects DROP CONSTRAINT IF EXISTS valid_project_deadline")
    cur.execute("ALTER TABLE public.tasks DROP COLUMN IF EXISTS deadline_date")
    cur.execute("ALTER TABLE public.tasks DROP COLUMN IF EXISTS deadline_time")
    cur.execute("ALTER TABLE public.projects DROP COLUMN IF EXISTS deadline_date")
    cur.execute("ALTER TABLE public.projects DROP COLUMN IF EXISTS deadline_time")

def _downgrade_to_2_3_0(cur) -> None:
    """Reconstruct the 2.3.0 shape: Deadline columns but no recurring template."""
    _drop_deadline_template_schema(cur)
    cur.execute(
        "ALTER TABLE public.tasks ADD CONSTRAINT tasks_deadline_not_recurring "
        "CHECK (((deadline_date IS NULL) OR (recurrence_series_id IS NULL)))"
    )
    cur.execute("UPDATE public.schema_meta SET value = '2.3.0' WHERE key = 'schema_version'")

def _downgrade_to_2_2_0(cur) -> None:
    """Reconstruct the 2.2.0 schema shape (no Deadline columns)."""
    _drop_deadline_schema(cur)
    cur.execute("UPDATE public.schema_meta SET value = '2.2.0' WHERE key = 'schema_version'")

def _downgrade_to_2_1_0(cur) -> None:
    """Reconstruct the 2.1.0 recurrence shape from a 2.4.0 database."""
    _drop_deadline_schema(cur)
    cur.execute(LEGACY_RULE_TABLE_SQL)
    cur.execute(
        """
        INSERT INTO public.task_recurrence_rules
            (task_id, frequency, "interval", by_day, by_month_day,
             occurrence_count, until_date, reset_hour, reset_minute,
             end_hour, end_minute, created_at)
        SELECT t.id, s.frequency, s."interval", s.by_day, s.by_month_day,
               s.occurrence_count, s.until_date, s.reset_hour, s.reset_minute,
               s.end_hour, s.end_minute, s.created_at
          FROM public.recurrence_series s
          JOIN public.tasks t ON t.recurrence_series_id = s.id
        """
    )
    cur.execute("ALTER TABLE public.tasks ADD COLUMN is_recurring boolean DEFAULT false NOT NULL")
    cur.execute(
        "UPDATE public.tasks SET is_recurring = true "
        "WHERE recurrence_series_id IS NOT NULL"
    )
    cur.execute("ALTER TABLE public.tasks DROP COLUMN recurrence_series_id")
    cur.execute("ALTER TABLE public.tasks DROP COLUMN recurrence_finalize_at")
    cur.execute("DROP TABLE public.recurrence_series_prerequisites")
    cur.execute("DROP TABLE public.recurrence_series_preconditions")
    cur.execute("DROP TABLE public.recurrence_series_availability")
    cur.execute("DROP TABLE public.recurrence_series")
    cur.execute("UPDATE public.schema_meta SET value = '2.1.0' WHERE key = 'schema_version'")

def _migration_database(test_database: str):
    base = AppConfig.load()
    name = "efos_migrate_" + uuid.uuid4().hex[:8]
    admin = psycopg2.connect(
        host=base.db_host,
        port=base.db_port,
        user=base.admin_user,
        password=base.db_password,
        dbname="postgres",
    )
    admin.autocommit = True
    with admin.cursor() as cur: cur.execute(f'CREATE DATABASE "{name}"')
    return base, name, admin

def test_schema_migrates_from_2_1_0_with_recurrence_data(test_database):
    base, name, admin = _migration_database(test_database)
    try:
        config = replace(base, db_name=name)
        first = EFOSService(config)
        first.start()
        legacy_start = datetime.now().replace(second=0, microsecond=0) - timedelta(days=1)
        task = first.create_task("Survives the migration", start=legacy_start, end=legacy_start + timedelta(hours=1))
        first.save_task_availability(task, [AvailabilityWindow(0, 8 * 60, 12 * 60)])
        gate = first.create_condition("Legacy gate", evaluation_state=True)
        first.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.TASK, task))
        first.save_note(NodeRef(NodeKind.TASK, task), "Legacy note content")
        first.save_rule(
            task,
            frequency=RecurrenceFrequency.DAILY,
            reset_hour=legacy_start.hour,
            reset_minute=legacy_start.minute,
            end_hour=(legacy_start + timedelta(hours=1)).hour,
            end_minute=(legacy_start + timedelta(hours=1)).minute,
            now=legacy_start + timedelta(minutes=5),
        )
        first.close()

        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.db_user,
            password=base.db_password,
            dbname=name,
        )
        conn.autocommit = True
        with conn.cursor() as cur: _downgrade_to_2_1_0(cur)
        conn.close()

        second = EFOSService(config)
        second.start()
        version = second.db.fetch_one("SELECT value FROM public.schema_meta WHERE key = 'schema_version'")["value"]
        assert version == "2.4.0"
        migrated = second.repo.get_task(task)
        assert migrated.name == "Survives the migration"
        assert migrated.recurrence is not None
        assert migrated.recurrence.reset_hour == legacy_start.hour
        # The legacy Task is preserved as the first execution. Startup
        # reconciliation then auto-deferred its stale grace period and advanced
        # the Series to the next applicable execution.
        assert migrated.current_state is TaskState.DEFERRED
        assert migrated.recurrence.current_task_id not in (None, task)
        assert migrated.recurrence_finalize_at is not None
        assert second.get_note(NodeRef(NodeKind.TASK, task)) == "Legacy note content"
        assert second.db.fetch_one("SELECT 1 FROM public.task_preconditions WHERE task_id = %s::uuid", (task,))
        assert second.db.fetch_one(
            "SELECT 1 FROM public.recurrence_series_preconditions "
            "WHERE series_id = %s::uuid AND condition_id = %s::uuid",
            (migrated.recurrence.id, gate),
        )
        assert second.db.fetch_one(
            "SELECT 1 FROM public.recurrence_series_availability "
            "WHERE series_id = %s::uuid",
            (migrated.recurrence.id,),
        )
        assert second.db.fetch_one(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'tasks' "
            "AND column_name = 'is_recurring'"
        ) is None
        assert second.db.fetch_one(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name = 'task_recurrence_rules'"
        ) is None
        assert second.db.fetch_one("SELECT 1 FROM public.events WHERE event_type = 'task.recurrence_saved'")
        second.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()

def test_task_reopening_restrictions_and_targets(service):
    # Non-recurring Completed → Ready.
    completed = service.create_task("Completed task")
    service.complete_task(completed)
    service.reopen_task(completed)
    assert service.repo.get_task(completed).current_state is TaskState.READY

    # Non-recurring Deferred without a blocking dependency → Ready.
    clean = service.create_task("Deferred without blocker")
    service.defer_task(clean)
    service.reopen_task(clean)
    assert service.repo.get_task(clean).current_state is TaskState.READY

    # Non-recurring Deferred with a blocking dependency → Blocked.
    gate = service.create_condition("Reopen gate", evaluation_state=False)
    blocked = service.create_task("Deferred with blocker")
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.TASK, blocked))
    assert service.repo.get_task(blocked).current_state is TaskState.BLOCKED
    service.defer_task(blocked)
    service.reopen_task(blocked)
    assert service.repo.get_task(blocked).current_state is TaskState.BLOCKED

    # A Completed Task whose dependency was later unsatisfied reopens as Blocked;
    # the database state machine permits COMPLETED → BLOCKED but not a false Ready.
    later_gate = service.create_condition("Later gate", evaluation_state=True)
    later = service.create_task("Completed then blocked")
    service.connect(NodeRef(NodeKind.CONDITION, later_gate), NodeRef(NodeKind.TASK, later))
    service.complete_task(later)
    service.set_condition_value(later_gate, False)
    service.reopen_task(later)
    assert service.repo.get_task(later).current_state is TaskState.BLOCKED

    # Recurring executions are never reopened; a Deferred outcome is
    # correction-only inside its retention period.
    recurring = service.create_task("Recurring restrictions")
    start = datetime.now().replace(second=0, microsecond=0) + timedelta(hours=2)
    service.save_rule(
        recurring,
        frequency=RecurrenceFrequency.DAILY,
        reset_hour=start.hour,
        reset_minute=start.minute,
        end_hour=(start + timedelta(hours=1)).hour,
        end_minute=(start + timedelta(hours=1)).minute,
        now=start - timedelta(minutes=5),
    )
    service.defer_task(recurring)
    assert service.repo.get_task(recurring).current_state is TaskState.DEFERRED
    with pytest.raises(ConflictError):
        service.reopen_task(recurring)
    service.correct_execution(recurring)
    assert service.repo.get_task(recurring).current_state is TaskState.COMPLETED
    with pytest.raises(ConflictError):
        service.reopen_task(recurring)


def test_project_reactivation_from_resolved_and_shelved(service):
    gate = service.create_condition("Reactivation gate", evaluation_state=True)
    resolved = service.create_project("Resolved then reopened")
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.PROJECT, resolved))
    service.confirm_project_resolution(resolved)
    assert service.repo.get_project(resolved).current_state is ProjectState.RESOLVED
    service.reopen_project(resolved)
    reopened = service.repo.get_project(resolved)
    assert reopened.current_state is ProjectState.ACTIVE
    # Reopening clears the satisfied dependencies and restores the placeholder.
    assert reopened.resolution_conditions_unknown is True
    assert service.repo.snapshot().dependency_count(NodeRef(NodeKind.PROJECT, resolved)) == 0

    shelved = service.create_project("Shelved then reactivated")
    service.shelve_project(shelved)
    service.unshelve_project(shelved)
    assert service.repo.get_project(shelved).current_state is ProjectState.ACTIVE


def test_schema_bootstrap_and_connection_v24_marker(service):
    version = service.db.fetch_one(
        "SELECT value FROM public.schema_meta WHERE key = 'schema_version'"
    )["value"]
    assert version == "2.4.0"


def test_schema_migrates_from_2_2_0_adding_deadline_columns(test_database):
    base, name, admin = _migration_database(test_database)
    try:
        config = replace(base, db_name=name)
        first = EFOSService(config)
        first.start()
        task = first.create_task("Pre-deadline task")
        project = first.create_project("Pre-deadline project")
        condition = first.create_condition("Preserved condition", evaluation_state=True)
        first.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.TASK, task))
        first.connect(NodeRef(NodeKind.CONDITION, condition), NodeRef(NodeKind.PROJECT, project))
        first.save_note(NodeRef(NodeKind.TASK, task), "Preserved note")
        first.close()

        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.db_user,
            password=base.db_password,
            dbname=name,
        )
        conn.autocommit = True
        with conn.cursor() as cur: _downgrade_to_2_2_0(cur)
        conn.close()

        second = EFOSService(config)
        second.start()
        assert (
            second.db.fetch_one(
                "SELECT value FROM public.schema_meta WHERE key = 'schema_version'"
            )["value"]
            == "2.4.0"
        )
        # Existing rows, notes, and dependencies survive the additive migration.
        migrated = second.repo.get_task(task)
        assert migrated.name == "Pre-deadline task"
        assert migrated.deadline is None
        assert second.repo.get_project(project).deadline is None
        assert second.get_note(NodeRef(NodeKind.TASK, task)) == "Preserved note"
        assert second.db.fetch_one(
            "SELECT 1 FROM public.task_preconditions WHERE task_id = %s::uuid",
            (task,),
        )
        assert second.db.fetch_one(
            "SELECT 1 FROM public.project_preconditions WHERE project_id = %s::uuid",
            (project,),
        )
        for table in ("tasks", "projects"):
            for column in ("deadline_date", "deadline_time"):
                assert second.db.fetch_one(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = %s "
                    "AND column_name = %s",
                    (table, column),
                )
        for column in ("template_deadline_offset_days", "template_deadline_time"):
            assert second.db.fetch_one(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'recurrence_series' "
                "AND column_name = %s",
                (column,),
            )
        # The migrated database accepts Deadlines immediately.
        second.save_task_deadline(task, Deadline(date.today(), time(10, 0)))
        assert second.repo.get_task(task).deadline == Deadline(date.today(), time(10, 0))
        second.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()

def test_schema_migrates_from_2_3_0_adding_recurring_deadlines(test_database):
    base, name, admin = _migration_database(test_database)
    try:
        config = replace(base, db_name=name)
        first = EFOSService(config)
        first.start()
        recurring = first.create_task("Preserved recurring Task")
        start = datetime.now().replace(second=0, microsecond=0) + timedelta(hours=3)
        end = start + timedelta(hours=1)
        first.save_rule(
            recurring,
            frequency=RecurrenceFrequency.DAILY,
            reset_hour=start.hour,
            reset_minute=start.minute,
            end_hour=end.hour,
            end_minute=end.minute,
            now=start - timedelta(minutes=5),
        )
        first.save_note(NodeRef(NodeKind.TASK, recurring), "Preserved note")
        plain = first.create_task("Preserved non-recurring deadline")
        plain_deadline = Deadline(date.today() + timedelta(days=2), time(9, 0))
        first.save_task_deadline(plain, plain_deadline)
        first.close()

        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.db_user,
            password=base.db_password,
            dbname=name,
        )
        conn.autocommit = True
        with conn.cursor() as cur: _downgrade_to_2_3_0(cur)
        conn.close()

        second = EFOSService(config)
        second.start()
        assert (
            second.db.fetch_one(
                "SELECT value FROM public.schema_meta WHERE key = 'schema_version'"
            )["value"]
            == "2.4.0"
        )
        assert second.db.fetch_one(
            "SELECT 1 FROM pg_constraint WHERE conname = 'tasks_deadline_not_recurring'"
        ) is None
        assert second.repo.get_task(plain).deadline == plain_deadline
        assert second.repo.get_task(recurring).is_recurring is True
        assert second.get_note(NodeRef(NodeKind.TASK, recurring)) == "Preserved note"
        # The migrated database now accepts a recurring Deadline and seeds the
        # Series template from the current execution.
        recurring_deadline = Deadline(date.today() + timedelta(days=3), time(10, 0))
        second.save_task_deadline(recurring, recurring_deadline)
        assert second.repo.get_task(recurring).deadline == recurring_deadline
        series = second.repo.get_series(recurring)
        assert series.template_deadline_offset_days is not None
        assert series.template_deadline_time == time(10, 0)
        second.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()

def test_schema_migrates_from_2_0_0_through_2_4_0(test_database):
    base, name, admin = _migration_database(test_database)
    try:
        config = replace(base, db_name=name)
        first = EFOSService(config)
        first.start()
        task = first.create_task("Survives the migration")
        first.save_note(NodeRef(NodeKind.TASK, task), "Preserved note")
        first.close()

        conn = psycopg2.connect(
            host=base.db_host,
            port=base.db_port,
            user=base.db_user,
            password=base.db_password,
            dbname=name,
        )
        conn.autocommit = True
        with conn.cursor() as cur:
            _downgrade_to_2_1_0(cur)
            cur.execute("DROP TABLE public.task_availability_windows")
            cur.execute(
                "UPDATE public.schema_meta SET value = '2.0.0' "
                "WHERE key = 'schema_version'"
            )
        conn.close()

        second = EFOSService(config)
        second.start()
        assert second.repo.get_task(task).name == "Survives the migration"
        assert second.get_note(NodeRef(NodeKind.TASK, task)) == "Preserved note"
        assert second.db.fetch_one("SELECT value FROM public.schema_meta WHERE key = 'schema_version'")["value"] == "2.4.0"
        assert second.db.fetch_one(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'task_availability_windows'"
        )
        assert second.db.fetch_one(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'recurrence_series'"
        )
        second.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()
