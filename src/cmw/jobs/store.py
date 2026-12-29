"""One transactional source of queue order, controls and execution evidence."""
from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import threading
import time
import unicodedata
from uuid import uuid4

from cmw.core.execution_layout import resolve_recorded_layout
from cmw.core.fs_identity import DEVICE, STATFS, pin
from .freshness import age_seconds, clock_stamp

# Manifest jobs saved in the innermost open transaction of this thread; their
# state.json is projected only after that transaction commits.
_MANIFEST_SAVES = threading.local()

PENDING = {"Queue", "Hold"}
ACTIVE = {"Starting", "Run", "Cancelling", "Unknown"}
TERMINAL = {"Done", "Fail", "Cancelled"}
NOTE_LIMIT = 4096
NOTE_FIELDS = ("note", "note_revision", "note_updated_at")
# Queue identity schema 1 pins a Store-backed node's queue by device. Schema 2
# marks a queue owned by a scheduler (#81): PBS, not a CMW controller, runs its
# jobs, and its root sits on a network filesystem, so it is pinned by statfs ID.
_QUEUE_IDENTITY_FIELDS = {'schema', 'node_id', 'host_id', 'queue_id', 'state_root',
                          'root_identity', 'database_identity'}
SCHEDULERS = frozenset({'pbs'})
SCHEDULER_OWNED = ('This queue belongs to a PBS node: PBS, not a CMW controller, runs its jobs. '
                   'Use cmw jobs --node ALIAS from the frontend instead')


class JobsError(ValueError):
    """A rejected operation, with no implied successful mutation."""


def private_opener(path, flags):
    """Explicit mode for newly created state files; existing modes are untouched."""
    return os.open(path, flags, 0o600)


def default_state() -> Path:
    if os.environ.get("CMW_JOBS_STATE"):
        return Path(os.environ["CMW_JOBS_STATE"]).expanduser().resolve()
    base = (Path.home() / "Library/Application Support" if sys.platform == "darwin"
            else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")))
    return base / "cmw/jobs"


def _positive(value, name, integer=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise JobsError(f"{name} must be positive and finite")
    if integer and int(value) != value:
        raise JobsError(f"{name} must be an integer")
    return int(value) if integer else value


def declared_cpu_demand(resources):
    """Declared MPI/thread metadata can contradict a smaller sharing budget."""
    return (resources.get('mpi_ranks') or 1) * (resources.get('threads_per_rank') or 1)


def scheduler_defaults():
    return {"mode": "sequential", "cpu_budget": None, "memory_gib": None,
            "cpu_reserve": None, "min_available_gib": None, "external_reservation": None}


def scheduling_defaults(cwd):
    return {"role": "primary", "allow_auxiliary": False, "independent": False,
            "resource_contract": None, "write_scope": cwd}


def _job_defaults(job):
    if 'cwd' in job:
        job.setdefault('scheduling', scheduling_defaults(job['cwd']))
        job.setdefault('sharing_anchor', None)
    job.setdefault('note', '')
    job.setdefault('note_revision', 0)
    job.setdefault('note_updated_at', None)
    return job


def validate_note(value):
    """Plain text, with LF newlines and no unsupported terminal controls."""
    if not isinstance(value, str):
        raise JobsError('Note must be a string')
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    if len(value) > NOTE_LIMIT:
        raise JobsError(f'Note must contain at most {NOTE_LIMIT} Unicode code points')
    if any(character not in '\n\t' and unicodedata.category(character) in {'Cc', 'Cf', 'Cs'}
           for character in value):
        raise JobsError('Note contains unsupported control characters; only tabs and newlines are allowed')
    return value


def _nonnegative(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise JobsError(f"{name} must be nonnegative and finite")
    return value


def _scheduling(value, resources, cwd):
    result = dict(value)
    if not isinstance(result['role'], str) or result['role'] not in {'primary', 'auxiliary'}:
        raise JobsError('Scheduling role must be primary or auxiliary')
    if not isinstance(result['allow_auxiliary'], bool) or not isinstance(result['independent'], bool):
        raise JobsError('Sharing flags must be boolean')
    if result['resource_contract'] is not None and result['resource_contract'] != 'trusted-declared':
        raise JobsError('Resource contract must be trusted-declared')
    scope = result['write_scope']
    if not isinstance(scope, (str, Path)) or not str(scope) or '\0' in str(scope):
        raise JobsError('Write scope must be a nonempty path')
    location = Path(scope).expanduser()
    location = (location if location.is_absolute() else Path(cwd)/location).resolve()
    if not location.is_dir():
        raise JobsError('Write scope must be an existing directory')
    result['write_scope'] = str(location)
    if result['role'] == 'auxiliary':
        if result['allow_auxiliary']:
            raise JobsError('Only a primary may allow an auxiliary')
        if not result['independent'] or result['resource_contract'] != 'trusted-declared':
            raise JobsError('Auxiliary requires independence and an explicit trusted-declared resource contract')
        if resources.get('cpus') is None or resources.get('memory_gib') is None:
            raise JobsError('Auxiliary requires declared CPUs and memory')
        if declared_cpu_demand(resources) > resources['cpus']:
            raise JobsError('Declared MPI/thread demand exceeds Auxiliary CPU request')
    return result


def normalized_argv(argv):
    argv = list(argv)
    if not argv or any(not isinstance(a, str) or "\0" in a for a in argv) or not argv[0]:
        raise JobsError("An explicit nonempty argv without NUL bytes is required")
    # Shell scripts must propagate command/pipeline failures, including a final echo.
    if Path(argv[0]).name in {"bash", "sh", "zsh"}:
        options = ["-e"] + (["-o", "pipefail"] if Path(argv[0]).name != "sh" else [])
        argv = [argv[0], *options, *argv[1:]]
    return argv


class Store:
    def __init__(self, root: Path | str | None = None, *, scheduler: str | None = None):
        if scheduler is not None and scheduler not in SCHEDULERS:
            raise JobsError('Unsupported queue scheduler')
        self.root = Path(root).expanduser().resolve() if root is not None else default_state()
        self.path = self.root / "queue.sqlite3"
        # Only the scheduler's own endpoint may open a scheduler-owned queue (#81).
        self.scheduler = scheduler

    def ensure_private_root(self, *, create=True):
        if os.name != 'posix':
            raise JobsError('Jobs state mutation requires POSIX ownership and permissions')
        if create:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = self.root.stat()
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.geteuid() or mode & 0o077:
            raise JobsError(f'Unsafe Jobs state directory {self.root}: mode {mode:04o}, owner UID {info.st_uid}. '
                            'Persisted argv, env and logs may be sensitive. Create/select a private directory '
                            'owned by your user with mode 0700 and use --state; existing permissions were not changed.')

    @staticmethod
    def _contention(exc):
        code = getattr(exc, 'sqlite_errorcode', None)
        return code is not None and (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}

    @contextmanager
    def _writer(self, wait):
        # The detached worker may outlive a competing reader or writer.
        # Retry only acquisition, never the body containing a control effect.
        delay = .05
        try:
            while True:
                con = None
                try:
                    con = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True,
                                          timeout=10 if wait is None else 0, isolation_level=None)
                    con.execute('BEGIN IMMEDIATE')
                except sqlite3.Error as exc:
                    if con is not None:
                        con.close()
                    if wait is None or not self._contention(exc):
                        raise
                    wait(delay)
                    delay = min(.5, 2 * delay)
                    continue
                break
            try:
                con.row_factory = sqlite3.Row
                yield con
            finally:
                con.close()  # Rolls back a read gate or a failed transaction.
        except sqlite3.Error as exc:
            raise JobsError(f"Queue database unavailable: {exc}") from exc

    def _commit(self, con, wait):
        delay = .05
        while True:
            try:
                con.commit()
                return
            except sqlite3.Error as exc:
                if wait is None or not con.in_transaction or not self._contention(exc):
                    raise
                # A reader can block COMMIT. Keep the same transaction and
                # repeat only COMMIT, without reexecuting the caller's work.
                wait(delay)
                delay = min(.5, 2 * delay)

    def _schema(self, con):
        row = con.execute("SELECT value FROM meta WHERE key='control'").fetchone()
        schema = json.loads(row[0]).get('schema') if row else None
        if type(schema) is not int or schema not in {1, 2, 3, 4}:
            raise JobsError("Unsupported Jobs state schema")
        if schema == 4:
            self._queue_identity(con, schema)
        return schema

    @contextmanager
    def delivery_gate(self, *, wait=None):
        """Exclude other writers until delivery; allow observers and never write."""
        self.ensure_private_root(create=False)
        with self._writer(wait) as con:
            con.execute('PRAGMA query_only=ON')
            if self._schema(con) == 1:
                raise JobsError('Legacy Jobs queue cannot authorize control delivery')
            yield con

    @contextmanager
    def transaction(self, *, create=True, wait=None):
        self.ensure_private_root(create=create)
        if create:
            with open(self.path, 'ab', opener=private_opener):
                pass
        with self._writer(wait) as con:
            con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, time REAL, job_id INTEGER, message TEXT)")
            con.execute("INSERT OR IGNORE INTO meta VALUES ('control', ?)", (json.dumps({"schema": 2, "dispatch": False, "stop": False, "reason": "Not started", "heartbeat": None, "owner": None, "scheduler": scheduler_defaults()}),))
            if self._schema(con) == 1:
                # Old supervisors reject schema 2 on their next receipt/finalize
                # transaction. Keep their state readable until they are done.
                from .ownership import lock_held
                from .ownership_hold import blocks_replacement
                control = self.control(con)
                if (any(job['status'] in ACTIVE for job in self.rows(con)) or
                        lock_held(self.root/'controller.lock') or blocks_replacement(control.get('owner'))):
                    raise JobsError('Legacy Jobs runtime still active or unresolved; let legacy attempts finish '
                                    'and stop the legacy controller with its original installation before migration')
                self.set_control(con, control)
                for job in self.rows(con):
                    self.save(con, job)
            stack = _MANIFEST_SAVES.__dict__.setdefault('stack', [])
            stack.append(set())
            try:
                yield con
                if con.in_transaction:
                    self._commit(con, wait)
            finally:
                saved = stack.pop()
        self._publish_manifest_states(saved)

    def _publish_manifest_states(self, job_ids):
        """Best-effort projection after commit; a failure never changes the queue outcome."""
        if not job_ids:
            return
        from .manifest_state import publish
        for job_id in sorted(job_ids):
            try:
                # A PBS node's reconciliation publishes a finished job, because that reads its output (#81).
                publish(self, job_id, classify=self.scheduler is None)
            except Exception as exc:  # noqa: BLE001 - the queue already committed; record and continue.
                try:
                    with self.transaction() as con:
                        self.event(con, job_id, f'Manifest state.json not updated: {str(exc)[:300]}')
                except Exception:  # noqa: BLE001
                    pass

    def _queue_identity(self, con, schema):
        row = con.execute("SELECT value FROM meta WHERE key='queue_identity'").fetchone()
        if row is None:
            if schema == 4:
                raise JobsError('Unsupported Jobs state schema: enrolled queue identity is missing')
            return None
        try:
            record = json.loads(row[0])
            version = record.get('schema') if isinstance(record, dict) else None
            if type(version) is not int or version not in {1, 2}:
                raise ValueError('Malformed queue identity')
            expected = _QUEUE_IDENTITY_FIELDS | ({'identity', 'scheduler'} if version == 2 else set())
            if (set(record) != expected
                    or version == 2 and (record['identity'] != STATFS or record['scheduler'] not in SCHEDULERS)
                    or schema != 4 or not re.fullmatch(r'[a-f0-9]{32}', record['queue_id'])
                    or any(not isinstance(record[key], list) or len(record[key]) != 2
                           or any(type(value) is not int or value < 0 for value in record[key])
                           for key in ('root_identity', 'database_identity'))
                    or any(not isinstance(record[key], str) or not record[key]
                           or len(record[key]) > 256 or any(ord(char) < 33 for char in record[key])
                           for key in ('node_id', 'host_id'))):
                raise ValueError('Malformed queue identity')
            if record.get('scheduler') != self.scheduler:
                raise self._scheduler_refusal()
            kind = STATFS if version == 2 else DEVICE
            root_info = self.root.lstat()
            database_info = self.path.lstat()
            if (not stat.S_ISDIR(root_info.st_mode) or not stat.S_ISREG(database_info.st_mode)
                    or self.root.resolve(strict=True) != self.root
                    or record['state_root'] != str(self.root)
                    or record['root_identity'] != pin(self.root, kind, info=root_info)
                    or record['database_identity'] != pin(self.path, kind, info=database_info)):
                raise JobsError('Enrolled queue was moved, replaced or copied; explicit new enrollment is required')
        except (ValueError, TypeError, KeyError, OSError) as exc:
            if isinstance(exc, JobsError):
                raise
            raise JobsError(f'Enrolled queue identity is malformed or unavailable: {exc}') from exc
        return record

    @contextmanager
    def read_transaction(self, *, _gate=True):
        """Observe an existing rollback-journal database without sidecar creation."""
        before = self.path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise JobsError('Queue database is not a regular file')
        con = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=2)
        try:
            con.execute('PRAGMA query_only=ON')
            # SQLite retains its read lock across format and identity checks.
            # Exclusive mode refuses WAL without creating SHM/WAL sidecars.
            con.execute('PRAGMA locking_mode=EXCLUSIVE')
            con.execute('BEGIN')
            try:
                journal_mode = con.execute('PRAGMA journal_mode').fetchone()[0]
            except sqlite3.Error as exc:
                raise JobsError('Unsupported database journal format for read-only observation') from exc
            if journal_mode != 'delete':
                raise JobsError('Unsupported database journal format for read-only observation')
            if _gate:
                self._scheduler_gate(con)
            yield con
            after = self.path.lstat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise JobsError('Queue database changed while reading observation')
        finally:
            con.close()

    @staticmethod
    def _recorded_scheduler(con):
        """``(enrolled, scheduler)`` from the identity record; never validates it."""
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone() is None:
            return False, None
        row = con.execute("SELECT value FROM meta WHERE key='queue_identity'").fetchone()
        try:
            record = json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            record = None
        return row is not None, record.get('scheduler') if isinstance(record, dict) else None

    def _scheduler_refusal(self):
        return JobsError(SCHEDULER_OWNED if self.scheduler is None else 'This queue is not enrolled for a PBS node')

    def _scheduler_gate(self, con):
        """Refuse an enrolled queue owned by another kind of runtime (#81).

        Only the scheduler's endpoint opens a scheduler-owned queue, and that
        endpoint opens nothing else. Validation of the record stays with
        ``_queue_identity``; this gate decides ownership only.
        """
        enrolled, scheduler = self._recorded_scheduler(con)
        if enrolled and scheduler != self.scheduler:
            raise self._scheduler_refusal()

    def _local_only(self):
        """Refuse controller dispatch and direct job changes on a scheduler-owned queue."""
        if self.scheduler is not None:
            raise JobsError('PBS, not a CMW controller, runs this queue; its jobs change only through PBS')

    def require_local(self):
        """Refuse a scheduler-owned queue before a local runtime touches its root (#81)."""
        self._local_only()
        if self.owning_scheduler() is not None:
            raise JobsError(SCHEDULER_OWNED)

    def owning_scheduler(self):
        """The scheduler named by this queue's identity record, or None (#81).

        Local commands use this to refuse a PBS node's queue with a clear
        message before acting. It never initializes anything: an unreadable or
        unenrolled queue reports None and keeps the command's own behaviour.
        """
        try:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                return None
            with self.read_transaction(_gate=False) as con:
                return self._recorded_scheduler(con)[1]
        except (OSError, sqlite3.Error, JobsError):
            return None

    def queue_identity(self):
        """Read enrollment without initializing, migrating or probing execution."""
        if not self.path.exists():
            return None
        try:
            with self.read_transaction() as con:
                tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables:
                    return None
                control = self.control(con)
                return self._queue_identity(con, control['schema'])
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError) as exc:
            if isinstance(exc, JobsError):
                raise
            raise JobsError(f'Queue identity unavailable: {exc}') from exc

    def enroll_queue(self, node_id, host_id):
        """Explicitly enroll an inactive queue, retaining existing jobs and IDs."""
        for label, value in (('Node', node_id), ('Host', host_id)):
            if (not isinstance(value, str) or not value or len(value) > 256
                    or any(ord(char) < 33 for char in value)):
                raise JobsError(f'{label} identity must be a nonempty bounded identifier')
        # A local command without --state must never land on a PBS node's queue.
        if self.scheduler is not None and self.root == default_state().resolve():
            raise JobsError('A PBS node queue needs its own state root, not the default local queue')
        with self.transaction() as con:
            control = self.control(con)
            existing = self._queue_identity(con, control['schema'])
            if existing is not None:
                if (existing['node_id'], existing['host_id']) != (node_id, host_id):
                    raise JobsError('Queue is already enrolled to another node or host identity')
                return existing
            from .ownership import lock_held
            from .ownership_hold import blocks_replacement
            if (any(job['status'] in ACTIVE for job in self.rows(con))
                    or lock_held(self.root / 'controller.lock') or blocks_replacement(control.get('owner'))):
                raise JobsError('Queue enrollment requires no active or unresolved attempts and an offline controller')
            kind = DEVICE if self.scheduler is None else STATFS
            root_info, database_info = self.root.stat(), self.path.stat()
            record = {'schema': 1, 'node_id': node_id, 'host_id': host_id,
                      'queue_id': uuid4().hex, 'state_root': str(self.root),
                      'root_identity': pin(self.root, kind, info=root_info),
                      'database_identity': pin(self.path, kind, info=database_info)}
            if self.scheduler is not None:
                record.update(schema=2, identity=STATFS, scheduler=self.scheduler)
            con.execute("INSERT INTO meta(key, value) VALUES ('queue_identity', ?)", (json.dumps(record),))
            # Older workers reject this schema rather than bypass node-local gates.
            control['schema'] = 4
            self.set_control(con, control)
            self.event(con, None, 'Queue explicitly enrolled for node access')
            return record

    @staticmethod
    def record_request(con, request_id, operation, digest, result):
        """Persist a receipt in the same transaction as its accepted queue change."""
        if (operation not in {'submit', 'control'} or not re.fullmatch(r'[a-f0-9]{32}', request_id)
                or not re.fullmatch(r'[a-f0-9]{64}', digest)):
            raise JobsError('Invalid node request receipt identity')
        con.execute('CREATE TABLE IF NOT EXISTS node_requests ('
                    'request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, '
                    'digest TEXT NOT NULL, result TEXT NOT NULL)')
        con.execute('INSERT INTO node_requests(request_id,operation,digest,result) VALUES (?,?,?,?)',
                    (request_id, operation, digest, json.dumps(result, allow_nan=False)))

    @staticmethod
    def _request_record(con, request_id):
        row = None
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_requests'").fetchone():
            row = con.execute('SELECT operation,digest,result FROM node_requests WHERE request_id=?',
                              (request_id,)).fetchone()
        if row is None:
            # An immutable job binding proves a receipt is missing, not its outcome.
            bound = con.execute("SELECT id FROM jobs WHERE json_extract(data, '$.node_submission.request_id')=? LIMIT 1",
                                (request_id,)).fetchone()
            if bound is not None:
                raise JobsError('Recorded node request journal is missing for an existing attempt; recovery refused')
            return None
        try:
            result = json.loads(row[2])
            if (row[0] not in {'submit', 'control'} or not re.fullmatch(r'[a-f0-9]{64}', row[1])
                    or not isinstance(result, dict)):
                raise ValueError('Unsupported request receipt')
            binding = result.get('node_submission', {}) if row[0] == 'submit' else result
            if (binding.get('request_id') != request_id or binding.get('digest') != row[1]
                    or row[0] == 'control' and result.get('status') not in {'ACCEPTED', 'COMPLETED'}):
                raise ValueError('Request identity differs from its recorded outcome')
            if row[0] == 'submit':
                job_row = con.execute('SELECT data FROM jobs WHERE id=?', (result.get('id'),)).fetchone()
                job = json.loads(job_row[0]) if job_row is not None else None
                if (not isinstance(job, dict) or result.get('attempt_id') != job.get('attempt_id')
                        or binding != job.get('node_submission')):
                    raise ValueError('Request outcome differs from its immutable attempt binding')
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise JobsError(f'Recorded node request is malformed: {exc}') from exc
        return {'request_id': request_id, 'operation': row[0], 'digest': row[1], 'result': result}

    def request_lookup(self, request_id):
        """Read a durable request outcome without creating or changing state."""
        if not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id):
            raise JobsError('Request ID must be a lowercase UUID hex identity')
        identity = self.queue_identity()
        if identity is None:
            return None
        try:
            con = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=2)
            try:
                con.execute('PRAGMA query_only=ON')
                con.execute('BEGIN')
                if self._queue_identity(con, self.control(con)['schema']) != identity:
                    raise JobsError('Queue identity changed while reading request outcome')
                result = self._request_record(con, request_id)
                if self._queue_identity(con, self.control(con)['schema']) != identity:
                    raise JobsError('Queue identity changed while reading request outcome')
                return result
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise JobsError(f'Queue request lookup unavailable: {exc}') from exc

    def _prepare_node_request(self, request, metadata):
        if (not isinstance(request, dict) or set(request) != {'request_id', 'digest'}
                or not isinstance(request['request_id'], str)
                or not re.fullmatch(r'[a-f0-9]{32}', request['request_id'])
                or not isinstance(request['digest'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', request['digest'])):
            raise JobsError('Remote registration requires one request ID and semantic SHA-256 digest')
        required = {'schema', 'node_id', 'queue_id', 'request_id', 'digest'}
        if (not isinstance(metadata, dict) or not required <= set(metadata)
                or type(metadata['schema']) is not int or metadata['schema'] != 1
                or metadata['request_id'] != request['request_id'] or metadata['digest'] != request['digest']):
            raise JobsError('Node submission metadata does not match the registration request')
        try:
            encoded = json.dumps(metadata, allow_nan=False, ensure_ascii=True)
            if len(encoded) > 65536:
                raise ValueError('Node submission metadata exceeds 64 KiB')
            metadata = json.loads(encoded)
        except (TypeError, ValueError, RecursionError) as exc:
            raise JobsError(f'Invalid node submission metadata: {exc}') from exc
        identity = self.queue_identity()
        if identity is None or any(metadata[key] != identity[key] for key in ('node_id', 'queue_id')):
            raise JobsError('Node submission requires the matching explicitly enrolled queue')
        return metadata

    @staticmethod
    def _same_request(record, request):
        if record['operation'] != 'submit' or record['digest'] != request['digest']:
            raise JobsError('Request identity conflict: this request ID already names different semantics')
        return record['result']

    @staticmethod
    def control(con):
        control = json.loads(con.execute("SELECT value FROM meta WHERE key='control'").fetchone()[0])
        if type(control.get('schema')) is not int or control['schema'] not in {1, 2, 3, 4}:
            raise JobsError('Unsupported Jobs state schema')
        control['schema'] = max(2, control['schema'])
        control['scheduler'] = {**scheduler_defaults(), **control.get('scheduler', {})}
        return control

    @staticmethod
    def node_revision(record):
        value = record.get('node_control_revision', 0)
        if type(value) is not int or value < 0:
            raise JobsError('Invalid node control revision')
        return value

    @staticmethod
    def _job_control_state(job):
        keys = ('id', 'attempt_id', 'display_id', 'name', 'engine', 'argv', 'cwd', 'env',
                'status', 'order', 'claim', 'claimed_at', 'worker', 'worker_protocol', 'group',
                'started_at', 'finished_at', 'cancel_requested', 'termination_requested',
                'resources', 'scheduling', 'sharing_anchor', 'on_failure', 'ownership_holds')
        result = {key: job.get(key) for key in keys}
        suspension = job.get('suspension') or {}
        result['suspension'] = {key: suspension.get(key) for key in
            ('backend', 'protocol', 'phase', 'desired', 'revision', 'request', 'inhibited', 'capability', 'clock')}
        return result

    @staticmethod
    def set_control(con, control):
        current = Store.control(con)
        if control['schema'] == 4:
            keys = ('schema', 'dispatch', 'stop', 'owner', 'scheduler', 'runtime_protocol')
            changed = any(current.get(key) != control.get(key) for key in keys)
            control['node_control_revision'] = Store.node_revision(current) + int(changed)
        con.execute("UPDATE meta SET value=? WHERE key='control'", (json.dumps(control),))

    @staticmethod
    def bump_control_revision(con):
        control = Store.control(con)
        if control['schema'] == 4:
            control['node_control_revision'] = Store.node_revision(control) + 1
            con.execute("UPDATE meta SET value=? WHERE key='control'", (json.dumps(control),))

    @staticmethod
    def rows(con):
        return [_job_defaults(json.loads(row[0])) for row in con.execute("SELECT data FROM jobs ORDER BY id")]

    @staticmethod
    def get(con, job_id):
        # Internal integer IDs skip the unindexed label scan: display IDs always
        # start with a letter (add/rename_id), so no label can equal str(int).
        # `type(...) is int` keeps bools on the invalid-ID path below.
        if type(job_id) is int:
            row = con.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobsError(f"No such job: {job_id}")
            return _job_defaults(json.loads(row[0]))
        # Custom display labels resolve to the same immutable job/attempt record.
        row = con.execute("SELECT data FROM jobs WHERE json_extract(data, '$.display_id')=?",
                          (str(job_id),)).fetchone()
        if row is not None:
            return _job_defaults(json.loads(row[0]))
        try:
            number = int(str(job_id).removeprefix("J").split(".")[0])
        except ValueError as exc:
            raise JobsError(f"Invalid job ID: {job_id}") from exc
        row = con.execute("SELECT data FROM jobs WHERE id=?", (number,)).fetchone()
        if row is None:
            raise JobsError(f"No such job: {job_id}")
        job = _job_defaults(json.loads(row[0]))
        if "." in str(job_id) and str(job_id) != job["display_id"]:
            raise JobsError("Attempt identity differs")
        return job

    @staticmethod
    def save(con, job):
        stack = getattr(_MANIFEST_SAVES, 'stack', None)
        if stack and job.get('manifest'):
            stack[-1].add(job['id'])
        # Lifecycle callers may hold a dictionary across transactions. Human
        # annotations are edited separately and the current row is authoritative.
        row = con.execute("SELECT data FROM jobs WHERE id=?", (job['id'],)).fetchone()
        current = json.loads(row[0]) if row is not None else {}
        if 'id' in current:
            current = _job_defaults(current)
            job.update({key: current[key] for key in NOTE_FIELDS})
            # This immutable declaration is supplied only at add. Preserve it
            # when an older lifecycle caller omits the additive metadata field.
            if 'progress_sources' in job and ('progress_sources' not in current
                    or job['progress_sources'] != current['progress_sources']):
                raise JobsError('Progress sources are immutable; declare them only when adding a job')
            if 'progress_sources' in current:
                if (job.get('attempt_id') != current.get('attempt_id')
                        or job.get('engine') != current.get('engine')):
                    raise JobsError('Progress source attempt and engine identity are immutable')
                job['progress_sources'] = current['progress_sources']
            if 'molecular_submission' in job and ('molecular_submission' not in current
                    or job['molecular_submission'] != current['molecular_submission']):
                raise JobsError('Molecular submission metadata is immutable; register a new attempt')
            if 'molecular_submission' in current:
                if (job.get('attempt_id') != current.get('attempt_id')
                        or job.get('engine') != current.get('engine')):
                    raise JobsError('Molecular submission attempt identity is immutable')
                job['molecular_submission'] = current['molecular_submission']
            if 'node_submission' in job and ('node_submission' not in current
                    or job['node_submission'] != current['node_submission']):
                raise JobsError('Node submission metadata is immutable; register a new attempt')
            if 'node_submission' in current:
                if (job.get('attempt_id') != current.get('attempt_id')
                        or job.get('engine') != current.get('engine')):
                    raise JobsError('Node submission attempt and engine identity are immutable')
                job['node_submission'] = current['node_submission']
        elif 'progress_sources' in job:
            from .source_declarations import recorded_sources
            recorded_sources(job)
        if Store.control(con)['schema'] == 4:
            changed = Store._job_control_state(current) != Store._job_control_state(job)
            job['node_control_revision'] = Store.node_revision(current) + int(changed)
            if changed:
                Store.bump_control_revision(con)
        con.execute("UPDATE jobs SET data=? WHERE id=?", (json.dumps(job), job["id"]))

    @staticmethod
    def event(con, job_id, message):
        con.execute("INSERT INTO events(time,job_id,message) VALUES (?,?,?)", (time.time(), job_id, message))

    @classmethod
    def normalize(cls, con):
        for index, job in enumerate(sorted((j for j in cls.rows(con) if j["status"] in PENDING), key=lambda j: j["order"]), 1):
            job["order"] = index
            cls.save(con, job)

    def add(self, *, argv, cwd, name, engine="Command", cpus=None, memory_gib=None,
            mpi_ranks=None, threads_per_rank=None, env=None, hold=False,
            on_failure="pause", layout=None, role="primary", allow_auxiliary=False,
            independent=False, resource_contract=None, write_scope=None, note='', suspension_backend=None,
            progress_sources=(), remote_request=None, node_submission=None, molecular_submission=None,
            manifest=None, admission=None, walltime_seconds=None, nodes=None, attempts_root=None):
        """Register one job; `admission` is called inside the write transaction before insertion.

        A node registration passes a re-read of its runtime pin: the runtime switch
        replaces that pin under the same queue write gate, so the check cannot go stale.

        A scheduler-owned queue (#81) takes only its own node's submissions, each with a
        `walltime_seconds` and an `attempts_root` on the shared storage, and optionally its number of
        `nodes`. No other queue takes any of them.
        """
        scheduled = self.scheduler is not None
        if scheduled and (node_submission is None or walltime_seconds is None or attempts_root is None
                          or molecular_submission is not None or suspension_backend is not None):
            raise JobsError('A PBS node queue takes only typed submissions through its endpoint, each with a walltime')
        if not scheduled and any(value is not None for value in (walltime_seconds, nodes, attempts_root)):
            raise JobsError('A walltime, several nodes and an attempt directory apply only to a PBS node queue')
        if remote_request is not None or node_submission is not None:
            node_submission = self._prepare_node_request(remote_request, node_submission)
            previous = self.request_lookup(remote_request['request_id'])
            if previous is not None:
                return self._same_request(previous, remote_request)
            hold = True
        if molecular_submission is not None:
            from .molecular import validate_binding
            molecular_submission = validate_binding(molecular_submission)
            hold = True
        from .source_declarations import declaration_record, validate_sources
        progress_sources = validate_sources(engine, progress_sources, require_complete=bool(progress_sources))
        note = validate_note(note)
        if suspension_backend is not None:
            from .suspension import BACKENDS
            if suspension_backend not in BACKENDS:
                raise JobsError('Unsupported suspension backend')
        argv = normalized_argv(argv)
        directory = Path(cwd).expanduser().resolve()
        if not directory.is_dir():
            raise JobsError(f"Working directory does not exist: {directory}")
        from .manifests import enclosing_project
        if manifest is None and enclosing_project(directory) is not None:
            raise JobsError("This directory is inside a manifest-enabled project's jobs/ tree; "
                            "use cmw jobs add --manifest-project")
        if not str(name).strip() or not str(engine).strip():
            raise JobsError("Name and engine are required")
        if on_failure not in {"pause", "continue"}:
            raise JobsError("on_failure must be pause or continue")
        environment = dict(env or {})
        for key, value in environment.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(value, str) or "\0" in value:
                raise JobsError("Environment overrides require NAME=VALUE without NUL bytes")
        if 'CMW_SUSPENSION_CONTEXT' in environment:
            raise JobsError('Suspension context is reserved for the execution worker')
        if suspension_backend:
            environment['CMW_JOBS_OWN_SESSION'] = '1'
        reference = None
        if layout:
            location = Path(layout).expanduser().resolve(strict=True)
            recorded = resolve_recorded_layout(json.loads(location.read_text()), metadata_path=location)
            if recorded.working_directory != directory:
                raise JobsError("Recorded layout working directory differs from --cwd")
            reference = {"path": str(location), "target_id": recorded.target_identifier,
                         "attempt_id": recorded.attempt_identifier}
        resources = {"cpus": _positive(cpus, "CPUs", True), "memory_gib": _positive(memory_gib, "Memory"),
                     "mpi_ranks": _positive(mpi_ranks, "MPI ranks", True),
                     "threads_per_rank": _positive(threads_per_rank, "Threads/rank", True)}
        if scheduled:
            resources["walltime_seconds"] = _positive(walltime_seconds, "Walltime", True)
            if nodes is not None:  # Absent means one, so earlier records keep their form.
                resources["nodes"] = _positive(nodes, "Nodes", True)
        scheduling = _scheduling(dict(role=role, allow_auxiliary=allow_auxiliary,
            independent=independent, resource_contract=resource_contract,
            write_scope=str(directory) if write_scope is None else write_scope), resources, directory)
        with self.transaction() as con:
            if remote_request is not None:
                identity = self._queue_identity(con, self.control(con)['schema'])
                if identity is None or any(node_submission[key] != identity[key] for key in ('node_id', 'queue_id')):
                    raise JobsError('Node submission queue identity changed before registration')
                previous = self._request_record(con, remote_request['request_id'])
                if previous is not None:
                    return self._same_request(previous, remote_request)
            successor = (node_submission or {}).get('successor')
            if successor:
                for existing in self.rows(con):
                    prior = existing.get('node_submission', {}).get('successor', {})
                    if prior.get('record_path') == successor.get('record_path'):
                        raise JobsError('Successor materialization already registered; reuse its original request ID')
            if molecular_submission is not None:
                for existing in self.rows(con):
                    prior = existing.get('molecular_submission', {})
                    if prior.get('request_id') == molecular_submission['request_id']:
                        if prior['digest'] != molecular_submission['digest']:
                            raise JobsError('Request ID already belongs to a different molecular submission')
                        return existing
            if admission is not None:
                admission()
            if suspension_backend:
                from .suspension import enroll_state
                enroll_state(self, con)
            number = con.execute("INSERT INTO jobs(data) VALUES ('{}')").lastrowid
            pending = [j for j in self.rows(con) if j.get("status") in PENDING]
            job = {"id": number, "display_id": f"J{number}.1", "attempt_id": uuid4().hex,
                   "name": str(name), "engine": str(engine), "argv": argv, "cwd": str(directory),
                   "note": note, "note_revision": 0, "note_updated_at": None,
                   "env": environment, "resources": resources, "layout": reference,
                   "status": "Hold" if hold else "Queue", "order": len(pending) + 1,
                   "on_failure": on_failure, "enqueued_at": time.time(), "started_at": None,
                   "finished_at": None, "exit_code": None, "signal": None, "reason": "",
                   "worker": None, "group": None, "claim": None, "claimed_at": None,
                   "cancel_requested": False, "scheduling": scheduling, "sharing_anchor": None}
            if node_submission is not None:
                job['node_submission'] = node_submission
            if manifest is not None:
                job['manifest'] = dict(manifest)
            if molecular_submission is not None:
                job['molecular_submission'] = molecular_submission
                from .molecular import launch_blocker
                blocker = launch_blocker(job)
                if blocker:
                    raise JobsError(blocker)
            from .input_sources import prepare_vasp_input
            vasp_input = prepare_vasp_input(job)
            if progress_sources or vasp_input is not None:
                job['progress_sources'] = declaration_record(engine, job['attempt_id'], progress_sources,
                                                             vasp_input=vasp_input)
                if molecular_submission is not None:
                    job['progress_sources']['origin'] = 'automatic-engine-plan'
                    job['progress_sources']['qualification'] = 'reviewed engine plan; scientific acceptance remains separate'
                    from .source_declarations import recorded_sources
                    recorded_sources(job)
            if suspension_backend:
                from .suspension import initial_state
                job['suspension'] = initial_state(suspension_backend)
            logs = self.root / "attempts" / job["attempt_id"]
            if scheduled:
                # Compute nodes never open the queue root (S08): each attempt has its own directory
                # on the storage, and each release its own `pbs-<n>` inside it. Release creates both.
                job["attempt_directory"] = str(Path(attempts_root) / job["attempt_id"])
                logs = Path(job["attempt_directory"]) / "pbs-1"
            job["logs"] = {stream: str(logs / f"{stream}.log") for stream in ("stdout", "stderr")}
            self.save(con, job)
            self.event(con, number, f"Enqueued at order {job['order']}")
            if remote_request is not None:
                self.record_request(con, remote_request['request_id'], 'submit', remote_request['digest'], job)
        return job

    def annotate(self, job_id, note, *, expected_revision=None, expected_attempt_id=None):
        """Replace only annotation metadata, optionally checking an editor token."""
        note = validate_note(note)
        if str(job_id).startswith('E'):
            raise JobsError('External observations are read-only and cannot have notes')
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise JobsError('Expected note revision must be a nonnegative integer')
        if not self.path.is_file():
            raise JobsError(f'No such job: {job_id}')
        with self.transaction(create=False) as con:
            job = self.get(con, job_id)
            if expected_attempt_id is not None and job['attempt_id'] != expected_attempt_id:
                raise JobsError('Attempt identity differs; close the editor and select the job again')
            if expected_revision is not None and job['note_revision'] != expected_revision:
                raise JobsError('Note changed since editing began; reload the current note before saving')
            if job['note'] == note:
                return job
            job.update(note=note, note_revision=job['note_revision'] + 1, note_updated_at=time.time())
            # This transaction reread the current row; save() deliberately keeps
            # its annotation fields unchanged for every other kind of writer.
            con.execute('UPDATE jobs SET data=? WHERE id=?', (json.dumps(job), job['id']))
            self.event(con, job['id'], 'Note updated' if note else 'Note cleared')
        return job

    def rename_id(self, job_id, display_id):
        with self.transaction() as con:
            job = self.get(con, job_id)
            if job['status'] not in PENDING or job.get('started_at') is not None:
                raise JobsError('Only an unstarted pending job may be renamed')
            if self.control(con)['dispatch']:
                raise JobsError('Pause dispatch before renaming a job ID')
            suffix = job['display_id'][1:]
            if not re.fullmatch(r'[A-DF-Z]' + re.escape(suffix), str(display_id)):
                raise JobsError('Use one uppercase prefix other than E; keep the job and attempt numbers')
            previous = job['display_id']
            job['display_id'] = display_id
            self.save(con, job)
            self.event(con, job['id'], f'Job ID renamed: {previous} -> {display_id}')
        return job

    def configure_sharing(self, mode, *, cpu_budget=None, memory_gib=None,
                          cpu_reserve=None, min_available_gib=None):
        if not isinstance(mode, str) or mode not in {'sequential', 'bounded-sharing'}:
            raise JobsError('Scheduling mode must be sequential or bounded-sharing')
        updates = dict(cpu_budget=cpu_budget, memory_gib=memory_gib,
                       cpu_reserve=cpu_reserve, min_available_gib=min_available_gib)
        with self.transaction() as con:
            control = self.control(con)
            scheduler = dict(control['scheduler'])
            for key, value in updates.items():
                if value is not None:
                    scheduler[key] = (_positive(value, key, key == 'cpu_budget') if key in {'cpu_budget', 'memory_gib'}
                                      else _nonnegative(value, key))
            if mode == 'bounded-sharing' and any(scheduler[key] is None for key in updates):
                raise JobsError('First Bounded Sharing activation requires all four explicit resource policy values')
            if any(value is not None for value in updates.values()) or mode == 'bounded-sharing':
                import psutil
                try:
                    logical = psutil.cpu_count(logical=True)
                    physical_gib = psutil.virtual_memory().total / (1024 ** 3)
                except (psutil.Error, OSError) as exc:
                    raise JobsError('Physical host resources unavailable; cannot validate sharing policy') from exc
                if not logical or physical_gib <= 0:
                    raise JobsError('Physical host resources unavailable; cannot validate sharing policy')
                if (scheduler['cpu_budget'] is not None and scheduler['cpu_budget'] > logical or
                        scheduler['cpu_reserve'] is not None and scheduler['cpu_reserve'] >= logical):
                    raise JobsError('CPU policy exceeds observable logical CPU capacity')
                if (scheduler['memory_gib'] is not None and scheduler['memory_gib'] > physical_gib or
                        scheduler['min_available_gib'] is not None and scheduler['min_available_gib'] >= physical_gib):
                    raise JobsError('Memory policy exceeds observable physical RAM')
            scheduler['mode'] = mode
            control['scheduler'] = scheduler
            self.set_control(con, control)
            self.event(con, None, 'Scheduling policy configured: ' + mode)
        return scheduler

    def set_sharing(self, job_id, *, role=None, allow_auxiliary=None, independent=None,
                    resource_contract=None, write_scope=None):
        updates = {k: v for k, v in dict(role=role, allow_auxiliary=allow_auxiliary,
            independent=independent, resource_contract=resource_contract, write_scope=write_scope).items() if v is not None}
        with self.transaction() as con:
            job = self.get(con, job_id)
            if job['status'] not in PENDING:
                if (job['status'] not in ACTIVE or job['scheduling']['role'] != 'primary' or
                        set(updates) != {'allow_auxiliary'}):
                    raise JobsError('Only allow_auxiliary metadata may change on an active primary; other sharing edits require a pending job')
            job['scheduling'] = _scheduling({**job['scheduling'], **updates}, job['resources'], job['cwd'])
            self.save(con, job)
            self.event(con, job['id'], 'Sharing declaration updated')
        return job

    def set_external_reservation(self, reservation):
        if reservation is not None:
            keys = {'observation_id', 'fingerprint', 'cpu_budget', 'memory_gib', 'write_scope',
                    'created_at', 'source', 'allow_auxiliary'}
            if not isinstance(reservation, dict) or set(reservation) != keys:
                raise JobsError('External reservation has an invalid shape')
            if (not isinstance(reservation['observation_id'], str) or not re.fullmatch(r'E[0-9a-f]+', reservation['observation_id']) or
                    not isinstance(reservation['fingerprint'], str) or not re.fullmatch(r'[0-9a-f]{64}', reservation['fingerprint']) or
                    reservation['source'] != 'user supplied' or reservation['allow_auxiliary'] is not True):
                raise JobsError('External reservation identity/source is invalid')
            reservation = dict(reservation)
            if reservation['cpu_budget'] is None or reservation['memory_gib'] is None:
                raise JobsError('External reservation requires explicit CPU and memory budgets')
            reservation['cpu_budget'] = _positive(reservation['cpu_budget'], 'External CPUs', True)
            reservation['memory_gib'] = _positive(reservation['memory_gib'], 'External memory')
            _nonnegative(reservation['created_at'], 'Reservation timestamp')
            scope = reservation['write_scope']
            if (not isinstance(scope, str) or '\0' in scope or not Path(scope).is_absolute() or
                    not Path(scope).is_dir() or str(Path(scope).resolve()) != scope):
                raise JobsError('External reservation requires a resolved existing write directory')
        with self.transaction() as con:
            control = self.control(con)
            control['scheduler']['external_reservation'] = reservation
            self.set_control(con, control)
            self.event(con, None, 'External reservation revoked' if reservation is None else 'External reservation declared')
        return control['scheduler']

    def dispatch(self, enabled):
        with self.transaction() as con:
            self._dispatch(con, enabled)

    def _dispatch(self, con, enabled):
        self._local_only()
        control = self.control(con)
        if enabled and any(j.get("ownership_holds") or j["status"] in {"Unknown", "Cancelling"} for j in self.rows(con)):
            raise JobsError("Needs attention or cancellation is unresolved; dispatch remains paused")
        control.update(dispatch=bool(enabled), reason="" if enabled else "User pause")
        self.set_control(con, control)
        self.event(con, None, "Dispatch resumed" if enabled else "Dispatch paused")

    def change(self, job_id, action, *, position=None, confirm=False, expected=None,
               expected_attempt_id=None):
        with self.transaction() as con:
            return self._change(con, job_id, action, position=position, confirm=confirm,
                                expected=expected, expected_attempt_id=expected_attempt_id)

    def _change(self, con, job_id, action, *, position=None, confirm=False, expected=None,
                expected_attempt_id=None):
        self._local_only()
        # Captured UI/node targets use internal IDs, never mutable display aliases.
        if expected_attempt_id is not None and type(job_id) is int:
            row = con.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobsError(f"No such job: {job_id}")
            job = _job_defaults(json.loads(row[0]))
        else:
            job = self.get(con, job_id)
        if expected_attempt_id is not None and job["attempt_id"] != expected_attempt_id:
            raise JobsError("Attempt changed since selection; refresh and try again")
        if expected is not None and job["status"] != expected:
            raise JobsError("Job changed since selection; refresh and try again")
        status = job["status"]
        if 'completion' in job.get('ownership_holds', {}):
            raise JobsError('Completion pending; the original worker is recording completion evidence; controls unavailable')
        if action in {"hold", "release", "move"} and status not in PENDING:
            raise JobsError("Only pending jobs can be held, released or reordered")
        if action == "hold":
            job["status"] = "Hold"
        elif action == "release":
            job["status"] = "Queue"
        elif action == "move":
            pending = sorted((j for j in self.rows(con) if j["status"] in PENDING), key=lambda j: j["order"])
            if position is None or not 1 <= position <= len(pending):
                raise JobsError(f"Order must be between 1 and {len(pending)}")
            pending = [j for j in pending if j["id"] != job["id"]]
            pending.insert(position - 1, job)
            for index, item in enumerate(pending, 1):
                item["order"] = index
                self.save(con, item)
            job["order"] = position
        elif action == "cancel":
            if status in PENDING:
                job.update(status="Cancelled", finished_at=time.time(), order=None, reason="Cancelled before execution")
            elif status in {"Starting", "Run"}:
                if not confirm:
                    raise JobsError("Running cancellation requires --yes; it terminates the managed process group")
                job.update(status="Cancelling", cancel_requested=True, reason="Waiting for confirmed termination")
                control = self.control(con)
                control.update(dispatch=False, reason="Cancellation requested; resume manually after termination")
                self.set_control(con, control)
            else:
                raise JobsError(f"Cannot cancel {status}; no unverified process will be signalled")
        else:
            raise JobsError(f"Unknown operation: {action}")
        self.save(con, job)
        self.normalize(con)
        self.event(con, job["id"], f"{action.capitalize()} requested")
        return job

    def snapshot(self, *, now=None):
        now = time.time() if now is None else now
        queue_identity = None
        empty = {"schema": 2, "scheduler": scheduler_defaults(), "dispatch": False, "stop": False, "owner": None, "heartbeat": None, "reason": "No queue; use cmw jobs add, then start"}
        if not self.path.exists():
            control, jobs, events = empty, [], []
        else:
            # Read-only snapshots never create a database or acquire dispatch ownership.
            try:
                con = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=10)
            except sqlite3.Error as exc:
                raise JobsError(f"Queue database unavailable: {exc}") from exc
            try:
                con.execute("BEGIN")
                tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not tables:
                    # A rejected first mutation can roll back CREATE TABLE while
                    # leaving the new empty SQLite file. No existing data is reset.
                    control, jobs, events = empty, [], []
                else:
                    control, jobs = self.control(con), self.rows(con)
                    if control['schema'] == 4:
                        queue_identity = self._queue_identity(con, control['schema'])
                    from .guard_history import GUARD_ROWS
                    # Keep recent queue and job history visible during a flood of guard observations.
                    recent = (f"SELECT * FROM (SELECT * FROM events WHERE {GUARD_ROWS} ORDER BY id DESC LIMIT 30) "
                              f"UNION ALL SELECT * FROM (SELECT * FROM events WHERE NOT ({GUARD_ROWS}) "
                              "ORDER BY id DESC LIMIT 30) ORDER BY id")
                    events = [dict(zip(("id", "time", "job_id", "message"), row)) for row in con.execute(recent)]
            except sqlite3.Error as exc:
                raise JobsError(f"Queue database unavailable: {exc}") from exc
            finally:
                con.close()
        from .ownership import owner_alive, lock_held
        online = bool(control["owner"] and owner_alive(control["owner"]) and lock_held(self.root / "controller.lock"))
        age = age_seconds(control.get("heartbeat_clock"), clock_stamp()) if control.get("heartbeat_clock") else None
        stale = bool(online and (age is None or age > 5))
        current = [j for j in jobs if j["status"] in ACTIVE]
        pending = sorted((j for j in jobs if j["status"] in PENDING), key=lambda j: j["order"])
        for job in jobs:
            job["elapsed"] = (None if job["started_at"] is None or (
                job["status"] in TERMINAL and job["finished_at"] is None)
                else max(0, (job["finished_at"] if job["finished_at"] is not None else now) - job["started_at"]))
            if job["status"] in PENDING:
                if job["status"] == "Hold":
                    job["reason"] = "User hold"
                elif current:
                    job["reason"] = "Active: " + ", ".join(f"{j['display_id']} ({j['status']})" for j in current)
                elif not online:
                    job["reason"] = "Controller offline; use start"
                elif stale:
                    job["reason"] = "Controller stale; needs attention"
                elif not control["dispatch"]:
                    job["reason"] = control["reason"] or "Dispatch paused"
                elif job["id"] != pending[0]["id"]:
                    job["reason"] = f"Queue order; behind {pending[0]['display_id']}"
                elif not job["reason"]:
                    job["reason"] = "Next in queue"
            if job.get("suspension"):
                from .suspension import project_timing
                project_timing(job)
            job["check"] = None
        return {"schema": control["schema"], **({"queue_identity": queue_identity} if queue_identity else {}),
                "state_directory": str(self.root), "controller_log": str(self.root / "controller.log"),
                "controller": {**control, "online": online, "stale": stale, "age_seconds": age},
                "mode": "Bounded Sharing" if control["scheduler"]["mode"] == "bounded-sharing" else "Sequential",
                "scheduler": control["scheduler"], "observed_at": now, "jobs": jobs, "events": events}
