"""Shared metadata inspector used by Manage, Registry, and the Flow canvas.

One component owns property editing, dependency attachment/removal, notes
(blur-save), lifecycle actions, and delegates temporal editing (Availability,
Schedule, Recurrence) to an attached TemporalDrawer.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from PyQt6.QtCore import QDateTime, QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCursor
from PyQt6.QtWidgets import (QDateTimeEdit, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QPlainTextEdit,
                             QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from ..errors import EFOSError
from ..formatting import deadline_span, fmt_date, fmt_datetime, schedule_span
from ..logic import availability_state_text, availability_summary, condition_truth_label, gate_summary
from ..models import NodeKind, NodeRef, ProjectState, Task, TaskState
from ..service import EFOSService, WorkspaceView
from .dialogs import AvailabilityDialog, DeadlineDialog, RecurrenceDialog, ScheduleConflictDialog, confirm_dialog
from .icons import icon
from .theme import c, fs, rgba, state_color, task_age_color
from .widgets import Badge, Divider, ElidedLabel, IconButton, SectionLabel

def _clear_layout(layout) -> None:  # type: ignore[no-untyped-def]
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        child = item.layout()
        if widget is not None:
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        elif child is not None: _clear_layout(child)

class NoteEdit(QPlainTextEdit):
    focus_lost = pyqtSignal()

    def focusOutEvent(self, event):  # type: ignore[no-untyped-def]
        super().focusOutEvent(event)
        self.focus_lost.emit()

class _ClickRaiseFrame(QFrame):
    """QFrame that raises itself to the top of its sibling stack on any mouse press."""

    def _enable_click_raise(self) -> None:
        self.installEventFilter(self)
        for child in self.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # type: ignore[no-untyped-def]
        if event.type() == QEvent.Type.ChildAdded and isinstance(event.child(), QWidget):
            event.child().installEventFilter(self)
        elif event.type() == QEvent.Type.MouseButtonPress:
            self.raise_()
        return super().eventFilter(watched, event)

class TemporalDrawer(_ClickRaiseFrame):
    """Slide-out drawer holding Availability, Schedule, Recurrence, and Deadline."""

    mutated = pyqtSignal(str)
    toast_requested = pyqtSignal(str, str)
    closed = pyqtSignal()

    def __init__(self, service: EFOSService, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("TemporalDrawer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"#TemporalDrawer {{ background: {c('surface')}; "
            f"border: 1px solid {c('border_hi')}; border-radius: 12px; }}"
        )
        self.service = service
        self.view: WorkspaceView | None = None
        self.ref: NodeRef | None = None
        self._schedule_start: QDateTimeEdit | None = None
        self._schedule_end: QDateTimeEdit | None = None
        self.setFixedWidth(360)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        top = QHBoxLayout()
        top.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon("calendar", c("accent"), 15).pixmap(15, 15))
        top.addWidget(glyph)
        eyebrow = QLabel("TEMPORAL")
        eyebrow.setProperty("role", "eyebrow")
        eyebrow.setStyleSheet(f"color: {c('accent')}; font-size: {fs(11)}px; font-weight: 700; letter-spacing: 0.8px;")
        top.addWidget(eyebrow)
        top.addStretch(1)
        close_btn = IconButton("close", "Close temporal drawer")
        close_btn.clicked.connect(self._close_drawer)
        top.addWidget(close_btn)
        outer.addLayout(top)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(10)
        outer.addLayout(self.body)
        width_strut = QWidget()
        width_strut.setFixedSize(328, 0)
        outer.addWidget(width_strut)
        self.hide()
        self._enable_click_raise()

    def _close_drawer(self) -> None:
        self.hide()
        self.closed.emit()

    def set_context(self, ref: NodeRef | None, view: WorkspaceView | None) -> None:
        self.ref = ref
        self.view = view
        if ref is None or view is None or ref.kind not in (NodeKind.TASK, NodeKind.PROJECT):
            if self.isVisible(): self._close_drawer()
            return
        if ref.kind is NodeKind.TASK:
            task = view.snapshot.tasks.get(ref.id)
            if task is None:
                if self.isVisible(): self._close_drawer()
                return
            self.render(task)
            return
        project = view.snapshot.projects.get(ref.id)
        if project is None:
            if self.isVisible(): self._close_drawer()
            return
        self.render_project(project)

    def render(self, task: Task) -> None:
        _clear_layout(self.body)
        self._schedule_start = None
        self._schedule_end = None

        if task.current_state.is_active:
            # 1. Availability
            avail_header = SectionLabel("Availability")
            self.body.addWidget(avail_header)

            now = datetime.now()
            if task.has_custom_availability:
                availability_line = (
                    f"{availability_summary(task.availability)} · "
                    f"{availability_state_text(task.availability, now)}"
                )
            else: availability_line = "24/7 — always available"

            avail_row = QHBoxLayout()
            avail_row.setSpacing(6)
            avail_label = _wrap_label(QLabel(availability_line))
            avail_label.setStyleSheet(
                f"color: {c('text_soft') if task.has_custom_availability else c('faint')}; "
                f"font-size: {fs(10)}px;"
            )
            avail_row.addWidget(avail_label, 1)
            edit_availability = QPushButton("Edit…")
            edit_availability.clicked.connect(lambda _=False, tid=task.id: self._edit_availability(tid))
            avail_row.addWidget(edit_availability)
            self.body.addLayout(avail_row)

            # 2. Schedule
            self.body.addWidget(Divider())
            self.body.addWidget(SectionLabel("Schedule"))
            self._schedule_start = QDateTimeEdit()
            self._schedule_end = QDateTimeEdit()
            for edit in (self._schedule_start, self._schedule_end):
                edit.setCalendarPopup(True)
                edit.setDisplayFormat("MMM d, yyyy HH:mm")
                edit.setMinimumHeight(32)
            start = task.scheduled_start or datetime.now().replace(minute=0, second=0, microsecond=0)
            end = task.scheduled_end or (start + timedelta(hours=1))
            self._schedule_start.setDateTime(QDateTime(start))
            self._schedule_end.setDateTime(QDateTime(end))
            self.body.addWidget(_kv_widget("Start", self._schedule_start))
            self.body.addWidget(_kv_widget("End", self._schedule_end))
            sched_row = QHBoxLayout()
            sched_row.setSpacing(7)
            save = QPushButton("Save schedule")
            save.setProperty("variant", "primary")
            save.clicked.connect(lambda _=False, tid=task.id: self._save_schedule(tid))
            sched_row.addWidget(save)
            clear = QPushButton("Clear")
            clear.setEnabled(task.has_schedule and not task.is_recurring)
            clear.setToolTip(
                "Remove the recurrence before clearing a recurring execution's schedule."
                if task.is_recurring
                else "Clear this schedule"
            )
            clear.clicked.connect(lambda _=False, tid=task.id: self._clear_schedule(tid))
            sched_row.addWidget(clear)
            sched_row.addStretch(1)
            self.body.addLayout(sched_row)
            self.body.addWidget(Divider())

        # 3. Recurrence
        self.body.addWidget(SectionLabel("Recurrence"))
        rec_row = QHBoxLayout()
        rec_row.setSpacing(6)
        is_recurring = task.recurrence is not None
        summary = _wrap_label(QLabel(task.recurrence.summary() if is_recurring else "Not recurring"))
        summary.setStyleSheet(
            f"color: {c('text_soft') if is_recurring else c('faint')}; "
            f"font-size: {fs(10)}px;"
        )
        rec_row.addWidget(summary, 1)
        is_current_execution = (
            is_recurring
            and task.recurrence is not None
            and task.recurrence.current_task_id == task.id
        )
        if not is_recurring or is_current_execution:
            can_configure_rec = is_recurring or task.has_schedule
            edit_rec = QPushButton("Edit…" if is_recurring else "Set recurrence…")
            edit_rec.setEnabled(can_configure_rec)
            edit_rec.setToolTip(
                "Configure how this Task repeats"
                if can_configure_rec
                else "Save a Schedule first before setting recurrence."
            )
            edit_rec.clicked.connect(lambda _=False, tid=task.id: self._edit_recurrence(tid))
            rec_row.addWidget(edit_rec)
        if is_current_execution:
            clear_rec = IconButton("close", "Remove recurrence", size=12)
            clear_rec.setFixedSize(26, 26)
            clear_rec.clicked.connect(lambda _=False, tid=task.id: self._remove_recurrence(tid))
            rec_row.addWidget(clear_rec)
        self.body.addLayout(rec_row)
        if is_recurring and task.recurrence is not None:
            series = task.recurrence
            lines = [
                f"Grace period · 4 hours after the scheduled window ends "
                f"(auto-deferred if not completed).",
                f"Series totals · {series.completed_count} completed · "
                f"{series.deferred_count} deferred.",
            ]
            if task.current_state.is_active and task.scheduled_end is not None:
                lines.append(
                    f"Auto-defer at · "
                    f"{fmt_datetime(task.scheduled_end + timedelta(hours=4))}"
                )
            if task.current_state.is_terminal:
                stamp = task.recurrence_finalize_at
                lines.append(
                    f"Seven-day correction · until {fmt_datetime(stamp)}"
                    if stamp is not None
                    else "Seven-day correction · period ended"
                )
            elif series.next_occurrence_at is not None:
                lines.append(f"Next execution · {fmt_datetime(series.next_occurrence_at)}")
            detail = _wrap_label(QLabel("\n".join(lines)))
            detail.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
            self.body.addWidget(detail)

        # 4. Deadline — every Task carries an optional Deadline. On a recurring
        # Task the current execution's Deadline also seeds the Series template.
        self.body.addWidget(Divider())
        self.body.addWidget(SectionLabel("Deadline"))
        row = QHBoxLayout()
        row.setSpacing(6)
        line = _wrap_label(QLabel(deadline_span(task.deadline)))
        line.setStyleSheet(
            f"color: {c('text_soft') if task.deadline else c('faint')}; "
            f"font-size: {fs(10)}px;"
        )
        row.addWidget(line, 1)
        edit_deadline = QPushButton("Edit…" if task.deadline else "Set deadline…")
        edit_deadline.clicked.connect(lambda _=False, tid=task.id: self._edit_task_deadline(tid))
        row.addWidget(edit_deadline)
        if task.deadline is not None:
            clear_deadline = IconButton("close", "Clear deadline", size=12)
            clear_deadline.setFixedSize(26, 26)
            clear_deadline.clicked.connect(lambda _=False, tid=task.id: self._clear_task_deadline(tid))
            row.addWidget(clear_deadline)
        self.body.addLayout(row)
        if is_recurring and is_current_execution:
            deadline_hint = (
                "Target date for this execution. Changes also update the Series "
                "template, so each successor Deadline advances with its occurrence."
            )
        elif is_recurring:
            deadline_hint = (
                "Retained execution deadline. Editing it does not change the "
                "Series template used by future executions."
            )
        else:
            deadline_hint = (
                "Optional target date, independent of the Schedule. Missing it "
                "never changes Status."
            )
        hint = _wrap_label(QLabel(deadline_hint))
        hint.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
        self.body.addWidget(hint)
        self.body.activate()
        self.adjustSize()

    def render_project(self, project) -> None:  # type: ignore[no-untyped-def]
        """Projects carry only a Deadline in the Temporal Drawer."""
        _clear_layout(self.body)
        self._schedule_start = None
        self._schedule_end = None
        self.body.addWidget(SectionLabel("Deadline"))
        row = QHBoxLayout()
        row.setSpacing(6)
        line = _wrap_label(QLabel(deadline_span(project.deadline)))
        line.setStyleSheet(
            f"color: {c('text_soft') if project.deadline else c('faint')}; "
            f"font-size: {fs(10)}px;"
        )
        row.addWidget(line, 1)
        edit_deadline = QPushButton("Edit…" if project.deadline else "Set deadline…")
        edit_deadline.clicked.connect(lambda _=False, pid=project.id: self._edit_project_deadline(pid))
        row.addWidget(edit_deadline)
        if project.deadline is not None:
            clear_deadline = IconButton("close", "Clear deadline", size=12)
            clear_deadline.setFixedSize(26, 26)
            clear_deadline.clicked.connect(lambda _=False, pid=project.id: self._clear_project_deadline(pid))
            row.addWidget(clear_deadline)
        self.body.addLayout(row)
        hint = _wrap_label(
            QLabel(
                "Projects have no Schedule or Availability. The Deadline is "
                "informational: it never resolves or shelves the Project."
            )
        )
        hint.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
        self.body.addWidget(hint)
        self.body.activate()
        self.adjustSize()

    # --------------------------------------------------------------- handlers
    def _edit_availability(self, task_id: str) -> None:
        task = self.view.snapshot.tasks.get(task_id) if self.view else None
        if task is None: return
        dialog = AvailabilityDialog(task.availability, self)
        if not dialog.exec(): return
        try: self.service.save_task_availability(task_id, dialog.values())
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Availability saved · Status unchanged")

    def _edit_task_deadline(self, task_id: str) -> None:
        task = self.view.snapshot.tasks.get(task_id) if self.view else None
        if task is None: return
        dialog = DeadlineDialog(task.deadline, self, entity_noun="Task")
        if not dialog.exec(): return
        try: self.service.save_task_deadline(task_id, dialog.deadline())
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Deadline cleared" if dialog.removed else "Deadline saved · metadata only")

    def _clear_task_deadline(self, task_id: str) -> None:
        try: self.service.save_task_deadline(task_id, None)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Deadline cleared")

    def _edit_project_deadline(self, project_id: str) -> None:
        project = self.view.snapshot.projects.get(project_id) if self.view else None
        if project is None: return
        dialog = DeadlineDialog(project.deadline, self, entity_noun="Project")
        if not dialog.exec(): return
        try: self.service.save_project_deadline(project_id, dialog.deadline())
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Deadline cleared" if dialog.removed else "Deadline saved · metadata only")

    def _clear_project_deadline(self, project_id: str) -> None:
        try: self.service.save_project_deadline(project_id, None)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Deadline cleared")

    def _read_schedule(self) -> tuple[datetime | None, datetime | None]:
        if not self._schedule_start or not self._schedule_end: return None, None
        return (self._schedule_start.dateTime().toPyDateTime(), self._schedule_end.dateTime().toPyDateTime())

    def _save_schedule(self, task_id: str) -> None:
        start, end = self._read_schedule()
        if start is None or end is None: return
        if end <= start:
            self.toast_requested.emit("Schedule end must be after its start.", "error")
            return
        try: conflicts = self.service.schedule_collisions(start, end, exclude_task_id=task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        if conflicts:
            dialog = ScheduleConflictDialog(conflicts, self)
            if not dialog.exec() or not dialog.force: return
        try: self.service.save_task_schedule(task_id, start, end)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Schedule saved")

    def _clear_schedule(self, task_id: str) -> None:
        try: self.service.save_task_schedule(task_id, None, None)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Schedule cleared")

    def _edit_recurrence(self, task_id: str) -> None:
        task = self.view.snapshot.tasks.get(task_id) if self.view else None
        if task is None or task.scheduled_start is None or task.scheduled_end is None:
            self.toast_requested.emit("Save a Schedule first before setting recurrence.", "error")
            return
        start, end = task.scheduled_start, task.scheduled_end
        if end <= start:
            self.toast_requested.emit("Schedule End must be after Start before setting recurrence.", "error")
            return
        rule = self.service.get_rule(task_id)
        dialog = RecurrenceDialog(rule, self, window_start=start, window_end=end)
        if not dialog.exec(): return
        values = dialog.values()
        try:
            if values["removed"]:
                self.service.delete_rule(task_id)
                self.mutated.emit("Recurrence removed")
                return
            self.service.save_rule(task_id, frequency=values["frequency"], interval=values["interval"], by_day=values["by_day"],
                                   by_month=values["by_month"], by_month_day=values["by_month_day"], occurrence_count=values["occurrence_count"],
                                   until_date=values["until_date"], reset_hour=start.hour, reset_minute=start.minute,
                                   end_hour=end.hour, end_minute=end.minute)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Recurrence saved")

    def _remove_recurrence(self, task_id: str) -> None:
        if not confirm_dialog(
            self,
            "Remove recurrence?",
            "Future executions stop. The current Task remains, and retained "
            "executions become ordinary historical Tasks.",
            confirm_text="Remove",
        ): return
        try: self.service.delete_rule(task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Recurrence removed")

class FlowGuideDrawer(_ClickRaiseFrame):
    """Drop-down guide card explaining the dependency model and canvas gestures."""
    closed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("FlowGuideDrawer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            f"#FlowGuideDrawer {{ background: {c('surface')}; "
            f"border: 1px solid {c('border_hi')}; border-radius: 12px; }}"
        )
        self.setFixedWidth(360)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 14)
        outer.setSpacing(6)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        top = QHBoxLayout()
        top.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon("help", c("accent"), 15).pixmap(15, 15))
        top.addWidget(glyph)
        eyebrow = QLabel("CANVAS & MODEL GUIDE")
        eyebrow.setProperty("role", "eyebrow")
        eyebrow.setStyleSheet(f"color: {c('accent')}; font-size: {fs(11)}px; font-weight: 700; letter-spacing: 0.8px;")
        top.addWidget(eyebrow)
        top.addStretch(1)
        close_btn = IconButton("close", "Close guide")
        close_btn.clicked.connect(self._close)
        top.addWidget(close_btn)
        outer.addLayout(top)
        outer.addSpacing(2)
        outer.addWidget(SectionLabel("Dependency model"))
        model = QLabel(
            "Dependencies are flat and conjunctive. A Precondition is an external "
            "three-valued fact. A Prerequisite is an internal entity state: a source "
            "Task must be completed, or a source Project resolved. Every attached "
            "dependency must pass; no manual status override exists."
        )
        model.setWordWrap(True)
        model.setFixedWidth(328)
        model.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
        outer.addWidget(model)
        outer.addSpacing(6)
        outer.addWidget(SectionLabel("Canvas gestures"))
        guide = QLabel(
            "1. Draw a Prerequisite: drag a Task or Project node to a downstream "
            "Task or Project target.\n"
            "2. Draw a Precondition: drag a Condition node to a Task or Project "
            "target.\n"
            "3. Directionality: every arrow is an operational execution path. A "
            "source node contributes directly to a target node's status or "
            "resolution."
        )
        guide.setWordWrap(True)
        guide.setFixedWidth(328)
        guide.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
        outer.addWidget(guide)
        gestures = QLabel(
            "Wheel: zoom · Middle-drag: pan · Double-click an edge or press Delete: "
            "remove a dependency · Drag from the right-hand port to connect."
        )
        gestures.setWordWrap(True)
        gestures.setFixedWidth(328)
        gestures.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
        outer.addWidget(gestures)
        self.hide()
        self._enable_click_raise()

    def _close(self) -> None:
        self.hide()
        self.closed.emit()

class InspectorPanel(QFrame):
    mutated = pyqtSignal(str)
    toast_requested = pyqtSignal(str, str)
    closed = pyqtSignal()
    temporal_drawer_toggled = pyqtSignal(bool)

    def __init__(self, service: EFOSService, *, docs: bool = False, closeable: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Inspector")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.service = service
        self.docs = docs
        self.closeable = closeable
        self.view: WorkspaceView | None = None
        self.ref: NodeRef | None = None
        self._note_edit: NoteEdit | None = None
        self.name_edit: QLineEdit | None = None
        self._saved_note = ""
        self._note_dirty = False
        self._loading = False
        self._drawer: TemporalDrawer | None = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(self.scroll, 1)
        self.host = QWidget()
        self.host.setMinimumWidth(0)
        self.host.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.content = QVBoxLayout(self.host)
        self.content.setContentsMargins(18, 16, 18, 18)
        self.content.setSpacing(12)
        self.content.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
        self.scroll.setWidget(self.host)
        # Bottom-left toggle bar for the slide-out TemporalDrawer
        self.drawer_bar = QFrame()
        self.drawer_bar.setStyleSheet(f"border-top: 1px solid {c('border')}; background: {c('surface')};")
        bar_layout = QHBoxLayout(self.drawer_bar)
        bar_layout.setContentsMargins(10, 6, 12, 6)
        bar_layout.setSpacing(6)
        self.drawer_button = IconButton("calendar", "Toggle temporal drawer", size=16)
        self.drawer_button.setCheckable(True)
        self.drawer_button.setFixedSize(28, 28)
        self.drawer_button.clicked.connect(self._toggle_drawer)
        bar_layout.addWidget(self.drawer_button)
        self.drawer_label = QLabel("Temporal")
        self.drawer_label.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px; font-weight: 600;")
        bar_layout.addWidget(self.drawer_label)
        bar_layout.addStretch(1)
        self.drawer_bar.hide()
        outer.addWidget(self.drawer_bar)
        self.setMinimumWidth(360)
        self.setMaximumWidth(420)
        self._empty()

    def attach_temporal_drawer(self, drawer: TemporalDrawer) -> None:
        """Bind a slide-out TemporalDrawer hosted in the parent workspace."""
        self._drawer = drawer
        drawer.mutated.connect(self.mutated)
        drawer.toast_requested.connect(self.toast_requested)
        drawer.closed.connect(self._on_drawer_closed)
        drawer.set_context(self.ref, self.view)
        self._sync_drawer_bar()

    def _toggle_drawer(self, checked: bool) -> None:
        if self._drawer is None: return
        self.commit_note(announce=False)
        if checked:
            self._drawer.set_context(self.ref, self.view)
            self._drawer.show()
            self._drawer.adjustSize()
            self._drawer.raise_()
        else: self._drawer.hide()
        self.temporal_drawer_toggled.emit(checked)

    def _on_drawer_closed(self) -> None:
        self.drawer_button.setChecked(False)
        self.temporal_drawer_toggled.emit(False)

    def _sync_drawer_bar(self) -> None:
        visible = (
            self._drawer is not None
            and self.ref is not None
            and self.ref.kind in (NodeKind.TASK, NodeKind.PROJECT)
        )
        self.drawer_bar.setVisible(visible)
        if self._drawer is not None:
            if not visible and self._drawer.isVisible(): self._drawer.hide()
            self.drawer_button.setChecked(self._drawer.isVisible())

# ------------------------------------------------------------------ state
    def _empty(self) -> None:
        _clear_layout(self.content)
        self.name_edit = None
        self._note_edit = None
        self._note_dirty = False
        self._sync_drawer_bar()
        self.content.addSpacing(40)
        mark = QLabel()
        mark.setPixmap(icon("task", c("faint"), 30).pixmap(30, 30))
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.content.addWidget(mark)
        title = QLabel("No record selected")
        title.setProperty("role", "h2")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setMinimumWidth(0)
        self.content.addWidget(title)
        hint = _wrap_label(QLabel("Select a task, project, or condition to inspect and edit its metadata."))
        hint.setProperty("role", "muted")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.content.addWidget(hint)
        self.content.addStretch(1)

    def set_ref(self, ref: NodeRef | None, view: WorkspaceView | None = None) -> None:
        if ref is None:
            self.commit_note()
            self.ref = None
            self._empty()
            return
        if self.ref == ref and view is not None and self.view is not view:
            if self._note_edit is not None and self._note_edit.hasFocus():
                self.view = view
                return
        if self.ref != ref: self.commit_note()
        self.ref = ref
        if view is not None: self.view = view
        self.render()

    def set_view(self, view: WorkspaceView, ref: NodeRef | None = None) -> None:
        if ref is not None and ref != self.ref:
            self.set_ref(ref, view)
            return
        self.view = view
        if self._note_edit is not None and self._note_edit.hasFocus(): return
        if self._note_dirty: self.commit_note(announce=False)
        if self.name_edit is not None and self.name_edit.hasFocus(): return
        if self.ref is None: self._empty()
        else: self.render()
# ------------------------------------------------------------------ notes
    def has_pending_note(self) -> bool: return bool(self._note_dirty and self._note_edit is not None)

    def commit_note(self, *, announce: bool = True) -> bool:
        if self.ref is None or self._note_edit is None: return True
        if not self._note_dirty: return True
        text = self._note_edit.toPlainText()
        if not text.strip():
            self._loading = True
            self._note_edit.setPlainText(self._saved_note)
            self._loading = False
            self._note_dirty = False
            if announce: self.toast_requested.emit("Empty note edits are not saved. Use the trash icon to delete.", "info")
            return True
        try: saved = self.service.save_note(self.ref, text)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return False
        if saved:
            self._saved_note = text
            self._note_dirty = False
            if announce: self.toast_requested.emit("Note saved", "success")
        return True

    def _note_changed(self) -> None:
        if not self._loading: self._note_dirty = True

    def _delete_note(self) -> None:
        if self.ref is None: return
        if not confirm_dialog(self, "Delete note?", "The saved note content will be removed permanently."): return
        try: self.service.delete_note(self.ref)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self._saved_note = ""
        self._note_dirty = False
        if self._note_edit is not None:
            self._loading = True
            self._note_edit.setPlainText("")
            self._loading = False
        self.mutated.emit("Note deleted")
# ------------------------------------------------------------------ render
    def render(self) -> None:
        if self.ref is None or self.view is None:
            self._empty()
            return
        if self._note_edit is not None and self._note_edit.hasFocus(): return
        if self._note_dirty: self.commit_note(announce=False)
        self._loading = True
        try:
            _clear_layout(self.content)
            self.name_edit = None
            self._note_edit = None
            self._note_dirty = False
            if self.ref.kind is NodeKind.TASK:
                self._render_task()
                self._render_unlocks()
            elif self.ref.kind is NodeKind.PROJECT:
                self._render_project()
                self._render_unlocks()
            else: self._render_condition()
            self._render_notes()
            self._render_delete_for_ref()
            self.content.addStretch(1)
            self._sync_drawer_bar()
            if self._drawer is not None:
                self._drawer.set_context(self.ref, self.view)
                if self._drawer.isVisible(): QTimer.singleShot(0, lambda: self.temporal_drawer_toggled.emit(True))
        finally: self._loading = False
# ------------------------------------------------------------------ header
    def _header(self, title: str, kind_text: str, state: str | None, tone: str,
                kind_key: str = "task", custom_color: str | None = None) -> QWidget:
        frame = QWidget()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        kind_color = custom_color or c(kind_key)
        self._badge: Badge | None = None
        top = QHBoxLayout()
        top.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon(kind_key, kind_color, 16).pixmap(16, 16))
        top.addWidget(glyph)
        eyebrow = QLabel(kind_text)
        eyebrow.setProperty("role", "eyebrow")
        eyebrow.setStyleSheet(
            f"color: {kind_color}; font-size: {fs(12)}px; "
            f"font-weight: 700; letter-spacing: 0.8px;"
        )
        top.addWidget(eyebrow)
        top.addStretch(1)
        if state is not None:
            self._badge = Badge(state.upper(), tone)
            top.addWidget(self._badge)
        if self.closeable:
            close = IconButton("close", "Close inspector", size=14)
            close.setFixedSize(24, 24)
            close.clicked.connect(self.closed)
            top.addWidget(close)
        layout.addLayout(top)
        self.name_label = _wrap_label(QLabel(title))
        self.name_label.setCursor(QCursor(Qt.CursorShape.IBeamCursor))
        self.name_label.setToolTip("Click to rename")
        self.name_label.setStyleSheet(
            f"QLabel {{ background: transparent; border: 1px solid transparent; border-radius: 6px; "
            f"color: {c('text')}; font-size: {fs(17)}px; font-weight: 650; padding: 3px 4px; }}"
            f"QLabel:hover {{ border-color: {c('border')}; }}"
        )
        self.name_edit = QLineEdit(title)
        self.name_edit.setStyleSheet(
            f"QLineEdit {{ background: {c('input')}; border: 1px solid {c('accent')}; "
            f"color: {c('text')}; font-size: {fs(17)}px; font-weight: 650; padding: 3px 4px; }}"
        )
        self.name_edit.hide()

        def _start_rename(event) -> None:  # type: ignore[no-untyped-def]
            if self.name_edit is not None:
                self.name_label.hide()
                self.name_edit.show()
                self.name_edit.setFocus()
                self.name_edit.selectAll()
            event.accept()

        self.name_label.mousePressEvent = _start_rename  # type: ignore[method-assign]
        self.name_edit.editingFinished.connect(self._rename)
        layout.addWidget(self.name_label)
        layout.addWidget(self.name_edit)
        return frame

    def _rename(self) -> None:
        if self.ref is None or self.view is None or self.name_edit is None: return
        name = self.name_edit.text().strip()
        current = self.view.snapshot.get_name(self.ref)
        if self.name_edit is not None and self.name_edit.isVisible():
            self.name_edit.hide()
            self.name_label.show()
        if name == current: return
        if not name:
            self.name_edit.setText(current)
            self.toast_requested.emit("Name cannot be empty.", "error")
            return
        self.commit_note()
        try:
            if self.ref.kind is NodeKind.TASK: self.service.update_task(self.ref.id, name=name)
            elif self.ref.kind is NodeKind.PROJECT: self.service.update_project(self.ref.id, name=name)
            else:
                condition = self.view.snapshot.conditions[self.ref.id]
                self.service.update_condition(self.ref.id, display_name=name, evaluation_state=condition.evaluation_state)
        except EFOSError as exc:
            self.name_edit.setText(current)
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Record renamed")

# ------------------------------------------------------------------ task
    def _render_task(self) -> None:
        assert self.ref is not None and self.view is not None
        task = self.view.snapshot.tasks.get(self.ref.id)
        if task is None:
            self._empty()
            return
        accent = task_age_color(task)
        self.content.addWidget(self._header(task.name, "TASK", task.current_state.value, task.current_state.value, kind_key="task", custom_color=accent))
        if task.current_state is TaskState.COMPLETED and self._badge is not None:
            self._badge.setStyleSheet(
                f"color: {accent}; background: {rgba(accent, 0.12)}; "
                f"border: 1px solid {rgba(accent, 0.28)};"
            )
        status = self.view.evaluation.task_status(task.id)

        # 1. Primary lifecycle actions right under the status badge
        actions = QHBoxLayout()
        actions.setSpacing(7)
        if task.current_state is TaskState.READY:
            complete = QPushButton("Complete task")
            complete.setProperty("variant", "primary")
            complete.setIcon(icon("check", "#FFFFFF", 14))
            before_start = bool(
                task.is_recurring
                and task.scheduled_start is not None
                and datetime.now() < task.scheduled_start
            )
            complete.setEnabled(status.ready and not before_start)
            complete.setToolTip(
                "A recurring execution cannot be completed before its scheduled start time."
                if before_start
                else "Complete this execution"
            )
            complete.clicked.connect(lambda: self._complete_task(task.id))
            actions.addWidget(complete)
        actions.addStretch(1)
        if task.current_state.is_active:
            defer = QPushButton("Defer task")
            defer.clicked.connect(lambda: self._defer_task(task.id))
            actions.addWidget(defer)
        if task.is_recurring and task.current_state is TaskState.DEFERRED:
            correct = QPushButton("Correct to completed")
            correct.setProperty("variant", "primary")
            correct.setToolTip(
                "Correct the recorded outcome inside the seven-day retention period. "
                "This does not create another successor."
            )
            correct.clicked.connect(lambda: self._correct_execution(task.id))
            actions.addWidget(correct)
        if task.current_state in (TaskState.COMPLETED, TaskState.DEFERRED) and not task.is_recurring:
            reopen = QPushButton("Reopen")
            reopen.setProperty("variant", "primary")
            reopen.clicked.connect(lambda: self._reopen_task(task.id))
            actions.addWidget(reopen)
        self.content.addLayout(actions)

        # 2. Core metadata summary (temporal editors live in TemporalDrawer)
        meta: list[tuple[str, str]] = []
        if task.has_custom_availability: meta.append(("Availability", availability_summary(task.availability)))
        meta.append(("Schedule", schedule_span(task)))
        if task.deadline is not None: meta.append(("Deadline", deadline_span(task.deadline)))
        series = task.recurrence
        if series is None: meta.append(("Recurrence", "Not recurring"))
        else:
            meta.append(("Recurrence", series.summary()))
            meta.append(("Grace period", "4 hours"))
            if task.current_state.is_terminal:
                meta.append(
                    (
                        "Correction",
                        f"Seven days · until {fmt_datetime(task.recurrence_finalize_at)}"
                        if task.recurrence_finalize_at is not None
                        else "Seven days · period ended",
                    )
                )
            meta.append(
                (
                    "Series totals",
                    f"{series.completed_count} completed · "
                    f"{series.deferred_count} deferred",
                )
            )
        meta.append(("Created", fmt_date(task.created_at)))
        if task.current_state is TaskState.COMPLETED and task.completed_at is not None: meta.append(("Completed", fmt_datetime(task.completed_at)))
        for key, value in meta: self.content.addWidget(_kv(key, value))
        self._render_dependencies()

    def _complete_task(self, task_id: str) -> None:
        self.commit_note()
        try: self.service.complete_task(task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Task completed")

    def _defer_task(self, task_id: str) -> None:
        self.commit_note()
        try: self.service.defer_task(task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Task deferred")

    def _correct_execution(self, task_id: str) -> None:
        self.commit_note()
        try: self.service.correct_execution(task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Outcome corrected · series totals update at finalization")

    def _reopen_task(self, task_id: str) -> None:
        try: self.service.reopen_task(task_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Task reopened · dependencies re-evaluated")
# --------------------------------------------------------------- project
    def _render_project(self) -> None:
        assert self.ref is not None and self.view is not None
        project = self.view.snapshot.projects.get(self.ref.id)
        if project is None:
            self._empty()
            return
        self.content.addWidget(
            self._header(project.name, "PROJECT", project.current_state.value, project.current_state.value, kind_key="project")
        )

        actions = QHBoxLayout()
        actions.setSpacing(7)
        if project.current_state in (ProjectState.ACTIVE, ProjectState.STALLED):
            shelve = QPushButton("Shelve project")
            shelve.clicked.connect(lambda _=False, pid=project.id: self._shelve(pid))
            actions.addWidget(shelve)
        if project.current_state is ProjectState.ACTIVE:
            stall = QPushButton("Mark stalled")
            stall.clicked.connect(lambda _=False, pid=project.id: self._stall(pid))
            actions.addWidget(stall)
        if project.current_state in (ProjectState.SHELVED, ProjectState.STALLED):
            activate = QPushButton("Reactivate" if project.current_state is ProjectState.STALLED else "Unshelve")
            activate.setProperty("variant", "primary")
            activate.clicked.connect(lambda _=False, pid=project.id: self._activate(pid, project.current_state))
            actions.addWidget(activate)
        if project.current_state is ProjectState.RESOLVED:
            reopen = QPushButton("Reopen project")
            reopen.setProperty("variant", "primary")
            reopen.clicked.connect(lambda _=False, pid=project.id: self._reopen_project(pid))
            actions.addWidget(reopen)
        actions.addStretch(1)
        self.content.addLayout(actions)

        undefined = project.resolution_conditions_unknown
        if undefined:
            banner = _wrap_label(
                QLabel(
                    "Requirements undefined — attach at least one precondition or "
                    "prerequisite to enable automatic resolution."
                )
            )
            banner.setStyleSheet(
                f"color: {c('amber')}; background: {rgba('amber', 0.07)}; "
                f"border: 1px solid {rgba('amber', 0.24)}; border-radius: 8px; "
                f"padding: 8px 10px; font-size: {fs(10)}px;"
            )
            self.content.addWidget(banner)

        requirements = (
            "Undefined · dependency required"
            if undefined
            else gate_summary(self.view.snapshot, self.view.evaluation, self.ref)
        )
        meta = [("Requirements", requirements)]
        if project.deadline is not None: meta.append(("Deadline", deadline_span(project.deadline)))
        meta.append(("Created", fmt_date(project.created_at)))
        for key, value in meta: self.content.addWidget(_kv(key, value))
        self._render_dependencies()

    def _shelve(self, project_id: str) -> None:
        self.commit_note()
        try: self.service.shelve_project(project_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Project shelved")

    def _stall(self, project_id: str) -> None:
        try: self.service.stall_project(project_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Project marked stalled")

    def _activate(self, project_id: str, state: ProjectState) -> None:
        try:
            if state is ProjectState.SHELVED: self.service.unshelve_project(project_id)
            else: self.service.reactivate_project(project_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Project reactivated · dependencies re-evaluated")

    def _reopen_project(self, project_id: str) -> None:
        if not confirm_dialog(
            self,
            "Reopen project?",
            "Old satisfied dependencies will be cleared and requirements reset to Undefined so the project stays active.",
            confirm_text="Reopen",
        ): return
        try: self.service.reopen_project(project_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Project reopened · requirements reset to Undefined")
# ------------------------------------------------------------- condition
    def _render_condition(self) -> None:
        assert self.ref is not None and self.view is not None
        condition = self.view.snapshot.conditions.get(self.ref.id)
        if condition is None:
            self._empty()
            return
        value = self.view.evaluation.condition_value(condition.id)
        self.content.addWidget(
            self._header(condition.display_name, "CONDITION · EXTERNAL FACT", condition_truth_label(value),
                         "true" if value is True else ("false" if value is False else "unknown"), kind_key="condition")
        )
        self.content.addWidget(_kv("Created", fmt_date(condition.created_at)))
        attached = self.view.snapshot.attached_preconditions(condition.id)
        self.content.addWidget(_kv("Attached targets", str(len(attached))))
        self.content.addWidget(SectionLabel("Manual evaluation"))
        row = QHBoxLayout()
        row.setSpacing(6)
        for label, tone, target in (("TRUE", "green", True), ("FALSE", "red", False), ("UNKNOWN", "muted", None)):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setChecked(value is target)
            button.setStyleSheet(
                f"QPushButton {{ color: {c(tone)}; font-weight: 700; font-size: {fs(10)}px; }}"
                f"QPushButton:checked {{ background: {rgba(tone, 0.14)}; "
                f"border-color: {c(tone)}; }}"
            )
            button.clicked.connect(lambda _=False, cid=condition.id, v=target: self._set_condition(cid, v))
            row.addWidget(button)
        row.addStretch(1)
        self.content.addLayout(row)

        if attached:
            self.content.addWidget(SectionLabel("Attached targets"))
            for target in attached:
                row_frame = QFrame()
                row_layout = QHBoxLayout(row_frame)
                row_layout.setContentsMargins(0, 2, 0, 2)
                row_layout.setSpacing(6)
                name = ElidedLabel(f"{target.kind.label} · {self.view.snapshot.get_name(target)}")
                name.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px;")
                row_layout.addWidget(name, 1)
                remove = IconButton("close", "Detach precondition", size=12)
                remove.setFixedSize(24, 24)
                remove.clicked.connect(lambda _=False, t=target, cid=condition.id: self._remove_precondition(t, cid))
                row_layout.addWidget(remove)
                self.content.addWidget(row_frame)

    def _set_condition(self, condition_id: str, value: bool | None) -> None:
        try: self.service.set_condition_value(condition_id, value)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Condition value updated")
# ------------------------------------------------------------ dependencies
    def _render_dependencies(self) -> None:
        if self.ref is None or self.view is None or self.ref.kind is NodeKind.CONDITION: return
        snapshot = self.view.snapshot
        evaluation = self.view.evaluation
        editable = True
        if self.ref.kind is NodeKind.TASK:
            task = snapshot.tasks.get(self.ref.id)
            editable = bool(task and task.current_state.is_active)
        else:
            project = snapshot.projects.get(self.ref.id)
            editable = bool(project and project.current_state is not ProjectState.RESOLVED)
        undefined_project = False
        if self.ref.kind is NodeKind.PROJECT:
            project = snapshot.projects.get(self.ref.id)
            undefined_project = bool(project and project.resolution_conditions_unknown)
        count = snapshot.dependency_count(self.ref)
        header_count = "\u2014" if undefined_project else str(count)
        self.content.addWidget(Divider())
        self.content.addWidget(SectionLabel(f"Dependencies · {header_count}"))
        if not editable:
            self.content.addWidget(
                _empty_line(
                    "Historical record · dependencies are read-only. Reopen or "
                    "reactivate the record to change its requirements."
                )
            )
        preconditions = sorted(
            snapshot.preconditions_for(self.ref),
            key=lambda cid: snapshot.conditions[cid].display_name.casefold()
            if cid in snapshot.conditions
            else cid,
        )
        prerequisites = sorted(snapshot.prerequisites_for(self.ref),
                               key=lambda source: (source.kind.value, snapshot.get_name(source).casefold()))
        if preconditions:
            self.content.addWidget(_sub_label("PRECONDITIONS"))
            for condition_id in preconditions:
                condition = snapshot.conditions.get(condition_id)
                if condition is None: continue
                status = evaluation.for_ref(self.ref)
                value = status.precondition_values.get(condition_id) if status else None
                row = QFrame()
                layout = QHBoxLayout(row)
                layout.setContentsMargins(0, 2, 0, 2)
                layout.setSpacing(6)
                badge = Badge(condition_truth_label(value), "true" if value is True else ("false" if value is False else "unknown"))
                badge.setMinimumWidth(62)
                layout.addWidget(badge)
                name = ElidedLabel(condition.display_name)
                name.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px;")
                layout.addWidget(name, 1)
                if editable:
                    remove = IconButton("close", "Detach precondition", size=12)
                    remove.setFixedSize(24, 24)
                    remove.clicked.connect(lambda _=False, cid=condition_id: self._remove_precondition(self.ref, cid))
                    layout.addWidget(remove)
                self.content.addWidget(row)
        if prerequisites:
            self.content.addWidget(_sub_label("PREREQUISITES"))
            for source in prerequisites:
                status = evaluation.for_ref(self.ref)
                value = status.prerequisite_values.get(source) if status else False
                row = QFrame()
                layout = QHBoxLayout(row)
                layout.setContentsMargins(0, 2, 0, 2)
                layout.setSpacing(6)
                badge = Badge("TRUE" if value else "FALSE", "true" if value else "false")
                badge.setMinimumWidth(52)
                layout.addWidget(badge)
                full_name = f"{source.kind.label} · {snapshot.get_name(source)}"
                text = ElidedLabel(full_name)
                text.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px;")
                text.setToolTip(f"{full_name}\nCurrent state: {snapshot.get_state(source)}")
                layout.addWidget(text, 1)
                if editable:
                    remove = IconButton("close", "Detach prerequisite", size=12)
                    remove.setFixedSize(24, 24)
                    remove.clicked.connect(lambda _=False, src=source: self._remove_prerequisite(self.ref, src))
                    layout.addWidget(remove)
                self.content.addWidget(row)

    def _remove_precondition(self, target: NodeRef, condition_id: str) -> None:
        try: self.service.remove_precondition(target.kind, target.id, condition_id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Precondition detached · downstream re-evaluated")

    def _render_unlocks(self) -> None:
        if self.ref is None or self.view is None or self.ref.kind is NodeKind.CONDITION: return
        snapshot = self.view.snapshot
        targets = sorted(
            snapshot.direct_downstream_targets(self.ref),
            key=lambda target: (target.kind.value, snapshot.get_name(target).casefold()),
        )
        if not targets: return
        self.content.addWidget(Divider())
        self.content.addWidget(SectionLabel(f"Unlocks · {len(targets)}"))
        for target in targets:
            row = QFrame()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 2, 0, 2)
            layout.setSpacing(6)
            full_name = f"{target.kind.label} · {snapshot.get_name(target)}"
            text = ElidedLabel(full_name)
            text.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px;")
            text.setToolTip(f"{full_name}\nCurrent state: {snapshot.get_state(target)}")
            layout.addWidget(text, 1)
            target_editable = False
            if target.kind is NodeKind.TASK:
                t_obj = snapshot.tasks.get(target.id)
                target_editable = bool(t_obj and t_obj.current_state.is_active)
            else:
                p_obj = snapshot.projects.get(target.id)
                target_editable = bool(p_obj and p_obj.current_state is not ProjectState.RESOLVED)
            if target_editable:
                remove = IconButton("close", "Detach downstream prerequisite", size=12)
                remove.setFixedSize(24, 24)
                remove.clicked.connect(lambda _=False, tgt=target, src=self.ref: self._remove_prerequisite(tgt, src))
                layout.addWidget(remove)
            self.content.addWidget(row)

    def _remove_prerequisite(self, target: NodeRef, source: NodeRef) -> None:
        try: self.service.remove_prerequisite(target.kind, target.id, source)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.mutated.emit("Prerequisite detached · downstream re-evaluated")

# ------------------------------------------------------------------ notes
    def _render_notes(self) -> None:
        if self.ref is None: return
        self.content.addWidget(Divider())
        header = QHBoxLayout()
        header.setSpacing(6)
        header.addWidget(SectionLabel("Note"))
        header.addStretch(1)
        self.note_status = QLabel("Saved")
        self.note_status.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
        header.addWidget(self.note_status)
        trash = IconButton("trash", "Delete note", size=14)
        trash.setFixedSize(26, 26)
        trash.clicked.connect(self._delete_note)
        header.addWidget(trash)
        self.content.addLayout(header)
        self._saved_note = self.service.get_note(self.ref)
        self._note_edit = NoteEdit()
        self._note_edit.setPlaceholderText(
            "Write a note. Content saves automatically when focus leaves; empty edits "
            "never erase the saved block."
        )
        self._note_edit.setMinimumHeight(96)
        self._note_edit.setPlainText(self._saved_note)
        self._note_edit.textChanged.connect(self._note_changed)
        self._note_edit.focus_lost.connect(self._on_note_focus_lost)
        self._note_dirty = False
        self.content.addWidget(self._note_edit)

    def _on_note_focus_lost(self) -> None: QTimer.singleShot(0, lambda: self.commit_note(announce=False))

# ---------------------------------------------------------------- delete
    def _render_delete_for_ref(self) -> None:
        """Render the destructive action at the very bottom of the inspector."""
        if self.ref is None or self.view is None: return
        name = self.view.snapshot.get_name(self.ref)
        noun = {NodeKind.TASK: "task", NodeKind.PROJECT: "project", NodeKind.CONDITION: "condition"}.get(self.ref.kind, "record")
        self._render_delete(noun, name)

    def _render_delete(self, noun: str, name: str) -> None:
        self.content.addSpacing(4)
        delete = QPushButton(f"Delete {noun}")
        delete.setProperty("variant", "danger")
        delete.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        delete.clicked.connect(lambda: self._delete_entity(noun, name))
        self.content.addWidget(delete)

    def _delete_entity(self, noun: str, name: str) -> None:
        if self.ref is None: return
        self.commit_note()
        if not confirm_dialog(self, f"Delete {noun}?",
                              f"“{name}” and all of its dependency links and note will be removed permanently."): return
        try:
            if self.ref.kind is NodeKind.TASK: self.service.delete_task(self.ref.id)
            elif self.ref.kind is NodeKind.PROJECT: self.service.delete_project(self.ref.id)
            else: self.service.delete_condition(self.ref.id)
        except EFOSError as exc:
            self.toast_requested.emit(str(exc), "error")
            return
        self.ref = None
        self._empty()
        self.mutated.emit(f"{noun.title()} deleted")

def _wrap_label(label: QLabel) -> QLabel:
    label.setWordWrap(True)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return label

def _kv(key: str, value: str) -> QWidget:
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 1, 0, 1)
    layout.setSpacing(10)
    label = QLabel(key)
    label.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
    label.setMinimumWidth(88)
    label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
    text = _wrap_label(QLabel(value))
    text.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px;")
    text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    layout.addWidget(label, 0, Qt.AlignmentFlag.AlignTop)
    layout.addWidget(text, 1)
    return holder

def _kv_widget(key: str, widget: QWidget) -> QWidget:
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 1, 0, 1)
    layout.setSpacing(10)
    label = QLabel(key)
    label.setStyleSheet(f"color: {c('muted')}; font-size: {fs(12)}px;")
    label.setMinimumWidth(58)
    layout.addWidget(label, 0, Qt.AlignmentFlag.AlignVCenter)
    layout.addWidget(widget, 1)
    return holder

def _sub_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px; font-weight: 700; letter-spacing: 0.8px;")
    return label

def _empty_line(text: str) -> QLabel:
    label = _wrap_label(QLabel(text))
    label.setStyleSheet(f"color: {c('faint')}; font-size: {fs(10)}px; font-style: italic;")
    return label