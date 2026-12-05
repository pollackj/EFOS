# EFOS — Executive Function Optimization System

A standalone native Windows desktop application for dependency-driven executive
planning. EFOS combines a direct PostgreSQL data layer, a flat visual dependency
canvas, deterministic conjunctive Task/Project status evaluation, optional
temporal Task availability, optional informational Deadlines for Tasks and
Projects, recurring Tasks governed by internal Recurrence Series, a read-only
Google Calendar OAuth synchronization cache, and a two-pass DeepSeek RAG
assistant.

Built with PyQt6 / Qt Graphics View. No browser, Streamlit, VS Code, or terminal
is required at runtime.

## What is included

- **Native desktop shell** — frameless PyQt6 window with a thin theme-aware outer
  outline, dark first-run default, a Dark / Graphite / Slate appearance choice
  drawn from the six-stop dark-to-slate palette, Default / Large / Extra Large
  text-size presets that scale every panel, table, badge, and canvas label, and
  locally persisted settings.
- **Suggested Focus** — a four-tier recommendation cascade over live database
  state: Ready Task, critical milestone, stalled Project, revisit candidate.
  Clicking it opens the shared Inspector without changing any data.
- **Flat dependency canvas** — only Tasks, Projects, and external Conditions.
  Condition → entity is a Precondition; entity → entity is a Prerequisite.
- **Manage + Flow dashboard** — one workspace with two views titled
  **Active Workspace** (Manage) and **Dependency Canvas** (Flow). Both views own
  the same active work: **Ready** and **Blocked** Tasks, **Active** and
  **Stalled** Projects, and Conditions. The left toolbar holds the segmented
  control, centred view title, and Flow-only canvas tools (Auto-layout direction,
  Auto layout, Fit, Zoom out, Zoom in, and the Canvas & Model Guide), while the
  right toolbar above the Inspector holds the unified **+ New** menu button and
  the **LINK / UNLINK** selection toggle.
- **Shared Inspector architecture** — Dashboard Manage and Flow share one
  Inspector selection model: they are **LINK**ed by default, so selecting an
  entity in either view updates the other view's selection and Inspector.
  Switching the toggle to **UNLINK** gives each view an independent selection;
  switching back to **LINK** restores the shared selection, adopting the active
  view's current selection. Registry reuses the same Inspector component with a
  selection that is always independent. The right-hand pane is a draggable
  360–420 px surface (Settings presets: 360 / 390 / 420 px), notes save on
  focus blur, and the bottom-bar **Temporal** drawer holds Availability,
  Schedule, Recurrence, and Deadline editors.
- **Sortable Registry** — All/Tasks/Projects/Conditions filters, typed column
  sorting, autocomplete search, and closed-record history. Registry membership
  is state-based: **Completed** and **Deferred** Tasks, **Resolved** and
  **Shelved** Projects, and Conditions. Tasks open sorted by operational Status
  priority — **Completed → Deferred** — alphabetized by task name inside each
  status; clicking any header re-sorts and toggles its direction.
- **Assistant launchpad** — permanent right-hand panel with four default
  queries, custom label/prompt presets, context envelope, two-pass diagnostics,
  and up to 256 FIFO conversation threads.
- **Four-view calendar** — Day, Week, Month, and Schedule layouts over local
  tasks, Task and Project Deadlines, and the incremental Google Calendar cache.
  Deadlines render as red all-day markers above the hourly grid and never occupy
  timed space.
- **Explicit dependency engine** — conjunctive three-valued preconditions,
  two-valued internal prerequisites, automatic Task derivation, user-confirmed
  Project resolution, and database-level bypass prevention. Temporal
  availability and Deadlines are separate models and never change Task Status or
  Project resolution.
- **Recurring Tasks** — every recurrence occurrence is a distinct execution Task
  governed by an internal **Recurrence Series**. The Series owns the rule, one
  mutable Task template, the open execution reference, and finalization
  counters. The template also carries the Deadline offset and optional Deadline
  time, so each successor's Deadline advances with its own occurrence. A fixed
  four-hour grace period auto-defers an uncompleted execution;
  completion and deferral propagate the next scheduled Task immediately. A
  seven-day correction period ends with counter finalization, event-ledger
  history, and deletion of the execution Task. A Series never appears in the
  Registry, on the Dependency Canvas, or as a dependency target.
- **Append-only audit ledger** — `public.events` rejects UPDATE and DELETE and
  survives entity deletion.
- **Background scheduler** — a 60-second QTimer pulse reconciles Recurrence
  Series (grace expiry, succession, missed occurrences, finalization); startup
  performs the same reconciliation before the first view. The database rejects
  unearned Ready transitions.

## Quick start

### 1. Configure `.env`

```dotenv
EFOS_DB_PASSWORD=...
DEEPSEEK_API_KEY=...
EFOS_GOOGLE_CLIENT_ID=...
EFOS_GOOGLE_CLIENT_SECRET=...
EFOS_GOOGLE_CALENDAR_ID=primary
```

Optional connection overrides are `EFOS_DB_HOST`, `EFOS_DB_PORT`,
`EFOS_DB_USER`, and `EFOS_DB_NAME`. A `.env` is discovered from
`EFOS_ENV_FILE`, the source tree or executable folder and their parents, the
working directory, `%APPDATA%\EFOS`, and `~/.efos`.

### 2. First launch

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

All development, test, and packaging steps use the project virtual environment's
interpreter; `build.ps1` resolves `.venv\Scripts\python.exe` automatically and
falls back to `python` only when the environment is absent.

If the target database or schema does not exist, the guided setup wizard asks
for:

- **Mode A** — one-time administrative credentials to create the database,
  execute the canonical schema, and grant routine privileges.
- **Mode B** — a separate low-privilege application role used for daily
  runtime queries. The app password is written to the Windows Credential
  Manager, not to a flat file.

Startup aborts with a detailed discrepancy report if the database exists but
its EFOS schema is partial, corrupted, or mismatched. No destructive recovery is
attempted.

An existing EFOS 2.3.0 database is upgraded automatically to schema 2.4.0 the
first time the 2.4.0 application starts; a 2.2.0 database passes through the
2.3.0 step first, 2.1.0 through 2.2.0 and 2.3.0, and 2.0.0 through the full
chain. The migration chain is transactional and preserves rows:

- **2.0.0 → 2.1.0** creates `public.task_availability_windows`.
- **2.1.0 → 2.2.0** creates the Recurrence Series and template tables, links
  existing recurring Tasks to a Series, copies their rules, notes, availability
  windows, and dependency templates, records any orphan `is_recurring` flag in
  the event ledger, and retires the legacy `public.task_recurrence_rules` table
  and `tasks.is_recurring` column.
- **2.2.0 → 2.3.0** adds the optional `deadline_date` / `deadline_time` columns
  to `public.tasks` and `public.projects` plus their validity and indexes. Every
  existing row gets a NULL Deadline; no data is rewritten.
- **2.3.0 → 2.4.0** adds `recurrence_series.template_deadline_offset_days` and
  `template_deadline_time`, backfills the template from any Deadline already on
  a current execution, and drops the old `tasks_deadline_not_recurring`
  constraint so recurring Tasks can carry a Deadline. All other columns, rows,
  dependencies, notes, and event-ledger records are untouched.

Existing Tasks, Projects, Conditions, dependencies, notes, calendar cache rows,
and the event ledger are preserved throughout, and `schema_meta` is updated at
each step. An orphan `is_recurring` flag with no stored rule becomes a one-shot
Task. If the runtime role cannot execute DDL, EFOS tries the configured
administrative credentials; if neither role may migrate, startup stops with the
exact missing-object report. Starting from an empty database still executes the
canonical schema verbatim.
To apply the migration without opening the UI, run
`.\.venv\Scripts\python.exe main.py --self-test`; it starts the service, performs
the row-preserving migration, reconciles recurrence state, validates the schema, and
writes `efos_selftest.json`.

### 3. Build the Windows executable

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

Output: `release/EFOS.exe`, a portable one-file windowed executable, plus
`EFOS.lnk`. Add `-DesktopShortcut` to place a shortcut on the Desktop. The build
first packages into `build/release-staging`, runs the staged binary's
`--self-test` against the configured database, and only then replaces
`release/EFOS.exe`; the previous verified executable is preserved at
`.tmp/EFOS.previous.exe`.

Verify a packaged build without opening a window:

```powershell
.\release\EFOS.exe --self-test
Get-Content .\efos_selftest.json
```

## Architecture

```
main.py
└─ efos_app/
   ├─ config.py           .env/runtime profile, data directory, UI state
   ├─ credentials.py      Windows Credential Manager wrapper
   ├─ db.py               bootstrap, row-preserving schema migration, verification, query helpers
   ├─ repository.py       transactional CRUD, Recurrence Series lifecycle, append-only events, cache
   ├─ models.py           domain records, enums, graph snapshots
   ├─ logic.py            dependency evaluation, workspace membership, deadlines, recurrence scheduling, recommendations
   ├─ service.py          mutations, startup reconciliation, derived state
   ├─ scheduler.py        60-second recurrence reconciliation pulse
   ├─ calendar_service.py OAuth 2.0, incremental sync, local cache
   ├─ rag_service.py      two-pass DeepSeek pipeline + priority analyzer
   ├─ workers.py          QThread workers for network/probe calls
   ├─ sql/schema.sql      canonical schema executed on first launch
   └─ ui/
      ├─ theme.py         six-stop dark/slate palettes, fs() scaling, QSS
      ├─ widgets.py       shared cards, badges, splitters, + New button, Link/Unlink toggle, toast
      ├─ graph.py         flat dependency canvas + zoom/centre snapshots
      ├─ flow_page.py     canvas workspace and shared Inspector selection signals
      ├─ inspector.py     shared Inspector, Temporal Drawer, and gesture guide
      ├─ dashboard.py     Overview + Manage/Flow dashboard, Linked/Unlinked selection, pinned toolbar
      ├─ registry_page.py sortable registry + operational Status ordering
      ├─ chat_page.py     assistant stream + permanent launchpad
      ├─ calendar_page.py Day/Week/Month/Schedule views
      ├─ settings_dialog.py local appearance/width/text-size preferences
      └─ main_window.py   shell, sidebar, Suggested Focus, status bar
```

### Canonical schema

`efos_app/sql/schema.sql` is the authoritative initialization script for schema
version 2.4.0. Core tables:

- `tasks` — Status: `ready`, `blocked`, `completed`, `deferred`; each recurring
  execution links to its Series through `recurrence_series_id`,
  `recurrence_finalize_at` marks the end of its correction period, and the
  optional `deadline_date` / `deadline_time` pair is the execution's Deadline
  (`deadline_time` is NULL for a date-only Deadline). A recurring execution's
  absolute Deadline is materialized from its Series template.
- `recurrence_series` — internal structural record: recurrence rule, mutable
  template fields (including `template_deadline_offset_days` and
  `template_deadline_time`), `current_task_id`, `next_occurrence_at`, and
  finalized `completed_count` / `deferred_count`
- `recurrence_series_availability`, `recurrence_series_preconditions`,
  `recurrence_series_prerequisites` — the Series template materialized onto each
  new execution
- `projects` — Status: `active`, `stalled`, `shelved`, `resolved`, plus
  `resolution_conditions_unknown` and the optional
  `deadline_date` / `deadline_time` pair
- `conditions` — nullable three-valued external facts
- `task_preconditions`, `project_preconditions`
- `task_prerequisites`, `project_prerequisites`
- `task_availability_windows`, `notes` + one-to-one junction tables
- `events` — append-only audit ledger without foreign keys
- `assistant_threads`, `assistant_messages`
- `custom_queries`
- `calendar_accounts`, `calendar_events` (OAuth metadata + local snapshot)

Native `CHECK` constraints (`valid_task_transition`, `valid_project_transition`,
`valid_task_deadline`, `valid_project_deadline`,
`recurrence_series_deadline_time`) and triggers enforce legal state changes,
reject unearned Ready or resolution transitions, maintain `previous_state`,
synchronize the project requirements flag, keep a Deadline date present whenever
a Deadline time is set (including in the Series template), and block
UPDATE/DELETE on `events`. The availability table has its own range constraints
and `ON DELETE CASCADE` foreign key; it is not referenced by any dependency
trigger. Deadline columns are independent metadata: no trigger or constraint
couples them to Status, resolution, scheduling, or availability. Execution
deletion cascades its dependency rows, and
`recurrence_series.current_task_id` is protected by a partial unique index.

### Authoritative dependency model

- **Precondition** — external 3VL fact. Only `TRUE` clears the barrier; `FALSE`
  and `UNKNOWN/NULL` block.
- **Prerequisite** — internal 2VL state. A source Task counts only when
  `completed`; a source Project only when `resolved`.
- Tasks are `ready` iff every attached precondition is TRUE and every
  prerequisite source satisfies its state. Projects use the same conjunctive
  requirement evaluation.
- Zero dependencies means the execution criteria are satisfied by default for
  a Task. A Project, by contrast, starts with undefined requirements and is not
  eligible for resolution until at least one requirement is attached.
- Task Status is derived automatically. Project eligibility is derived, but
  resolution requires explicit user confirmation.
- New projects begin with `resolution_conditions_unknown = TRUE`; Project
  resolution candidates are suppressed until a dependency is attached and the
  flag drops.
- Removing a dependency deletes only the mapping row, leaves the source record
  untouched, re-evaluates every downstream target, and appends an audit event
  in the same transaction.
- Temporal availability is not a dependency. A Task can be `ready` while its
  availability window is closed, and a `blocked` Task can be inside its
  availability window.
- A Deadline is not a dependency either. It is informational target metadata and
  never participates in precondition or prerequisite evaluation.

### Project resolution confirmation

When an ACTIVE Project has defined requirements and every one is satisfied,
EFOS marks it as a resolution candidate and asks whether the Project is actually
finished:

- **Yes** — the Project is finished. EFOS applies the validated
  `ACTIVE → RESOLVED` transition through the existing Project state machine,
  records the normal `project.state_changed` event, and reevaluates the
  workspace so downstream Tasks and Projects see the new `resolved` source.
- **No** — the Project is not finished. EFOS keeps it ACTIVE and restores its
  dependency placeholder by deleting every Project precondition and prerequisite
  in one transaction. The underlying Conditions, Tasks, and prerequisite
  Projects are neither deleted nor state-changed. The database triggers restore
  `resolution_conditions_unknown = TRUE`; the operation records one
  `dependency.removed` event per mapping row plus one aggregate
  `project.placeholder_restored` event.

Candidates are presented one at a time and the workspace is reevaluated after
each decision, so resolving one Project can surface the next. A confirmed
Project leaves the candidate set because it becomes RESOLVED; a declined Project
leaves it because its requirements were reset and the unknown flag is TRUE.
Only ACTIVE Projects are candidates — STALLED and SHELVED Projects remain
excluded, and reactivating them produces a candidate rather than an automatic
resolution. Every refresh path — startup, ordinary refresh, mutation,
recompute, and a scheduler-triggered refresh — runs through the same
confirmation gate.

### Temporal availability

Availability describes when a Task can actually be performed in the real world
(for example, a telephone call to a business during its operating hours). It is
separate from Task Status, scheduling, and recurrence:

- Every new Task defaults to **24/7 availability**. No configuration is
  required to create or complete a Task.
- Custom availability is optional and is edited through **Edit…** in the
  Temporal Drawer's Availability section. The dialog follows the recurrence
  editor's weekday and window conventions.
- The dialog supports selected weekdays, multiple windows within a day, and
  local wall-clock times such as Mon–Fri 09:00–17:00, selected weekdays
  08:00–12:00, or every day 07:00–22:00.
- A window whose end is at or before its start crosses midnight. It is
  normalized on save into two non-crossing rows (for example Fri 22:00–24:00
  and Sat 00:00–02:00) so evaluation and SQL constraints stay simple.
- `public.task_availability_windows` stores one row per weekday/window:
  `weekday` 0 = Monday … 6 = Sunday, `start_minute` inclusive and `end_minute`
  exclusive, in minutes after local midnight. **No rows means 24/7.**
- Availability never changes Task Status, never affects dependency evaluation,
  never prevents completion, and never prevents Project resolution. It also
  does not reuse `scheduled_start`, `scheduled_end`, or any recurrence record.

The UI presents these as separate concepts: **Status** (formal Task state),
**Availability** (when it can be performed), **Schedule** (a dated block on the
calendar), **Recurrence** (a repeat rule), and **Deadline** (a declared target
date). Selecting 24/7 in the dialog clears custom windows and restores the
default.

### Workspace membership and Inspector selection

Workspace membership is determined by entity state, never by the age of the
record:

| Workspace | Tasks | Projects | Conditions |
|---|---|---|---|
| **Dashboard — Manage and Flow** | Ready, Blocked | Active, Stalled | Visible |
| **Registry** | Completed, Deferred | Resolved, Shelved | Visible |

- Recurring executions follow their Status: an open execution is on the
  Dashboard, while a retained Completed or Deferred execution belongs
  exclusively to the Registry.
- Conditions are visible in all three workspaces and remain unchanged by this
  architecture.
- **LINK** (default) — Manage and Flow share one Inspector selection. Selecting
  an entity in Manage updates the Flow selection and Inspector, and selecting an
  entity in Flow updates the Manage selection and Inspector.
- **UNLINK** — Manage and Flow maintain independent selections. Switching views
  never changes the other view's selection; returning to **LINK** shares the
  active view's current selection.
- **Registry selection is always independent** of the Dashboard in either mode.
  Opening the Registry Inspector never changes the Manage or Flow selection.
- The Linked/Unlinked preference is runtime state and is not persisted across
  application restarts.
- **Selection invalidation** — when an entity leaves a workspace's eligible
  scope after a lifecycle transition, that workspace's Inspector drops it
  immediately. In Linked mode the shared selection is cleared from both views.
  Examples: completing a Ready Task, deferring a Blocked Task, or resolving or
  shelving an Active Project removes it from the Dashboard; reopening a
  Completed/Deferred Task or reactivating a Resolved/Shelved Project removes it
  from the Registry.
- Automatic movement between workspaces is preserved: Task Status derivation,
  recurrence succession and auto-deferral, Project shelving/resolution, and the
  scheduler all refresh the same state-based membership.

Lifecycle operations available from each Inspector:

| Entity | Workspace | Operations |
|---|---|---|
| Ready / Blocked Task | Dashboard | Complete (subject to existing restrictions), Defer, Delete, edit name/Notes, configure Availability/Schedule/Recurrence/Deadline; Flow also configures dependency chains |
| Completed / Deferred Task | Registry | Inspect, rename, edit Notes, Delete, and the lifecycle operations below |
| Active / Stalled Project | Dashboard | Inspect, rename, edit Notes, Delete, Shelve (Active only), Mark stalled (Active only), Reactivate (Stalled), configure Deadline, edit dependencies |
| Resolved / Shelved Project | Registry | Inspect, rename, edit Notes, Delete, Reopen (Resolved) or Unshelve (Shelved) to Active, configure Deadline |

Task reopening and correction rules:

- A **non-recurring Completed Task** may be reopened; it returns to Ready when
  its dependencies are still satisfied (otherwise it returns to Blocked, which
  is what the database state machine permits).
- A **recurring Completed Task** cannot be reopened because its successor
  occurrence already exists.
- A **non-recurring Deferred Task** may be reopened to Ready when it has no
  blocking dependency, or to Blocked when it does.
- A **recurring Deferred Task** can never be reopened or reactivated. It may only
  be corrected to Completed inside its existing seven-day retention period, and
  that correction is available from the Registry because the execution is no
  longer on the Dashboard.
- **Resolved and Shelved Projects** may both be returned to Active from the
  Registry (Reopen / Unshelve). Reopening a Resolved Project clears its satisfied
  dependencies and restores the undefined-requirements placeholder, as before.

### Temporal Drawer

The Inspector's bottom-bar **Temporal** drawer holds every temporal editor so the
general metadata area stays uncluttered. Each property is independent:

| Property | Non-recurring Task | Recurring Task | Project |
|---|---|---|---|
| **Availability** | Yes | Yes (current execution) | No |
| **Schedule** | Yes | Yes (fixed occurrence window) | No |
| **Recurrence** | Yes (creates a Series) | Yes (current execution only) | No |
| **Deadline** | Yes | Yes (Series template; advances with each execution) | Yes |

- **Availability** describes when a Task can be performed and never changes
  Status.
- **Schedule** is a dated block on the Calendar and never changes Status.
- **Recurrence** attaches the Task to a Recurrence Series. A Deadline no longer
  blocks recurrence configuration, and the drawer offers Deadline editing on
  recurring executions as well as ordinary Tasks.
- **Deadline** is optional target metadata with a required date and an optional
  time. On a recurring Task it is part of the Series template rather than a
  separate rule; see **Deadlines** below.

### Deadlines

A Deadline is an optional metadata property of **Tasks** and **Projects**. It is
a declared target for completing a Task or resolving a Project. A recurring
Task's Deadline belongs to its Recurrence Series and advances with each
generated execution.

- **Required date, optional time.** `public.tasks` and `public.projects` store
  `deadline_date date` plus a nullable `deadline_time time without time zone`. A
  date-only Deadline keeps `deadline_time = NULL`; EFOS never invents a midnight
  time. The Deadline dialog exposes a date field and an opt-in **Also specify a
  time** control, and supports setting, editing, and clearing.
- **Independent of Schedule and Availability.** A Task may have neither a
  Schedule nor a Deadline, a Schedule without a Deadline, a Deadline without a
  Schedule, or both. Setting or changing one property never configures or
  rewrites the other; the current execution's Deadline remains fixed when its
  Schedule moves. Projects have a Deadline but no Schedule or Availability.
- **Recurring Tasks: Series-owned advancement.** The Recurrence Series template
  stores `template_deadline_offset_days` (the Deadline's offset in calendar days
  from each execution's scheduled occurrence date) and
  `template_deadline_time`. When a successor execution is generated, its
  Deadline is materialized from **its own** occurrence date plus that offset, so
  the predecessor's absolute date is never copied. A monthly execution scheduled
  for December 4, 2026 with a December 6, 2026 Deadline is followed by a
  January 4, 2027 execution with a January 6, 2027 Deadline, then a February 4
  execution with a February 6 Deadline, and so on. Month boundaries, skipped
  months, leap years, and year transitions follow the existing Recurrence Series
  progression because the successor occurrence date is the base.
- **Every successor path uses the template.** Completion, manual deferral, and
  automatic four-hour grace expiry all terminate the current execution and run
  the same succession path, so each produces the same advanced Deadline. Missed
  occurrences skipped during startup/scheduler reconciliation also materialize
  the deadline for the next applicable execution. Editing the current
  execution's Deadline updates the Series template; editing a retained
  historical execution changes only that record; clearing the current
  execution's Deadline stops future materialization. The schedule is always
  recurrence-derived and is never derived from the Deadline.
- **Metadata, not lifecycle.** A Deadline never blocks or defers a Task, never
  prevents completion, never prevents Project resolution, and never shelves a
  Project. Missing a Deadline triggers no automatic transition and no scheduler
  action. EFOS also adds no "Approaching", "Overdue", or "Due Soon" status or
  label: the date itself communicates that a future Deadline is approaching and
  a past Deadline is overdue. A Deadline is intended to influence Suggested Focus
  in a future implementation; Suggested Focus itself is unchanged.
- **Calendar presentation.** Deadlines appear in the existing Day, Week, Month,
  and Schedule views as **red all-day events pinned at the top of their date,
  above the hourly time grid**. They never render as timed blocks and never
  occupy calendar space. A Deadline with a user-specified time displays that
  time; a date-only Deadline displays only the date.
- **Active-entity visibility.** Only Deadlines belonging to Active entities
  appear on the Calendar:

  | Entity | Deadline visible |
  |---|---|
  | Ready Task (including a recurring execution) | Yes |
  | Blocked Task | Yes |
  | Completed Task | No |
  | Deferred Task | No |
  | Active Project | Yes |
  | Stalled Project | Yes |
  | Resolved Project | No |
  | Shelved Project | No |

  A lifecycle transition changes calendar visibility only. When a recurring
  execution is completed or deferred, its marker disappears and the successor's
  advanced Deadline becomes visible. The stored Deadline survives Completion,
  Deferral, Resolution, and Shelving, and becomes visible again if the entity
  returns to an active state.
- **Interaction.** Double-clicking a Task's Deadline opens Dashboard → Manage
  with that Task selected in the Inspector, matching the existing scheduled-Task
  behavior. This includes a recurring execution's Deadline. Double-clicking a
  Project's Deadline follows the existing Project navigation and selects the
  Project in the same Inspector.
- **Overview.** The Overview metric tile is **Deadlines** (replacing the former
  Scheduled Blocks tile). It counts Deadlines belonging to Active Tasks
  (including active recurring executions) and Active/Stalled Projects and
  excludes Completed, Deferred, Resolved, and Shelved entities.

### Recurring Tasks and Recurrence Series

A **Recurrence Series** is an internal structural database object, not a
user-facing EFOS entity. It never appears in the Registry, as a node on the
Dependency Canvas, or as the target of a dependency. A Series originates when a
Task is configured as recurring and is managed through that Task's current
execution. It is persistent independently of the individual execution Tasks.

Each Series owns:

- the recurrence rule (`daily` / `weekly` / `monthly` / `yearly`, interval,
  by-day or month-day selection, occurrence count or until-date bound);
- exactly one **mutable Task template** (name, scheduled window clock,
  availability windows, preconditions, prerequisites, note content, and the
  Deadline offset/time template);
- `current_task_id`, the single open execution Task;
- `next_occurrence_at`, the candidate successor occurrence; and
- finalized `completed_count` and `deferred_count` counters.

**Successive execution Tasks.** Every recurrence occurrence is a new, distinct
Task with its own id, lifecycle state, schedule, dependency rows, note, and
event history. Monday's execution is Task A, Tuesday's is Task B, and so on;
`created_at` provides their chronological order. The Series reference is updated
transactionally whenever a successor is created, so only one execution owns the
Series at a time. Changes to the template affect subsequent executions only;
already-created execution Tasks are never rewritten.

**Scheduling.** Occurrences are generated from calendar dates with local
wall-clock times, so month lengths, year boundaries, leap years, and daylight
saving transitions are handled correctly (a 09:00 daily execution remains 09:00
across a DST change). EFOS creates one applicable execution at a time rather
than generating an unlimited future collection.

**Deadline succession.** The Series template also stores the Deadline offset
from the execution occurrence date and the optional Deadline time. Every
successor materializes its Deadline from its own occurrence date, so the
Deadline advances with the Series rather than repeating the predecessor's
absolute date. A monthly December 4 execution with a December 6 Deadline is
followed by a January 4 execution with a January 6 Deadline and a February 4
execution with a February 6 Deadline. Completion, manual deferral, automatic
grace expiry, and startup/scheduler succession all use the same template path.
Editing the current execution's Deadline updates the template; editing a
retained execution does not. Clearing the Deadline stops future materialization.
The Schedule is always derived from the recurrence rule and never from the
Deadline.

**Four-hour grace period and deferral.** A recurring execution has a fixed
four-hour grace period after its scheduled window ends. If it is not Completed within
that period, EFOS automatically marks it Deferred. The grace period is not
user-configurable. Manual deferral remains available alongside automatic
deferral. The execution terminates at completion or deferral; the next
scheduled Task is created immediately, transactionally, and exactly once. The
same propagation path is used whether the trigger is a user action, the
scheduler, or startup reconciliation. Recurring executions may not be Completed
before their scheduled start time; ordinary Tasks may.

**Seven-day correction and finalization.** A Completed or Deferred execution
enters a seven-day correction period. During that period the execution remains
inspectable and associated with its Series, the next execution may already be
running, and a Deferred outcome may be corrected to Completed. Correction does
not reopen the Task and never creates another successor. When the period
expires, EFOS finalizes the outcome, increments the matching Series counter,
records the relevant history in the append-only event ledger, and deletes the
execution Task. After deletion the outcome cannot be corrected. Completed and
Deferred executions share this lifecycle. There is no Task archival and no
separate recurring-execution history table: the event ledger is the historical
record.

**Dependencies.** Dependencies remain execution-specific: a relationship
involving a recurring Task references an individual execution Task, never its
Series. Dependency rows are copied from the template onto each successor.
When an execution is finalized and deleted, its dependency rows are removed by
the existing cascading deletion behavior and the removal is recorded in the
event ledger. A dependent Task previously blocked by a Deferred prerequisite is
released by that removal rather than remaining permanently blocked; the same is
true when the prerequisite was Completed. The ledger retains the creation,
removal, and Task state transition history.

**Missed occurrences and startup reconciliation.** If EFOS is closed when one or
more occurrences would have been processed, those missed occurrences are
skipped. On startup EFOS reconciles every active Series against the current
local date and time before the application presents its initial current-state
view: expired grace periods are auto-deferred, interrupted succession is
finished, the schedule advances past missed occurrences, and the next applicable
future execution Task is created. No Task, completion, deferral, or
execution-history record is fabricated for a skipped occurrence; the resulting
historical gaps are intentional. The same reconciliation runs on every
60-second scheduler pulse.

**Counters.** Completion and deferral counters are updated only at
finalization, so a correction made during the correction period is reflected in
the final totals.

### Notes

`notes` is a central table mapped one-to-one through `task_notes`,
`project_notes`, and `condition_notes`. Note edits save on focus blur. An empty
edit never overwrites or deletes historical content; only the trash icon
removes the note. Context changes synchronously commit a pending note before
navigation. Entity deletion removes the entity row, mapping row, and note in one
transaction.

### Assistant pipeline

Exactly two DeepSeek calls per ordinary message:

1. **Intent routing** → `QUERY` or `CHAT`.
2. **SQL compiler or grounded text**. SQL runs inside a `READ ONLY` transaction
   with a statement timeout, 200-row cap, and a strict local guard.

The top-3 priorities preset is intercepted before any model call and answered by
a deterministic, read-only analyzer that only selects authoritatively Ready
Tasks.

Conversation threads are stored in PostgreSQL. The repository keeps at most 256
threads with a rolling FIFO deletion at the boundary. Custom queries store a
short display label separately from the full backend prompt and support create,
edit, delete, reorder, and favorite pins.

### Google Calendar

- OAuth 2.0 authorization code flow with PKCE and a loopback redirect.
- Scope: `calendar.readonly`. Access and refresh tokens live only in the Windows
  Credential Manager.
- One-way Google → EFOS synchronization, incremental via `syncToken`; a full
  import is used only on first sync or when Google expires the token.
- The local snapshot is preserved when synchronization fails and the header
  displays `Sync Unavailable — Data Stale as of [timestamp]`.
- Incoming datetimes are converted to the local Windows system timezone before
  storage because schedules use `timestamp without time zone`.
- Collision detection runs entirely offline against the persisted cache. Local
  scheduling conflicts present a warning with an explicit **Force Save** button.
  The legacy API-key audit panel is removed.
- Local Task and Project Deadlines are rendered alongside the synchronized cache
  as all-day markers; they are EFOS metadata and are never written back to
  Google Calendar.

### Application scheduler

A 60-second QTimer in the application layer reconciles every active Recurrence
Series. It repairs a missing next-occurrence marker, finishes succession left
incomplete by an interruption, auto-defers executions whose four-hour grace
expired, creates the next execution for a Series with no open Task, and
finalizes executions whose seven-day correction period ended. Each operation is
transactional and idempotent: a Series row lock and `current_task_id` check
guarantee succession happens exactly once even when the scheduler, startup
reconciliation, or a user action race. `EFOSService.start()` runs the same
reconciliation before any view is loaded.

## Using EFOS

- **Overview** — workload snapshot, Ready Tasks, Deadlines, schedule, Projects,
  and dependency health, plus a **+ New** menu button in the hero card. The
  **Deadlines** tile counts only Active Tasks and Active/Stalled Projects.
- **Dashboard → Manage** — the toolbar title reads **Active Workspace**. Create
  via the **+ New** menu above the Inspector, rename, inspect, schedule,
  configure availability, configure recurrence, configure Deadlines, attach
  dependencies, defer/reopen, shelve/unshelve, toggle Conditions, and write
  notes. Availability and Deadline rows appear only when configured; recurring
  executions show their Series schedule, the fixed `4 hours` grace period, and
  finalized Series counters, while a retained execution shows its seven-day
  correction window. A recurring Task's Deadline is editable in the Temporal
  drawer; changing it also updates the Series template so future executions
  advance their Deadlines. A Deferred execution offers **Correct to completed**
  inside its seven-day correction period; recurring executions are never reopened.
  When a Project's defined requirements are all satisfied, a Yes/No dialog asks
  whether the Project is actually finished. The Inspector width is draggable
  between 360 and 420 px.
- **Dashboard → Flow** — the toolbar title reads **Dependency Canvas**. Drag from
  a node's right-hand port. Wheel zooms; middle-drag pans; double-click an edge
  or press Delete to remove a dependency. The Inspector includes the current
  canvas gesture guide. Switching appearance or text size rebuilds the interface
  but keeps the current zoom level and scroll/centre position. The **Link / Unlink**
  slider toggle in the toolbar above the Inspector switches selection
  sharing between Manage and Flow.
- **Registry** — filter by object type, type to see autocomplete suggestions,
  click column headers to sort, and inspect closed records. Registry membership
  is the **Completed** and **Deferred** Tasks, **Resolved** and **Shelved**
  Projects, and Conditions; active work lives on the Dashboard. The Tasks view
  opens on the operational Status order **Completed → Deferred**, alphabetized
  inside each status. The Status column always shows the Task's formal state;
  availability, schedule, Deadline, recurrence, and Series counters appear in the
  row tooltip. A Completed non-recurring Task can be reopened, a Deferred non-
  recurring Task returns to Ready or Blocked based on its dependencies, a Deferred
  recurring execution offers **Correct to completed** inside its seven-day retention
  period, and Resolved/Shelved Projects offer **Reopen** / **Unshelve**.
  Recurrence Series themselves never appear as Registry rows.
- **Assistant** — use a default or custom launchpad query. The right panel shows
  the context envelope and the two-pass routing trace.
- **Calendar** — switch among Day, Week, Month, and Schedule. Deadlines render as
  red all-day markers at the top of their date and show a time only when one was
  supplied. Double-click a scheduled task or either kind of Deadline to open it
  in Dashboard → Manage with the Inspector selected; external events are
  read-only. Calendar blocks are scheduling data, not temporal availability.
- **Settings** — the sidebar gear (or `Ctrl+,`) opens local preferences only:
  three appearance choices (Dark / Graphite / Slate), the Inspector width presets
  (360 / 390 / 420 px), text size (Default / Large / Extra Large), the default
  landing view, and Flow startup auto-layout. Everything is stored in
  `ui_state.json`; the PostgreSQL schema is never touched.

Keyboard shortcuts: `Ctrl+1…5` pages, `Ctrl+N` new task, `Ctrl+R` recompute,
`Ctrl+K` assistant, `Ctrl+,` settings. `Enter` sends; `Shift+Enter` inserts a
newline.

## Tests

```powershell
$env:QT_QPA_PLATFORM="offscreen"
$env:QT_QPA_FONTDIR="C:\Windows\Fonts"
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
```

The suite creates and drops disposable PostgreSQL databases (`efos_test_*`,
`efos_bad_*`, and `efos_migrate_*`) and covers:

- first-launch schema bootstrap, partial-schema abort, and the row-preserving
  2.0.0 → 2.1.0 → 2.2.0 → 2.3.0 → 2.4.0 migration with Task, Project, note,
  dependency, recurrence-configuration, Deadline-column, Series Deadline-template,
  and event-ledger preservation
- the complete recurring-Tasks lifecycle: Recurrence Series creation from a
  Task, successive distinct execution Tasks, mutable template application,
  completion-triggered and manual-deferral-triggered propagation, automatic
  deferral exactly four hours after the scheduled window ends, exactly-once
  propagation under repeated scheduler execution and interrupted recovery,
  `current_task_id` maintenance, Deferred → Completed correction inside seven
  days, no correction after finalization, counter updates only at finalization,
  finalized Task deletion, event-ledger retention, dependency removal and
  dependent-Task release on prerequisite deletion, missed-occurrence skipping,
  and startup reconciliation before the first view
- Registry and Dependency Canvas exclusion of Recurrence Series
- calendar recurrence generation across month lengths, leap years, year
  boundaries, and daylight saving wall-clock transitions
- all supported Task and Project states
- conjunctive preconditions, FALSE/NULL handling, prerequisite completion gates,
  and Project resolution candidate detection
- Project resolution confirmation: Yes resolves through the validated state
  machine; No atomically clears the Project's preconditions and prerequisites,
  preserves the underlying entities, lets the trigger restore
  `resolution_conditions_unknown = TRUE`, and reevaluates downstream work
- database rejection of forced Ready/resolution transitions
- unknown-requirement blocking and exclusion of STALLED/SHELVED Projects
- dependency removal cascade, transactional events, append-only enforcement,
  and complete rollback when placeholder restoration fails
- sequential startup, refresh, recompute, and scheduler candidate prompts
  without a repeated prompt after declining
- temporal availability: 24/7 default, custom weekday windows, multiple daily
  windows, cross-midnight normalization, persistence/edit/clear, and proof that
  availability never changes Status, completion, or Project resolution
- Deadlines: creation/editing/removal for Tasks and Projects, required date with
  an optional time, date-only values remaining date-only, independence from
  Schedule and Availability, recurring Deadlines seeded into and advanced by the
  Series template (including the December 4 → January 4 / December 6 → January 6
  acceptance scenario), advancement through completion, manual deferral, and
  automatic grace expiry, retained-execution and template-edit separation,
  all-day red Calendar placement, optional time display, Task and Project
  Deadline double-click navigation to Dashboard → Manage, active-entity Calendar
  visibility, no lifecycle consequences for a missed Deadline, and the Overview
  Deadlines tile replacing Scheduled Blocks
- the Inspector architecture: Linked selection synchronization between Manage and
  Flow, independent selections when Unlinked, the **LINK / UNLINK** toggle
  control, independent Registry selection, selection invalidation when an entity
  leaves a workspace, and state-based membership across every Task and Project state
- the specified reopening and correction restrictions: non-recurring Completed
  Tasks reopen, recurring Completed Tasks do not, non-recurring Deferred Tasks
  return to Ready or Blocked by dependency state, recurring Deferred Tasks are
  correction-only inside seven days, and Resolved/Shelved Projects reactivate
- note blur semantics and atomic cascade deletion
- 256-thread FIFO (bounded in tests), custom query metadata separation
- calendar cache collisions, stale-state warning, timezone mapping
- typed registry sorting, autocomplete selection, Suggested Focus navigation,
  notes context interception, assistant priority routing, four calendar views,
  the availability dialog and Status/Availability separation, the three-choice
  appearance and 360/390/420 px Inspector-width presets, unified two-pane page
  geometry, assistant bottom-scroll, calendar time-grid padding, and Google
  OAuth failure/timeout recovery
- the Default / Large / Extra Large text-size presets, their persistence, and
  the `fs()` 8 px floor (13 px for Large, 15 px for Extra Large small labels)
- the Registry's default operational Status order (**Completed → Deferred**) and
  its column-click direction toggles
- the centred Active Workspace / Dependency Canvas Dashboard titles and the
  toolbar's alignment with the left workspace column
- Flow zoom, scroll/centre position, tab, and toolbar visibility surviving
  `_rebuild_interface()` (appearance and text-size changes)

## Security

- PostgreSQL passwords, DeepSeek keys, and Google OAuth tokens are held in memory;
  OAuth tokens and the optional app-role password are stored in the Windows
  Credential Manager.
- The packaged build does not embed `.env`.
- Model-generated SQL is validated and executed read-only with a row cap.
- `public.events` is append-only at the database layer.
- Google synchronization is read-only and one-way.

## Repository layout

```
main.py                 entry point
efos_app/               application package
assets/                 Windows version metadata
scripts/                demo seed + build icon helper
tests/                  logic, integration, and headless UI tests
build.ps1               test + staged verification + PyInstaller packaging
release/                generated EFOS.exe and README.txt
requirements.txt
```
