"""Identity-preserving switch of an enrolled node to the runtime running this command.

Node, host, queue and storage identities are kept. Only the runtime pin, its
original observation and the profiles derived from it change. The switch
previews by default; ``apply`` archives the previous ``node.json`` and replaces
it while every queue is held against writers and has nothing left to strand.
A PBS node that only observes (schema 3) has no profiles or queue database, so
only its runtime changes; a submitting one (schema 4) re-pins its typed
profiles and holds its PBS-owned queue like any other (#81).
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import sys

from cmw.core.fsio import atomic_write_bytes
from cmw.core.locks import acquire_lock, release_lock
from cmw.core.provenance import canonical_json_bytes

from .identity import (MAX_CONFIG_BYTES, _decode, _object, _pbs_profile, _private_root, _profile,
                       _validate_config, _validate_runtime, check_node, load_node, runtime_observed)
from .protocol import NodeError
from .runner_profiles import profile_version


LOCK_NAME = 'node.lock'
HISTORY = 'history'
_SPEC_FIELDS = {'expected_runtime', 'profiles'}
_SUMMARY = ('fingerprint', 'version', 'package_origin', 'executable')


def archive_previous(root, prefix, data):
    """Keep the replaced bytes in an owner-only ``history`` directory; never overwrite."""
    history = Path(root) / HISTORY
    history.mkdir(mode=0o700, exist_ok=True)
    info = history.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise NodeError('UNSAFE_CONFIGURATION', f'Private owned history directory required: {history}')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    path = history / f'{prefix}-{stamp}.json'
    atomic_write_bytes(path, data, exclusive=True, mode=0o600)
    return path


def _summary(runtime):
    return {key: runtime[key] for key in _SUMMARY}


def _profiles(current, specs, runtime, pin=_profile):
    if not isinstance(specs, dict) or set(specs) != set(current):
        raise NodeError('PROFILE_MISMATCH', 'Profiles must name exactly the enrolled aliases; '
                        'adding or removing a profile is a separate change')
    profiles = {}
    for alias, spec in specs.items():
        if not isinstance(spec, dict) or spec.get('engine') != current[alias]['engine']:
            raise NodeError('PROFILE_MISMATCH', f'{alias}: a runtime switch cannot change the profile engine')
        if profile_version(current[alias]) == 2 and profile_version(spec) != 2:
            raise NodeError('PROFILE_MISMATCH', f'{alias}: an interpreter-pinned profile must stay pinned')
        profiles[alias] = pin(spec, runtime)
    return profiles


def _profile_changes(current, profiles):
    changes = {}
    for alias, new in profiles.items():
        old = current[alias]
        changes[alias] = {
            'changed': sorted(key for key in set(old) | set(new) if old.get(key) != new.get(key)),
            'runner_interpreter': {'from': (old.get('runner_interpreter') or {}).get('path'),
                                   'to': (new.get('runner_interpreter') or {}).get('path')}}
    return changes


def _queue_state(store, con):
    """Count jobs and name what a runtime change would strand on this queue."""
    from cmw.jobs.ownership import lock_held
    from cmw.jobs.ownership_hold import blocks_replacement
    from cmw.jobs.store import ACTIVE, PENDING, TERMINAL
    jobs = store.rows(con)
    label = lambda job: str(job.get('display_id') or job['id'])
    counts = {name: sum(job['status'] in group for job in jobs)
              for name, group in (('terminal', TERMINAL), ('pending', PENDING), ('active', ACTIVE))}
    blockers = []
    open_jobs = [label(job) for job in jobs if job['status'] not in TERMINAL]
    if open_jobs:
        blockers.append('non-terminal jobs ' + ', '.join(open_jobs[:8]) + ('…' if len(open_jobs) > 8 else '')
                        + ': finish, cancel or retire them first')
    held = [label(job) for job in jobs if job.get('ownership_holds')]
    if held:
        blockers.append('ownership holds on ' + ', '.join(held[:8]))
    if lock_held(store.root / 'controller.lock'):
        blockers.append('the controller is running: stop it first')
    elif blocks_replacement(store.control(con).get('owner')):
        blockers.append('the recorded controller owner is not confirmed gone')
    return counts, blockers


def _queues(config, store_type, *, gate, stack):
    states, blockers = {}, []
    for alias, queue in config['queues'].items():
        if 'state' not in queue:
            # An observing PBS node has no queue database and nothing to strand.
            states[alias] = {'queue_id': queue['queue_id'], 'jobs': None}
            continue
        store = store_type(queue['state'], **({'scheduler': 'pbs'} if config.get('kind') == 'pbs' else {}))
        con = stack.enter_context(store.delivery_gate() if gate else store.read_transaction())
        counts, problems = _queue_state(store, con)
        states[alias] = {'queue_id': queue['queue_id'], 'jobs': counts}
        blockers += [f'{alias}: {problem}' for problem in problems]
    return states, blockers


def switch_runtime(config_root, spec, *, apply=False, host_provider=None, runtime_provider=None,
                   storage_provider=None, store_factory=None):
    """Preview, or with ``apply`` perform, the switch to the runtime running this process."""
    root = _private_root(config_root)
    if not apply:
        return _switch(root, spec, apply=False, host_provider=host_provider, runtime_provider=runtime_provider,
                       storage_provider=storage_provider, store_factory=store_factory)
    lock = root / LOCK_NAME
    try:
        owner = acquire_lock(lock, job_id='nodes.switch-runtime')
    except RuntimeError as exc:
        raise NodeError('NODE_BUSY', f'Another node configuration change holds {LOCK_NAME}: {exc}') from exc
    try:
        return _switch(root, spec, apply=True, host_provider=host_provider, runtime_provider=runtime_provider,
                       storage_provider=storage_provider, store_factory=store_factory)
    finally:
        release_lock(lock, token=owner.token)


def _switch(root, spec, *, apply, host_provider, runtime_provider, storage_provider, store_factory):
    from cmw.jobs.store import Store
    path = root / 'node.json'
    previous = path.read_bytes()
    current = load_node(root)
    if len(previous) > MAX_CONFIG_BYTES or _decode(previous) != current:
        raise NodeError('NODE_CHANGED', 'Node configuration changed while reading')
    pbs = current.get('kind') == 'pbs'
    observing = pbs and current['schema'] == 3
    _object(spec, _SPEC_FIELDS, {'expected_runtime'} if observing else _SPEC_FIELDS, 'runtime switch')
    if spec['expected_runtime'] != current['runtime']['fingerprint']:
        raise NodeError('RUNTIME_CHANGED', 'The enrolled runtime is not expected_runtime; re-read the node first')
    if runtime_provider is None:
        if not (sys.flags.isolated and sys.flags.dont_write_bytecode):
            raise NodeError('UNSAFE_RUNTIME', "Run the switch through the new snapshot's -I -B endpoint wrapper")
        # A PBS node keeps the observation bound it enrolled for its filesystem (#191).
        runtime, observed = runtime_observed(observation_seconds=current.get('runtime_observation_seconds'))
    else:
        runtime, observed = runtime_provider(), None
    _validate_runtime(runtime)
    if runtime == current['runtime']:
        raise NodeError('RUNTIME_UNCHANGED', 'This command runs the runtime the node already pins')
    try:
        profiles = _profiles(current.get('profiles', {}), spec.get('profiles', {}), runtime,
                             _pbs_profile if pbs else _profile)
    except (OSError, ValueError) as exc:
        if isinstance(exc, NodeError):
            raise
        raise NodeError('PROFILE_MISMATCH', str(exc)) from exc
    config = {key: value for key, value in current.items() if key != 'runtime_observation'}
    config['runtime'] = runtime
    if not observing:
        config['profiles'] = profiles
    if not pbs:
        config['schema'] = max(current['schema'], 2 if any(profile_version(p) == 2 for p in profiles.values()) else 1)
    if observed is not None:
        config['runtime_observation'] = observed
    _validate_config(config)
    # The full readiness check of the new pin, including a fresh verification of
    # the running runtime against the observation captured above.
    readiness = check_node(config, host_provider=host_provider, runtime_provider=runtime_provider,
                           storage_provider=storage_provider, store_factory=store_factory)
    store_type = Store if store_factory is None else store_factory
    result = {'node_id': current['node_id'], 'host_id': current['host_id'],
              'runtime': {'from': _summary(current['runtime']), 'to': _summary(runtime)},
              'profiles': _profile_changes(current.get('profiles', {}), profiles), 'archive': None}
    with ExitStack() as stack:
        # Applying holds every queue against writers until node.json is replaced.
        result['queues'], blockers = _queues(current, store_type, gate=apply, stack=stack)
        blockers = [*readiness['errors'], *blockers]
        result['blockers'] = blockers
        if not apply:
            result['status'] = 'BLOCKED' if blockers else 'READY'
            return result
        if blockers:
            raise NodeError('RUNTIME_SWITCH_REFUSED', '; '.join(blockers)[:4096])
        if path.read_bytes() != previous:
            raise NodeError('NODE_CHANGED', 'Node configuration changed during the switch')
        result['archive'] = str(archive_previous(root, 'node-' + current['runtime']['fingerprint'][:12], previous))
        content = canonical_json_bytes(config) + b'\n'
        if len(content) > MAX_CONFIG_BYTES:
            raise NodeError('INVALID_SPEC', 'Node configuration exceeds 1 MiB')
        atomic_write_bytes(path, content, mode=0o600)
    if load_node(root) != config:
        raise NodeError('NODE_CHANGED', 'Switched node configuration did not read back identically')
    result['status'] = 'SWITCHED'
    return result
