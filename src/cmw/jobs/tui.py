"""Observation-only Textual client; all controls revalidate in the queue store."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import unicodedata
from copy import deepcopy
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual import events
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Input, Label, Static, TextArea

from .cli import elapsed, safe_text, name_text, tail, guard_text, external_detail, usage_cells, usage_detail, usage_summary, machine_text, machine_detail, sharing_text, job_sharing_detail, observation_sharing
from .store import ACTIVE, PENDING, JobsError, Store
from .status_presentation import admission_presentation, scheduling_detail
from .navigation import NavigationApp, NavigationTable
from .locations import discover
from .folder_opener import OpenResult, open_location, request_open
from .history_ui import HistoryDetails, ProgressHistory
from .copy_ui import CopyPreview, FrozenText, SelectableStatic
from .clipboard import copy_text
from .suspension_ui import SuspensionConfirm
from .sources_ui import Sources
from .review_ui import ReviewScreen
from .catalogue_ui import LocalCatalogue, CatalogueSearch, CatalogueDetails
from .review_models import cached_review, review_text
from .suspension_presentation import effective_status, intended_action, suspension_summary, suspension_detail, submission_text


def _database_identity(store):
    """Metadata-only worker check; never called from the Textual event loop."""
    try:
        value = store.path.stat()
    except OSError:
        return None
    return value.st_dev, value.st_ino


# Read states in which another bounded catch-up poll can make progress.
_CATCHUP_HEALTH = frozenset({'OK', 'DEGRADED', 'PARTIAL'})


def _catching_up(snapshot):
    """Whether a live snapshot still has bounded backlog to read."""
    return snapshot is not None and (snapshot.completeness == 'CATCHING_UP'
                                     or any(source.has_more for source in snapshot.sources))


def literal(value):
    return Text(safe_text(value))


def table_name(value, width):
    """Keep both ends of a literal name within the renderer's display-cell budget."""
    text = name_text(value)
    if cell_len(text) <= width:
        return Text(text, no_wrap=True)
    suffix_budget = (width - 1) // 2
    suffix = ""
    for char in reversed(text):
        if cell_len(char + suffix) > suffix_budget:
            break
        suffix = char + suffix
    # A cropped suffix must not begin with an orphan combining/variation mark.
    suffix = suffix.lstrip(" ")
    while suffix and unicodedata.category(suffix[0]).startswith("M"):
        suffix = suffix[1:]
    prefix = set_cell_size(text, width - 1 - cell_len(suffix)).rstrip()
    return Text(prefix + "…" + suffix, no_wrap=True)


def managed_columns(viewport_width, *, bounded=False):
    """Keep identification stable across lifecycle changes; scroll below 59 columns."""
    columns = [('id', 'ID P/A' if bounded and viewport_width < 128 else 'JOB ID', 8),
               ('files', 'FILES', 5), ('name', 'NAME', 12), ('status', 'STATUS', 10), ('elapsed', 'ELAPSED', 10)]
    if viewport_width >= 108:
        columns[-1:-1] = [('cpu_now', 'CPU NOW', 7), ('ram_now', 'RAM NOW', 15)]
    if viewport_width >= 128:
        columns.insert(0, ('order', 'ORDER', 5))
        columns.insert(4, ('role', 'ROLE', 9) if bounded else ('engine', 'ENGINE', 7))
        columns.insert(-3, ('cpus', 'CPUS', 4))
    if viewport_width >= 168:
        columns.append(('reason', 'REASON', 24))
    # Each cell has one space either side; reserve the vertical scrollbar too.
    remaining = viewport_width - 2 - sum(width + 2 for key, _, width in columns if key != 'name') - 2
    return [(key, label, max(12, remaining) if key == 'name' else width) for key, label, width in columns]


def timestamp(value):
    return "—" if value is None else datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def detail(job, *, narrow=False):
    if not job:
        return "No selection. Add a prepared job through cmw jobs add."
    resource = job["resources"]
    completion = (suspension_summary(job) + '\n'
                  if 'completion' in job.get('ownership_holds', {}) else '')
    resources = (f"Requested: {resource['cpus'] or '—'} CPUs / {resource['memory_gib'] or '—'} GiB\n"
                 f"MPI: {resource['mpi_ranks'] or '—'} ranks × {resource['threads_per_rank'] or '—'} threads/rank\n" if narrow else
                 f"CPUs requested: {resource['cpus'] or '—'}    MPI ranks: {resource['mpi_ranks'] or '—'}    "
                 f"Threads/rank: {resource['threads_per_rank'] or '—'}    RAM requested: {resource['memory_gib'] or '—'} GiB\n")
    return (f"SELECTED: {job['display_id']} / {name_text(job['name'])}\n"
            f"Status: {effective_status(job)}    Order: {job['order'] or '—'}    Engine: {job['engine']}\n"
            f"{usage_summary(job.get('usage'))}\n"
            f"{resources}"
            f"Working directory: {job['cwd']}\n{_backend_line(job)}{completion}{job['reason'] or '—'}")


def _backend_line(job):
    """Argv-only marker; evidence itself is read by `cmw jobs show` on the owner."""
    argv = job.get('argv') or []
    if '--binary-manifest' not in argv:
        return ''
    index = argv.index('--binary-manifest')
    name = argv[index + 1] if index + 1 < len(argv) else '?'
    return f"Backend: EXPERIMENTAL binary manifest {name}; evidence via `cmw jobs show`\n"


class Prompt(ModalScreen):
    BINDINGS = [("escape", "dismiss(None)", "Back")]
    DEFAULT_CSS = """
    Prompt { align: center middle; background: $background 70%; }
    Prompt > Vertical { width: 64; height: auto; max-height: 90%; padding: 1 2; border: round $accent; background: $surface; }
    Prompt Input { margin: 1 0; }
    Prompt Button { margin-top: 1; }
    """

    def __init__(self, message, *, order=False):
        super().__init__()
        self.message, self.order = message, order

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(literal(self.message))
            yield Input(placeholder="New pending order" if self.order else "Type CANCEL to confirm", id="answer")
            yield Button("Apply", id="apply", variant="primary")
            yield Button("Back", id="back")

    def on_mount(self):
        self.query_one(Input).focus()

    def on_input_submitted(self, event):
        self.dismiss(event.value)

    def on_button_pressed(self, event):
        self.dismiss(self.query_one(Input).value if event.button.id == "apply" else None)


class Inspect(ModalScreen):
    BINDINGS = [Binding("d", "doctor", "Doctor", priority=True), ("y", "select_text", "Select frozen text"), ("escape", "dismiss(None)", "Back"), ("q", "dismiss(None)", "Back"), ("ctrl+c", "dismiss(None)", "Back")]
    DEFAULT_CSS = """
    Inspect { align: center middle; background: $background 70%; }
    Inspect > Vertical { width: 94%; height: 90%; border: round $accent; padding: 1 2; background: $surface; }
    Inspect VerticalScroll { height: 1fr; }
    Inspect Static { height: auto; }
    """

    def __init__(self, store, job_id, logs=False, job_provider=None, progress_provider=None, execution_provider=None, expected_attempt=None, review_provider=None, doctor_target=None):
        super().__init__()
        self.doctor_target = doctor_target
        self.expected_attempt = expected_attempt
        self.store, self.job_id, self.logs = store, job_id, logs
        self.log_stamps = None
        self.job_provider = job_provider
        self.progress_provider = progress_provider
        self.execution_provider = execution_provider
        self.review_provider = review_provider

    def compose(self):
        with Vertical():
            yield Label("LOG TAIL · stdout / stderr · bounded to 16 KiB each" if self.logs else "ATTEMPT DETAILS")
            with VerticalScroll():
                yield SelectableStatic(id="body", markup=False)
            yield Label(("D: Doctor · " if self.doctor_target and not self.logs else "")
                        + "Esc / Q: back · Y: select text · PgUp / PgDn: scroll")

    def on_mount(self):
        self.refresh_content()
        self.refresh_timer = self.set_interval(1 if self.logs else 0.5, self.refresh_content)

    def on_unmount(self):
        if timer := getattr(self, 'refresh_timer', None):
            timer.stop()

    def action_select_text(self):
        self.app.push_screen(FrozenText(str(self.query_one("#body", Static).render())))

    def action_doctor(self):
        if self.logs or self.doctor_target is None:
            return
        from cmw.doctor.presentation import DoctorReport
        state, job_id, attempt_id = self.doctor_target

        def inspect():
            from cmw.doctor.service import inspect_local
            return inspect_local(state=state, job_id=job_id, expected_attempt_id=attempt_id)

        self.app.push_screen(DoctorReport(self.doctor_target, f'LOCAL / {self.job_id} / {attempt_id}',
                                         loader=inspect))

    def refresh_content(self):
        if not self.is_attached or self not in self.app.screen_stack or not self.query('#body'):
            return
        if getattr(self.query_one("#body", Static), "_copy_selected", False):
            return
        job = (self.job_provider(self.job_id) if self.job_provider and not self.logs else
               next((j for j in self.store.snapshot()["jobs"] if j["display_id"] == self.job_id), None))
        if not job or self.expected_attempt is not None and job["attempt_id"] != self.expected_attempt:
            self.query_one("#body", Static).update("Job/attempt is no longer available")
            return
        if self.logs:
            stamps = []
            for path in job["logs"].values():
                try:
                    stat = Path(path).stat()
                    stamps.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
                except FileNotFoundError:
                    stamps.append(None)
            if stamps == self.log_stamps:
                return
            self.log_stamps = stamps
            text = "\n\n".join(f"{stream.upper()} · {path}\n{tail(path)}" for stream, path in job["logs"].items())
        else:
            text = (detail(job) + f"\n\nNote (human annotation):\n{job.get('note') or '—'}\n\n"
                    + job_sharing_detail(job) + "\n\n" + usage_detail(job.get("usage")) + "\n\n" + machine_detail(getattr(self.app, "activity_projection", {}).get("machine_usage")) + f"\n\nAttempt: {job['attempt_id']}\n"
                    f"Enqueued: {timestamp(job['enqueued_at'])}\nStarted: {timestamp(job['started_at'])}\n"
                    f"Finished: {timestamp(job['finished_at'])}\nExit code: {job['exit_code']}   Signal: {job['signal']}\n"
                    f"Failure policy: {job['on_failure']}\nCHECK: Not evaluated\n\n"
                    + json.dumps({key: job[key] for key in ("argv", "env", "cwd", "logs", "worker", "group", "layout")}, indent=2, ensure_ascii=False))
        if not self.logs and job.get("suspension"):
            text += "\n\n" + suspension_detail(job)
        if self.execution_provider and not self.logs and job['status'] in ACTIVE:
            observation = self.execution_provider(job)
            text += "\n\nEXECUTION OBSERVATION — read only\n"
            text += (json.dumps(observation, indent=2, ensure_ascii=False) if observation is not None
                     else "Observation pending / unavailable; stored status is not freshly verified.")
            if self.app.execution_error:
                text += "\n" + self.app.execution_error
        if self.progress_provider and not self.logs:
            snapshot = self.progress_provider(job)
            if snapshot is not None:
                from cmw.progress.formatting import progress_text
                text += "\n\nSCIENTIFIC EVIDENCE — parser success does not verify execution\n" + progress_text(snapshot, detailed=True)
                if self.app.progress_error:
                    text += "\nObservation read unavailable; cached evidence: " + self.app.progress_error
        if self.review_provider and not self.logs:
            review = self.review_provider(job)
            if review is not None:
                text += "\n\n" + review_text(review)
        self.query_one("#body", Static).update(literal(text))


class NoteEditor(ModalScreen):
    """An explicit save targets the captured attempt/revision, never a display label."""
    BINDINGS = [Binding("ctrl+s", "save", "Save", priority=True),
                Binding("escape", "dismiss(None)", "Cancel", priority=True),
                Binding("ctrl+c", "detach", "Detach without saving", priority=True)]
    DEFAULT_CSS = """
    NoteEditor { align: center middle; background: $background 70%; }
    NoteEditor > Vertical { width: 94%; height: 85%; border: round $accent; padding: 1 2; background: $surface; }
    NoteEditor #note-title { height: 1; }
    NoteEditor TextArea { height: 1fr; margin: 1 0; }
    NoteEditor #note-error { height: auto; max-height: 3; color: $warning; }
    NoteEditor Horizontal { height: 3; }
    NoteEditor Button { min-width: 10; margin-right: 1; }
    NoteEditor #note-help { height: auto; }
    """

    def __init__(self, store, job):
        super().__init__()
        self.store = store
        self.job_id, self.attempt_id = job['id'], job['attempt_id']
        self.revision = job.get('note_revision', 0)
        self.initial_note = safe_text(job.get('note', ''))
        self.display_id = job['display_id']

    def compose(self):
        with Vertical():
            yield Label(literal(f"NOTE · {self.display_id} · human annotation"), id="note-title")
            yield TextArea(self.initial_note, id="note-text", tab_behavior="indent")
            yield Static("", id="note-error", markup=False)
            with Horizontal():
                yield Button("Save", id="note-save", variant="primary")
                yield Button("Reload", id="note-reload")
                yield Button("Cancel", id="note-cancel")
            yield Label("Ctrl-S Save · Esc Cancel · Ctrl-C Detach without saving\n4096 characters · Reload replaces your buffer", id="note-help")

    def on_mount(self):
        self.query_one(TextArea).focus()

    def action_save(self):
        try:
            self.store.annotate(self.job_id, self.query_one(TextArea).text,
                                expected_revision=self.revision, expected_attempt_id=self.attempt_id)
        except (ValueError, OSError) as exc:
            self.query_one('#note-error', Static).update(literal(f"Not saved: {exc}. Your text is kept; Reload reads the saved note."))
            return
        self.dismiss(True)

    def action_reload(self):
        try:
            job = next((job for job in self.store.snapshot()['jobs'] if job['id'] == self.job_id), None)
            if job is None or job['attempt_id'] != self.attempt_id:
                raise JobsError("The original job/attempt is no longer available")
        except (ValueError, OSError) as exc:
            self.query_one('#note-error', Static).update(literal(f"Not reloaded: {exc}. Your text is kept."))
            return
        self.revision = job.get('note_revision', 0)
        self.query_one(TextArea).load_text(safe_text(job.get('note', '')))
        self.query_one('#note-error', Static).update("")
        self.query_one(TextArea).focus()

    def action_detach(self):
        self.app.exit()

    def on_button_pressed(self, event):
        event.stop()
        if event.button.id == 'note-save':
            self.action_save()
        elif event.button.id == 'note-reload':
            self.action_reload()
        elif event.button.id == 'note-cancel':
            self.dismiss(None)


class ExternalInspect(ModalScreen):
    BINDINGS = [("escape", "dismiss(None)", "Back"), ("q", "dismiss(None)", "Back"), ("ctrl+c", "dismiss(None)", "Back")]
    DEFAULT_CSS = Inspect.DEFAULT_CSS.replace("Inspect", "ExternalInspect")

    def __init__(self, observation, provider=None):
        super().__init__()
        self.observation = observation
        self.provider = provider

    def compose(self):
        with Vertical():
            yield Label("EXTERNAL OBSERVATION — READ ONLY")
            with VerticalScroll():
                yield Static(literal(external_detail(self.observation)), id="external-body", markup=False)
            yield Label("Esc / Q: back · No managed controls or logs")

    def on_mount(self):
        self.refresh_timer = self.set_interval(0.5, self.refresh_content)

    def on_unmount(self):
        if timer := getattr(self, 'refresh_timer', None):
            timer.stop()

    def refresh_content(self):
        if not self.is_attached or self not in self.app.screen_stack or not self.query('#external-body'):
            return
        observation = self.provider(self.observation['id']) if self.provider else self.observation
        self.query_one("#external-body", Static).update(literal(
            external_detail(observation) if observation else "External process no longer observed; outcome is not known."))


class SharingInspect(ModalScreen):
    BINDINGS = [("escape", "dismiss(None)", "Back"), ("q", "dismiss(None)", "Back"), ("ctrl+c", "dismiss(None)", "Back")]
    DEFAULT_CSS = Inspect.DEFAULT_CSS.replace("Inspect", "SharingInspect")

    def __init__(self, provider):
        super().__init__()
        self.provider = provider

    def compose(self):
        with Vertical():
            yield Label("SCHEDULING DETAILS — READ ONLY")
            with VerticalScroll():
                yield Static(id="sharing-body", markup=False)
            yield Label("Esc / Q: back · CLI config/sharing/reserve change declarations")

    def on_mount(self):
        self.refresh_content()
        self.refresh_timer = self.set_interval(0.5, self.refresh_content)

    def on_unmount(self):
        if timer := getattr(self, 'refresh_timer', None):
            timer.stop()

    def refresh_content(self):
        if not self.is_attached or self not in self.app.screen_stack or not self.query('#sharing-body'):
            return
        state = self.provider()
        text = scheduling_detail(state)
        self.query_one("#sharing-body", Static).update(literal(text))


@dataclass(frozen=True)
class FilesRequest:
    """A UI request is scoped to one state, immutable attempt and visible context."""
    state_directory: str
    job_id: int
    attempt_id: str
    context: tuple
    generation: int


class FilesChooser(ModalScreen):
    BINDINGS = [("escape", "dismiss(None)", "Back"), ("q", "dismiss(None)", "Back"),
                ("ctrl+c", "dismiss(None)", "Back")]
    DEFAULT_CSS = """
    FilesChooser { align: center middle; background: $background 70%; }
    FilesChooser > Vertical { width: 94%; height: 90%; border: round $accent; padding: 1 2; background: $surface; }
    FilesChooser VerticalScroll { height: 1fr; }
    FilesChooser Static { height: auto; }
    FilesChooser Button { margin-bottom: 1; }
    FilesChooser #files-message { color: $warning; margin: 1 0; }
    """

    def __init__(self, request, result, message=""):
        super().__init__()
        self.request, self.result, self.message = request, result, message

    def compose(self):
        with Vertical():
            yield Label(literal(f"FILES · {self.result.display_id} · read-only navigation"))
            yield Static(literal(self.message or "Choose a declared location. Opening grants no process ownership."), id="files-message")
            with VerticalScroll():
                for index, location in enumerate(self.result.locations):
                    stage = f" · Stage: {location.stage}" if location.stage else ""
                    yield Static(literal(f"{location.role}{stage} · {location.accessibility}\n"
                                         f"{location.path or location.declared_path or 'Location unknown'}\n"
                                         f"{location.origin} · {location.qualification}"
                                         + (f"\n{location.detail}" if location.detail else "")))
                    yield Button("Open folder", id=f"files-location-{index}", disabled=location.path is None)
            yield Label("Esc / Q: back · Tab: choose a folder button · full paths shown above")

    def on_unmount(self):
        self.app.files_generation += 1

    def on_button_pressed(self, event):
        event.stop()
        index = int(event.button.id.removeprefix('files-location-'))
        self.app.start_file_open(self.request, self.result, self.result.locations[index], chooser=self)


class JobsTable(NavigationTable):
    BINDINGS = [Binding("enter", "select_cursor", "Details")]

    async def _on_click(self, event):
        if self.app.copy_mouse_dragged:
            event.stop()
            event.prevent_default()
            return
        if self.id != "table":
            return
        # Textual 6 uses rendered cell metadata, not RowSelected, for mouse hit tests.
        row, column = event.style.meta.get("row"), event.style.meta.get("column")
        if (isinstance(row, int) and isinstance(column, int) and 0 <= row < self.row_count
                and 0 <= column < len(self.ordered_columns)
                and self.ordered_columns[column].key.value == "files"):
            key = self.ordered_rows[row].key.value
            event.stop()
            event.prevent_default()  # Do not also dispatch DataTable.RowSelected / Details.
            self.move_cursor(row=row, column=column, animate=False)
            if self.app.selected_id != key or self.app.external_selected_id:
                self.app.files_generation += 1
                self.app.suspension_selection_generation += 1
            self.app.external_selected_id = None
            self.app.selected_id = key
            self.app.pin_selection()
            self.app.action_files()

    def on_focus(self):
        previous = self.app.external_selected_id
        if self.id == "external" and self.row_count:
            self.app.external_selected_id = self.app.external_rows[self.cursor_row]
        elif self.id == "table":
            self.app.external_selected_id = None
        if previous != self.app.external_selected_id:
            self.app.files_generation += 1
            self.app.suspension_selection_generation += 1
        self.app.query_one("#selected", Static).update(literal(self.app.selected_text()))
        self.app.sync_progress_selection()


class ScientificProgress(SelectableStatic):
    """Apply frame chrome with the accepted paint, including deferred selections."""

    def update(self, content='', *, layout=True):
        if not getattr(self, '_copy_selected', False):
            plain = content.plain if isinstance(content, Text) else str(content)
            self.set_class(any(line.startswith('┌─') for line in plain.splitlines()), 'framed')
        super().update(content, layout=layout)


class JobsApp(LocalCatalogue, NavigationApp):
    TITLE = "CMW / JOBS"
    # Consecutive bounded polls per catch-up worker run, before yielding for 50 ms.
    PROGRESS_CATCHUP_SECONDS = .1
    CSS = """
    /* A scrollbar with a width narrows and wraps the rows, which can then keep it on screen. */
    Screen { background: #111820; color: #d7e0e8; scrollbar-size-vertical: 0; }
    #heading { height: 1; padding: 0 1; color: #b7d8dd; text-style: bold; }
    #sharing { height: auto; max-height: 4; padding: 0 1; color: #b7d8dd; }
    #machine { height: auto; max-height: 2; padding: 0 1; color: #b7d8dd; }
    #controller { height: auto; min-height: 2; padding: 0 1; color: #a9b9c7; }
    #table { height: 1fr; min-height: 5; margin: 1 1 0 1; }
    DataTable > .datatable--header { background: #22303d; color: #d7e0e8; text-style: bold; }
    DataTable > .datatable--cursor { background: #30475a; color: #ffffff; }
    #guard { height: auto; max-height: 5; padding: 0 1; color: #efbd82; }
    #external-heading { height: 1; padding: 0 1; }
    #external { height: 5; margin: 0 1; }
    #selected { height: auto; max-height: 7; margin: 1 1 0 1; padding: 0 1; border-left: solid #5c8996; }
    #execution { height: auto; max-height: 2; margin: 0 1; padding: 0 1; border-left: solid #5c8996; color: #efbd82; }
    #progress { height: auto; max-height: 11; margin: 0 1; padding: 0 1; border-left: solid #5c8996; }
    #progress.framed { border-left: none; padding: 0 1 0 0; }
    #events { height: 5; margin: 1 1 0 1; color: #9caeba; }
    #message { height: auto; max-height: 3; padding: 0 1; color: #efbd82; }
    #command-bar { dock: bottom; height: auto; }
    Footer { dock: none; background: #22303d; }
    #execution-controls { dock: none; height: 1; padding: 0 1; background: #22303d; }
    #suspension-action { height: 1; min-height: 1; width: 23; min-width: 23; border: none; padding: 0; }
    #suspension-summary { height: 1; width: 1fr; padding-left: 1; color: #b7d8dd; }
    #shortcuts { dock: none; height: auto; background: #22303d; color: #d7e0e8; padding: 0 1; }
    """
    BINDINGS = [Binding("enter", "details", "Details"), Binding("f", "files", "Files"), Binding("g", "history", "Progress"), Binding("y", "copy_snapshot", "Copy"), Binding("s", "sources", "Sources"), Binding("n", "note", "Note"), Binding("l", "logs", "Logs"), Binding("b", "scheduling", "Scheduling"), Binding("r", "review", "Review"), Binding("slash", "search", "Search"), Binding("t", "catalogue", "Catalogue"),
                Binding("p", "dispatch", "Dispatch"), Binding("h", "hold", "Hold"),
                Binding("o", "order", "Order"), Binding("x", "cancel", "Cancel"),
                Binding("u", "suspension", "Suspend/Continue", show=False),
                Binding("q", "quit", "Detach", priority=True), Binding("ctrl+c", "detach", "Detach", show=False, priority=True)]

    def __init__(self, store=None, *, clock=None, observer=None, sampler=None,
                 location_descriptors=(), location_resolvers=None, file_opener=None,
                 progress_sources=(), progress_engine=None, progress_service=None, progress_resolver=None,
                 execution_provider=None, clipboard_backend=None):
        super().__init__()
        self.store = store or Store()
        self.clock = clock
        self.state = None
        self.selected_id = None
        self._selected_label = None
        self._selected_target = None
        self._row_targets = {}
        self.columns_mode = None
        self.row_ids = []
        self.external_selected_id = None
        self.external_rows = []
        self.external_columns_mode = None
        self.activity_projection = {}
        self.observer = observer
        self.sampler = sampler
        self.sampler_lock = threading.Lock()
        self.job_usage = {}
        self.collecting = False
        self.empty_notice_shown = False
        self.location_descriptors = tuple(location_descriptors)
        self.location_resolvers = location_resolvers
        self.file_opener = file_opener or request_open
        self.files_busy = False
        self.files_generation = 0
        self.progress_sources = tuple(progress_sources)
        self.progress_engine = progress_engine
        self.progress_service = progress_service
        self.progress_resolver = progress_resolver
        self.progress_busy = False
        self.progress_closed = False
        self.progress_retry_timer = None
        self.progress_generation = 0
        self.progress_selection = None
        self.progress_snapshot = None
        self.progress_error = None
        self.history_view = None
        self.sources_view = None
        self.sources_request = None
        self.session_sources = {}
        self.source_binding_generation = 0
        self.suspension_busy = False
        self.suspension_selection_generation = 0
        self.execution_provider = execution_provider
        self.execution_busy = False
        self.execution_closed = False
        self.execution_generation = 0
        self.execution_selection = None
        self.execution_observation = None
        self.execution_error = None
        self.clipboard_backend = clipboard_backend
        self.copy_busy = False
        self.copy_result = None
        self.copy_mouse_dragged = False
        self.copy_mouse_start = None
        self.review_service = None
        self.review_cache = {}
        self.init_catalogue()

    def job_target(self, job):
        return (str(getattr(self.store, 'root', self.store)), job['id'], job['attempt_id'])

    def pin_selection(self):
        job = self.current_job(self.selected_id)
        self._selected_label = self.selected_id if self.state is not None else None
        self._selected_target = self.job_target(job) if job else None

    def navigation_context(self, screen):
        if screen is self.screen_stack[0]:
            return (str(getattr(self.store, 'root', self.store)), self.selected_id, self.external_selected_id,
                    self.suspension_selection_generation)
        return super().navigation_context(screen)

    def navigation_row_identity(self, table, key):
        if table.screen is self.screen_stack[0]:
            if table.id == 'table':
                return self._row_targets.get(key)
            if table.id == 'external':
                return (str(getattr(self.store, 'root', self.store)), 'external', key)
        return super().navigation_row_identity(table, key)

    def navigation_selection(self, screen):
        if screen is self.screen_stack[0]:
            self.selected()  # Pin the current attempt before observing later snapshots.
            return (self.selected_id, self.external_selected_id, self._selected_target)
        return super().navigation_selection(screen)

    def navigation_restore_selection(self, screen, snapshot):
        if screen is self.screen_stack[0]:
            self.selected_id, self.external_selected_id, self._selected_target = snapshot.selection
            self._selected_label = self.selected_id
            return self.external_selected() is not None if self.external_selected_id else self.selected() is not None
        return super().navigation_restore_selection(screen, snapshot)

    def compose(self):
        yield Static("CMW / JOBS                                             LOCAL", id="heading")
        yield Static(id="controller", markup=False)
        yield Static(id="machine", markup=False)
        yield Static(id="sharing", markup=False)
        yield JobsTable(id="table", cursor_type="row", zebra_stripes=True)
        yield Static(id="guard", markup=False)
        yield Static("EXTERNAL ACTIVITY — READ ONLY", id="external-heading", markup=False)
        yield JobsTable(id="external", cursor_type="row", zebra_stripes=True)
        yield SelectableStatic(id="selected", markup=False)
        yield Static(id="execution", markup=False)
        yield ScientificProgress(id="progress", markup=False)
        yield Static(id="events", markup=False)
        yield Static("/ Search · T Catalogue · Best-effort guard · Q / Ctrl-C detaches.", id="message", markup=False)
        with Vertical(id="command-bar"):
            with Horizontal(id="execution-controls"):
                yield Button(literal("[U] Suspend job"), id="suspension-action")
                yield Static("", id="suspension-summary", markup=False)
            yield Static("Enter Details · F Files · G Progress · S Sources · Y Copy · N Note · L Logs\nP Dispatch · H Hold · O Order · X Cancel · B Queue · R Review · Q Detach", id="shortcuts", markup=False)
            yield Footer()

    def on_mount(self):
        self.refresh_state()
        self.query_one(DataTable).focus()
        self.refresh_timers = [self.set_interval(0.5, self.refresh_state)]
        self.collect_activity()
        self.refresh_timers.extend((self.set_interval(2, self.collect_activity),
                                    self.set_interval(4, self.collect_progress),
                                    self.set_interval(4, self.collect_execution)))

    async def on_unmount(self):
        for timer in getattr(self, 'refresh_timers', ()):
            timer.stop()
        if self.progress_retry_timer is not None:
            self.progress_retry_timer.stop()
        self.files_generation += 1
        self.catalogue_cancel.set()
        self.catalogue_generation += 1
        self.execution_closed = True
        self.execution_generation += 1
        self.progress_closed = True
        self.progress_generation += 1
        # Cancelling a Textual worker cannot stop a filesystem thread. Keep the
        # busy gate until its real return, and let that worker release readers.
        if not self.progress_busy and self.progress_service is not None:
            self.progress_service.close()
        # Await the bounded provider shutdown without blocking Textual's event loop.
        # The lock also prevents an in-flight observer from creating it after close.
        await asyncio.to_thread(self.close_sampler)
        if self.review_service is not None:
            await asyncio.to_thread(self.review_service.close)

    def execution_identity(self):
        job = self.selected()
        if (self.external_selected_id or job is None or job['status'] not in ACTIVE
                or not hasattr(self.store, 'root')):
            return None
        from .lifecycle import observation_key
        return observation_key(self.store, job)

    def sync_execution_selection(self):
        if self.execution_closed:
            return
        selection = self.execution_identity()
        if selection != self.execution_selection:
            self.execution_generation += 1
            self.execution_selection = selection
            self.execution_observation = None
            self.execution_error = None
            if not self.execution_busy:
                self.collect_execution()
        self.render_execution()

    def collect_execution(self):
        if self.execution_busy or self.execution_closed:
            return
        selection = self.execution_identity()
        if selection != self.execution_selection:
            self.sync_execution_selection()
            return
        if selection is None:
            return
        generation = self.execution_generation
        job = deepcopy(self.selected())
        state = {'schema': self.state.get('schema'),
                 'controller': deepcopy(self.state.get('controller', {}))}
        now = self.clock() if self.clock else None
        self.execution_busy = True
        def collect():
            observation, error = None, None
            try:
                from .lifecycle import observe_execution
                provider = self.execution_provider or observe_execution
                observation = provider(self.store, job, state=state, now=now)
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
            try:
                if not self.execution_closed:
                    self.call_from_thread(self.accept_execution, selection, generation, observation, error)
            except RuntimeError:
                pass  # Detached clients cannot accept a delayed observation.
            finally:
                if self.execution_closed:
                    self.execution_busy = False
        self.run_worker(collect, thread=True, group="execution-observation", exit_on_error=False)

    def accept_execution(self, selection, generation, observation, error):
        self.execution_busy = False
        if self.execution_closed:
            return
        if generation != self.execution_generation or selection != self.execution_identity():
            self.sync_execution_selection()
            # Sync may already start the current read; a delayed callback could
            # otherwise repeat it after a later explicit selection completes.
            self.collect_execution()
            return
        self.execution_observation = observation
        self.execution_error = error
        self.render_execution()

    def selected_execution(self, job):
        if (self.execution_observation is None or self.execution_closed
                or self.execution_selection != self.execution_identity()
                or self.selected() is None or job['attempt_id'] != self.selected()['attempt_id']
                or job['id'] != self.selected()['id']):
            return None
        return self.execution_observation.to_dict(now=self.clock() if self.clock else None)

    def render_execution(self):
        if not self.is_mounted or not self.refresh_available():
            return
        widget = self.query_one('#execution', Static)
        job = self.selected()
        widget.display = self.execution_selection is not None and job is not None
        if not widget.display:
            return
        observation = self.selected_execution(job)
        if observation is None:
            summary = 'Observation unavailable' if self.execution_error else 'Observation pending'
            note = 'Stored status is not freshly verified; Enter details'
        else:
            category = observation['observed_execution']
            summary = {
                'VERIFIED_WORKER': 'Verified worker + anchor',
                'VERIFIED_STOPPED': 'Verified stopped (observed scope)',
                'CONTROLLED_PHASE': 'Worker verified; control phase stored',
                'WORKER_MISSING': 'UNVERIFIED — worker missing',
                'OWNERSHIP_UNVERIFIED': 'UNVERIFIED — ownership',
                'PARTIAL_DOMAIN': 'UNVERIFIED — partial domain',
                'TERMINAL_EVIDENCE_PRESENT': 'Terminal evidence; unresolved',
                'OBSERVATION_UNAVAILABLE': 'Observation unavailable',
                'NOT_APPLICABLE': 'Not applicable',
            }.get(category, 'UNVERIFIED')
            age = observation.get('age_seconds')
            freshness = 'Observation age unavailable' if age is None else f'Observed {int(age)}s ago'
            if observation.get('stale'):
                summary = 'STALE — ' + summary
            note = ('Reconciliation required' if observation.get('reconciliation_required')
                    else 'Execution scope: worker + anchor; RAM scope in Details' if category == 'VERIFIED_WORKER'
                    else 'Enter details for observation scope')
            suspension = observation.get('evidence', {}).get('suspension', {})
            if suspension.get('phase') and suspension.get('verdict') != 'not_applicable':
                note = 'Stored phase: ' + str(suspension['phase'])
                if observation.get('reconciliation_required'):
                    note += ' · Reconciliation required'
                elif suspension.get('inhibited'):
                    note += ' · inhibited'
            note += ' · ' + freshness
        width = max(12, self.size.width - 5)
        widget.update(literal(set_cell_size(f"Stored: {job['status']} · Execution: {summary}", width).rstrip()
                              + '\n' + set_cell_size(note, width).rstrip()))

    def progress_identity(self):
        job = self.selected()
        if self.external_selected_id or job is None or not hasattr(self.store, 'root'):
            return None
        declarations = json.dumps({key: job.get(key) for key in ('argv', 'cwd', 'layout', 'engine', 'progress_sources')}, sort_keys=True)
        base = (str(self.store.root), job['id'], job['attempt_id'])
        session = self.session_source_for(base)
        return (*base, declarations, self.progress_sources, self.progress_engine,
                self.location_descriptors, session.identity if session else None,
                session.generation if session else None)

    def session_source_for(self, selection):
        if selection is None:
            return None
        return next((item for item in self.session_sources.values()
                     if item.identity[0] == selection[0]
                     and item.identity[3:5] == selection[1:3]), None)

    def request_sources(self, view, kind, payload=None):
        self.sources_request = (view, kind, payload, view.request_generation)
        self.collect_progress()

    def collect_sources(self, request, selection, generation):
        view, kind, payload, request_generation = request
        self.sources_request = None
        self.progress_busy = True
        session = self.session_source_for(selection)
        def collect():
            result, error = None, None
            database_identity = _database_identity(self.store)
            try:
                from .source_selection import inspect_selection, validate_selection, activate_selection
                options = dict(expected_attempt_id=selection[2], descriptors=self.location_descriptors,
                               resolvers=self.location_resolvers, engine=self.progress_engine)
                if kind == 'inspect':
                    result = inspect_selection(self.store, selection[1], session_selection=session, **options)
                elif kind == 'validate':
                    result = validate_selection(self.store, selection[1], payload, **options)
                else:
                    validation, confirmed = payload
                    result = activate_selection(self.store, validation, self.source_binding_generation + 1,
                                                confirmed=confirmed, descriptors=self.location_descriptors,
                                                resolvers=self.location_resolvers)
                if database_identity != _database_identity(self.store):
                    raise JobsError('Jobs database changed while checking sources; reopen Sources')
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
            try:
                if not self.progress_closed:
                    self.call_from_thread(self.accept_sources, request, selection, generation, result, error)
            except RuntimeError:
                pass
            finally:
                if self.progress_closed and self.progress_service is not None:
                    self.progress_service.close()
        self.run_worker(collect, thread=True, group='live-progress', exit_on_error=False)

    async def accept_sources(self, request, selection, generation, result, error):
        self.progress_busy = False
        if self.progress_closed:
            return
        view, kind, _, request_generation = request
        current = (not self.progress_closed and not view.closed and not view.expired
                   and generation == self.progress_generation and selection == self.progress_identity()
                   and request_generation == view.request_generation)
        if current:
            if kind == 'activate' and result is not None and error is None:
                self.session_sources[result.identity] = result
                self.source_binding_generation = result.generation
                while len(self.session_sources) > 32:
                    del self.session_sources[next(iter(self.session_sources))]
            await view.accept_result(kind, result, error, request_generation)
            if kind == 'activate' and result is not None and error is None:
                self.sync_progress_selection()
        if self.sources_request is not None:
            self.collect_progress()
        elif not self.progress_closed:
            self.schedule_progress()

    def clear_session_source(self, view):
        if view.selection != self.progress_identity() or view.expired:
            view.invalidate()
            return
        session = self.session_source_for(view.selection)
        if session is not None:
            self.session_sources.pop(session.identity, None)
        view.closed = True
        view.dismiss(None)
        self.sync_progress_selection()

    def sync_progress_selection(self):
        self.sync_execution_selection()
        selection = self.progress_identity()
        if selection != self.progress_selection:
            if self.sources_view is not None and not self.sources_view.closed and self.sources_view.selection != selection:
                self.sources_view.invalidate()
            if self.history_view is not None and self.history_view.selection != selection:
                self.history_view.invalidate()
            self.progress_generation += 1
            self.progress_selection = selection
            self.progress_snapshot = None
            self.progress_error = None
            if not self.progress_busy:
                self.collect_progress()
        self.render_progress()

    def schedule_progress(self):
        if self.progress_retry_timer is not None:
            self.progress_retry_timer.stop()
        if not self.progress_closed:
            self.progress_retry_timer = self.set_timer(.05, self.collect_progress)

    def collect_progress(self):
        if self.progress_busy or self.progress_closed:
            return
        selection = self.progress_identity()
        if selection != self.progress_selection:
            self.sync_progress_selection()
            return
        if selection is None:
            if self.progress_service is not None:
                self.progress_service.retain(())
            return
        generation = self.progress_generation
        request = self.sources_request
        if request is not None:
            view = request[0]
            if not view.closed and not view.expired and view.selection == selection:
                self.collect_sources(request, selection, generation)
                return
            self.sources_request = None
        session = self.session_source_for(selection)
        history_view = self.history_view
        history_request = ((history_view, history_view.request_generation, history_view.parameters())
                           if history_view is not None and not history_view.closed and not history_view.expired
                           and history_view.selection == selection else None)
        self.progress_busy = True
        def collect():
            snapshot, error, history_page = None, None, None
            invalid_session = None
            database_identity = _database_identity(self.store)
            database_changed = False
            try:
                from cmw.progress.service import ObservationService
                from .progress import resolve_context
                if self.progress_service is None:
                    self.progress_service = ObservationService()
                resolver = self.progress_resolver or resolve_context
                options = dict(expected_attempt_id=selection[2], descriptors=self.location_descriptors,
                               resolvers=self.location_resolvers, sources=self.progress_sources,
                               engine=self.progress_engine)
                if session is not None:
                    options['session_selection'] = session
                try:
                    context = resolver(self.store, selection[1], **options)
                except JobsError:
                    invalid_session = session
                    raise
                self.progress_service.retain((context,))
                if history_request:
                    self.call_from_thread(history_request[0].bind_context, context)
                    if not history_request[0].closed and not history_request[0].expired:
                        history_page = self.progress_service.history_page(context, **history_request[2])
                    snapshot = self.progress_service.snapshot(context)
                else:
                    snapshot = self.progress_service.poll(context)
                    # While catching up, keep taking bounded polls for a short budget
                    # instead of one 64 KiB slice per timer hop. Only thread-safe state
                    # is consulted; any change of selection or view ends the run.
                    deadline = time.monotonic() + self.PROGRESS_CATCHUP_SECONDS
                    while (_catching_up(snapshot) and snapshot.read_health in _CATCHUP_HEALTH
                           and time.monotonic() < deadline and not self.progress_closed
                           and generation == self.progress_generation and self.sources_request is None
                           and self.history_view is history_view):
                        snapshot = self.progress_service.poll(context)
            except Exception as exc:
                error = f'{type(exc).__name__}: {exc}'
            database_changed = database_identity != _database_identity(self.store)
            try:
                if not self.progress_closed:
                    self.call_from_thread(self.accept_progress, selection, generation, snapshot, error, history_request, history_page, invalid_session, database_changed)
            except RuntimeError:
                pass  # Detached clients no longer own a visible request.
            finally:
                if self.progress_closed and self.progress_service is not None:
                    self.progress_service.close()
        self.run_worker(collect, thread=True, group="live-progress", exit_on_error=False)

    def accept_progress(self, selection, generation, snapshot, error, history_request=None, history_page=None, invalid_session=None, database_changed=False):
        self.progress_busy = False
        if self.progress_closed:
            return
        if generation != self.progress_generation or selection != self.progress_identity():
            # No replacement starts while an earlier underlying read is blocked.
            if self.progress_service is not None:
                self.progress_service.retain(())
            self.sync_progress_selection()
            if self.sources_request is not None and not self.progress_closed:
                self.collect_progress()
            return
        if database_changed:
            self.session_sources.clear()
            self.progress_snapshot = None
            self.progress_selection = None
            if self.history_view is not None:
                self.history_view.invalidate()
            if self.sources_view is not None and not self.sources_view.closed:
                self.sources_view.invalidate()
            if self.query('#message'):
                self.query_one('#message', Static).update('Jobs database changed during observation; earlier source results were discarded.')
            self.sync_progress_selection()
            return
        if invalid_session is not None:
            self.session_sources.pop(invalid_session.identity, None)
            if self.query('#message'):
                self.query_one('#message', Static).update(literal('Session sources changed; [S] review Sources. ' + (error or '')))
            self.sync_progress_selection()
            return
        if snapshot is not None:
            self.progress_snapshot = snapshot
        self.progress_error = error
        self.render_progress()
        if self.sources_request is not None:
            self.collect_progress()
            return
        current_history = self.history_view
        if history_request and history_page is not None:
            view, request_generation, _ = history_request
            if current_history is view and not view.closed:
                view.accept_page(history_page.context, history_page, request_generation)
            elif self.progress_service is not None:
                self.progress_service.release_history(history_page.context)
        history_pending = (current_history is not None and not current_history.closed and not current_history.expired
                           and (history_request is None or current_history is not history_request[0]
                                or current_history.request_generation != history_request[1]
                                or history_page is not None and history_page.status == 'LOADING'))
        if history_pending or _catching_up(snapshot):
            # Catch up once in bounded background slices, then return to 4s polls.
            self.schedule_progress()

    def selected_progress(self, job):
        snapshot = self.progress_snapshot
        if (snapshot is None or snapshot.context.attempt_id != job['attempt_id']
                or snapshot.context.job_id != job['id']):
            return None
        return snapshot

    def scientific_line_budget(self):
        """Reserve visible operations and three managed rows before card decoration."""
        def height(widget):
            if not widget.display:
                return 0
            styles = widget.styles
            width = max(1, self.size.width - styles.margin.width - styles.gutter.width)
            content = widget.get_content_height(self.size, self.size, width)
            if styles.height is not None and not styles.height.is_auto:
                content = int(styles.height.value)
            if styles.min_height is not None:
                content = max(content, int(styles.min_height.value))
            if styles.max_height is not None:
                content = min(content, int(styles.max_height.value))
            return content + styles.gutter.height + styles.margin.height

        reserved = sum(height(self.query_one('#' + name)) for name in (
            'heading', 'controller', 'machine', 'sharing', 'guard', 'external-heading',
            'external', 'selected', 'execution', 'events', 'message', 'execution-controls', 'shortcuts'))
        reserved += height(self.query_one(Footer))
        table = self.query_one('#table', DataTable)
        if table.display:
            reserved += table.header_height + 3 + table.styles.margin.height
        return max(3, self.size.height - reserved)

    def render_progress(self):
        if not self.is_mounted or not self.refresh_available():
            return
        widget = self.query_one('#progress', Static)
        widget.display = self.progress_selection is not None
        compact = self.size.width < 110 or self.size.height < 36
        structured_card = bool(self.progress_snapshot and self.progress_snapshot.card_groups)
        job = self.selected()
        suspended = bool(job and effective_status(job) == 'Suspended')
        extra_lines = bool(self.progress_error) + suspended
        line_budget = (min(8 + extra_lines, self.scientific_line_budget()) if structured_card
                       else 3 if self.size.width < 60 else 6 if compact else 11)
        if not structured_card and compact and self.query_one('#external', DataTable).display:
            line_budget = 3
        if self.progress_error:
            line_budget = max(4, line_budget)
        widget.styles.max_height = line_budget
        if self.progress_snapshot is not None:
            from cmw.progress.formatting import progress_text
            width = max(20, self.size.width - 7)
            structured_card = bool(self.progress_snapshot.card_groups)
            display_snapshot = self.progress_snapshot if structured_card else replace(self.progress_snapshot, read_health="Parser: " + self.progress_snapshot.read_health)
            # Reserve the longer scientific label before the formatter places
            # bounded context and essential trailing qualifiers such as pending.
            text = progress_text(display_snapshot, compact=compact, width=width if structured_card else width - 4,
                                 now=self.clock() if self.clock else None, max_lines=line_budget - bool(self.progress_error) - suspended, framed=True)
            lines = text.splitlines()
            if lines and lines[0].startswith("ACTIVE: "):
                lines[0] = set_cell_size("Scientific: " + lines[0][8:], width).rstrip()
                text = "\n".join(lines)
            if self.progress_error:
                error = table_name('Read unavailable; cached evidence: ' + self.progress_error, width).plain
                text = error + '\n' + text
        else:
            text = 'Progress: ' + (self.progress_error or 'awaiting bounded observation…')
        line_budget = max(line_budget, len(text.splitlines()))
        widget.styles.max_height = line_budget
        if suspended:
            text = 'Suspended: inactivity expected; source age remains actual.\n' + text
            widget.styles.max_height = max(line_budget, len(text.splitlines()))
        framed = any(line.startswith('┌─') for line in text.splitlines())
        rendered = literal(text)
        if framed:
            for index, char in enumerate(rendered.plain):
                if char in '─│┌┐└┘├┤┴':
                    rendered.stylize('#5c8996', index, index + 1)
        widget.update(rendered)

    def close_sampler(self):
        with self.sampler_lock:
            sampler = self.sampler
        if sampler is not None:
            sampler.close()

    def collect_activity(self):
        if self.collecting or self.execution_closed:
            return
        self.collecting = True
        def collect():
            try:
                from .activity import DEFAULT_OBSERVER, project
                if self.observer is None:
                    self.observer = DEFAULT_OBSERVER
                with self.sampler_lock:
                    if self.execution_closed:
                        return
                    if self.sampler is None:
                        from .telemetry import Sampler
                        self.sampler = Sampler()
                state = project(self.store, observer=self.observer, sampler=self.sampler)
                projection = {key: state[key] for key in ("external_activity", "admission", "controller_guard", "machine_usage", "sharing_evidence", "scheduler", "mode") if key in state}
                projection["job_usage"] = {j["attempt_id"]: j.get("usage") for j in state["jobs"] if j["status"] in ACTIVE}
            except Exception as exc:
                # A client collection failure must not erase the last observed processes.
                guard = deepcopy(self.activity_projection.get("external_activity", {}))
                guard.update(state="UNAVAILABLE", reason=f"Client observation failed: {exc}", stale=True,
                             source="client", scope="current local user / recognized accessible executables")
                guard.setdefault("observations", [])
                projection = {**deepcopy(self.activity_projection), "external_activity": guard, "admission": {"permitted": False, "reason": guard["reason"]}}
            if self.execution_closed:
                if self.sampler is not None:
                    self.sampler.close()
                return
            try:
                self.call_from_thread(self.accept_activity, projection)
            except RuntimeError:
                if self.sampler is not None:
                    self.sampler.close()
        self.run_worker(collect, thread=True, group="external-observation", exit_on_error=False)

    def accept_activity(self, projection):
        if self.execution_closed:
            return
        self.activity_projection = deepcopy(projection)
        self.job_usage = self.activity_projection.get("job_usage", {})
        self.collecting = False
        self.refresh_state()

    def external_observation(self, observation_id):
        item = next((item for item in self.activity_projection.get("external_activity", {}).get("observations", [])
                     if item["id"] == observation_id), None)
        return {**item, "scheduling_context": observation_sharing({**(self.state or {}), "admission": self.activity_projection.get('admission', {})})} if item else None

    def external_selected(self):
        return self.external_observation(self.external_selected_id)

    def current_job(self, job_id):
        return next((job for job in (self.state or {}).get("jobs", []) if job["display_id"] == job_id), None)

    def refresh_usage(self):
        from .telemetry import age_usage
        self.activity_projection["machine_usage"] = age_usage(self.activity_projection.get("machine_usage"))
        active_ids = {job['attempt_id'] for job in self.state['jobs'] if job['status'] in ACTIVE}
        self.job_usage = {key: value for key, value in self.job_usage.items() if key in active_ids}
        for job in self.state['jobs']:
            job['usage'] = age_usage(self.job_usage.get(job['attempt_id'])) if job['status'] in ACTIVE else None
        for item in self.activity_projection.get('external_activity', {}).get('observations', []):
            item['usage'] = age_usage(item.get('usage'))
        self.query_one("#machine", Static).update(literal(machine_text(self.activity_projection.get("machine_usage"))))

    def selected_text(self):
        item = self.external_selected()
        if item:
            return (f"EXTERNAL: {item['id']} / {item['engine']} — READ ONLY\n"
                    f"Ownership: {item.get('ownership', 'External / unattributed')} · PID {item['pid']}\n"
                    f"{usage_summary(item.get('usage'), width=max(12, self.size.width - 8))}\n"
                    f"NPROC: {item.get('nproc', 1)} observed processes · Process age: {elapsed(item.get('age_seconds'))}\n"
                    f"Working directory: {item.get('cwd') or '—'}\nEnter: measurement quality and evidence")
        if self.external_selected_id:
            return "Selected external process is no longer observed; outcome is not known."
        job = self.selected()
        if not job and self.catalogue_query is not None:
            return 'No visible attempt selected. Select a catalogue row explicitly.'
        if not job:
            return "Selected job/attempt is no longer available. Select a current row explicitly." if self._selected_target else detail(None)
        width = max(12, self.size.width - 8)
        role = (f" [{job.get('scheduling', {}).get('role', 'primary').title()}]"
                if self.state.get('mode') == 'Bounded Sharing' else '')
        phase = effective_status(job)
        phase_label = f" [{phase}]" if phase != job['status'] else ""
        prefix = f"SELECTED: {job['display_id']}{role}{phase_label} / "
        heading = prefix + table_name(job['name'], max(1, width - cell_len(prefix))).plain
        lines = detail(job, narrow=self.size.width < 110).splitlines()
        lines[0] = heading
        lines[2] = usage_summary(job.get('usage'), width=width)
        if job['status'] in ACTIVE and (self.size.width < 110 or self.size.height < 36):
            return '\n'.join((heading, lines[2]))
        if job.get('note'):
            preview = 'Note: ' + table_name(job['note'], max(1, width - 6)).plain
            if self.size.width < 110 or self.size.height < 36:
                return '\n'.join((heading, preview, lines[2]))
            lines.insert(1, preview)
        if self.size.width < 110 or self.size.height < 36:
            return '\n'.join((heading, lines[2]))
        return '\n'.join(lines)

    def external_read_only(self):
        if self.external_selected_id:
            self.query_one("#message", Static).update("External observation is read-only: no notes, logs, cancel, hold, or order actions.")
            return True
        return False

    def display_state(self):
        return {**self.activity_projection, **(self.state or {}), "admission": self.activity_projection.get("admission", {})}

    def refresh_external(self, wide):
        guard = self.activity_projection.get("external_activity")
        if guard and guard.get("observed_at") is not None:
            from .activity import MAX_AGE
            from .freshness import age_seconds, clock_stamp
            guard["age_seconds"] = age_seconds(guard.get("observed_clock"), clock_stamp())
            if guard["age_seconds"] is None or guard["age_seconds"] > MAX_AGE:
                guard.update(state="UNAVAILABLE", stale=True, reason="Client observation is stale")
                self.activity_projection["admission"] = {"permitted": False, "reason": guard["reason"]}
        if guard:
            from .activity import admission
            self.activity_projection["admission"] = admission(self.state, guard)
            decision = self.activity_projection["admission"]
            for job in self.state['jobs']:
                if job['status'] in PENDING and job['id'] == decision.get('candidate_id'):
                    job['reason'] = decision['reason']
        display_state = self.display_state()
        presentation = admission_presentation(display_state)
        tones = {'neutral': '#a9b9c7', 'caution': '#efbd82', 'warning': '#ea9595'}
        summary = self.query_one("#guard", Static)
        summary.update(table_name(presentation.summary, max(12, self.size.width - 2)))
        summary.styles.color = tones[presentation.tone]
        compact = self.size.width < 110 or self.size.height < 36
        sharing = self.query_one("#sharing", Static)
        sharing.display = self.state.get('mode') == 'Bounded Sharing'
        sharing.styles.max_height = 1 if compact else 4
        sharing.update(literal(sharing_text(display_state, compact=compact)))
        table = self.query_one("#external", DataTable)
        observations = (guard or {}).get("observations", [])
        table.styles.height = min(4, len(observations) + 1) if compact else 5
        external_heading = self.query_one("#external-heading", Static)
        external_heading.update(table_name(presentation.external_summary, max(12, self.size.width - 2)))
        external_heading.styles.color = tones[presentation.external_tone]
        table.display = bool(observations)
        columns = ([('id', 'OBS ID', 14), ('engine', 'ENGINE', 6), ('pid', 'PID', 7), ('nproc', 'NPROC', 5),
                    ('status', 'OS STATE', 9), ('cpu_now', 'CPU NOW', 7), ('ram_now', 'RAM NOW', 15), ('age', 'PROCESS AGE', 11), ('exe', 'EXECUTABLE', 32)] if wide else
                   [('id', 'OBS ID', 12), ('engine', 'ENGINE', 5), ('cpu_now', 'CPU NOW', 7), ('ram_now', 'RAM NOW', 15), ('age', 'AGE', 8)])
        if wide != self.external_columns_mode:
            table.clear(columns=True)
            for key, label, width in columns:
                table.add_column(label, key=key, width=width)
            self.external_columns_mode = wide
            self.external_rows = []
        ids = [item['id'] for item in observations]
        for key in list(self.external_rows):
            if key not in ids:
                table.remove_row(key)
                self.external_rows.remove(key)
        for item in observations:
            cpu_now, ram_now = usage_cells(item.get('usage'))
            values = dict(item, age=elapsed(item.get('age_seconds')), cpu_now=cpu_now, ram_now=ram_now)
            cells = [literal(values.get(column) or '—') for column, _, _ in columns]
            if item['id'] not in self.external_rows:
                table.add_row(*cells, key=item['id'])
                self.external_rows.append(item['id'])
            else:
                for (column, _, _), cell in zip(columns, cells):
                    if table.get_cell(item['id'], column) != cell:
                        table.update_cell(item['id'], column, cell)
        if self.external_selected_id and self.external_selected_id not in ids:
            self.query_one("#message", Static).update("Selected external process is no longer observed; outcome is not known.")
        table.set_class(bool(self.external_selected_id and self.external_selected_id not in ids), 'navigation-unavailable')
        if self.external_selected_id in self.external_rows:
            table.move_cursor(row=self.external_rows.index(self.external_selected_id), animate=False, scroll=False)

    def on_resize(self):
        self.files_generation += 1
        if self.is_mounted and not self.execution_closed and self.screen_stack:
            self.screen_stack[0].call_after_refresh(self.refresh_state)

    def selected(self):
        if self._selected_label != self.selected_id:
            self.pin_selection()
        job = self.current_job(self.selected_id)
        if self.catalogue_query is not None and self.selected_id not in self.row_ids:
            return None
        return job if job and self.job_target(job) == self._selected_target else None

    def _adopt_navigation_cursors(self, origin):
        # Movement invalidates pending restoration synchronously. Adopt its old
        # row identity before either snapshotting selection or rebuilding rows.
        if self.navigation_pending(origin):
            return
        previous = self.selected_id, self.external_selected_id
        table = origin.query_one('#table', DataTable)
        # A covered parent can retain table focus. Its newer cursor still wins;
        # the input generation invalidates the older modal-return snapshot.
        if table.has_focus and 0 <= table.cursor_row < len(self.row_ids):
            key = self.row_ids[table.cursor_row]
            if key != self.selected_id and self.selected() is not None:
                self.selected_id = key
                self.pin_selection()
        external = origin.query_one('#external', DataTable)
        if (external.has_focus and not self.navigation_origin_covered(origin)
                and self.external_selected() is not None
                and 0 <= external.cursor_row < len(self.external_rows)):
            key = self.external_rows[external.cursor_row]
            if key != self.external_selected_id and self.external_observation(key) is not None:
                self.external_selected_id = key
        if previous != (self.selected_id, self.external_selected_id):
            self.files_generation += 1
            self.suspension_selection_generation += 1

    def refresh_available(self):
        if self.execution_closed or not self.screen_stack:
            return False
        origin = self.screen_stack[0]
        # The base screen can lose children before the App's Unmount handler.
        # Check the entire refresh surface, not just the surviving tables.
        if not origin.is_attached or any(not origin.query(selector) for selector in (
                '#table', '#external', '#machine', '#controller', '#events', '#message',
                '#guard', '#selected', '#sharing', '#execution', '#progress',
                '#heading', '#external-heading', '#execution-controls', '#shortcuts',
                '#suspension-action', '#suspension-summary')):
            return False
        return True

    def refresh_state(self):
        if not self.refresh_available():
            return
        origin = self.screen_stack[0]
        self._adopt_navigation_cursors(origin)
        view = self.capture_view(origin)
        before = (self.columns_mode, tuple(self._row_targets.items()),
                  self.external_columns_mode, tuple(self.external_rows))
        # Rebuild highlights are implementation effects, not a new selection.
        table = origin.query_one('#table', DataTable)
        external = origin.query_one('#external', DataTable)
        with self.navigation_update(), table.prevent(DataTable.RowHighlighted), external.prevent(DataTable.RowHighlighted):
            self._refresh_state()
        after = (self.columns_mode, tuple(self._row_targets.items()),
                 self.external_columns_mode, tuple(self.external_rows))
        if ((before[1] or before[3]) and before != after and not self.navigation_origin_covered(origin)
                and not self.navigation_pending(origin)):
            self.restore_view(view)

    def _refresh_state(self):
        previous_job = self.selected()
        previous_files_context = self.files_context(previous_job) if previous_job else None
        table = self.query_one(DataTable)
        try:
            self.state = self.store.snapshot(now=self.clock() if self.clock else None)
        except (ValueError, OSError) as exc:
            self.query_one("#message", Static).update(literal(f"State unavailable: {exc}"))
            self.render_progress()
            return
        self.state['sharing_evidence'] = self.activity_projection.get('sharing_evidence')
        self.refresh_usage()
        control = self.state["controller"]
        status = "STALE — needs attention" if control["stale"] else "Online" if control["online"] else "Offline"
        jobs = self.state["jobs"]
        active = [j for j in jobs if j["status"] in ACTIVE]
        cpu = sum(j["resources"]["cpus"] or 0 for j in active) or "—"
        ram = sum(j["resources"]["memory_gib"] or 0 for j in active) or "—"
        age = "never" if control["age_seconds"] is None else f"{int(control['age_seconds'])}s ago"
        compact = self.size.width < 110 or self.size.height < 36
        mode = self.state.get('mode', 'Sequential')
        bounded = mode == 'Bounded Sharing'
        counts = (f"Run: {sum(j['status']=='Run' for j in jobs)}   Queue: {sum(j['status']=='Queue' for j in jobs)}   "
                  f"Hold: {sum(j['status']=='Hold' for j in jobs)}")
        short_counts = f"Run {sum(j['status']=='Run' for j in jobs)} Queue {sum(j['status']=='Queue' for j in jobs)} Hold {sum(j['status']=='Hold' for j in jobs)}"
        unknown_count = sum(j['status']=='Unknown' for j in jobs)
        if unknown_count:
            short_counts += f' Unknown {unknown_count}'
            counts += f' Unknown: {unknown_count}'
        header = (f"Controller: {status} · Dispatch {'ON' if control['dispatch'] else 'OFF'} · {short_counts} · {mode}" if compact else
                  f"Controller: {status}   Dispatch intent: {'ON' if control['dispatch'] else 'OFF'}   Mode: {mode}   Updated: {age}\n"
                  f"Managed requested: CPUs {cpu}   RAM: {ram} GiB   {counts}")
        self.query_one("#controller", Static).update(literal(header))
        self.query_one("#events", Static).display = not compact
        tiny = self.size.width < 60
        self.query_one("#controller", Static).styles.min_height = 1 if compact else 2
        self.query_one("#controller", Static).styles.max_height = None
        self.query_one("#machine", Static).styles.max_height = 1 if tiny else 2
        self.query_one("#message", Static).styles.max_height = 1 if tiny else 3
        self.query_one("#guard", Static).styles.max_height = 1 if tiny else 3 if compact else 5
        self.query_one("#selected", Static).styles.max_height = 2 if tiny else 3
        self.query_one("#selected", Static).styles.margin = (0 if compact else 1, 1, 0, 1)
        table.styles.min_height = 3 if tiny else 4 if compact else 5
        table.styles.margin = (0 if compact else 1, 1, 0, 1)
        table.display = bool(jobs)
        wide = self.size.width >= 110
        self.refresh_external(wide)
        jobs = self.catalogue_jobs(jobs)
        table.display = bool(jobs)
        self.query_one(Footer).display = wide
        self.query_one("#shortcuts", Static).display = not wide
        viewport_width = max(1, self.size.width - 2)
        columns = managed_columns(viewport_width, bounded=bounded)
        # Rebuild only for changed columns or row ordering; ordinary updates stay in place.
        layout_mode = tuple(columns)
        row_targets = {job['display_id']: self.job_target(job) for job in jobs}
        if layout_mode != self.columns_mode:
            table.clear(columns=True)
            for key, label, width in columns:
                table.add_column(label, key=key, width=width)
            self.columns_mode = layout_mode
            self.row_ids = []
        elif list(row_targets)[:len(self.row_ids)] != self.row_ids:
            table.clear()
            self.row_ids = []
        self._row_targets = row_targets
        for job in jobs:
            key = job['display_id']
            cpu_now, ram_now = usage_cells(job.get('usage'))
            role = job.get('scheduling', {}).get('role', 'primary')
            values = {'files': '[F]', 'order': str(job['order'] or '—').rjust(5), 'id': key + (' A' if role == 'auxiliary' else ' P') if bounded and viewport_width < 128 else key, 'name': job['name'], 'engine': job['engine'],
                      'role': role.title(),
                      'status': effective_status(job), 'cpus': str(job['resources']['cpus'] or '—').rjust(4),
                      'cpu_now': cpu_now, 'ram_now': ram_now,
                      'elapsed': elapsed(job['elapsed']).rjust(10), 'reason': job['reason'] or '—'}
            cells = []
            for column, _, width in columns:
                cell = table_name(values[column], width) if column == 'name' else literal(values[column])
                if column == 'status':
                    cell.stylize({'Run':'#86c6b0', 'Queue':'#b9c8dc', 'Hold':'#d9bc7e', 'Fail':'#ea9595',
                                  'Unknown':'bold #f3b875', 'Cancelling':'#e9ba94', 'Done':'#8baaa0',
                                  'Suspended':'#b7d8dd', 'Suspending':'#e9ba94', 'Resuming':'#e9ba94', 'Unverified':'bold #f3b875'}.get(effective_status(job), '#a1afbc'))
                cells.append(cell)
            if key not in self.row_ids:
                table.add_row(*cells, key=key)
                self.row_ids.append(key)
            else:
                for (column, _, _), cell in zip(columns, cells):
                    if table.get_cell(key, column) != cell:
                        table.update_cell(key, column, cell)
        if not self.selected_id and jobs and self.catalogue_auto_select:
            self.selected_id = jobs[0]['display_id']
            self.pin_selection()
        table.set_class(self.selected() is None, 'navigation-unavailable')
        if self.selected_id in self.row_ids and table.cursor_row != self.row_ids.index(self.selected_id):
            table.move_cursor(row=self.row_ids.index(self.selected_id), animate=False, scroll=False)
        self.query_one("#selected", Static).update(literal(self.selected_text()))
        events = self.state['events'][-3:]
        self.query_one("#events", Static).update(literal("EVENTS\n" + "\n".join(
            f"{datetime.fromtimestamp(e['time']).strftime('%H:%M:%S')}  {'J'+str(e['job_id'])+'.1' if e['job_id'] else 'Controller'}  {e['message']}" for e in events)))
        if not jobs and not self.empty_notice_shown:
            self.query_one("#message", Static).update("No managed jobs. Add, then start explicitly. B: guard details; Q: detach.")
            self.empty_notice_shown = True
        elif jobs:
            self.empty_notice_shown = False

        if self.catalogue_query is not None:
            self.query_one("#message", Static).update(self.catalogue_summary())
        self.refresh_suspension_controls()
        self.render_execution()
        current_job = self.selected()
        current_files_context = self.files_context(current_job) if current_job else None
        if previous_files_context != current_files_context:
            self.files_generation += 1
        self.sync_progress_selection()

    def on_data_table_row_selected(self, event):
        if event.data_table.id not in ("table", "external"):
            return
        if event.data_table.id == "external":
            self.external_selected_id = event.row_key.value
        else:
            self.external_selected_id = None
            self.selected_id = event.row_key.value
            self.pin_selection()
        self.action_details()

    def on_data_table_row_highlighted(self, event):
        if event.data_table.id not in ("table", "external"):
            return
        rows = self.external_rows if event.data_table.id == "external" else self.row_ids
        # Layout rebuilds queue transient highlights before restoring the cursor.
        # Only its current row may change the selected observation or open history.
        if (event.cursor_row != event.data_table.cursor_row
                or not 0 <= event.cursor_row < len(rows)
                or rows[event.cursor_row] != event.row_key.value):
            return
        previous = (self.selected_id, self.external_selected_id)
        if event.data_table.id == "external":
            if not event.data_table.has_focus:
                return
            self.external_selected_id = event.row_key.value
        else:
            if self.query_one("#external", DataTable).has_focus:
                return
            self.external_selected_id = None
            self.selected_id = event.row_key.value
            self.pin_selection()
        event.data_table.remove_class('navigation-unavailable')
        if previous != (self.selected_id, self.external_selected_id):
            self.files_generation += 1
            self.suspension_selection_generation += 1
        self.query_one("#selected", Static).update(literal(self.selected_text()))
        self.refresh_suspension_controls()
        self.sync_progress_selection()

    def apply(self, function):
        try:
            function()
            self.query_one("#message", Static).update("Operation accepted.")
        except (ValueError, OSError) as exc:
            self.query_one("#message", Static).update(literal(f"Not applied: {exc}"))
        self.refresh_state()

    def action_scheduling(self):
        self.push_screen(SharingInspect(self.display_state))

    def check_action(self, action, parameters):
        # App priority bindings run before focused text widgets, including Q.
        protected = {'details', 'files', 'history', 'sources', 'copy_snapshot', 'review', 'search', 'catalogue', 'note', 'logs', 'scheduling', 'dispatch', 'hold', 'order', 'cancel', 'quit', 'suspension'}
        if action in {'dispatch', 'hold', 'order', 'cancel', 'suspension'} and self.selected_copy_text():
            return False
        if isinstance(self.focused, (Input, TextArea)) and action in protected:
            return False
        if isinstance(self.screen, (Inspect, ExternalInspect, SharingInspect, NoteEditor, FilesChooser, ProgressHistory, HistoryDetails, SuspensionConfirm, Sources, FrozenText, ReviewScreen, CatalogueSearch, CatalogueDetails)) and action in {
            'details', 'files', 'history', 'sources', 'copy_snapshot', 'review', 'search', 'catalogue', 'note', 'logs', 'scheduling', 'dispatch', 'hold', 'order', 'cancel', 'quit', 'detach', 'suspension'
        }:
            return False
        return super().check_action(action, parameters)

    def files_context(self, job):
        # No path probing here: discovery and the final accessibility check run in workers.
        declarations = json.dumps({key: job.get(key) for key in ('argv', 'env', 'cwd', 'logs', 'layout')},
                                  sort_keys=True)
        rows = tuple((j['id'], j['attempt_id'], j.get('order')) for j in (self.state or {}).get('jobs', []))
        return (self.selected_id, self.external_selected_id, tuple(self.size), rows, declarations)

    def files_current(self, request):
        job = self.selected()
        screen_valid = (not isinstance(self.screen, ModalScreen)
                        or isinstance(self.screen, FilesChooser) and self.screen.request == request)
        return (screen_valid and job is not None and request.generation == self.files_generation
                and str(self.store.root) == request.state_directory
                and job['id'] == request.job_id and job['attempt_id'] == request.attempt_id
                and self.files_context(job) == request.context)

    def files_message(self, message, chooser=None):
        target = chooser.query_one('#files-message', Static) if chooser and chooser.is_mounted else self.query_one('#message', Static)
        target.update(literal(message))

    def action_files(self):
        if self.external_selected_id:
            self.files_message("Files navigation is currently available for managed jobs only; external activity remains read-only.")
            return
        job = self.selected()
        if job is None:
            return
        if self.files_busy:
            self.files_message("A Files request is still being checked; try again when it finishes.")
            return
        request = FilesRequest(str(self.store.root), job['id'], job['attempt_id'],
                               self.files_context(job), self.files_generation)
        self.files_busy = True
        self.files_message("Checking declared file locations…")
        def collect():
            try:
                result = discover(self.store, request.job_id, expected_attempt_id=request.attempt_id,
                                  descriptors=self.location_descriptors, resolvers=self.location_resolvers)
            except (ValueError, OSError) as exc:
                self.call_from_thread(self.accept_files, request, None, str(exc))
            else:
                self.call_from_thread(self.accept_files, request, result, None)
        self.run_worker(collect, thread=True, group="files-navigation", exit_on_error=False)

    def accept_files(self, request, result, error):
        self.files_busy = False
        if not self.files_current(request):
            self.files_message("Files request expired after the selection, layout or job changed. Select Files again.")
            return
        if error:
            self.files_message(f"Cannot inspect Files: {error}")
            return
        preferred = next((location for location in result.locations if location.key == result.preferred_key), None)
        if preferred and preferred.accessibility == 'AVAILABLE':
            self.start_file_open(request, result, preferred)
        else:
            message = (f"{preferred.accessibility}: {preferred.path or preferred.declared_path}. Choose an alternative below."
                       if preferred else "No unique current output. Choose a role and stage below.")
            self.push_screen(FilesChooser(request, result, message))

    def start_file_open(self, request, result, location, chooser=None):
        if not self.files_current(request):
            self.files_message("Files selection expired. Close this chooser and select Files again.", chooser)
            return
        if self.files_busy:
            self.files_message("A Files request is still being checked; try again when it finishes.", chooser)
            return
        self.files_busy = True
        self.files_message(f"Checking {location.path or location.declared_path}…", chooser)
        def guarded_opener(path):
            try:
                current = self.call_from_thread(self.files_current, request)
            except RuntimeError:
                current = False  # The application was detached while the worker checked paths.
            if not current:
                return OpenResult('LOCATION_CHANGED', 'Files selection changed before opening', path)
            return self.file_opener(path)
        def opening():
            try:
                opened = open_location(self.store, location, descriptors=self.location_descriptors,
                                       resolvers=self.location_resolvers, opener=guarded_opener)
            except (ValueError, OSError) as exc:
                opened = OpenResult('OPEN_FAILED', str(exc), location.path)
            self.call_from_thread(self.accept_file_open, request, result, opened, chooser)
        self.run_worker(opening, thread=True, group="files-navigation", exit_on_error=False)

    def accept_file_open(self, request, result, opened, chooser):
        self.files_busy = False
        if not self.files_current(request):
            self.files_message("Files response expired after the selection, layout or job changed.", chooser)
            return
        message = f"{opened.status}: {opened.reason}" + (f"\n{opened.path}" if opened.path else "")
        if opened.status != 'OPEN_REQUESTED' and chooser is None:
            self.push_screen(FilesChooser(request, result, message))
        else:
            self.files_message(message, chooser)

    @staticmethod
    def suspension_target(job):
        record = job.get('suspension') or {}
        return (job['id'], job['attempt_id'], job['status'], record.get('phase', 'Run'),
                record.get('revision', 0), deepcopy(job.get('worker')))

    def refresh_suspension_controls(self):
        button = self.query_one('#suspension-action', Button)
        job = self.selected() if not self.external_selected_id else None
        phase = effective_status(job) if job else None
        action = intended_action(job) if job else 'suspend'
        button.label = literal('[U] ' + action.title() + ' job')
        button.disabled = (job is None or job.get('status') != 'Run'
                           or phase in {'Suspending', 'Resuming', 'Unverified'} or self.suspension_busy)
        summary = suspension_summary(job, compact=self.size.width < 110) if job else ''
        self.query_one('#suspension-summary', Static).update(table_name(summary, max(10, self.size.width - 27)))

    def suspension_current(self, request):
        job = self.selected()
        screen_valid = (not isinstance(self.screen, ModalScreen)
                        or isinstance(self.screen, SuspensionConfirm) and self.screen.request == request)
        return (screen_valid and not self.external_selected_id and job is not None
                and self.suspension_target(job) == request['target']
                and str(self.store.root) == request['state_directory']
                and request['generation'] == self.suspension_selection_generation)

    def action_suspension(self):
        if isinstance(self.screen, ModalScreen) or self.suspension_busy:
            return
        if self.external_read_only():
            return
        job = self.selected()
        if job is None:
            return
        if effective_status(job) in {'Suspending', 'Resuming', 'Unverified'}:
            self.query_one('#message', Static).update('Execution transition is pending or unverified; inspect Details. Confirmed cancellation remains available with X.')
            return
        request = dict(target=self.suspension_target(job), state_directory=str(self.store.root),
                       job_id=job['id'], attempt_id=job['attempt_id'], action=intended_action(job),
                       generation=self.suspension_selection_generation)
        self.suspension_busy = True
        self.refresh_suspension_controls()
        def inspect():
            from .suspension import readiness
            try:
                result = readiness(self.store, request['job_id'], request['action'])
            except (ValueError, OSError) as exc:
                self.call_from_thread(self.accept_suspension_readiness, request, None, str(exc))
            else:
                self.call_from_thread(self.accept_suspension_readiness, request, result, None)
        self.run_worker(inspect, thread=True, group='execution-control', exit_on_error=False)

    def accept_suspension_readiness(self, request, result, error):
        self.suspension_busy = False
        self.refresh_suspension_controls()
        if not self.suspension_current(request):
            self.query_one('#message', Static).update('Execution selection changed; open U again for a fresh confirmation.')
            return
        if error:
            self.query_one('#message', Static).update(literal('Readiness unavailable: ' + error))
            return
        if (result.get('attempt_id') != request['attempt_id']
                or result.get('revision') != request['target'][4]
                or result.get('phase') != request['target'][3]):
            self.query_one('#message', Static).update('Execution state changed while checking readiness; open U again.')
            return
        request = {**request, 'revision': result['revision'], 'phase': result['phase'],
                   'authority': deepcopy(result.get('authority'))}
        self.push_screen(SuspensionConfirm(request, result))

    def submit_suspension(self, screen, reason):
        request = screen.request
        if screen.busy:
            return
        if not self.suspension_current(request):
            screen.message('This confirmation is stale after the selection or execution state changed. Close it and open U again.')
            screen.query_one('#suspension-confirm', Button).disabled = True
            return
        screen.busy = True
        screen.query_one('#suspension-confirm', Button).disabled = True
        screen.message('Submitting the captured request; completion requires worker verification…')
        def submitting():
            from .suspension import submit
            try:
                result = submit(self.store, request['job_id'], request['action'], reason=reason,
                                expected_attempt_id=request['attempt_id'], expected_revision=request['revision'],
                                expected_phase=request['phase'], expected_authority=request['authority'])
            except (ValueError, OSError) as exc:
                self.call_from_thread(self.accept_suspension_submission, screen, None, str(exc))
            else:
                self.call_from_thread(self.accept_suspension_submission, screen, result, None)
        self.run_worker(submitting, thread=True, group='execution-control', exit_on_error=False)

    def accept_suspension_submission(self, screen, result, error):
        if screen is not self.screen or not screen.is_mounted:
            return
        if error:
            screen.message('Not applied: ' + error + '. Close and reopen U to recheck readiness.')
            return
        screen.dismiss(None)
        self.refresh_state()
        self.query_one('#message', Static).update(literal(submission_text(result)))

    def on_button_pressed(self, event):
        if event.button.id == 'suspension-action':
            self.action_suspension()

    def action_note(self):
        if self.external_read_only():
            return
        selected = self.selected()
        if not selected:
            return
        try:
            job = next((job for job in self.store.snapshot()['jobs'] if job['id'] == selected['id']), None)
            if job is None or job['attempt_id'] != selected['attempt_id']:
                raise JobsError("The selected job/attempt is no longer available")
        except (ValueError, OSError) as exc:
            self.query_one('#message', Static).update(literal(f"Cannot edit note: {exc}"))
            return
        self.push_screen(NoteEditor(self.store, job), lambda saved: self.refresh_state())

    def action_detach(self):
        self.exit()

    def selected_copy_text(self):
        focused = self.focused
        if isinstance(focused, (TextArea, Input)) and focused.selected_text:
            return focused.selected_text
        get_text = getattr(self.screen, 'get_selected_text', None)
        return get_text() if get_text else None

    async def on_event(self, event):
        # Priority Ctrl-C otherwise reaches Detach before any widget handler.
        if isinstance(event, events.Key) and not event.is_forwarded and event.key == 'ctrl+c':
            selected = self.selected_copy_text()
            if selected:
                event.stop()
                event.prevent_default()
                self.request_copy(selected, view=self.screen)
                return
        if isinstance(event, events.MouseDown) and not event.is_forwarded:
            self.copy_mouse_start = event.screen_offset
            self.copy_mouse_dragged = False
        elif isinstance(event, (events.MouseMove, events.MouseUp)) and not event.is_forwarded:
            if self.copy_mouse_start is not None and event.screen_offset != self.copy_mouse_start:
                self.copy_mouse_dragged = True
        await super().on_event(event)

    def copy_to_clipboard(self, text):
        # TextArea's supported copy action also uses the verified backend.
        self.request_copy(text, view=self.screen)

    def request_copy(self, text, *, view=None):
        if self.copy_busy:
            self.notify('Clipboard request pending; selection retained.')
            return
        self.copy_busy = True
        driver_ready = self._driver is not None and sys.stdout.isatty()
        def deliver():
            from .clipboard import CopyResult
            try:
                if self.clipboard_backend is not None:
                    result = self.clipboard_backend(text)
                else:
                    osc52 = (lambda value: self.call_from_thread(super(JobsApp, self).copy_to_clipboard, value)) if driver_ready else None
                    result = copy_text(text, osc52=osc52)
            except Exception as exc:
                result = CopyResult('FAILED', f'Clipboard failed ({type(exc).__name__}); selection retained.')
            try:
                self.call_from_thread(self.accept_copy, result, view)
            except RuntimeError:
                pass
        self.run_worker(deliver, thread=True, group='clipboard', exit_on_error=False)

    def accept_copy(self, result, view):
        self.copy_busy = False
        if self.execution_closed:
            return
        self.copy_result = result
        if isinstance(view, FrozenText) and view in self.screen_stack and view.query('#copy-status'):
            view.query_one('#copy-status', Static).update(result.message)
        else:
            self.notify(result.message)

    def capture_copy_snapshot(self, identity=None):
        from .snapshot import capture_snapshot
        job = self.selected()
        if job is None or self.external_selected_id:
            return None
        if identity is not None and identity != (job['id'], job['attempt_id']):
            return None
        return capture_snapshot(job, progress=self.selected_progress(job),
            execution=self.selected_execution(job), captured_at=self.clock() if self.clock else None,
            read_error=self.progress_error, execution_error=self.execution_error,
            machine_usage=self.activity_projection.get('machine_usage'), review=self.selected_review(job))

    def selected_review(self, job):
        record = self.review_cache.get(self.job_target(job))
        return cached_review(record) if record is not None else None

    def action_review(self):
        job = self.selected()
        if job is None or self.external_selected_id:
            return
        from .review import ReviewService
        from uuid import uuid4
        if self.review_service is None:
            self.review_service = ReviewService(self.store)
        key, selected = self.job_target(job), deepcopy(job)
        def request(operation, params, callback):
            def collect():
                try:
                    kwargs = {'expected_attempt_id':selected['attempt_id']}
                    if operation == 'review.preview':
                        record = self.review_service.preview(selected['id'], **kwargs)
                    elif operation == 'review.start':
                        record = self.review_service.start(selected['id'], params['options'], uuid4().hex, **kwargs)
                    else:
                        method = self.review_service.poll if operation == 'review.poll' else self.review_service.cancel
                        record = method(selected['id'], params['review_id'], **kwargs)
                    error = None
                except Exception as exc:
                    record, error = None, exc
                def accepted():
                    if record is not None:
                        self.review_cache[key] = record
                        while len(self.review_cache) > 8:
                            del self.review_cache[next(iter(self.review_cache))]
                    callback(record, error)
                try:
                    self.call_from_thread(accepted)
                except RuntimeError:
                    pass
            self.run_worker(collect, thread=True, group='result-review', exit_on_error=False)
        self.push_screen(ReviewScreen(selected['display_id'], request, cached=self.selected_review(selected)))

    def action_copy_snapshot(self):
        snapshot = self.capture_copy_snapshot()
        if snapshot is not None:
            self.push_screen(CopyPreview(snapshot, self.capture_copy_snapshot))

    def action_sources(self):
        if self.external_read_only():
            return
        selection = self.progress_identity()
        if selection is not None and self.selected_id:
            self.push_screen(Sources(selection, self.selected_id))

    def action_history(self):
        if self.external_read_only():
            return
        selection = self.progress_identity()
        if selection is not None and self.selected_id:
            self.push_screen(ProgressHistory(selection, self.selected_id))

    def action_details(self):
        if self.external_selected():
            self.push_screen(ExternalInspect(self.external_selected(), provider=self.external_observation))
            return
        job = self.selected()
        if job:
            self.push_screen(Inspect(self.store, self.selected_id, job_provider=self.current_job, progress_provider=self.selected_progress, execution_provider=self.selected_execution, expected_attempt=job['attempt_id'], review_provider=self.selected_review, doctor_target=self.job_target(job)))

    def action_logs(self):
        if self.external_read_only():
            return
        job = self.selected()
        if job:
            self.push_screen(Inspect(self.store, self.selected_id, logs=True, expected_attempt=job['attempt_id']))

    def action_dispatch(self):
        self.apply(lambda: self.store.dispatch(not self.state['controller']['dispatch']))

    def action_hold(self):
        if self.external_read_only():
            return
        job = self.selected()
        if job:
            self.apply(lambda: self.store.change(job['id'], 'release' if job['status']=='Hold' else 'hold', expected=job['status'], expected_attempt_id=job['attempt_id']))

    def confirmation_current(self, job, generation):
        selected = self.selected()
        if (selected is None or self.job_target(selected) != self.job_target(job)
                or generation != self.suspension_selection_generation):
            self.query_one('#message', Static).update('Confirmation expired: selected job/attempt changed. Select the action again.')
            return False
        return True

    def action_order(self):
        if self.external_read_only():
            return
        job = self.selected()
        if not job:
            return
        if job['status'] not in PENDING:
            self.query_one("#message", Static).update("Only pending jobs can be reordered.")
            return
        generation = self.suspension_selection_generation
        def submit(value):
            if value is not None and self.confirmation_current(job, generation):
                self.apply(lambda: self.store.change(job['id'], 'move', position=int(value), expected=job['status'], expected_attempt_id=job['attempt_id']))
        self.push_screen(Prompt(f"Move {job['display_id']} / {name_text(job['name'])} to pending order:", order=True), submit)

    def action_cancel(self):
        if self.external_read_only():
            return
        job = self.selected()
        if not job:
            return
        generation = self.suspension_selection_generation
        def submit(value):
            if value == 'CANCEL' and self.confirmation_current(job, generation):
                self.apply(lambda: self.store.change(job['id'], 'cancel', confirm=True, expected=job['status'], expected_attempt_id=job['attempt_id']))
        self.push_screen(Prompt(f"Cancel {job['display_id']} / {name_text(job['name'])}?\nRunning cancellation terminates its managed process group. Dispatch pauses."), submit)
