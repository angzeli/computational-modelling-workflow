"""The PBS job script and launch specification of one release (#81 S10, S11).

Both are fixed, versioned templates. Every value in them is a validated integer
or a path CMW derived from the enrollment; no text a user supplied reaches the
script. The payload's command, environment and paths travel in the JSON
specification, which only the job-side guardian reads.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sys

from cmw.core.fsio import atomic_write_bytes, sync_directory
from cmw.jobs import guardian

SCRIPT_VERSION = 3
SCRIPT, OUTPUT, ERRORS = 'job.sh', 'pbs.out', 'pbs.err'
# PBS job names are kept to 15 characters: `cmw-`, eight digits, `-` and two more.
MAX_SUBMISSIONS = 99
# As the enrollment requires of its storage root, so a directive needs no quoting.
_DIRECTIVE_PATH = re.compile(r'(?:/[A-Za-z0-9._+-]+)+\Z')


def job_name(attempt_id, number):
    """The name a submission is found by when its `qsub` reply is lost."""
    if not re.fullmatch(r'[a-f0-9]{32}', attempt_id) or type(number) is not int or not 1 <= number <= MAX_SUBMISSIONS:
        raise ValueError('A PBS job name needs an attempt ID and a submission number')
    return f'cmw-{attempt_id[:8]}-{number}'


def _count(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f'{name} must be a positive integer')
    return value


def _share(total, nodes, name):
    if _count(total, name) % nodes:
        raise ValueError(f'{name} must divide evenly over {nodes} nodes')
    return total // nodes


def select_text(resources, chunk=None):
    """One chunk per node with everything explicit, because the server fills missing values with its own (F05).

    The resources are the whole job's; each node gets an equal share of them. ``chunk`` holds
    the fixed values the enrolled profile adds to every chunk, such as a CPU type.
    """
    nodes = _count(resources.get('nodes', 1), 'Nodes')
    memory = resources['memory_gib'] * 1024 / nodes
    if not memory.is_integer() or memory < 1:
        raise ValueError('Memory must be a whole number of MiB' + (f' on each of {nodes} nodes' if nodes > 1 else ''))
    return (f"select={nodes}:ncpus={_share(resources['cpus'], nodes, 'CPUs')}"
            f":mpiprocs={_share(resources.get('mpi_ranks') or 1, nodes, 'MPI ranks')}"
            f":ompthreads={_count(resources.get('threads_per_rank') or 1, 'Threads per rank')}:mem={int(memory)}mb"
            + ''.join(f':{name}={value}' for name, value in sorted((chunk or {}).items())))


def place_text(resources):
    """Chunks may share a host unless PBS is told otherwise; one chunk needs no placement."""
    return 'place=scatter' if resources.get('nodes', 1) > 1 else None


def request_text(resources, chunk=None):
    """Everything a release will ask PBS for, as the previews show it."""
    place = place_text(resources)
    return (select_text(resources, chunk) + (f', {place}' if place else '')
            + f", walltime {walltime_text(resources['walltime_seconds'])}")


def walltime_text(seconds):
    seconds = _count(seconds, 'Walltime')
    return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'


def walltime_seconds(text):
    """Seconds in PBS's `[[HH:]MM:]SS` duration, or None when it is anything else."""
    if not isinstance(text, str) or not re.fullmatch(r'(?:[0-9]{1,6}:){0,2}[0-9]{1,9}', text):
        return None
    seconds = 0
    for part in text.split(':'):
        seconds = seconds * 60 + int(part)
    return seconds


def script_text(name, directory, resources, *, python, import_path, chunk=None):
    directory = str(directory)
    if _DIRECTIVE_PATH.fullmatch(directory) is None:
        raise ValueError('The attempt directory cannot be written into a PBS directive')
    if any('\n' in value or '\0' in value for value in (python, import_path)):
        raise ValueError('The runtime path cannot be written into a job script')
    place = place_text(resources)
    place = f'#PBS -l {place}\n' if place else ''
    # The directives name no queue: routing stays with the server and its defaults.
    return f"""#!/bin/bash
# CMW PBS job script, version {SCRIPT_VERSION} (#81 S10). Written by CMW; do not edit or submit by hand.
#PBS -N {name}
#PBS -S /bin/bash
#PBS -r n
#PBS -m n
#PBS -o {directory}/{OUTPUT}
#PBS -e {directory}/{ERRORS}
#PBS -l {select_text(resources, chunk)}
{place}#PBS -l walltime={walltime_text(resources['walltime_seconds'])}
cd {directory} || exit {guardian.REFUSED}
exec /usr/bin/env -u PYTHONHOME PYTHONPATH={shlex.quote(import_path)} \\
    {shlex.quote(python)} -B -P -m cmw.jobs.guardian {directory}/{guardian.SPEC}
"""


def specification(job, number, directory):
    directory = Path(directory)
    return {'schema': guardian.SCHEMA, 'attempt_id': job['attempt_id'], 'submission': number,
            'directory': str(directory), 'argv': list(job['argv']), 'cwd': job['cwd'], 'env': dict(job['env']),
            'stdout': str(directory / 'stdout.log'), 'stderr': str(directory / 'stderr.log')}


def _owned_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if path.resolve() != path or not path.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(f'{path.name} is not a private directory of this user')


def prepare(job, first, *, python=None, import_path=None, chunk=None):
    """Create the next free submission directory with its two files; returns ``(number, directory)``.

    A directory left by a release that never committed was never submitted, so
    its number is skipped rather than reused.
    """
    if import_path is None:
        from cmw.jobs.runtime import runtime_environment
        import_path = runtime_environment()['PYTHONPATH']
    attempt = Path(job['attempt_directory'])
    _owned_directory(attempt.parent)
    _owned_directory(attempt)
    for number in range(first, MAX_SUBMISSIONS + 1):
        directory = attempt / f'pbs-{number}'
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            continue
        break
    else:
        raise ValueError(f'This attempt has used all {MAX_SUBMISSIONS} submission numbers; register a new one')
    script = script_text(job_name(job['attempt_id'], number), directory, job['resources'],
                         python=python or sys.executable, import_path=import_path, chunk=chunk)
    spec = json.dumps(specification(job, number, directory), sort_keys=True, allow_nan=False).encode() + b'\n'
    atomic_write_bytes(directory / guardian.SPEC, spec, exclusive=True)
    atomic_write_bytes(directory / SCRIPT, script.encode(), exclusive=True)
    sync_directory(attempt)
    return number, directory


def discard(directory):
    """Remove a prepared directory whose release was refused before it committed."""
    for name in (SCRIPT, guardian.SPEC):
        (Path(directory) / name).unlink(missing_ok=True)
    Path(directory).rmdir()
