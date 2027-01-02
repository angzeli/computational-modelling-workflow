"""Staging, stop timer and closing record of the cluster VASP runner (#81 Phase 3).

``scripts/pbs/run-vasp.sh`` owns the environment, the launch and the signals, and
calls this module three times on the job's first compute node:

``stage``   checks everything that can be checked before a module is loaded,
            copies the four inputs, and WAVECAR and CHGCAR of the job this one
            continues, to a new run directory and opens its record.
``timer``   writes STOPCAR at the requested times before the walltime ends.
``finish``  closes the record and hashes the files a later job may start from.

INCAR is copied byte for byte. Nothing here opens a queue or judges a result.
The record is the Mac runner's ``RUN_METADATA.txt`` with a few more keys, whose
grammar ``result_runner`` owns.
"""
from __future__ import annotations

from collections import Counter
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import time

from cmw.core.fs_identity import STATFS, filesystem_id
from cmw.core.fsio import atomic_write_bytes, loads_strict
from cmw.jobs.guardian import STARTED_AT
from cmw.jobs.runner_assets import file_identity

from .inputs import INPUT_NAMES, parse_incar, parse_kpoints, restart_conflicts
from .result_runner import _CLUSTER_KEYS, _KEYS, CLUSTER_DIALECT, RESTART_FILES, _parse_record, validate_cluster_argv
from .results import BANNER, SUPPORTED_VERSIONS

SITE, PARENT = 'CMW_VASP_SITE', 'CMW_VASP_PARENT'
RECORD = 'RUN_METADATA.txt'
REFUSED = 65  # As the Mac runner reports refused inputs and an unexpected version.
# What a later job may start from, smallest first.
OUTPUTS = ('CONTCAR', 'CHGCAR', 'WAVECAR')
MAX_NODE_FILE, MAX_INPUT = 4 * 1024**2, 256 * 1024**2
# Hashing must not run into the walltime: a floor for the read rate, and time kept for the receipt.
HASH_BYTES_PER_SECOND, RESERVED_SECONDS = 100 * 1024**2, 60
_CHUNK = 8 * 1024**2
_MODULE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+/:-]{0,199}\Z')
_PLAIN_PATH = re.compile(r'(?:/[A-Za-z0-9._+-]+)+\Z')
_LAUNCHER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z')
_FOOTER = 'General timing and accounting informations for this job'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def site_settings(text):
    """The enrolled site values this job was registered with; every one is checked before use."""
    site = loads_strict(text.encode())
    _require(isinstance(site, dict) and set(site) == {'schema', 'version', 'module_init', 'modules', 'launcher', 'binaries'}
             and site['schema'] == 1, 'The site settings are malformed or of an unsupported version')
    _require(site['version'] in SUPPORTED_VERSIONS, 'The enrolled VASP version is unsupported')
    _require(isinstance(site['module_init'], str) and _PLAIN_PATH.match(site['module_init']), 'Unusable module init file')
    _require(isinstance(site['modules'], list) and site['modules']
             and all(isinstance(name, str) and _MODULE.match(name) for name in site['modules']), 'Unusable module names')
    _require(isinstance(site['launcher'], str) and _LAUNCHER.match(site['launcher']), 'Unusable MPI launcher name')
    _require(isinstance(site['binaries'], dict) and site['binaries'] and set(site['binaries']) <= {'std', 'gam'}
             and all(isinstance(item, dict) and set(item) == {'path', 'sha256', 'size_bytes'}
                     and isinstance(item['path'], str) and _PLAIN_PATH.match(item['path'])
                     for item in site['binaries'].values()), 'Unusable VASP binaries')
    return site


def parent_files(text, names):
    """The size and hash that the earlier job's own runner recorded for each file this one starts from."""
    if not names:
        return {}
    value = loads_strict(text.encode())
    _require(isinstance(value, dict) and set(value) == {'schema', 'files'} and value['schema'] == 1
             and isinstance(value['files'], dict) and set(value['files']) == set(names)
             and all(isinstance(item, dict) and set(item) == {'sha256', 'bytes'} and type(item['bytes']) is int
                     and isinstance(item['sha256'], str) for item in value['files'].values()),
             'The recorded hashes of the restart files are malformed or incomplete')
    return value['files']


def ranks_per_node(path, expected):
    """How many ranks PBS gave each node; host names stay out of the record."""
    with open(path, 'rb') as handle:
        payload = handle.read(MAX_NODE_FILE + 1)
    _require(len(payload) <= MAX_NODE_FILE, 'The PBS node file exceeds its bound')
    counts = Counter(payload.split())
    _require(sum(counts.values()) == expected,
             f'PBS allocated {sum(counts.values())} ranks, but this job was submitted with {expected}')
    return list(counts.values())


def _identity(path, limit=MAX_INPUT):
    """The four numbers of a ``staged_file`` line; the filesystem ID replaces st_dev, which differs between hosts."""
    info = os.lstat(path)
    _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit,
             f'{Path(path).name} must be a nonempty regular file of at most {limit} bytes')
    return filesystem_id(path), info.st_ino, info.st_size, info.st_mtime_ns


def _copy(source, destination, limit=MAX_INPUT):
    before, digest = _identity(source, limit), hashlib.sha256()
    with open(source, 'rb') as reader, open(destination, 'xb') as writer:
        while block := reader.read(_CHUNK):
            digest.update(block)
            writer.write(block)
    _require(_identity(source, limit) == before, f'{Path(source).name} changed while it was staged')
    return before, digest.hexdigest()


def _carry(source, output, name, recorded):
    """Copy one large file of the earlier job. Only an exact copy stays: it counts towards the user's quota."""
    try:
        identity, digest = _copy(source / name, output / name, recorded['bytes'])
        _require((identity[2], digest) == (recorded['bytes'], recorded['sha256']),
                 f'{name} is not the file that the earlier job recorded')
    except BaseException:
        (output / name).unlink(missing_ok=True)  # This attempt's own new folder, never the earlier job's.
        raise
    return identity, digest


def _note(output, *lines):
    """Append whole lines in one write, because the timer and the shell append to the same record."""
    text = ''.join(f'{key}: {str(value).replace(chr(10), "; ")}\n' for key, value in lines)
    with open(Path(output) / RECORD, 'ab', buffering=0) as handle:
        handle.write(text.encode())


def input_settings(checked, options):
    """INCAR and KPOINTS facts the launch depends on; the submission's own values must agree with them."""
    incar = parse_incar(checked['INCAR'].decode())
    _require(not [item for item in incar['findings'] if item['severity'] in ('error', 'unsupported')],
             'INCAR is outside the supported subset')
    settings = incar['settings']
    _require('NPAR' not in settings, 'NPAR is not supported; set NCORE instead')
    for tag, option in (('NCORE', '--ncore'), ('KPAR', '--kpar')):
        _require(settings.get(tag, 1) == options[option], f'{tag} in INCAR differs from the submission')
    if options['--binary'] == 'gam':
        kpoints = parse_kpoints(checked['KPOINTS'].decode())
        _require(_gamma_only(kpoints), 'The gam binary needs KPOINTS with only the Gamma point')
    relaxes = settings.get('NSW', 0) > 0
    _require(relaxes or not options['--abort-before'], 'A second stop applies only to a relaxation')
    if carried := RESTART_FILES[options['--restart']]:
        conflicts = restart_conflicts(settings, carried)
        _require(not conflicts, '; '.join(conflicts))
    return relaxes


def _gamma_only(kpoints):
    """One unshifted point. A Monkhorst-Pack mesh of one point is Gamma as well."""
    return (not [item for item in kpoints['findings'] if item['severity'] in ('error', 'unsupported')]
            and kpoints.get('mesh') == [1, 1, 1] and not any(kpoints['shift']))


def stage(argv, environment=os.environ):
    """Check, copy and record; returns what the shell launches from."""
    options, source, output = validate_cluster_argv(argv)
    site = site_settings(environment.get(SITE, ''))
    binary = site['binaries'].get(options['--binary'])
    _require(binary is not None, f'This profile has no {options["--binary"]} binary')
    try:
        began = float(environment[STARTED_AT])
    except (KeyError, ValueError) as exc:
        raise ValueError('The job start time is missing; only the job-side guardian starts this runner') from exc
    ends = began + options['--timeout']
    nodes = ranks_per_node(environment.get('PBS_NODEFILE', ''), options['--ranks'])
    checked = {name: (source / name).read_bytes() for name in ('INCAR', 'KPOINTS')}
    relaxes = input_settings(checked, options)
    carried = parent_files(environment.get(PARENT, ''), RESTART_FILES[options['--restart']])
    _require(file_identity(binary['path']) == binary, 'The VASP binary differs from the enrolled one')
    try:
        output.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ValueError('The run directory already exists; no earlier run is overwritten') from exc
    command = [site['launcher'], '-np', str(options['--ranks']), binary['path']]
    _note(output, ('state', 'STAGING'), ('child_status', 'NOT STARTED'), ('staging_start_utc', _utc(time.time())),
          ('runner_dialect', CLUSTER_DIALECT), ('source', source), ('output', output),
          ('variant', options['--binary']), ('requested_version', site['version']),
          ('binary', binary['path']), ('sha', binary['sha256']), ('command', shlex.join(command)),
          ('pbs_jobid', environment.get('PBS_JOBID', '')), ('job_started_utc', _utc(began)),
          ('ranks_per_node', ','.join(map(str, nodes))), ('threads', 1),
          ('hard_budget_seconds', options['--timeout']), ('hard_deadline_utc', _utc(ends)),
          ('stop_before_seconds', options['--stop-before']), ('abort_before_seconds', options['--abort-before']),
          ('managed_foreground', True), ('restart_requested', options['--restart']),
          *([('donor', options['--restart-from'])] if carried else ()),
          ('filesystem_identity', STATFS))
    for name in INPUT_NAMES:
        identity, digest = _copy(source / name, output / name)
        _require(name not in checked or digest == hashlib.sha256(checked[name]).hexdigest(),
                 f'{name} changed after it was checked')
        _note(output, ('staged_file', f'{name}; bytes={identity[2]}; source_stat={identity}; SHA256={digest}'))
        if name == 'INCAR':
            _note(output, ('original_incar_sha256', digest), ('effective_incar_sha256', digest))
    for name, recorded in carried.items():
        identity, digest = _carry(options['--restart-from'], output, name, recorded)
        _note(output, ('staged_file', f'{name}; bytes={identity[2]}; source_stat={identity}; SHA256={digest}'))
    _note(output, ('state', 'RUNNING'), ('launch_utc', _utc(time.time())))
    stop_at, abort_at = (f'{ends - options[key]:.3f}' if options[key] else 0 for key in ('--stop-before', '--abort-before'))
    return {'output': str(output), 'binary': binary['path'], 'launcher': site['launcher'], 'ranks': options['--ranks'],
            'stop_tag': 'LSTOP' if relaxes else 'LABORT', 'stop_at': stop_at, 'abort_at': abort_at,
            'module_init': site['module_init'], 'modules': ' '.join(site['modules'])}  # No name holds a space.


FOREIGN = 'kept a STOPCAR this runner did not write'


def _request(output, tag, own):
    """Write one stop request; returns ``(outcome, bytes written)``. Only this runner's own file is replaced."""
    path, payload = Path(output) / 'STOPCAR', f'{tag} = .TRUE.\n'.encode()
    if own is None:
        try:
            atomic_write_bytes(path, payload, exclusive=True)
            return 'written', payload
        except FileExistsError:
            return FOREIGN, None
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        return 'not made, the first request is gone', own  # VASP can remove STOPCAR as it ends.
    if current != own:
        return FOREIGN, None
    atomic_write_bytes(path, payload)
    return 'written', payload


def timer(output, tag, *moments):
    """Sleep until each moment (0: none) and request a stop; the second one is always LABORT."""
    own = None
    for index, moment in enumerate(map(float, moments)):
        if not moment:
            continue
        while (left := moment - time.time()) > 0:
            time.sleep(min(left, 60))  # Short steps, so that a corrected clock is noticed.
        name = 'LABORT' if index else tag
        try:
            outcome, own = _request(output, name, own)
        except OSError as exc:  # A full disk, for example; the second request is still worth a try.
            outcome = f'failed: {exc.strerror}'
        with suppress(OSError):
            _note(output, ('stop_request', f'{name}; at={_utc(time.time())}; {outcome}'))
        if outcome == FOREIGN:
            break


def _text(path):
    with open(path, 'rb') as handle:
        head = handle.read(4096)
        handle.seek(max(0, os.fstat(handle.fileno()).st_size - 16384))
        return head.decode('utf-8', 'replace'), handle.read().decode('utf-8', 'replace')


def _observed(output):
    """The version OUTCAR names and whether VASP reached its closing summary."""
    try:
        head, tail = _text(Path(output) / 'OUTCAR')
    except OSError:
        return None, False
    banner = next(filter(None, map(BANNER.match, head.splitlines())), None)
    return banner and banner[1], _FOOTER in tail


def _hash_outputs(output, deadline):
    """Hash what a later job may start from, unless that could run into the walltime."""
    present = [(name, info.st_size) for name in OUTPUTS
               if (path := Path(output) / name).is_file() and not path.is_symlink() and (info := path.stat()).st_size]
    left = lambda: deadline - RESERVED_SECONDS - time.time()
    needed = sum(size for _, size in present) / HASH_BYTES_PER_SECOND
    if needed > left():
        return f'skipped, too little time left before the walltime for {len(present)} files'
    for name, size in present:
        digest = hashlib.sha256()
        with open(Path(output) / name, 'rb') as handle:
            while block := handle.read(_CHUNK):
                digest.update(block)
                if left() < 0:
                    return f'stopped at {name}, too little time left before the walltime'
        _note(output, ('output_file', f'{name}; bytes={size}; SHA256={digest.hexdigest()}'))
    return 'complete'


def finish(output, code):
    """Close the record of a launcher that ended by itself; returns the job's exit code."""
    ended = time.time()
    values, _, _ = _parse_record((Path(output) / RECORD).read_text(), _KEYS | _CLUSTER_KEYS)
    launched = datetime.fromisoformat(values['launch_utc'][0]).timestamp()
    written = [line.split(';')[0] for line in values.get('stop_request', ()) if line.endswith('; written')]
    stop = written[-1] if written else 'not reached' if values['stop_before_seconds'] != ['0'] else 'disabled'
    version, footer = _observed(output)
    status = code
    if code == 0 and version != values['requested_version'][0]:
        status = REFUSED
        _note(output, ('failure', f'OUTCAR names VASP {version}, not the enrolled {values["requested_version"][0]}'))
    if 'failure' in values:  # The shell refused the environment, so VASP was never started.
        _note(output, ('status', code), ('reason', 'refused before launch'))
    else:
        _note(output, ('status', code), ('child_status', code), ('reason', 'child failure' if code else 'completed'))
    _note(output,
          ('start_utc', _utc(launched)), ('end_utc', _utc(ended)), ('elapsed_s', f'{ended - launched:.3f}'),
          ('advance_stop', stop), ('observed_version', version), ('normal_footer', footer))
    deadline = datetime.fromisoformat(values['hard_deadline_utc'][0]).timestamp()
    _note(output, ('output_hashing', _hash_outputs(output, deadline)), ('launcher_status', status), ('state', 'FINISHED'))
    return status


def main(arguments=None):
    step, *arguments = sys.argv[1:] if arguments is None else arguments
    try:
        if step == 'stage':
            print(json.dumps(stage(arguments)))
            return 0
        if step == 'timer':
            timer(*arguments)
            return 0
        return finish(arguments[0], int(arguments[1]))
    except (OSError, ValueError, KeyError) as exc:
        print(f'cmw-vasp {step}: {exc}', file=sys.stderr, flush=True)
        return REFUSED


if __name__ == '__main__':
    sys.exit(main())
