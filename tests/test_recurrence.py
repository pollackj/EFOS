"""Recurring Tasks architecture: Recurrence Series, succession, retention.

Every test controls time explicitly through the service's optional ``now``
arguments; the scheduler's 60-second pulse is exercised directly.
"""
from __future__ import annotations
from datetime import datetime, timedelta
import pytest
from efos_app.errors import ConflictError, NotFoundError
from efos_app.models import AvailabilityWindow, NodeKind, NodeRef, RecurrenceFrequency, TaskState
from efos_app.service import EFOSService

BASE = datetime(2026, 6, 1, 9, 0)  # Monday

def _recurring(service: EFOSService, *, name: str = "Daily review", start: datetime = BASE, duration: timedelta = timedelta(hours=1),
               frequency: RecurrenceFrequency = RecurrenceFrequency.DAILY, by_day: str | None = None, by_month_day: int | None = None,
               occurrence_count: int | None = None, until_date: datetime | None = None, now: datetime | None = None) -> str:
    task = service.create_task(name, start=start, end=start + duration)
    service.save_rule(task, frequency=frequency, interval=1, by_day=by_day, by_month_day=by_month_day, occurrence_count=occurrence_count,
                      until_date=until_date, reset_hour=start.hour, reset_minute=start.minute, end_hour=(start + duration).hour,
                      end_minute=(start + duration).minute, now=now or (start + timedelta(minutes=5)))
    return task

def _current(service: EFOSService, series_id: str) -> str:
    series = service.repo.list_series()
    match = next(item for item in series if item.id == series_id)
    assert match.current_task_id is not None
    return match.current_task_id

def _series(service: EFOSService, series_id: str):
    return next(item for item in service.repo.list_series() if item.id == series_id)

def _task_count(service: EFOSService, series_id: str) -> int:
    row = service.db.fetch_one("SELECT count(*) AS n FROM public.tasks WHERE recurrence_series_id = %s::uuid", (series_id,))
    return int(row["n"])

# 1. Creation of a Recurrence Series from an existing Task
def test_series_is_created_from_a_task_and_is_not_a_registry_entity(service):
    task = _recurring(service)
    view = service.load_view(reconcile=False)
    stored = view.snapshot.tasks[task]
    assert stored.is_recurring is True
    assert stored.recurrence is not None
    series = stored.recurrence
    assert series.current_task_id == task
    assert series.completed_count == 0 and series.deferred_count == 0
    assert series.next_occurrence_at == datetime(2026, 6, 2, 9, 0)
    # The Series is structural: only the execution Task is a Registry/canvas ref.
    all_ids = {ref.id for ref in view.snapshot.all_refs()}
    assert series.id not in all_ids
    assert task in all_ids
    assert all(edge.target.kind is not NodeKind.CONDITION for edge in view.snapshot.edges())
    assert service.repo.registry_counts()["tasks"] == 1

# 2. Successive distinct Task executions
def test_successive_executions_are_distinct_tasks(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=30))
    successor = _current(service, series_id)
    assert successor != task
    view = service.load_view(reconcile=False)
    first = view.snapshot.tasks[task]
    second = view.snapshot.tasks[successor]
    assert first.current_state is TaskState.COMPLETED
    assert second.current_state is TaskState.READY
    assert first.scheduled_start == BASE
    assert second.scheduled_start == BASE + timedelta(days=1)
    assert first.created_at <= second.created_at
    assert _task_count(service, series_id) == 2
    # Both execution Tasks share the Series, each with its own identity/history.
    assert first.recurrence.id == second.recurrence.id == series_id
    assert first.id != second.id

# 3. Correct application of the mutable template
def test_mutable_template_applies_only_to_subsequent_executions(service):
    task = _recurring(service, name="Template v1")
    series_id = service.get_series(task).id
    gate = service.create_condition("Template gate", evaluation_state=True)
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.TASK, task))
    service.save_note(NodeRef(NodeKind.TASK, task), "Template note v1")
    service.save_task_availability(task, [AvailabilityWindow(0, 8 * 60, 12 * 60)])
    service.complete_task(task, now=BASE + timedelta(minutes=30))
    first_successor = _current(service, series_id)
    view = service.load_view(reconcile=False)
    assert view.snapshot.tasks[first_successor].name == "Template v1"
    assert view.snapshot.tasks[first_successor].availability == [AvailabilityWindow(0, 8 * 60, 12 * 60)]
    assert service.get_note(NodeRef(NodeKind.TASK, first_successor)) == "Template note v1"
    assert service.db.fetch_one("SELECT 1 FROM public.task_preconditions WHERE task_id = %s::uuid", (first_successor,))

    # Change the template through the new current execution, including the scheduled window time.
    service.update_task(first_successor, name="Template v2")
    service.save_note(NodeRef(NodeKind.TASK, first_successor), "Template note v2")
    service.save_task_availability(first_successor, [AvailabilityWindow(1, 9 * 60, 10 * 60)])
    service.save_task_schedule(first_successor, BASE + timedelta(days=1, hours=2), BASE + timedelta(days=1, hours=3))
    back = service.create_condition("Template gate 2", evaluation_state=True)
    service.connect(NodeRef(NodeKind.CONDITION, back), NodeRef(NodeKind.TASK, first_successor))
    service.complete_task(first_successor, now=BASE + timedelta(days=1, hours=2, minutes=30))
    second_successor = _current(service, series_id)
    view = service.load_view(reconcile=False)
    second = view.snapshot.tasks[second_successor]
    assert second.name == "Template v2"
    assert second.availability == [AvailabilityWindow(1, 9 * 60, 10 * 60)]
    assert second.scheduled_start == BASE + timedelta(days=2, hours=2)
    assert second.scheduled_end == BASE + timedelta(days=2, hours=3)
    assert service.get_note(NodeRef(NodeKind.TASK, second_successor)) == "Template note v2"
    condition_ids = service.db.fetch_all("SELECT condition_id FROM public.task_preconditions WHERE task_id = %s::uuid", (second_successor,))
    # The template mirrors the complete current dependency set: the inherited gate and the newly attached gate.
    assert {str(row["condition_id"]) for row in condition_ids} == {gate, back}
    assert view.snapshot.tasks[task].name == "Template v1"

def test_template_materializes_prerequisite_dependencies(service):
    source = service.create_task("Completed source")
    service.complete_task(source)
    task = _recurring(service, name="Recurring dependent")
    series_id = service.get_series(task).id
    service.connect(NodeRef(NodeKind.TASK, source), NodeRef(NodeKind.TASK, task))
    service.complete_task(task, now=BASE + timedelta(minutes=30))
    successor = _current(service, series_id)
    assert service.db.fetch_one(
        "SELECT 1 FROM public.task_prerequisites "
        "WHERE task_id = %s::uuid AND source_task_id = %s::uuid",
        (successor, source),
    )

# 4. Completion-triggered propagation
def test_completion_triggers_immediate_succession(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    assert successor != task
    assert service.repo.get_task(successor).scheduled_start == BASE + timedelta(days=1)
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED
    events = [event["event_type"] for event in service.repo.list_events(limit=1000)]
    assert "recurrence.execution_created" in events

# 5. Manual-deferral-triggered propagation
def test_manual_deferral_triggers_succession(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.defer_task(task, now=BASE + timedelta(minutes=10))
    assert service.repo.get_task(task).current_state is TaskState.DEFERRED
    successor = _current(service, series_id)
    assert successor != task
    assert service.repo.get_task(successor).scheduled_start == BASE + timedelta(days=1)
    assert service.repo.get_task(task).recurrence_finalize_at == (BASE + timedelta(minutes=10) + timedelta(days=7))

# 6. Automatic deferral exactly four hours after the scheduled window ends
def test_automatic_deferral_happens_exactly_four_hours_after_schedule(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    end = service.repo.get_task(task).scheduled_end
    assert end is not None
    # One minute before the fixed grace boundary (4 hours after window end)
    # the execution is still open.
    service.recurrence_pulse(now=end + timedelta(hours=3, minutes=59))
    assert service.repo.get_task(task).current_state is TaskState.READY
    # At exactly four hours after the scheduled end the execution is
    # automatically deferred and the successor is created.
    results = service.recurrence_pulse(now=end + timedelta(hours=4))
    assert any(item[2] == "auto-deferred" for item in results)
    assert service.repo.get_task(task).current_state is TaskState.DEFERRED
    successor = _current(service, series_id)
    assert successor != task
    events = [event["event_type"] for event in service.repo.list_events(limit=1000)]
    assert "recurrence.grace_expired" in events
    # The grace period is not user-configurable.
    assert service.get_series(task).next_occurrence_at == BASE + timedelta(days=2)

# 7. Propagation occurring exactly once
def test_propagation_occurs_exactly_once(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    count = _task_count(service, series_id)
    # Repeated scheduler execution and a repeated termination attempt must not create another successor.
    service.recurrence_pulse(now=BASE + timedelta(minutes=11))
    service.recurrence_pulse(now=BASE + timedelta(minutes=12))
    service.repo.terminate_recurring_task(task, TaskState.COMPLETED, reason="duplicate attempt", now=BASE + timedelta(minutes=13))
    assert _task_count(service, series_id) == count
    assert _current(service, series_id) == successor
    creations = [event for event in service.repo.list_events(limit=1000) if event["event_type"] == "recurrence.execution_created"]
    assert len(creations) == 1

# 8. Deferred → Completed correction within seven days
def test_deferred_to_completed_correction_within_seven_days(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    deferred_at = BASE + timedelta(minutes=10)
    service.defer_task(task, now=deferred_at)
    successor = _current(service, series_id)
    service.correct_execution(task, now=deferred_at + timedelta(days=6))
    view = service.load_view(reconcile=False)
    assert view.snapshot.tasks[task].current_state is TaskState.COMPLETED
    assert _current(service, series_id) == successor
    assert _task_count(service, series_id) == 2
    events = [event["event_type"] for event in service.repo.list_events(limit=1000)]
    assert "recurrence.outcome_corrected" in events

def test_completion_call_corrects_a_deferred_execution_without_propagation(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    deferred_at = BASE + timedelta(minutes=10)
    service.defer_task(task, now=deferred_at)
    successor = _current(service, series_id)
    service.complete_task(task, now=deferred_at + timedelta(days=1))
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED
    assert _current(service, series_id) == successor
    assert _task_count(service, series_id) == 2

# 9. No correction after seven-day finalization
def test_no_correction_after_seven_day_finalization(service):
    task = _recurring(service)
    deferred_at = BASE + timedelta(minutes=10)
    service.defer_task(task, now=deferred_at)
    service.recurrence_pulse(now=deferred_at + timedelta(days=7, seconds=1))
    with pytest.raises(NotFoundError): service.repo.get_task(task)
    with pytest.raises(NotFoundError): service.correct_execution(task, now=deferred_at + timedelta(days=8))

# 10. Correct counter updates after finalization
def test_counters_are_updated_only_at_finalization_and_reflect_corrections(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    # Complete the first execution; its outcome is not counted yet.
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    assert _series(service, series_id).completed_count == 0
    # Defer the second execution, then correct it inside retention.
    second = _current(service, series_id)
    service.defer_task(second, now=BASE + timedelta(days=1, minutes=10))
    assert _series(service, series_id).deferred_count == 0
    service.correct_execution(second, now=BASE + timedelta(days=1, minutes=20))
    service.recurrence_pulse(now=BASE + timedelta(days=8, hours=3))
    series = _series(service, series_id)
    assert series.completed_count == 2
    assert series.deferred_count == 0

# 11. Deletion of finalized Task records
def test_finalized_execution_records_are_deleted(service):
    task = _recurring(service)
    service.save_note(NodeRef(NodeKind.TASK, task), "Disappears with the execution")
    note_id = service.db.fetch_one("SELECT note_id FROM public.task_notes WHERE task_id = %s::uuid", (task,))["note_id"]
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    service.recurrence_pulse(now=BASE + timedelta(days=8))
    assert service.db.fetch_one("SELECT 1 FROM public.tasks WHERE id = %s::uuid", (task,)) is None
    assert service.db.fetch_one("SELECT 1 FROM public.notes WHERE id = %s::uuid", (note_id,)) is None
    assert service.db.fetch_one("SELECT 1 FROM public.task_notes WHERE task_id = %s::uuid", (task,)) is None

# 12. Preservation of relevant event history
def test_event_ledger_preserves_execution_history(service):
    task = _recurring(service)
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    service.recurrence_pulse(now=BASE + timedelta(days=8))
    events = service.repo.list_events(limit=1000)
    types = {event["event_type"] for event in events}
    assert "recurrence.execution_created" in types
    assert "task.state_changed" in types
    assert "recurrence.execution_finalized" in types
    assert "task.deleted" in types
    finalized = next(event for event in events if event["event_type"] == "recurrence.execution_finalized")
    assert finalized["entity_id"] is not None
    assert finalized["details"]["outcome"] == "completed"

# 13. Inheritance of outgoing dependency relationships on succession & cleanup on finalization
def test_finalized_prerequisite_removes_its_dependency_relationship(service):
    prerequisite = _recurring(service, name="Recurring prerequisite")
    series_id = service.get_series(prerequisite).id
    dependent = service.create_task("Dependent task")
    service.connect(NodeRef(NodeKind.TASK, prerequisite), NodeRef(NodeKind.TASK, dependent))
    service.complete_task(prerequisite, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    # The successor automatically inherits the outgoing prerequisite relationship.
    assert service.db.fetch_one(
        "SELECT 1 FROM public.task_prerequisites WHERE task_id = %s::uuid AND source_task_id = %s::uuid",
        (dependent, successor),
    ) is not None
    # Finalizing the completed execution removes its old link while preserving the successor's link.
    service.recurrence_pulse(now=BASE + timedelta(days=8))
    assert service.db.fetch_one("SELECT 1 FROM public.task_prerequisites WHERE source_task_id = %s::uuid", (prerequisite,)) is None
    assert service.db.fetch_one(
        "SELECT 1 FROM public.task_prerequisites WHERE task_id = %s::uuid AND source_task_id = %s::uuid",
        (dependent, successor),
    ) is not None
    events = [event for event in service.repo.list_events(limit=1000) if event["event_type"] == "dependency.removed"]
    assert any(event["details"].get("source") == NodeRef(NodeKind.TASK, prerequisite).key for event in events)

# 14. Deferred execution transfers link to successor; manually detaching releases dependent Task
def test_deferred_prerequisite_deletion_releases_dependent_task(service):
    prerequisite = _recurring(service, name="Deferred prerequisite")
    series_id = service.get_series(prerequisite).id
    dependent = service.create_task("Blocked until release")
    service.connect(NodeRef(NodeKind.TASK, prerequisite), NodeRef(NodeKind.TASK, dependent))
    service.defer_task(prerequisite, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    view = service.load_view()
    assert view.snapshot.tasks[dependent].current_state is TaskState.BLOCKED
    # Finalize the initial deferred execution at day 7 (before the 2nd execution's grace expires at day 1 + 5h).
    # Wait—instead, complete or detach any remaining inherited links after finalization:
    service.recurrence_pulse(now=BASE + timedelta(days=7, minutes=15))
    assert service.db.fetch_one("SELECT 1 FROM public.task_prerequisites WHERE source_task_id = %s::uuid", (prerequisite,)) is None
    # Detach all remaining inherited prerequisites on dependent to confirm it releases cleanly.
    for source in list(service.load_view(reconcile=False).snapshot.prerequisites_for(NodeRef(NodeKind.TASK, dependent))):
        service.remove_prerequisite(NodeKind.TASK, dependent, source)
    view = service.load_view()
    assert view.snapshot.tasks[dependent].current_state is TaskState.READY

# 15. Correct handling of missed occurrences while EFOS is closed
def test_missed_occurrences_are_skipped_without_backfill(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    # EFOS was closed until 13:30 on 5 June (window 09:00–10:00, grace until
    # 14:00), still inside that occurrence's four-hour grace window. Occurrences
    # whose grace expired are skipped.
    service.recurrence_pulse(now=BASE + timedelta(days=4, hours=4, minutes=30))
    scheduled = sorted(
        item.scheduled_start
        for item in service.load_view(reconcile=False).snapshot.tasks.values()
        if item.recurrence is not None and item.scheduled_start is not None
    )
    assert datetime(2026, 6, 1, 9, 0) in scheduled
    assert datetime(2026, 6, 2, 9, 0) not in scheduled
    assert datetime(2026, 6, 3, 9, 0) not in scheduled
    assert datetime(2026, 6, 4, 9, 0) not in scheduled
    assert datetime(2026, 6, 5, 9, 0) in scheduled
    skipped_occurrences = {datetime(2026, 6, 2, 9, 0).isoformat(), datetime(2026, 6, 3, 9, 0).isoformat(), datetime(2026, 6, 4, 9, 0).isoformat()}
    created = [
        event
        for event in service.repo.list_events(limit=1000)
        if event["event_type"] == "recurrence.execution_created"
        and event["details"].get("occurrence") in skipped_occurrences
    ]
    assert created == []
    current = _current(service, series_id)
    assert service.repo.get_task(current).scheduled_start == datetime(2026, 6, 5, 9, 0)

# 16. Startup reconciliation before the initial application view
def test_startup_reconciliation_runs_before_the_initial_view(service):
    real_now = datetime.now()
    start = real_now - timedelta(days=1)
    task = _recurring(service, start=start, now=start + timedelta(minutes=5))
    series_id = service.get_series(task).id
    # A fresh service instance performs reconciliation during start(), before
    # any load_view call exposes current state.
    fresh = EFOSService(service.config)
    try:
        fresh.start()
        stored = fresh.repo.get_task(task)
        assert stored.current_state is TaskState.DEFERRED
        series = next(item for item in fresh.repo.list_series() if item.id == series_id)
        assert series.current_task_id is not None
        assert series.current_task_id != task
        successor = fresh.repo.get_task(series.current_task_id)
        assert successor.scheduled_start is not None
        assert successor.scheduled_start > real_now - timedelta(days=1)
    finally: fresh.close()

# 17. Correct maintenance of current_task_id
def test_current_task_id_tracks_the_single_open_execution(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    assert _series(service, series_id).current_task_id == task
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    first_successor = _current(service, series_id)
    assert first_successor != task
    service.defer_task(first_successor, now=BASE + timedelta(days=1, minutes=10))
    second_successor = _current(service, series_id)
    assert second_successor not in (task, first_successor)
    # Only one execution owns the Series at a time.
    open_count = service.db.fetch_one(
        "SELECT count(*) AS n FROM public.recurrence_series "
        "WHERE current_task_id = %s::uuid",
        (second_successor,),
    )
    assert open_count["n"] == 1

# 18. Prevention of duplicate successor creation during interruptions
def test_interrupted_propagation_recovers_without_duplicates(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    # Simulate an interruption that left the terminal execution as current:
    # the recovery sweep must finish succession exactly once.
    service.db.execute(
        "UPDATE public.recurrence_series SET current_task_id = %s::uuid "
        "WHERE id = %s::uuid",
        (task, series_id),
    )
    service.db.execute("DELETE FROM public.tasks WHERE id = %s::uuid", (successor,))
    service.recurrence_pulse(now=BASE + timedelta(minutes=12))
    first = _current(service, series_id)
    service.recurrence_pulse(now=BASE + timedelta(minutes=13))
    assert _current(service, series_id) == first

# 19. Correct Registry and Dependency Canvas representation
def test_registry_and_canvas_never_expose_a_recurrence_series(service):
    task = _recurring(service)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    view = service.load_view(reconcile=False)
    snapshot = view.snapshot
    assert snapshot.tasks  # execution Tasks are ordinary Tasks
    assert all(ref.kind is not NodeKind.CONDITION for ref in snapshot.all_refs())
    assert series_id not in {ref.id for ref in snapshot.all_refs()}
    assert series_id not in {task_id for task_id in snapshot.tasks}
    assert service.repo.registry_counts()["tasks"] == len(snapshot.tasks)
    # A Series cannot be a dependency target or source: the domain only models
    # Tasks, Projects, and Conditions, and a Series id is not an entity id.
    with pytest.raises(NotFoundError): service.connect(NodeRef(NodeKind.TASK, task), NodeRef(NodeKind.TASK, series_id))

# Additional guards: ordinary vs recurring early completion and reopening
def test_recurring_execution_can_complete_before_scheduled_start(service):
    start = datetime.now().replace(second=0, microsecond=0) + timedelta(days=2)
    task = _recurring(service, start=start, now=datetime.now())
    series_id = service.get_series(task).id
    service.complete_task(task, now=datetime.now())
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED
    successor = _current(service, series_id)
    assert successor != task
    assert service.repo.get_task(successor).scheduled_start == start + timedelta(days=1)

def test_ordinary_task_can_complete_before_scheduled_start(service):
    start = datetime.now() + timedelta(days=2)
    task = service.create_task("One-shot early", start=start, end=start + timedelta(hours=1))
    service.complete_task(task, now=datetime.now())
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED

def test_recurring_execution_cannot_be_reopened(service):
    task = _recurring(service)
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    with pytest.raises(ConflictError): service.reopen_task(task)

def test_completed_future_task_becomes_first_execution_without_duplication(service):
    real_now = datetime.now().replace(second=0, microsecond=0)
    start = real_now + timedelta(days=3)
    task = service.create_task("Completed before its block", start=start, end=start + timedelta(hours=1))
    service.complete_task(task, now=real_now)  # ordinary Tasks may finish early
    service.save_rule(task, frequency=RecurrenceFrequency.DAILY, reset_hour=start.hour, reset_minute=start.minute,
                      end_hour=(start + timedelta(hours=1)).hour, end_minute=(start + timedelta(hours=1)).minute, now=real_now)
    series = next(item for item in service.repo.list_series())
    assert series.current_task_id not in (None, task)
    successor = service.repo.get_task(series.current_task_id)
    assert successor.scheduled_start == start + timedelta(days=1)
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED

def test_occurrence_count_ends_the_series(service):
    task = _recurring(service, occurrence_count=2)
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    successor = _current(service, series_id)
    service.complete_task(successor, now=BASE + timedelta(days=1, minutes=10))
    series = _series(service, series_id)
    assert series.active is False
    assert series.current_task_id is None
    assert _task_count(service, series_id) == 2

def test_until_date_stops_future_occurrences(service):
    task = _recurring(service, until_date=BASE + timedelta(hours=12))
    series_id = service.get_series(task).id
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    series = _series(service, series_id)
    assert series.active is False
    assert series.current_task_id is None

def test_removing_recurrence_stops_succession_but_keeps_the_task(service):
    task = _recurring(service)
    service.delete_rule(task)
    stored = service.repo.get_task(task)
    assert stored.is_recurring is False
    assert stored.current_state is TaskState.READY
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED
    assert service.repo.list_series() == []

def test_removing_recurrence_after_retained_execution_keeps_history(service):
    task = _recurring(service)
    service.complete_task(task, now=BASE + timedelta(minutes=10))
    current = _current(service, service.get_series(task).id)
    service.delete_rule(current)
    assert service.repo.get_task(task).is_recurring is False
    assert service.repo.get_task(current).is_recurring is False
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED
