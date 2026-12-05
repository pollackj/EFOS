"""Overview and the primary Dashboard workspace with Manage and Flow tabs."""
from __future__ import annotations
from datetime import datetime, timedelta
from PyQt6.QtCore import QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..formatting import deadline_span, schedule_span, truncate
from ..logic import active_deadlines, availability_summary, project_in_dashboard, ref_in_dashboard, task_in_dashboard
from ..models import NodeKind, NodeRef, ProjectState, TaskState
from ..service import EFOSService, WorkspaceView
from .flow_page import FlowWorkspace
from .graph import LayoutStore
from .icons import icon
from .inspector import FlowGuideDrawer, InspectorPanel, TemporalDrawer
from .theme import c, display_font, fs, rgba
from .widgets import (
    Badge,
    Card,
    ClickableRow,
    Divider,
    ElidedLabel,
    IconButton,
    InspectorSplitter,
    MetricCard,
    NewEntityButton,
    PANE_GUTTER,
    SectionHeader,
    SegmentedControl,
    LabeledPillToggle,
    page_margins,
    toolbar_row,
)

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

class StatusRing(QWidget):
    def __init__(self, ready: int, active: int, parent: QWidget | None = None):
        super().__init__(parent)
        self.ready = ready
        self.active = max(active, 1)
        self.setFixedSize(148, 148)

    def paintEvent(self, event):  # type: ignore[no-untyped-def]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(14, 14, self.width() - 28, self.height() - 28)
        painter.setPen(QPen(QColor(c("border")), 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(rect, 0, 360 * 16)
        fraction = min(1.0, self.ready / self.active) if self.active else 0.0
        gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
        gradient.setColorAt(0, QColor(c("accent")))
        gradient.setColorAt(1, QColor(c("teal")))
        pen = QPen(QColor(c("accent")), 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        pen.setBrush(gradient)
        painter.setPen(pen)
        painter.drawArc(rect, 90 * 16, -int(360 * 16 * fraction))
        painter.setPen(QColor(c("text")))
        font = QFont("Segoe UI Variable Display", fs(25))
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.drawText(rect.adjusted(0, -10, 0, -10), Qt.AlignmentFlag.AlignCenter, str(self.ready))
        painter.setPen(QColor(c("muted")))
        small = QFont("Segoe UI", fs(8))
        small.setBold(True)
        small.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.0)
        painter.setFont(small)
        painter.drawText(rect.adjusted(0, 38, 0, 38), Qt.AlignmentFlag.AlignCenter, "READY NOW")

class OverviewPage(QWidget):
    create_requested = pyqtSignal(object)
    open_node = pyqtSignal(object)
    open_dashboard = pyqtSignal()
    open_registry = pyqtSignal()
    open_chat = pyqtSignal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.view: WorkspaceView | None = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        outer.addWidget(self.scroll)
        self.host = QWidget()
        self.content = QVBoxLayout(self.host)
        self.content.setContentsMargins(26, 20, 26, 26)
        self.content.setSpacing(18)
        self.scroll.setWidget(self.host)

    def refresh(self, view: WorkspaceView) -> None:
        self.view = view
        _clear_layout(self.content)
        snapshot = view.snapshot
        active = [task for task in snapshot.tasks.values() if task.current_state.is_active]
        ready = [
            task
            for task in active
            if task.current_state is TaskState.READY
            and view.evaluation.task_status(task.id).ready
        ]
        projects = list(snapshot.projects.values())
        open_projects = [p for p in projects if p.current_state.is_open]
        stalled = [p for p in projects if p.current_state is ProjectState.STALLED]
        scheduled = sorted(
            (task for task in active if task.has_schedule),
            key=lambda task: task.scheduled_start or datetime.max,
        )
        # Applicable Deadlines: Active Tasks and Active (including Stalled)
        # Projects only. Closed entities keep their metadata but are excluded.
        deadlines = active_deadlines(snapshot)
        completed_tasks = sum(1 for task in snapshot.tasks.values() if task.current_state is TaskState.COMPLETED)
        resolved_projects = sum(1 for project in projects if project.current_state is ProjectState.RESOLVED)
        self.content.addWidget(
            self._hero(
                ready=len(ready),
                active=len(active),
                completed=completed_tasks,
                resolved=resolved_projects,
            )
        )
        self.content.addLayout(self._metrics(view, ready, open_projects, stalled, deadlines))
        if not snapshot.tasks and not snapshot.projects and not snapshot.conditions:
            self.content.addWidget(self._empty())
            self.content.addStretch(1)
            return
        grid = QHBoxLayout()
        grid.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(16)
        left.addWidget(self._ready_card(ready, view))
        left.addWidget(self._schedule_card(scheduled))
        right = QVBoxLayout()
        right.setSpacing(16)
        right.addWidget(self._projects_card(open_projects))
        right.addWidget(self._health_card(view))
        grid.addLayout(left, 3)
        grid.addLayout(right, 2)
        self.content.addLayout(grid)
        self.content.addStretch(1)

    # ------------------------------------------------------------------ hero
    def _hero(self, *, ready: int, active: int, completed: int, resolved: int) -> QWidget:
        hero = QFrame()
        hero.setObjectName("HeroCard")
        hero.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        hero.setMinimumHeight(202)
        hero.setStyleSheet(
            "#HeroCard { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, "
            f"stop:0 {rgba('accent', 0.16)}, stop:0.55 {c('surface')}, stop:1 {c('surface')}); "
            f"border: 1px solid {c('border')}; border-radius: 16px; }}"
        )
        layout = QHBoxLayout(hero)
        layout.setContentsMargins(26, 24, 26, 24)
        layout.setSpacing(24)
        left = QVBoxLayout()
        left.setSpacing(8)
        eyebrow = QLabel(datetime.now().strftime("%A · %B %d").upper())
        eyebrow.setStyleSheet(f"color: {c('accent')}; font-size: {fs(10)}px; font-weight: 700; letter-spacing: 2px;")
        left.addWidget(eyebrow)
        title = QLabel("The Big Picture")
        title.setStyleSheet(
            f"color: {c('text')}; font-family: 'Segoe UI Variable Display'; "
            f"font-size: {fs(29)}px; font-weight: 650;"
        )
        left.addWidget(title)
        description = QLabel("Task status and Project resolution is based on satisfying preconditions and prerequisites.")
        description.setStyleSheet(f"color: {c('muted')}; font-size: {fs(12)}px;")
        description.setWordWrap(True)
        left.addWidget(description)
        left.addSpacing(6)
        stats = QHBoxLayout()
        stats.setSpacing(28)
        for value, label, tone in (
            (str(completed), "tasks completed", "task"),
            (str(resolved), "projects resolved", "project"),
        ):
            block = QVBoxLayout()
            block.setSpacing(0)
            number = QLabel(value)
            number.setStyleSheet(
                f"color: {c(tone)}; font-family: 'Segoe UI Variable Display'; "
                f"font-size: {fs(25)}px; font-weight: 650;"
            )
            block.addWidget(number)
            text = QLabel(label)
            text.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(10)}px; font-weight: 600;")
            block.addWidget(text)
            stats.addLayout(block)
        left.addLayout(stats)
        left.addStretch(1)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        open_dashboard = QPushButton("Open dashboard")
        open_dashboard.setProperty("variant", "primary")
        open_dashboard.clicked.connect(self.open_dashboard)
        new_btn = NewEntityButton()
        new_btn.create_requested.connect(self.create_requested)
        ask = QPushButton("Ask assistant")
        ask.clicked.connect(self.open_chat)
        actions.addWidget(open_dashboard)
        actions.addWidget(new_btn)
        actions.addWidget(ask)
        actions.addStretch(1)
        left.addLayout(actions)
        layout.addLayout(left, 1)
        layout.addWidget(StatusRing(ready, max(active, 1)), 0, Qt.AlignmentFlag.AlignVCenter)
        return hero

    def _metrics(self, view, ready, projects, stalled, deadlines) -> QHBoxLayout:  # type: ignore[no-untyped-def]
        layout = QHBoxLayout()
        layout.setSpacing(14)
        blocked_tasks = sum(
            1
            for task in view.snapshot.tasks.values()
            if task.current_state is TaskState.BLOCKED
        )
        blocked_projects = sum(
            1
            for project in projects
            if project.resolution_conditions_unknown
            or bool(view.evaluation.project_status(project.id).blockers)
        )
        cards = [
            ("Ready tasks", str(len(ready)), "", "task", "task"),
            ("Active projects", str(len(projects)), "", "project", "project"),
            # Replaces the former Scheduled Blocks tile: Deadlines are the
            # informational target dates for Active Tasks and Projects.
            ("Deadlines", str(len(deadlines)), "", "calendar", "red"),
            ("Blocked items", str(blocked_tasks + blocked_projects), "", "lock", "amber"),
        ]
        for label, value, hint, icon_name, tone in cards: layout.addWidget(MetricCard(label, value, hint, icon_name, tone), 1)
        return layout

    # ------------------------------------------------------------- ready
    def _ready_card(self, ready, view) -> QWidget:  # type: ignore[no-untyped-def]
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        action = QPushButton("Open dashboard")
        action.setProperty("variant", "ghost")
        action.clicked.connect(self.open_dashboard)
        layout.addWidget(
            SectionHeader(
                "Ready now",
                "Actionable items" if ready else "No actionable tasks right now.",
                action,
            )
        )
        layout.addWidget(Divider())
        if not ready:
            empty = QLabel("No ready tasks. Resolve a precondition or complete a prerequisite.")
            empty.setProperty("role", "muted")
            empty.setWordWrap(True)
            empty.setContentsMargins(4, 14, 4, 14)
            layout.addWidget(empty)
            return frame
        for task in sorted(ready, key=lambda item: (
                item.scheduled_start is None,
                item.scheduled_start or datetime.max,
                item.name.casefold(),
            )):
            row = ClickableRow()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(10, 9, 8, 9)
            row_layout.setSpacing(10)
            mark = QLabel()
            mark.setPixmap(icon("task", c("task"), 16).pixmap(16, 16))
            mark.setFixedSize(28, 28)
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            mark.setStyleSheet(f"background: {rgba('task', 0.08)}; border-radius: 8px;")
            row_layout.addWidget(mark)
            text = QVBoxLayout()
            text.setSpacing(1)
            title = ElidedLabel(task.name)
            title.setStyleSheet(f"color: {c('text')}; font-size: {fs(12)}px; font-weight: 600;")
            text.addWidget(title)
            meta_parts = [schedule_span(task)]
            if task.has_custom_availability: meta_parts.append(availability_summary(task.availability))
            meta = QLabel(" · ".join(meta_parts))
            meta.setStyleSheet(f"color: {c('faint')}; font-size: {fs(10)}px;")
            text.addWidget(meta)
            row_layout.addLayout(text, 1)
            row_layout.addWidget(Badge("READY", "ready"))
            row.clicked.connect(lambda _=False, tid=task.id: self.open_node.emit(NodeRef(NodeKind.TASK, tid)))
            layout.addWidget(row)
        layout.addStretch(1)
        return frame

    def _schedule_card(self, scheduled) -> QWidget:  # type: ignore[no-untyped-def]
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(SectionHeader("Upcoming schedule", "Scheduled task blocks.", None))
        layout.addWidget(Divider())
        if not scheduled:
            empty = QLabel("No scheduled blocks. Open a task to save a schedule.")
            empty.setProperty("role", "muted")
            empty.setWordWrap(True)
            empty.setContentsMargins(4, 14, 4, 14)
            layout.addWidget(empty)
            return frame
        upcoming = [
            task
            for task in scheduled
            if task.scheduled_start and task.scheduled_start >= datetime.now() - timedelta(hours=1)
        ]
        display = (upcoming or scheduled)[:5]
        for task in display:
            row = ClickableRow()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(10, 8, 8, 8)
            row_layout.setSpacing(10)
            day = QVBoxLayout()
            day.setSpacing(0)
            date = QLabel(task.scheduled_start.strftime("%d") if task.scheduled_start else "—")
            date.setAlignment(Qt.AlignmentFlag.AlignCenter)
            date.setStyleSheet(
                f"color: {c('accent')}; font-family: 'Segoe UI Variable Display'; "
                f"font-size: {fs(17)}px; font-weight: 650;"
            )
            day.addWidget(date)
            month = QLabel(task.scheduled_start.strftime("%b").upper() if task.scheduled_start else "")
            month.setAlignment(Qt.AlignmentFlag.AlignCenter)
            month.setStyleSheet(f"color: {c('faint')}; font-size: {fs(8)}px; font-weight: 700;")
            day.addWidget(month)
            row_layout.addLayout(day)
            text = QVBoxLayout()
            text.setSpacing(1)
            title = QLabel(truncate(task.name, 42))
            title.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px; font-weight: 600;")
            text.addWidget(title)
            when = QLabel(
                f"{task.scheduled_start.strftime('%H:%M') if task.scheduled_start else ''} – "
                f"{task.scheduled_end.strftime('%H:%M') if task.scheduled_end else ''}"
            )
            when.setStyleSheet(f"color: {c('faint')}; font-size: {fs(10)}px;")
            text.addWidget(when)
            row_layout.addLayout(text, 1)
            row_layout.addWidget(Badge(task.current_state.label, task.current_state.value))

            row.clicked.connect(lambda _=False, tid=task.id: self.open_node.emit(NodeRef(NodeKind.TASK, tid)))
            layout.addWidget(row)
        layout.addStretch(1)
        return frame

    def _projects_card(self, projects) -> QWidget:  # type: ignore[no-untyped-def]
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(SectionHeader("Project resolution", "Active projects and remaining dependencies", None))
        layout.addWidget(Divider())
        if not projects:
            empty = QLabel("No active projects.")
            empty.setProperty("role", "muted")
            empty.setContentsMargins(4, 14, 4, 14)
            layout.addWidget(empty)
            return frame
        for project in sorted(projects, key=lambda item: item.name.casefold())[:6]:
            row = ClickableRow()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(9, 9, 8, 9)
            row_layout.setSpacing(9)
            mark = QLabel()
            mark.setPixmap(icon("project", c("project"), 16).pixmap(16, 16))
            mark.setFixedSize(28, 28)
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            mark.setStyleSheet(f"background: {rgba('project', 0.08)}; border-radius: 8px;")
            row_layout.addWidget(mark)
            text = QVBoxLayout()
            text.setSpacing(1)
            title = QLabel(truncate(project.name, 36))
            title.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(11)}px; font-weight: 600;")
            text.addWidget(title)
            ref = NodeRef(NodeKind.PROJECT, project.id)
            total_deps = self.view.snapshot.dependency_count(ref)
            remaining_deps = len(self.view.evaluation.project_status(project.id).blockers)
            if project.resolution_conditions_unknown: meta_text = "Requirements Undefined"
            elif total_deps == 0: meta_text = "No dependencies"
            elif remaining_deps == total_deps: meta_text = f"{remaining_deps} remaining"
            else: meta_text = f"{remaining_deps} of {total_deps} remaining"
            meta = QLabel(meta_text)
            meta.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
            text.addWidget(meta)
            row_layout.addLayout(text, 1)
            row_layout.addWidget(Badge(project.current_state.label, project.current_state.value))
            row.clicked.connect(lambda _=False, pid=project.id: self.open_node.emit(NodeRef(NodeKind.PROJECT, pid)))
            layout.addWidget(row)
        layout.addStretch(1)
        return frame

    def _health_card(self, view) -> QWidget:  # type: ignore[no-untyped-def]
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(
            SectionHeader("Dependency health", "Status of all attached preconditions and prerequisites.", None)
        )
        layout.addWidget(Divider())
        snapshot = view.snapshot
        evaluation = view.evaluation
        true = 0
        false = 0
        unknown = 0
        for task in snapshot.tasks.values():
            if not task.current_state.is_active: continue
            for cid in snapshot.preconditions_for(NodeRef(NodeKind.TASK, task.id)):
                val = evaluation.condition_value(cid)
                if val is True: true += 1
                elif val is False: false += 1
                else: unknown += 1
            for source in snapshot.prerequisites_for(NodeRef(NodeKind.TASK, task.id)):
                if source.kind is NodeKind.TASK:
                    src_task = snapshot.tasks.get(source.id)
                    if src_task and src_task.current_state is TaskState.COMPLETED: true += 1
                    else: false += 1
                elif source.kind is NodeKind.PROJECT:
                    src_proj = snapshot.projects.get(source.id)
                    if src_proj and src_proj.current_state is ProjectState.RESOLVED: true += 1
                    else: false += 1
        for project in snapshot.projects.values():
            if not project.current_state.is_open: continue
            for cid in snapshot.preconditions_for(NodeRef(NodeKind.PROJECT, project.id)):
                val = evaluation.condition_value(cid)
                if val is True: true += 1
                elif val is False: false += 1
                else: unknown += 1
            for source in snapshot.prerequisites_for(NodeRef(NodeKind.PROJECT, project.id)):
                if source.kind is NodeKind.TASK:
                    src_task = snapshot.tasks.get(source.id)
                    if src_task and src_task.current_state is TaskState.COMPLETED: true += 1
                    else: false += 1
                elif source.kind is NodeKind.PROJECT:
                    src_proj = snapshot.projects.get(source.id)
                    if src_proj and src_proj.current_state is ProjectState.RESOLVED: true += 1
                    else: false += 1
        total = max(true + false + unknown, 1)

        for label, count, tone in (("TRUE", true, "green"), ("FALSE", false, "red"), ("UNKNOWN", unknown, "muted")):
            row = QHBoxLayout()
            row.setSpacing(8)
            name = QLabel(label)
            name.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
            name.setFixedWidth(60)
            row.addWidget(name)
            track = QFrame()
            track.setFixedHeight(5)
            track.setStyleSheet(f"background: {c('surface_3')}; border-radius: 2px;")
            track_layout = QHBoxLayout(track)
            track_layout.setContentsMargins(0, 0, 0, 0)
            fill = QFrame()
            fill.setStyleSheet(f"background: {c(tone)}; border-radius: 2px;")
            fill.setFixedWidth(int(170 * count / total))
            track_layout.addWidget(fill)
            track_layout.addStretch(1)
            row.addWidget(track, 1)
            number = QLabel(str(count))
            number.setStyleSheet(f"color: {c(tone)}; font-size: {fs(10)}px; font-weight: 700;")
            number.setFixedWidth(24)
            number.setAlignment(Qt.AlignmentFlag.AlignRight)
            row.addWidget(number)
            layout.addLayout(row)
        layout.addSpacing(2)

        for label, value, tone in (
             ("Preconditions",
             sum(len(v) for tid, v in snapshot.task_preconditions.items()
                 if tid in snapshot.tasks and snapshot.tasks[tid].current_state.is_active)
             + sum(len(v) for pid, v in snapshot.project_preconditions.items()
                   if pid in snapshot.projects and snapshot.projects[pid].current_state.is_open),
             "teal"),
            ("Prerequisites",
             sum(len(v) for tid, v in snapshot.task_prerequisites.items()
                 if tid in snapshot.tasks and snapshot.tasks[tid].current_state.is_active)
             + sum(len(v) for pid, v in snapshot.project_prerequisites.items()
                   if pid in snapshot.projects and snapshot.projects[pid].current_state.is_open),
             "blue"),
            ("Undefined projects", sum(
                1 for project in snapshot.projects.values()
                if project.resolution_conditions_unknown
            ), "amber"),
            ("Audit events", self._event_count(), "faint"),
        ):
            row = QHBoxLayout()
            dot = QLabel("●")
            dot.setStyleSheet(f"color: {c(tone)}; font-size: {fs(8)}px;")
            row.addWidget(dot)
            name = QLabel(label)
            name.setStyleSheet(f"color: {c('muted')}; font-size: {fs(10)}px;")
            row.addWidget(name, 1)
            number = QLabel(str(value))
            number.setStyleSheet(f"color: {c('text_soft')}; font-size: {fs(10)}px; font-weight: 600;")
            row.addWidget(number)
            layout.addLayout(row)
        layout.addStretch(1)
        return frame

    def _event_count(self) -> str: return "append-only"

    def _empty(self) -> QWidget:
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(28, 28, 28, 28)
        layout.setSpacing(12)
        title = QLabel("No workspace data yet")
        title.setProperty("role", "h2")
        layout.addWidget(title)
        copy = QLabel(
            "Start with a task, project, or external condition. Attach dependencies on "
            "the canvas or from the shared inspector."
        )
        copy.setProperty("role", "muted")
        copy.setWordWrap(True)
        layout.addWidget(copy)
        actions = QHBoxLayout()
        new_task = QPushButton("Create first task")
        new_task.setProperty("variant", "primary")
        new_task.clicked.connect(lambda: self.create_requested.emit(NodeKind.TASK))
        new_condition = QPushButton("Create condition")
        new_condition.clicked.connect(lambda: self.create_requested.emit(NodeKind.CONDITION))
        actions.addWidget(new_task)
        actions.addWidget(new_condition)
        actions.addStretch(1)
        layout.addLayout(actions)
        return frame

class DashboardPage(QWidget):
    create_requested = pyqtSignal(object)
    open_node = pyqtSignal(object)
    mutated = pyqtSignal(str)
    toast_requested = pyqtSignal(str, str)
    open_registry = pyqtSignal()
    layout_mode_changed = pyqtSignal(str)

    def __init__(self, service: EFOSService, layout_store: LayoutStore, parent: QWidget | None = None):
        super().__init__(parent)
        self.service = service
        self.view: WorkspaceView | None = None
        # Selection architecture: Manage and Flow share one selection in Linked
        # mode (the default) and keep independent selections in Unlinked mode.
        # Registry selection is always independent.
        self.manage_ref: NodeRef | None = None
        self.flow_ref: NodeRef | None = None
        self.linked_selection = True
        self._syncing_selection = False
        self._group_widgets: dict[str, QWidget] = {}
        self._create_buttons: list[QPushButton] = []

        # The Flow canvas is built first so the shared toolbar can own its
        # Auto layout / Fit / Zoom controls instead of adding a second header
        # row above the Flow splitter.
        self.flow = FlowWorkspace(service, layout_store)
        self.flow.create_requested.connect(self.create_requested)
        self.flow.mutated.connect(self._flow_mutated)
        self.flow.toast_requested.connect(self.toast_requested)
        self.flow.selection_changed.connect(self._on_flow_selection)

        root = QVBoxLayout(self)
        page_margins(root)
        root.setSpacing(12)

        self._syncing_toolbar = False
        self.toolbar, self.toolbar_layout = toolbar_row()
        self.toolbar_layout.setSpacing(0)

        # Left toolbar zone: exact width of the left Tasks / Flow canvas frame
        self.left_toolbar = QWidget()
        left_tb_layout = QHBoxLayout(self.left_toolbar)
        left_tb_layout.setContentsMargins(0, 0, 0, 0)
        left_tb_layout.setSpacing(8)

        self.tabs = SegmentedControl(["Manage", "Flow"])
        self.tabs.setMinimumHeight(30)
        self.tabs.setFixedWidth(168)
        self.tabs.changed.connect(self._switch_tab)
        left_tb_layout.addWidget(self.tabs)
        left_tb_layout.addStretch(1)
        self.canvas_title = ElidedLabel("Active Workspace")
        self.canvas_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.canvas_title.setFont(display_font(18, QFont.Weight.DemiBold))
        self.canvas_title.setStyleSheet(
            f"color: {c('text')}; font-family: 'Segoe UI Variable Display'; "
            f"font-size: {fs(18)}px; font-weight: 650;"
        )

        left_tb_layout.addWidget(self.canvas_title)
        left_tb_layout.addStretch(1)

        # Right flank of left toolbar: fixed width matching tabs (168 px) so
        # canvas_title stays dead-center over the left frame on both tabs.
        self.left_right_flank = QWidget()
        self.left_right_flank.setFixedWidth(204)

        flank_layout = QHBoxLayout(self.left_right_flank)
        flank_layout.setContentsMargins(0, 0, 0, 0)
        flank_layout.setSpacing(0)
        flank_layout.addStretch(1)
        self.flow_tools = self._flow_tools()
        flank_layout.addWidget(self.flow_tools)
        left_tb_layout.addWidget(self.left_right_flank)
        self.toolbar_layout.addWidget(self.left_toolbar, 1)

        # Center gutter matching the splitter handle width
        self.toolbar_gutter = QWidget()
        self.toolbar_gutter.setFixedWidth(PANE_GUTTER)
        self.toolbar_layout.addWidget(self.toolbar_gutter)

        # Right toolbar zone: sits directly above the InspectorPanel
        self.right_toolbar = QWidget()
        right_tb_layout = QHBoxLayout(self.right_toolbar)
        right_tb_layout.setContentsMargins(0, 0, 0, 0)
        right_tb_layout.setSpacing(8)

        self.new_button = NewEntityButton()
        self.new_button.create_requested.connect(self.create_requested)
        right_tb_layout.addWidget(self.new_button)
        right_tb_layout.addStretch(1)

        self.link_toggle = LabeledPillToggle("Link", "Unlink", checked=self.linked_selection)
        self.link_toggle.setToolTip(
            "Link: Manage and Flow share one Inspector selection\n"
            "Unlink: Manage and Flow keep independent selections"
        )
        self.link_toggle.toggled.connect(self.set_linked_selection)
        right_tb_layout.addWidget(self.link_toggle)

        self.toolbar_layout.addWidget(self.right_toolbar)
        root.addWidget(self.toolbar)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.manage = self._build_manage()
        self.stack.addWidget(self.manage)
        self.stack.addWidget(self.flow)
        self._wire_toolbar_splitters()
        self._sync_toolbar()
        self.flow_guide = FlowGuideDrawer(self)
        self.flow_guide.closed.connect(lambda: self.help_button.setChecked(False))

    # ---------------------------------------------------------------- toolbar
    def _flow_tools(self) -> QWidget:
        holder = QWidget()
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.align_button = IconButton("align_start", "Auto-layout: From start (click for To finish)", size=22)
        self.align_button.clicked.connect(self._toggle_layout_mode)
        self.layout_button = IconButton("layout", "Auto layout", size=22)
        self.layout_button.clicked.connect(lambda: self.flow.auto_layout())
        self.fit_button = IconButton("fit", "Fit to content", size=22)
        self.fit_button.clicked.connect(lambda: self.flow.viewport.fit_content())
        self.zoom_out_button = IconButton("zoom_out", "Zoom out", size=22)
        self.zoom_out_button.clicked.connect(lambda: self.flow.viewport.zoom_out())
        self.zoom_in_button = IconButton("zoom_in", "Zoom in", size=22)
        self.zoom_in_button.clicked.connect(lambda: self.flow.viewport.zoom_in())
        self.help_button = IconButton("help", "Dependency model & canvas gestures", size=22)
        self.help_button.setCheckable(True)
        self.help_button.clicked.connect(self._toggle_flow_guide)

        for button in (
            self.align_button,
            self.layout_button,
            self.fit_button,
            self.zoom_out_button,
            self.zoom_in_button,
            self.help_button,
        ):
            layout.addWidget(button)
        return holder

    def set_layout_mode(self, mode: str, *, relayout: bool = False) -> None:
        normalized = "sink" if mode == "sink" else "source"
        self.flow.set_layout_mode(normalized, relayout=relayout)
        if normalized == "sink":
            self.align_button.setIcon(icon("align_finish", c("muted"), 22))
            self.align_button.setToolTip("Auto-layout: To finish (click for From start)")
        else:
            self.align_button.setIcon(icon("align_start", c("muted"), 22))
            self.align_button.setToolTip("Auto-layout: From start (click for To finish)")

    def _toggle_layout_mode(self) -> None:
        new_mode = "sink" if self.flow.layout_mode == "source" else "source"
        self.set_layout_mode(new_mode, relayout=True)
        self.layout_mode_changed.emit(new_mode)

    def _active_splitter(self):  # type: ignore[no-untyped-def]
        """Return the splitter beneath the visible tab once it has been built."""
        flow_splitter = getattr(self.flow, "splitter", None)
        if self.stack.currentIndex() == 1 and flow_splitter is not None: return flow_splitter
        return getattr(self, "splitter", None)

    def _inspector_width(self) -> int:
        """Current width of the Inspector pane so right_toolbar stays aligned."""
        splitter = self._active_splitter()
        if splitter is None: return 360
        sizes = splitter.sizes()
        if len(sizes) >= 2 and sizes[1] > 0: return int(sizes[1])
        pane = splitter.pane_width() if hasattr(splitter, "pane_width") else None
        return int(pane or 360)

    def _sync_toolbar_geometry(self) -> None:
        """Match left_toolbar to the left pane and right_toolbar to the Inspector."""
        if self._syncing_toolbar: return
        if not hasattr(self, "right_toolbar") or not hasattr(self, "stack"): return
        self._syncing_toolbar = True
        try:
            splitter = self._active_splitter()
            gutter = splitter.handleWidth() if splitter is not None else PANE_GUTTER
            self.toolbar_gutter.setFixedWidth(max(0, gutter))
            self.right_toolbar.setFixedWidth(self._inspector_width())
        finally: self._syncing_toolbar = False

    def _sync_toolbar(self) -> None:
        """Show the Flow canvas tools on Flow and title the shared toolbar row."""
        is_flow = self.stack.currentIndex() == 1
        self.canvas_title.setText("Dependency Canvas" if is_flow else "Active Workspace")
        self.flow_tools.setVisible(is_flow)
        self._sync_toolbar_geometry()
        if not is_flow and hasattr(self, "flow_guide") and self.flow_guide.isVisible():
            self.flow_guide.hide()
            self.help_button.setChecked(False)

    def sync_toolbar(self) -> None:
        """Re-sync the shared toolbar after a rebuild or Inspector resize."""
        if not hasattr(self, "stack"): return
        self._sync_toolbar()

    def _wire_toolbar_splitters(self) -> None:
        for splitter in (getattr(self, "splitter", None), self.flow.splitter):
            if splitter is None: continue
            splitter.splitterMoved.connect(lambda *_args: self._sync_toolbar_geometry())
        self.flow_guide = FlowGuideDrawer(self)
        self.flow_guide.closed.connect(lambda: self.help_button.setChecked(False))

    # ------------------------------------------------------------ flow state
    def capture_flow_state(self) -> dict | None:
        """Snapshot the Flow canvas zoom and centre before a rebuild."""
        try: return self.flow.capture_view_state()
        except Exception: return None

    def restore_flow_state(self, state: dict | None) -> bool:
        """Restore a snapshot captured by :meth:`capture_flow_state`."""
        if not state: return False
        return self.flow.restore_view_state(state)

    def _position_manage_drawer(self) -> None:
        if not hasattr(self, "manage_drawer") or not hasattr(self, "manage_inspector"): return
        host = self.manage_drawer.parentWidget()
        if host is None: return
        self.manage_drawer.adjustSize()
        insp_top_left = self.manage_inspector.mapTo(host, self.manage_inspector.rect().topLeft())
        x = max(8, insp_top_left.x() - self.manage_drawer.width() - 8)
        y = max(8, host.height() - self.manage_drawer.height() - 8)
        self.manage_drawer.move(x, y)
        if self.manage_drawer.isVisible(): self.manage_drawer.raise_()

    def _toggle_flow_guide(self, checked: bool) -> None:
        if checked:
            self.flow_guide.adjustSize()
            self._position_flow_guide()
            self.flow_guide.show()
            self.flow_guide.raise_()
        else: self.flow_guide.hide()

    def _position_flow_guide(self) -> None:
        if not hasattr(self, "flow_guide") or not hasattr(self, "help_button"): return
        self.flow_guide.adjustSize()
        btn_bottom_right = self.help_button.mapTo(self, self.help_button.rect().bottomRight())
        x = max(8, btn_bottom_right.x() - self.flow_guide.width())
        y = btn_bottom_right.y() + 8
        self.flow_guide.move(x, y)
        if self.flow_guide.isVisible(): self.flow_guide.raise_()

    # ----------------------------------------------------------------- events
    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        # A rebuild or a page switch can land here with a stale toolbar; always
        # mirror the visible tab's controls whenever the Dashboard is shown.
        self._sync_toolbar()
        # The splitters apply their remembered Inspector width on their own
        # show events, so re-align once the layout has settled.
        QTimer.singleShot(0, self._sync_toolbar_geometry)
        QTimer.singleShot(0, self._position_manage_drawer)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._sync_toolbar_geometry()
        self._position_manage_drawer()
        self._position_flow_guide()

    # ---------------------------------------------------------------- manage
    def _build_manage(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # The page-level toolbar above the stack already carries the create
        # actions, so Manage starts directly with the splitter. Its left edge —
        # and the Tasks/Projects cards inside it — align with the toolbar.
        splitter = InspectorSplitter()
        left_shell = QWidget()
        left_layout = QVBoxLayout(left_shell)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.manage_scroll = QScrollArea()
        self.manage_scroll.setWidgetResizable(True)
        self.manage_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.manage_host = QWidget()
        self.manage_content = QVBoxLayout(self.manage_host)
        self.manage_content.setContentsMargins(0, 0, 8, 4)
        self.manage_content.setSpacing(14)
        self.manage_scroll.setWidget(self.manage_host)
        left_layout.addWidget(self.manage_scroll, 1)
        splitter.addWidget(left_shell)
        self.manage_inspector = InspectorPanel(self.service)
        self.manage_inspector.mutated.connect(self.mutated)
        self.manage_inspector.toast_requested.connect(self.toast_requested)
        splitter.addWidget(self.manage_inspector)
        splitter.setSizes([820, 360])
        splitter.setStretchFactor(0, 1)
        layout.addWidget(splitter, 1)
        self.splitter = splitter
        self.manage_drawer = TemporalDrawer(self.service, page)
        self.manage_inspector.attach_temporal_drawer(self.manage_drawer)
        self.manage_inspector.temporal_drawer_toggled.connect(lambda _open: self._position_manage_drawer())
        splitter.splitterMoved.connect(lambda *_args: self._position_manage_drawer())
        return page

    def refresh(self, view: WorkspaceView) -> None:
        self.view = view
        self._populate_manage()
        self.flow.refresh(view)
        self._reconcile_selections(view)

    # ------------------------------------------------------------- selection
    @property
    def selected_ref(self) -> NodeRef | None:
        """The Manage selection, kept as the Dashboard's canonical selection."""
        return self.manage_ref

    def _sync_link_toggle(self) -> None:
        self.link_toggle.setChecked(self.linked_selection, emit=False)

    def set_linked_selection(self, linked: bool, *, adopt: bool = True) -> None:
        """Switch between Linked and Unlinked selection without persisting it."""
        self.linked_selection = bool(linked)
        self._sync_link_toggle()
        if self.linked_selection and adopt:
            source = self.manage_ref if self.stack.currentIndex() == 0 else self.flow_ref
            if source is None: source = self.manage_ref or self.flow_ref
            if source is not None: self._apply_selection(source, manage=True, flow=True)

    def _toggle_link(self) -> None: self.set_linked_selection(not self.linked_selection)

    def _apply_selection(self, ref: NodeRef, *, manage: bool, flow: bool) -> None:
        if self.view is None: return
        self._syncing_selection = True
        try:
            if manage:
                self.manage_ref = ref
                self._populate_manage()
                self.manage_inspector.set_ref(ref, self.view)
            if flow:
                self.flow_ref = ref
                self.flow.apply_selection(ref)
        finally:
            self._syncing_selection = False

    def _clear_selection(self) -> None:
        self._syncing_selection = True
        try:
            self.manage_ref = None
            self.flow_ref = None
            self.manage_inspector.set_ref(None, self.view)
            self.flow.apply_selection(None)
        finally:
            self._syncing_selection = False

    def _on_flow_selection(self, ref) -> None:  # type: ignore[no-untyped-def]
        """Mirror a Flow canvas selection into Manage when Linked."""
        if self._syncing_selection or self.view is None: return
        if not isinstance(ref, NodeRef): return
        if not self.view.snapshot.exists(ref): return
        self.flow_ref = ref
        if self.linked_selection:
            self.manage_ref = ref
            self._populate_manage()
            self.manage_inspector.set_ref(ref, self.view)

    def _reconcile_selections(self, view: WorkspaceView) -> None:
        """Drop selections whose entity left a workspace's eligible scope.

        Linked mode is one shared selection, so a lifecycle transition that
        removes the entity from the Dashboard clears both Inspectors. In Unlinked
        mode each workspace is invalidated on its own.
        """
        snapshot = view.snapshot
        in_dashboard = lambda ref: ref_in_dashboard(snapshot, ref)  # noqa: E731
        if self.linked_selection:
            ref = self.manage_ref or self.flow_ref
            if ref is None:
                if self.manage_inspector.ref is not None: self.manage_inspector.set_ref(None, view)
                if self.flow.inspector.ref is not None: self.flow.inspector.set_ref(None, view)
                return
            if not in_dashboard(ref):
                self._clear_selection()
                return
            self.manage_ref = ref
            self.flow_ref = ref
            self.manage_inspector.set_ref(ref, view)
            self.flow.apply_selection(ref)
            return
        # Unlinked: each surface keeps its own selection independently.
        if self.manage_ref is None:
            self.manage_inspector.set_ref(None, view)
        elif not in_dashboard(self.manage_ref):
            self.manage_ref = None
            self.manage_inspector.set_ref(None, view)
        else:
            self.manage_inspector.set_ref(self.manage_ref, view)
        if self.flow_ref is None:
            self.flow.inspector.set_ref(None, view)
        elif not in_dashboard(self.flow_ref):
            self.flow_ref = None
            self.flow.apply_selection(None)
        else:
            self.flow.apply_selection(self.flow_ref)

    def _populate_manage(self) -> None:
        if self.view is None: return
        _clear_layout(self.manage_content)
        snapshot = self.view.snapshot
        active_tasks = sorted(
            (task for task in snapshot.tasks.values() if task_in_dashboard(task)),
            key=lambda task: (task.name.casefold()),
        )
        projects = sorted(
            (project for project in snapshot.projects.values() if project_in_dashboard(project)),
            key=lambda item: item.name.casefold(),
        )
        conditions = sorted(snapshot.conditions.values(), key=lambda item: item.display_name.casefold())
        self._group_widgets = {
            "Tasks": self._group(
                "Tasks",
                f"{len(active_tasks)} active · completed and deferred records live in the Registry",
                [
                    self._record_row(
                        NodeRef(NodeKind.TASK, task.id),
                        task.name,
                        "task",
                        task.current_state.value,
                        self._task_meta(task),
                    )
                    for task in active_tasks
                ],
                empty="No active tasks.",
            ),
            "Projects": self._group(
                "Projects",
                f"{len(projects)} active or stalled · resolved and shelved records live in the Registry",
                [
                    self._record_row(
                        NodeRef(NodeKind.PROJECT, project.id),
                        project.name,
                        "project",
                        project.current_state.value,
                        "Requirements Undefined"
                        if project.resolution_conditions_unknown
                        else f"{snapshot.dependency_count(NodeRef(NodeKind.PROJECT, project.id))} dependencies",
                    )
                    for project in projects
                ],
                empty="No active projects.",
            ),
            "Conditions": self._group(
                "Conditions",
                f"{len(conditions)} external facts · TRUE, FALSE, or UNKNOWN",
                [
                    self._record_row(
                        NodeRef(NodeKind.CONDITION, condition.id),
                        condition.display_name,
                        "condition",
                        self.view.evaluation.condition_value(condition.id),
                        "External precondition"
                        if condition.evaluation_state is not None
                        else "Unknown / NULL",
                    )
                    for condition in conditions
                ],
                empty="No conditions.",
            ),
        }
        for group in self._group_widgets.values(): self.manage_content.addWidget(group)
        self.manage_content.addStretch(1)

    @staticmethod
    def _task_meta(task) -> str:  # type: ignore[no-untyped-def]
        parts = [schedule_span(task)]
        if task.has_custom_availability: parts.append(availability_summary(task.availability))
        if task.deadline is not None: parts.append(f"Deadline · {deadline_span(task.deadline)}")
        return " · ".join(parts)

    def _group(self, title: str, subtitle: str, rows: list[QWidget], *, empty: str) -> QWidget:
        frame = Card()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        layout.addWidget(SectionHeader(title, subtitle, None))
        layout.addWidget(Divider())
        if not rows:
            label = QLabel(empty)
            label.setProperty("role", "muted")
            label.setContentsMargins(4, 10, 4, 10)
            layout.addWidget(label)
        for row in rows: layout.addWidget(row)
        return frame

    def _record_row(self, ref: NodeRef, name: str, icon_name: str, state, meta: str) -> QWidget:
        row = ClickableRow()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(9, 8, 9, 8)
        layout.setSpacing(9)
        mark = QLabel()
        mark.setPixmap(icon(icon_name, c(icon_name), 15).pixmap(15, 15))
        mark.setFixedSize(26, 26)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setStyleSheet(f"background: {rgba(icon_name, 0.08)}; border-radius: 7px;")
        layout.addWidget(mark)
        text = QVBoxLayout()
        text.setSpacing(0)
        title = QLabel(truncate(name, 62))
        title.setStyleSheet(
            f"color: {c('text')}; font-size: {fs(12)}px; "
            f"font-weight: {'700' if self.selected_ref == ref else '600'};"
        )
        text.addWidget(title)
        sub = QLabel(meta)
        sub.setStyleSheet(f"color: {c('faint')}; font-size: {fs(9)}px;")
        text.addWidget(sub)
        layout.addLayout(text, 1)
        if ref.kind is NodeKind.CONDITION:
            from ..logic import condition_truth_label

            label = condition_truth_label(state)
            tone = "true" if state is True else ("false" if state is False else "unknown")
            layout.addWidget(Badge(label, tone))
        else: layout.addWidget(Badge(str(state).upper(), str(state)))
        if self.selected_ref == ref:
            row.setStyleSheet(
                f"ClickableRow {{ background: {rgba('accent', 0.10)}; "
                f"border: 1px solid {rgba('accent', 0.30)}; border-radius: 9px; }}"
            )
        row.clicked.connect(lambda _=False, r=ref: self.select_manage(r))
        return row

    # ------------------------------------------------------------------- tabs
    def _switch_tab(self, index: int) -> None:
        self.manage_inspector.commit_note()
        self.flow.flush_notes()
        self.stack.setCurrentIndex(index)
        self._sync_toolbar()
        if index == 1: self.flow.maybe_startup_layout()

    def show_manage(self) -> None:
        self.tabs.select(0, emit=False)
        self.stack.setCurrentIndex(0)
        self._sync_toolbar()

    def show_flow(self) -> None:
        self.tabs.select(1, emit=False)
        self.stack.setCurrentIndex(1)
        self._sync_toolbar()
        self.flow.maybe_startup_layout()

    def focus_group(self, name: str) -> None:
        """Scroll the Manage queue to a named group (Tasks/Projects/Conditions)."""
        self.show_manage()
        group = self._group_widgets.get(name)
        if group is None: return
        self.manage_scroll.ensureWidgetVisible(group, 0, 0)

    def select_manage(self, ref: NodeRef) -> None:
        if self.view is None: return
        if not self.manage_inspector.commit_note(): return
        if not self.view.snapshot.exists(ref):
            self.toast_requested.emit("That record no longer exists.", "error")
            return
        self.manage_ref = ref
        self.show_manage()
        if self.linked_selection:
            self._apply_selection(ref, manage=True, flow=True)
        else:
            self._apply_selection(ref, manage=True, flow=False)

    def select_flow(self, ref: NodeRef) -> bool:
        self.show_flow()
        if self.view is None or not self.view.snapshot.exists(ref): return False
        if not self.flow.apply_selection(ref): return False
        self.flow_ref = ref
        if self.linked_selection:
            self._apply_selection(ref, manage=True, flow=False)
        return True

    def _flow_mutated(self, message: str) -> None: self.mutated.emit(message)

    def flush_notes(self) -> bool:
        manage_ok = self.manage_inspector.commit_note()
        flow_ok = self.flow.flush_notes()
        return manage_ok and flow_ok

    def shutdown(self) -> None:
        self.manage_inspector.commit_note(announce=False)
        self.flow.shutdown()
