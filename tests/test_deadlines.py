"""Deadline semantics: metadata, lifecycle independence, calendar presentation."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from efos_app.logic import active_deadlines, deadline_visible, ref_in_dashboard, ref_in_registry
from efos_app.models import (
    AvailabilityWindow,
    Deadline,
    NodeKind,
    NodeRef,
    ProjectState,
    RecurrenceFrequency,
    TaskState,
)
from efos_app.ui.calendar_page import item_text, item_tone
from efos_app.ui.theme import c


def _day(offset: int = 0) -> date:
    return date.today() + timedelta(days=offset)


def test_deadline_creation_editing_and_removal(service):
    task = service.create_task("Publish report")
    stored = service.repo.get_task(task)
    assert stored.deadline is None
    assert stored.has_deadline is False

    day = _day(3)
    service.save_task_deadline(task, Deadline(day))
    stored = service.repo.get_task(task)
    assert stored.deadline == Deadline(day, None)
    assert stored.deadline.has_time is False
    # A date-only Deadline is stored date-only: no silent midnight time.
    row = service.db.fetch_one(
        "SELECT deadline_date, deadline_time FROM public.tasks WHERE id = %s::uuid",
        (task,),
    )
    assert row["deadline_date"] == day
    assert row["deadline_time"] is None

    # Editing can add an optional time; the date is required by the model.
    service.save_task_deadline(task, Deadline(day, time(17, 30)))
    stored = service.repo.get_task(task)
    assert stored.deadline == Deadline(day, time(17, 30))
    row = service.db.fetch_one(
        "SELECT deadline_date, deadline_time FROM public.tasks WHERE id = %s::uuid",
        (task,),
    )
    assert row["deadline_time"] == time(17, 30)

    # Clearing removes the Deadline without touching lifecycle state.
    service.save_task_deadline(task, None)
    stored = service.repo.get_task(task)
    assert stored.deadline is None
    assert stored.current_state is TaskState.READY
    events = [
        event
        for event in service.repo.list_events(limit=1000)
        if event["event_type"] == "task.deadline_changed"
    ]
    assert len(events) == 3
    assert events[0]["details"]["cleared"] is True


def test_project_deadline_creation_editing_and_removal(service):
    project = service.create_project("Launch the site")
    assert service.repo.get_project(project).deadline is None
    day = _day(5)
    service.save_project_deadline(project, Deadline(day, time(9, 15)))
    stored = service.repo.get_project(project)
    assert stored.deadline == Deadline(day, time(9, 15))
    assert stored.current_state is ProjectState.ACTIVE
    row = service.db.fetch_one(
        "SELECT deadline_date, deadline_time FROM public.projects WHERE id = %s::uuid",
        (project,),
    )
    assert row["deadline_date"] == day and row["deadline_time"] == time(9, 15)
    service.save_project_deadline(project, Deadline(day))
    assert service.repo.get_project(project).deadline == Deadline(day, None)
    service.save_project_deadline(project, None)
    assert service.repo.get_project(project).deadline is None
    assert service.repo.get_project(project).current_state is ProjectState.ACTIVE
    events = [
        event
        for event in service.repo.list_events(limit=1000)
        if event["event_type"] == "project.deadline_changed"
    ]
    assert len(events) == 3


def test_deadline_is_independent_of_schedule_and_availability(service):
    task = service.create_task("Independent metadata")
    start = datetime.now().replace(minute=0, second=0, microsecond=0) + timedelta(days=1)
    service.save_task_schedule(task, start, start + timedelta(hours=1))
    service.save_task_availability(task, [AvailabilityWindow(0, 9 * 60, 17 * 60)])
    service.save_task_deadline(task, Deadline(_day(4), time(11, 0)))

    stored = service.repo.get_task(task)
    assert stored.scheduled_start == start
    assert len(stored.availability) == 1
    assert stored.deadline == Deadline(_day(4), time(11, 0))

    # Clearing the Schedule leaves both Availability and the Deadline intact.
    service.save_task_schedule(task, None, None)
    stored = service.repo.get_task(task)
    assert stored.scheduled_start is None and stored.scheduled_end is None
    assert len(stored.availability) == 1
    assert stored.deadline == Deadline(_day(4), time(11, 0))

    # Clearing Availability leaves the Deadline intact.
    service.clear_task_availability(task)
    stored = service.repo.get_task(task)
    assert stored.availability == []
    assert stored.deadline == Deadline(_day(4), time(11, 0))

    # A Deadline without any Schedule is valid.
    service.save_task_deadline(task, Deadline(_day(6)))
    stored = service.repo.get_task(task)
    assert stored.has_schedule is False
    assert stored.deadline == Deadline(_day(6), None)


def _monthly_payment(
    service,
    name: str = "Make monthly loan payment",
    *,
    deadline: Deadline | None = Deadline(date(2026, 12, 6)),
) -> str:
    """The fixed acceptance scenario: Dec 4 2026 schedule, Dec 6 2026 deadline."""
    task = service.create_task(name)
    start = datetime(2026, 12, 4, 14, 0)
    service.save_task_schedule(task, start, start + timedelta(hours=1))
    if deadline is not None:
        service.save_task_deadline(task, deadline)
    service.save_rule(
        task,
        frequency=RecurrenceFrequency.MONTHLY,
        by_month_day=4,
        reset_hour=14,
        reset_minute=0,
        end_hour=15,
        end_minute=0,
        now=datetime(2026, 12, 4, 13, 0),
    )
    return task


def _successor_of(service, task_id: str) -> tuple[str, object]:
    series = service.repo.get_series(task_id)
    assert series is not None
    successor_id = series.current_task_id
    assert successor_id not in (None, task_id)
    return successor_id, service.repo.get_task(successor_id)


def test_recurring_task_accepts_a_deadline_and_seeds_the_series_template(service):
    task = _monthly_payment(service, "Recurring deadline", deadline=None)
    assert service.repo.get_task(task).is_recurring is True
    service.save_task_deadline(task, Deadline(date(2026, 12, 8), time(10, 0)))
    stored = service.repo.get_task(task)
    assert stored.deadline == Deadline(date(2026, 12, 8), time(10, 0))
    series = service.repo.get_series(task)
    assert series.template_deadline_offset_days == 4
    assert series.template_deadline_time == time(10, 0)


def test_a_deadline_does_not_block_recurrence_configuration(service):
    task = service.create_task("One-shot with deadline")
    service.save_task_deadline(task, Deadline(date(2026, 12, 6), time(8, 0)))
    service.save_rule(
        task,
        frequency=RecurrenceFrequency.WEEKLY,
        reset_hour=9,
        reset_minute=0,
        end_hour=10,
        end_minute=0,
        now=datetime(2026, 12, 4, 8, 0),
    )
    stored = service.repo.get_task(task)
    assert stored.is_recurring is True
    assert stored.deadline == Deadline(date(2026, 12, 6), time(8, 0))
    assert service.repo.get_series(task).template_deadline_offset_days is not None


def test_recurring_schedule_change_does_not_rewrite_the_current_deadline(service):
    task = _monthly_payment(service)
    # Move only the scheduled clock; the Deadline date and Series template stay.
    service.save_task_schedule(
        task,
        datetime(2026, 12, 4, 15, 0),
        datetime(2026, 12, 4, 16, 0),
    )
    stored = service.repo.get_task(task)
    assert stored.scheduled_start == datetime(2026, 12, 4, 15, 0)
    assert stored.deadline == Deadline(date(2026, 12, 6))
    assert service.repo.get_series(task).template_deadline_offset_days == 2
    # The successor Deadline still advances from the successor occurrence date.
    service.complete_task(task, now=datetime(2026, 12, 4, 15, 30))
    _, january = _successor_of(service, task)
    assert january.scheduled_start == datetime(2027, 1, 4, 15, 0)
    assert january.deadline == Deadline(date(2027, 1, 6))


def test_monthly_recurring_deadline_advances_with_the_completed_successor(service):
    task = _monthly_payment(service)
    december = service.repo.get_task(task)
    assert december.scheduled_start == datetime(2026, 12, 4, 14, 0)
    assert december.deadline == Deadline(date(2026, 12, 6))
    series = service.repo.get_series(task)
    # The Series stores the Deadline as an offset from each occurrence, not as
    # the predecessor's absolute date.
    assert series.template_deadline_offset_days == 2

    service.complete_task(task, now=datetime(2026, 12, 4, 14, 30))
    completed = service.repo.get_task(task)
    assert completed.current_state is TaskState.COMPLETED
    successor_id, january = _successor_of(service, task)
    assert january.scheduled_start == datetime(2027, 1, 4, 14, 0)
    assert january.scheduled_end == datetime(2027, 1, 4, 15, 0)
    assert january.deadline == Deadline(date(2027, 1, 6))
    # The successor schedule is recurrence-derived, not deadline-derived.
    assert january.scheduled_start.date() == date(2027, 1, 4)
    assert january.deadline.on_date == date(2027, 1, 6)

    # The completed December Deadline disappears; the January Deadline appears.
    december_items = service.calendar_items(
        datetime(2026, 12, 1), datetime(2026, 12, 8)
    )
    january_items = service.calendar_items(
        datetime(2027, 1, 1), datetime(2027, 1, 8)
    )
    assert not any(
        item.kind == "deadline" and item.target is not None and item.target.id == task
        for item in december_items
    )
    assert any(
        item.kind == "deadline"
        and item.target is not None
        and item.target.id == successor_id
        for item in january_items
    )
    # The completed execution keeps its own stored Deadline for history.
    assert service.repo.get_task(task).deadline == Deadline(date(2026, 12, 6))


def test_recurring_deadline_advances_after_manual_deferral(service):
    task = _monthly_payment(service)
    service.defer_task(task, now=datetime(2026, 12, 4, 14, 30))
    assert service.repo.get_task(task).current_state is TaskState.DEFERRED
    _, january = _successor_of(service, task)
    assert january.deadline == Deadline(date(2027, 1, 6))


def test_recurring_deadline_advances_after_automatic_grace_expiry(service):
    task = _monthly_payment(service)
    results = service.reconcile_recurrence(datetime(2026, 12, 4, 19, 1))
    assert results
    assert service.repo.get_task(task).current_state is TaskState.DEFERRED
    _, january = _successor_of(service, task)
    assert january.deadline == Deadline(date(2027, 1, 6))


def test_recurring_deadline_edit_and_clear_update_the_series_template(service):
    task = _monthly_payment(service)
    # Editing the current execution's Deadline reseeds the template.
    service.save_task_deadline(task, Deadline(date(2026, 12, 9), time(16, 0)))
    successor_id, january = _successor_of_after_completion(service, task)
    assert january.deadline == Deadline(date(2027, 1, 9), time(16, 0))
    # Clear the successor's Deadline: future materialization stops.
    service.save_task_deadline(successor_id, None)
    series = service.repo.get_series(successor_id)
    assert series.template_deadline_offset_days is None
    assert series.template_deadline_time is None
    service.complete_task(successor_id, now=datetime(2027, 1, 4, 14, 30))
    _, february = _successor_of(service, successor_id)
    assert february.deadline is None


def _successor_of_after_completion(service, task_id: str) -> tuple[str, object]:
    service.complete_task(task_id, now=datetime(2026, 12, 4, 14, 30))
    return _successor_of(service, task_id)


def test_recurring_deadline_keeps_an_optional_time(service):
    task = _monthly_payment(
        service, deadline=Deadline(date(2026, 12, 6), time(17, 45))
    )
    service.complete_task(task, now=datetime(2026, 12, 4, 14, 30))
    _, january = _successor_of(service, task)
    assert january.deadline == Deadline(date(2027, 1, 6), time(17, 45))


def test_retained_execution_deadline_edit_does_not_change_the_series_template(service):
    task = _monthly_payment(service)
    service.complete_task(task, now=datetime(2026, 12, 4, 14, 30))
    # The completed December execution is retained for seven days.
    service.save_task_deadline(task, Deadline(date(2026, 12, 10)))
    assert service.repo.get_task(task).deadline == Deadline(date(2026, 12, 10))
    series = service.repo.get_series(task)
    assert series.template_deadline_offset_days == 2
    _, january = _successor_of(service, task)
    assert january.deadline == Deadline(date(2027, 1, 6))


def test_calendar_visibility_follows_entity_lifecycle_state(service):
    ready = service.create_task("Ready deadline")
    service.save_task_deadline(ready, Deadline(_day(1)))
    completed = service.create_task("Completed deadline")
    service.save_task_deadline(completed, Deadline(_day(1)))
    service.complete_task(completed)
    deferred = service.create_task("Deferred deadline")
    service.save_task_deadline(deferred, Deadline(_day(1)))
    service.defer_task(deferred)

    active_project = service.create_project("Active project deadline")
    service.save_project_deadline(active_project, Deadline(_day(2)))
    stalled_project = service.create_project("Stalled project deadline")
    service.save_project_deadline(stalled_project, Deadline(_day(2)))
    service.stall_project(stalled_project)
    resolved_project = service.create_project("Resolved project deadline")
    service.save_project_deadline(resolved_project, Deadline(_day(2)))
    gate = service.create_condition("Resolution gate", evaluation_state=True)
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.PROJECT, resolved_project))
    service.confirm_project_resolution(resolved_project)
    shelved_project = service.create_project("Shelved project deadline")
    service.save_project_deadline(shelved_project, Deadline(_day(2)))
    service.shelve_project(shelved_project)

    start = datetime.combine(_day(-1), time.min)
    end = datetime.combine(_day(4), time.min)
    items = service.calendar_items(start, end)
    deadline_ids = {
        (item.target.kind, item.target.id)
        for item in items
        if item.kind == "deadline" and item.target is not None
    }
    assert (NodeKind.TASK, ready) in deadline_ids
    assert (NodeKind.TASK, completed) not in deadline_ids
    assert (NodeKind.TASK, deferred) not in deadline_ids
    assert (NodeKind.PROJECT, active_project) in deadline_ids
    # STALLED is an open Project state and stays on the Dashboard/Calendar.
    assert (NodeKind.PROJECT, stalled_project) in deadline_ids
    assert (NodeKind.PROJECT, resolved_project) not in deadline_ids
    assert (NodeKind.PROJECT, shelved_project) not in deadline_ids

    # Lifecycle transitions change visibility only; metadata is never erased.
    assert service.repo.get_task(completed).deadline == Deadline(_day(1), None)
    assert service.repo.get_task(deferred).deadline == Deadline(_day(1), None)
    assert service.repo.get_project(resolved_project).deadline == Deadline(_day(2), None)
    assert service.repo.get_project(shelved_project).deadline == Deadline(_day(2), None)


def test_calendar_deadline_is_all_day_and_time_is_optional(service):
    untimed = service.create_task("Untimed deadline")
    service.save_task_deadline(untimed, Deadline(_day(2)))
    timed = service.create_task("Timed deadline")
    service.save_task_deadline(timed, Deadline(_day(2), time(14, 45)))

    start = datetime.combine(_day(2), time.min)
    end = start + timedelta(days=1)
    items = {
        item.title: item
        for item in service.calendar_items(start, end)
        if item.kind == "deadline"
    }
    plain = items["Untimed deadline"]
    assert plain.all_day is True
    assert plain.has_time is False
    assert plain.start == datetime.combine(_day(2), time.min)
    assert plain.target == NodeRef(NodeKind.TASK, untimed)
    clocked = items["Timed deadline"]
    assert clocked.all_day is True
    assert clocked.has_time is True
    assert clocked.start == datetime.combine(_day(2), time(14, 45))
    # Deadlines are not Scheduled Blocks.
    assert "Deadline" in item_text(plain)
    assert "14:45" in item_text(clocked)
    assert "14:45" not in item_text(plain)
    assert item_tone(plain) == c("red")
    assert item_tone(clocked) == c("red")


def test_missing_a_deadline_has_no_lifecycle_consequences(service):
    task = service.create_task("Overdue task")
    service.save_task_deadline(task, Deadline(_day(-10), time(9, 0)))
    service.defer_task(service.create_task("Keep deferred alive"))  # unrelated noise
    view = service.load_view()
    assert view.snapshot.tasks[task].current_state is TaskState.READY
    # Reconciliation and the scheduler pulse never touch a missed Deadline.
    service.pulse()
    view = service.load_view()
    assert view.snapshot.tasks[task].current_state is TaskState.READY
    assert view.snapshot.tasks[task].deadline == Deadline(_day(-10), time(9, 0))
    # ...and the Task still completes normally.
    service.complete_task(task)
    assert service.repo.get_task(task).current_state is TaskState.COMPLETED

    project = service.create_project("Overdue project")
    service.save_project_deadline(project, Deadline(_day(-10)))
    gate = service.create_condition("Project gate", evaluation_state=True)
    service.connect(NodeRef(NodeKind.CONDITION, gate), NodeRef(NodeKind.PROJECT, project))
    view = service.load_view()
    # It becomes a normal resolution candidate; the past Deadline neither
    # resolves nor shelves it.
    assert view.snapshot.projects[project].current_state is ProjectState.ACTIVE
    assert project in [candidate.id for candidate in view.project_resolution_candidates]
    service.pulse()
    assert service.repo.get_project(project).current_state is ProjectState.ACTIVE


def test_deadline_dialog_keeps_time_optional(qapp):
    from PyQt6.QtCore import QDate, QTime

    from efos_app.ui.dialogs import DeadlineDialog

    dialog = DeadlineDialog(None)
    try:
        assert dialog.time_check.isChecked() is False
        assert dialog.time_edit.isEnabled() is False
        values = dialog.values()
        assert values["date"] == date.today()
        assert values["time"] is None
        assert dialog.deadline() == Deadline(date.today(), None)
        # Opting in supplies a time; opting out removes it again.
        dialog.time_check.setChecked(True)
        assert dialog.time_edit.isEnabled() is True
        dialog.date_edit.setDate(QDate(2030, 5, 6))
        dialog.time_edit.setTime(QTime(16, 45))
        assert dialog.deadline() == Deadline(date(2030, 5, 6), time(16, 45))
        dialog.time_check.setChecked(False)
        assert dialog.deadline() == Deadline(date(2030, 5, 6), None)
    finally:
        dialog.deleteLater()

    existing = DeadlineDialog(Deadline(date(2031, 2, 3), time(8, 0)))
    try:
        assert existing.time_check.isChecked() is True
        assert existing.deadline() == Deadline(date(2031, 2, 3), time(8, 0))
        existing._clear()
        assert existing.removed is True
        assert existing.deadline() is None
    finally:
        existing.deleteLater()


def test_active_deadline_count_only_counts_dashboard_entities(service):
    ready = service.create_task("Ready with deadline")
    service.save_task_deadline(ready, Deadline(_day(1)))
    without = service.create_task("Ready without deadline")
    completed = service.create_task("Completed with deadline")
    service.save_task_deadline(completed, Deadline(_day(1)))
    service.complete_task(completed)
    active_project = service.create_project("Active with deadline")
    service.save_project_deadline(active_project, Deadline(_day(1)))
    stalled_project = service.create_project("Stalled with deadline")
    service.save_project_deadline(stalled_project, Deadline(_day(1)))
    service.stall_project(stalled_project)
    shelved_project = service.create_project("Shelved with deadline")
    service.save_project_deadline(shelved_project, Deadline(_day(1)))
    service.shelve_project(shelved_project)

    view = service.load_view()
    entries = active_deadlines(view.snapshot)
    assert {ref.id for ref, _ in entries} == {ready, active_project, stalled_project}
    assert service.deadline_count(view) == 3
    # Workspace membership helpers share the same state rules.
    assert ref_in_dashboard(view.snapshot, NodeRef(NodeKind.TASK, ready)) is True
    assert ref_in_dashboard(view.snapshot, NodeRef(NodeKind.TASK, completed)) is False
    assert ref_in_registry(view.snapshot, NodeRef(NodeKind.TASK, completed)) is True
    assert ref_in_dashboard(view.snapshot, NodeRef(NodeKind.PROJECT, shelved_project)) is False
    assert ref_in_registry(view.snapshot, NodeRef(NodeKind.PROJECT, shelved_project)) is True
    assert deadline_visible(view.snapshot, NodeRef(NodeKind.PROJECT, stalled_project)) is True
    assert deadline_visible(view.snapshot, NodeRef(NodeKind.PROJECT, shelved_project)) is False
    assert without in view.snapshot.tasks
