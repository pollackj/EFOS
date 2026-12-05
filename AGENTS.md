# EFOS — Agent & Engineering Guide

## Project Overview
- **Application:** EFOS (Executive Function Operating System — deterministic desktop task/project/condition dependency manager).
- **Stack:** Python 3.x, Qt (`PyQt6`), PostgreSQL (`localhost:5432/efos`), packaged via `build.ps1` (PyInstaller) into `release/EFOS.exe`.

## Core Architecture & Invariants
- **Database Schema (`efos_app/sql/schema.sql` & `efos_app/db.py`):**
  - Frozen unless explicitly requested. When an additive schema change is explicitly requested, update `SCHEMA_VERSION` in `config.py`, `efos_app/sql/schema.sql`, `EFOS_REQUIRED_COLUMNS` / `EFOS_INDEXES` in `db.py`, and add a non-destructive `migrate_vX_Y_to_vX_Z` helper in `db.py` so existing databases upgrade cleanly without dropping tables or rows.
  - All database timestamps use `timestamp without time zone` in local wall-clock time.

- **UI & Styling (`efos_app/ui/`):**
  - Always use valid palette keys from `theme.py` via `c(...)` (e.g., `surface`, `surface_2`, `surface_3`, `input`, `border`, `border_hi`, `accent`, `text`, `text_soft`, `muted`, `faint`, `task`, `project`, `condition`, `green`, `amber`, `red`, `teal`).
  - Theme system uses 3 dark-to-slate presets (`Dark`, `Graphite`, and `Slate`, mapped internally to stops `0`, `2`, and `4`); do not reintroduce light themes.
  - Scale typography via `fs(px)` from `theme.py` (`Default` / `Large` / `Extra Large` presets) so small UI text remains readable without clipping.
  - `rgba(key_or_hex, alpha)` in `theme.py` accepts palette keys and hex strings; keep QSS rules valid and verify zero Qt stylesheet warnings at startup.
  - Always use `GreenCheckBox` from `widgets.py` (crisp green-outlined checkmark) for checkboxes rather than solid-fill `QCheckBox` indicators.
  - When styling custom `QPushButton` subclasses directly via `self.setStyleSheet(...)`, target the subclass name (e.g., `HelpButton { ... }`) rather than `QPushButton`.
  - Reuse shared UI primitives (`SectionLabel`, `Divider`, `Badge`, `MetricCard`, `ClickableRow`, `ElidedLabel`, `GreenCheckBox`, existing layout spacing) so new panels match the Inspector and main window.
  - Keep `InspectorPanel` focused on core header/actions, top metadata (`Status`, `Availability`, `Schedule`, `Deadline`, `Recurrence`, `Requirements`, `Created`), `DEPENDENCIES`, and `NOTE`; temporal editors (`Schedule`, `Availability`, `Recurrence`, `Deadline`) belong in the contextual slide-out temporal drawer rather than bloated inline form sections.
  - Workspace membership is state-based: Dashboard (Manage + Flow) owns Ready/Blocked Tasks and Active/Stalled Projects; Registry owns Completed/Deferred Tasks and Resolved/Shelved Projects; Conditions stay visible in both. Manage and Flow share one Linked Inspector selection (with an Unlink/Link control) while Registry selection stays independent.

- **Graph Layout (`efos_app/ui/graph.py`):**
  - Connected chains flow left-to-right (upstream Tasks/Conditions on the left, downstream Projects on the right), sorted alphabetically by Project with upstream dependencies clustered and vertically centered beside their target.
  - Keep the `CANVAS GESTURES` guide visible on the Flow canvas (bottom-right overlay) rather than hidden in the empty-selection Inspector state.

## Workflow & Verification Rules
1. **Plan First for Multi-File Features:** Before editing multiple files, outline affected modules and shared state changes.
2. **Test Locally:** Verify changes using `.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider` and a brief GUI smoke check (`main.py`) rather than `uv run` (which fails under sandbox cache locks), confirming clean startup with zero Qt stylesheet or console warnings.
3. **Packaging:** Do NOT run `build.ps1` automatically after minor edits; only run it when explicitly asked to build `release/EFOS.exe`.
