"""The cluster VASP profile of a PBS node (#81 S16): its site values, command and input checks.

``cmw.periodic.vasp.cluster_run`` runs on the compute node and owns the rules for
the site values and for what INCAR and KPOINTS must say. Enrollment, the frontend
and the endpoint apply those same rules earlier, so that a job the runner would
refuse is refused before it is uploaded, registered or released.
"""
from __future__ import annotations

import json
import os
import re
import sys

from .protocol import NodeError

RUNNER = 'pbs/run-vasp.sh'
_SITE_FIELDS = ('version', 'module_init', 'modules', 'launcher', 'binaries')
REQUIRED = frozenset(_SITE_FIELDS)
FIELDS = REQUIRED | {'max_nodes', 'chunk'}
PINNED_FIELDS = frozenset({'max_nodes', 'chunk', 'vasp'})
MAX_NODES, MAX_CPUS = 1024, 65536
# Fixed values a site needs in every chunk, such as a CPU type. CMW's own are never among them.
_CHUNK_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,31}\Z')
_CHUNK_VALUE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
_RESERVED = frozenset({'select', 'ncpus', 'mpiprocs', 'ompthreads', 'mem', 'nodes', 'place', 'walltime', 'host', 'vnode'})


def _refuse(message):
    raise NodeError('INVALID_SUBMISSION', message)


def _limits(record):
    """``(max_cpus, max_ranks, max_nodes)``; ranks default to the CPUs and nodes to one."""
    cpus = record['max_cpus']
    limits = cpus, record.get('max_ranks', cpus), record.get('max_nodes', 1)
    if any(type(value) is not int or value < 1 for value in limits):
        raise ValueError('VASP profile limits must be positive integers')
    if cpus > MAX_CPUS or limits[1] > cpus or limits[2] > min(limits[1], MAX_NODES):
        raise ValueError(f'VASP profile limits must satisfy nodes <= ranks <= CPUs <= {MAX_CPUS} and nodes <= {MAX_NODES}')
    return limits


def _chunk(value):
    if not isinstance(value, dict) or len(value) > 8 or any(
            not isinstance(name, str) or _CHUNK_NAME.match(name) is None or name.lower() in _RESERVED
            or not isinstance(text, str) or _CHUNK_VALUE.match(text) is None for name, text in value.items()):
        raise ValueError('chunk must name at most 8 fixed PBS chunk resources that CMW does not set itself')
    return dict(value)


def pin(spec):
    """The profile's own fields and the files to pin with it, from an enrollment specification."""
    cpus, ranks, nodes = _limits(spec)
    binaries = spec['binaries']
    if not isinstance(binaries, dict) or not binaries or any(not isinstance(path, str) for path in binaries.values()):
        raise ValueError('binaries must map std and/or gam to absolute paths')
    if not isinstance(spec['module_init'], str):
        raise ValueError('module_init must be the absolute path of the site file that defines `module`')
    if any(not os.access(path, os.X_OK) for path in binaries.values()):
        raise ValueError('A VASP binary is not executable')
    return ({'max_cpus': cpus, 'max_ranks': ranks, 'max_nodes': nodes, 'chunk': _chunk(spec.get('chunk', {})),
             'vasp': {name: spec[name] for name in _SITE_FIELDS}},
            [spec['module_init'], *binaries.values()])


def site(profile):
    """The runner's site document of a pinned profile, checked by the runner's own rule."""
    from cmw.periodic.vasp.cluster_run import site_settings
    settings, pinned = profile['vasp'], {item['path']: item for item in profile['dependencies']}
    if not isinstance(settings, dict) or set(settings) != REQUIRED or not isinstance(settings['binaries'], dict):
        raise ValueError('Malformed pinned VASP site values')
    paths = [settings['module_init'], *settings['binaries'].values()]
    if any(not isinstance(path, str) or path not in pinned for path in paths):
        raise ValueError('The module init file and every VASP binary must be pinned')
    binaries = {name: {'path': path, 'sha256': pinned[path]['sha256'], 'size_bytes': pinned[path]['bytes']}
                for name, path in settings['binaries'].items()}
    text = json.dumps({'schema': 1, **settings, 'binaries': binaries}, sort_keys=True)
    site_settings(text)
    return text


def check_profile(profile):
    """Validate the fields a pinned VASP profile adds to the common ones."""
    _limits(profile)
    _chunk(profile['chunk'])
    site(profile)


def environment(profile, parent=None):
    """What the runner reads from the job's environment, frozen when the job is registered."""
    from cmw.periodic.vasp.cluster_run import PARENT, SITE
    carried = {name: item for name, item in (parent or {}).get('files', {}).items() if name != 'CONTCAR'}
    return {SITE: site(profile), 'PYTHON_BIN': sys.executable,
            **({PARENT: json.dumps({'schema': 1, 'files': carried}, sort_keys=True)} if carried else {})}


def is_cluster_form(options):
    """Whether submission settings are meant for this profile; the Mac runner's have no ``binary``."""
    return isinstance(options, dict) and 'binary' in options


def command(runner, source, output, resources, options, *, parent_run=None):
    """The runner's explicit command. ``--timeout`` is the job's walltime, never a second value.

    ``parent_run`` is the folder that WAVECAR and CHGCAR are copied from, for a job that continues another.
    """
    from cmw.periodic.vasp.result_runner import validate_cluster_argv
    required = {'binary', 'ncore', 'kpar', 'stop_before'}
    if not isinstance(options, dict) or not required <= set(options) <= required | {'abort_before', 'restart'}:
        _refuse('VASP on a PBS node requires explicit binary, ncore, kpar and stop_before, and optionally abort_before; '
                'restart belongs to a job that continues another')
    numbers = {key: options.get(key, 0) for key in ('ncore', 'kpar', 'stop_before', 'abort_before')}
    if any(type(value) is not int for value in numbers.values()):
        _refuse('ncore, kpar, stop_before and abort_before must be integers')
    if resources.get('threads_per_rank', 1) != 1:
        _refuse('VASP on a PBS node runs one thread per rank')
    if 'walltime_seconds' not in resources:
        _refuse('A PBS node requires walltime_seconds; it has no default')
    argv = [str(runner), '--input', str(source), '--output', str(output), '--binary', options['binary'],
            '--ranks', str(resources.get('mpi_ranks', 1)), '--ncore', str(numbers['ncore']), '--kpar', str(numbers['kpar']),
            '--mpi-mode', 'pbs', '--restart', options.get('restart', 'none'), '--timeout', str(resources['walltime_seconds']),
            '--stop-before', str(numbers['stop_before']), '--abort-before', str(numbers['abort_before']),
            '--managed-foreground']
    if options.get('restart', 'none') != 'none':
        argv[-1:-1] = ['--restart-from', str(parent_run)]
    try:
        validate_cluster_argv(argv)
    except (ValueError, TypeError) as exc:
        _refuse(f'VASP settings: {exc}')
    return argv


def require_inputs(files, resources, options, *, structure=None):
    """Refuse input files that the runner, or D17-D20, would refuse for this request.

    ``structure`` is what the node said about the parent's last structure, when POSCAR stays there.
    """
    from cmw.periodic.vasp.cluster_run import input_settings
    from cmw.periodic.vasp.inputs import check_input_bytes
    from cmw.periodic.vasp.result_runner import RESTART_FILES, validate_cluster_argv
    from .vasp_plan import plan_vasp
    settings, _, _ = validate_cluster_argv(command('/run-vasp.sh', '/inputs', '/run', resources, options, parent_run='/parent'))
    carried = RESTART_FILES[settings['--restart']] if 'restart' in options else None
    checked = check_input_bytes(files, carried=carried, poscar=structure)
    problems = [f"{item['scope']}: {item['message']}" for item in checked['findings']
                if item['severity'] in ('error', 'unsupported')]
    if checked['status'] != 'valid':
        _refuse('VASP inputs were refused: ' + '; '.join(problems)[:2000])
    parsed = checked['inputs']
    plan_vasp(parsed['INCAR'], poscar_species=parsed['POSCAR']['species'],
              potcar_species=[item['element'] for item in parsed['POTCAR']['datasets']],
              mpi_ranks=settings['--ranks'], threads_per_rank=1,
              hardware={'physical_cores': resources['cpus'], 'core_tiers': [],
                        'recommended_max_parallelism': None}).require_submission()
    try:
        input_settings(files, settings)
    except ValueError as exc:
        _refuse(f'VASP inputs were refused: {exc}')
