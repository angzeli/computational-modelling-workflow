"""Portable specification -> verified destination-local held registration.

Transfer lineage is not execution provenance. The existing Store hook records
prepared POSCAR identity only after publication at its final local path.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat

from cmw.core.fs_identity import STATFS, pin
from cmw.core.provenance import stable_hash
from cmw.jobs.store import Store
from cmw.progress.models import SourceDescriptor
from .identity import load_node, check_node, check_pbs_submission
from .protocol import NodeError, identifier
from .storage import check_storage

_SPEC_FIELDS = {'schema', 'request_id', 'node_id', 'queue_id', 'storage', 'profile', 'engine',
                'name', 'resources', 'manifest', 'arguments', 'vasp', 'progress_sources',
                'intent', 'dependencies_complete', 'note', 'scientific', 'native', 'continue_from'}
_REQUIRED = _SPEC_FIELDS - {'arguments', 'vasp', 'progress_sources', 'note', 'scientific', 'native', 'continue_from'}


def _require(condition, message, code='INVALID_SUBMISSION'):
    if not condition:
        raise NodeError(code, message)


def _relative(value):
    _require(isinstance(value, str) and 0 < len(value) <= 1024 and '\0' not in value,
             'Path reference must be a bounded relative path')
    path = PurePosixPath(value)
    _require(not path.is_absolute() and str(path) == value and all(part not in {'.', '..'} for part in path.parts)
             and '\\' not in value, 'Path reference must be canonical and cannot escape its declared root')
    return value


def normalize_spec(value):
    from .transfer import normalize_manifest
    _require(isinstance(value, dict) and not set(value) - _SPEC_FIELDS and _REQUIRED <= set(value),
             'Unexpected or missing portable submission fields')
    _require(type(value['schema']) is int and value['schema'] == 1, 'Submission requires schema 1')
    for key in ('request_id', 'node_id', 'queue_id'):
        identifier(value[key], key)
    _require(value['intent'] == 'held', 'Remote submission only registers Hold; release and dispatch are separate explicit actions')
    _require(value['dependencies_complete'] is True,
             'Review and explicitly declare all supporting dependencies before submission')
    for key in ('storage', 'profile'):
        _require(isinstance(value[key], str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}', value[key]),
                 f'{key} must name an enrolled destination profile')
    _require(isinstance(value['engine'], str) and value['engine'] in {'Command', 'VASP', 'ORCA', 'Multiwfn', 'Probe'}, 'Submission engine must select a supported explicit route')
    _require(isinstance(value['name'], str) and 0 < len(value['name'].strip()) <= 256 and '\0' not in value['name'],
             'Name must be bounded literal text')
    resources = value['resources']
    _require(isinstance(resources, dict) and {'cpus', 'memory_gib'} <= set(resources)
             and not set(resources) - {'cpus', 'memory_gib', 'mpi_ranks', 'threads_per_rank', 'walltime_seconds', 'nodes'}, 'Explicit CPU and memory resources are required')
    for key, amount in resources.items():
        _require(type(amount) in (int, float) and math.isfinite(amount) and amount > 0,
                 f'{key} must be positive and finite')
        if key != 'memory_gib':
            _require(type(amount) is int, f'{key} must be an integer')
    resources = {'mpi_ranks': 1, 'threads_per_rank': 1, **resources}
    _require(resources['cpus'] >= resources['mpi_ranks'] * resources['threads_per_rank'],
             'CPU request understates the declared rank/thread demand')
    manifest = normalize_manifest(value['manifest'])
    _require(manifest['node_id'] == value['node_id'] and manifest['queue_id'] == value['queue_id'],
             'Bundle and submission target identities differ')
    arguments = value.get('arguments', [])
    _require(isinstance(arguments, list) and len(arguments) <= 128, 'Arguments must be a bounded literal list')
    for argument in arguments:
        if isinstance(argument, str):
            _require(len(argument) <= 8192 and '\0' not in argument and not argument.startswith('/'),
                     'Literal arguments cannot carry an undeclared absolute local path; use a typed dependency reference')
        else:
            _require(isinstance(argument, dict) and len(argument) == 1 and
                     next(iter(argument)) in {'bundle', 'run', 'dependency'}, 'Unsupported portable path reference')
            key, path = next(iter(argument.items()))
            if key == 'dependency':
                _require(type(path) is int and 0 <= path < 32, 'Dependency reference must index the pinned profile dependencies')
            else:
                _relative(path)
    sources = value.get('progress_sources', [])
    _require(isinstance(sources, list) and len(sources) <= 8, 'At most eight explicit progress-source roles are supported')
    for source in sources:
        _require(isinstance(source, dict) and {'role', 'path'} <= set(source)
                 and not set(source) - {'role', 'path', 'stage', 'optional'}, 'Malformed progress source')
        _require(isinstance(source['role'], str) and isinstance(source['path'], dict)
                 and len(source['path']) == 1 and next(iter(source['path'])) in {'bundle', 'run'},
                 'Progress source must use a destination-local bundle or run reference')
        _relative(next(iter(source['path'].values())))
        _require(type(source.get('optional', False)) is bool, 'Source optional flag must be boolean')
    if value['engine'] == 'Probe':
        _require(not arguments and not sources, 'The Probe route takes no arguments or progress sources')
    if value['engine'] in {'ORCA', 'Multiwfn'}:
        from .molecular import normalize_scientific
        _require(not arguments and not sources and 'vasp' not in value, 'Molecular routes derive arguments and exact source declarations from their reviewed engine plan')
        normalize_scientific(value['engine'], value.get('scientific'))
    elif 'scientific' in value:
        _require(False, 'Only molecular engine routes carry a scientific specification')
    if value['engine'] == 'VASP':
        _require(not arguments and isinstance(value.get('vasp'), dict), 'VASP uses the explicit managed runner settings')
        _require({item['path'] for item in manifest['files'] if item['path'].startswith('inputs/')} ==
                 {'inputs/INCAR', 'inputs/POSCAR', 'inputs/KPOINTS', 'inputs/POTCAR'},
                 'VASP requires exactly the existing four-file input bundle')
        from .continuation import normalize
        normalize(value.get('continue_from'), manifest, value['vasp'])
    else:
        _require('vasp' not in value, 'Command specification cannot carry VASP settings')
        _require('continue_from' not in value and not any(item['role'] == 'parent' for item in manifest['files']),
                 'Only a VASP job can continue from a finished one')
    if 'native' in value:
        from cmw.jobs.manifests import REMOTE_ENGINES, validate_native
        validate_native(value['native'])
        _require(value['engine'] in REMOTE_ENGINES, 'Native manifests support remote VASP and Command submissions')
    result = {**value, 'resources': resources, 'manifest': manifest, 'arguments': arguments,
              'progress_sources': sources, 'note': value.get('note', '')}
    from cmw.jobs.store import validate_note
    result['note'] = validate_note(result['note'])
    _require(len(json.dumps(result).encode()) <= 128 * 1024, 'Submission exceeds 128 KiB')
    return result


def submission_digest(spec):
    normalized = normalize_spec(spec)
    return stable_hash({key: value for key, value in normalized.items() if key != 'request_id'})


def _paths(config, spec):
    storage = config['storages'][spec['storage']]
    namespace = Path(storage['root']) / ('cmw-' + config['node_id'])
    bundle = namespace / 'prepared' / spec['request_id']
    if 'native' in spec:
        # The job directory is keyed by its permanent ID; inputs stay in the verified bundle.
        from cmw.jobs.manifests import target_layout
        work = target_layout(storage['root'], spec['native'])[1]
        return bundle, work, work / 'run'
    work = namespace / 'runs' / spec['request_id']
    return bundle, work, work / 'native'


def _resolve_argument(argument, bundle, work, profile, manifest):
    if isinstance(argument, str):
        return argument
    key, value = next(iter(argument.items()))
    if key == 'dependency':
        _require(value < len(profile['dependencies']), 'Required target-local dependency is not enrolled')
        return profile['dependencies'][value]['path']
    if key == 'bundle':
        _require(value in {item['path'] for item in manifest['files']}, 'Required supporting file is absent from the selected manifest')
        return str(bundle / value)
    return str(work / value)


def _argv(spec, profile, bundle, work, native, *, input_directory=None, parent_run=None):
    if spec['engine'] in {'Command', 'Probe'}:
        return [profile['runner'], *[_resolve_argument(item, bundle, work, profile, spec['manifest'])
                                     for item in spec['arguments']]]
    options = spec['vasp']
    if 'vasp' in profile:  # A PBS node's profile (#81 S16).
        from .pbs_vasp import command
        argv = command(profile['runner'], bundle / 'inputs', native, spec['resources'], options, parent_run=parent_run)
        _require(options['binary'] in profile['vasp']['binaries'], f"This profile has no {options['binary']} binary")
        return argv
    keys = {'ncore', 'kpar', 'mpi_mode', 'timeout', 'stop_before'}
    _require(set(options) == keys, 'VASP requires explicit ncore, kpar, mpi_mode, timeout and stop_before')
    _require(isinstance(options['mpi_mode'], str) and options['mpi_mode'] in {'synthetic', 'native'}, 'Unsupported VASP MPI mode')
    for key in ('ncore', 'kpar'):
        _require(type(options[key]) is int and options[key] > 0, f'{key} must be a positive integer')
    for key in ('timeout', 'stop_before'):
        _require(type(options[key]) in (int, float) and math.isfinite(options[key]), f'{key} must be finite')
    argv = [profile['runner'], '--input', str(bundle / 'inputs' if input_directory is None else input_directory), '--output', str(native),
            '--binary', 'std', '--ranks', str(spec['resources']['mpi_ranks']),
            '--ncore', str(options['ncore']), '--kpar', str(options['kpar']),
            '--mpi-mode', options['mpi_mode'], '--restart', 'none',
            '--timeout', str(options['timeout']), '--stop-before', str(options['stop_before']),
            '--managed-foreground']
    from cmw.periodic.vasp.result_runner import validate_runner_argv
    validate_runner_argv(argv)
    from cmw.periodic.vasp.runner_compatibility import check_runner
    interface = check_runner(profile['runner'], argv[1:], allow_planned_input=True)
    reason = ('; '.join(interface['missing_requirements'])
              or str(interface['interface_compatibility'].get('reason', 'unknown interface')))
    _require(interface['exit_code'] == 0, 'Target runner interface is unqualified: ' + reason)
    return argv


def _scheduled(config):
    """Whether PBS, not a CMW controller, runs this node's jobs (#81)."""
    return config.get('kind') == 'pbs'


def _working_identity(config, work):
    """How this node pins a working directory: by device, or by statfs ID on a PBS node (S09)."""
    if _scheduled(config):
        return {'identity': STATFS, 'pin': pin(work, STATFS)}
    info = work.stat()
    return {'device': info.st_dev, 'inode': info.st_ino}


def _require_walltime(config, spec):
    """S10: walltime is a typed resource of PBS nodes only, required there and without a default.

    `nodes` is theirs too, and optional: without it the job has one. PBS takes
    equal chunks of whole MiB, so a request that does not divide is refused here
    rather than rounded: a held job is exactly what release will ask for.
    """
    resources = spec['resources']
    if not _scheduled(config):
        for name in ('walltime_seconds', 'nodes'):
            _require(name not in resources, f'{name} applies only to a PBS node')
        return
    _require('walltime_seconds' in resources, 'A PBS node requires walltime_seconds; it has no default')
    limit = config['scheduler']['max_walltime_seconds']
    _require(resources['walltime_seconds'] <= limit,
             f'walltime_seconds exceeds the enrolled maximum of {limit}')
    from .pbs_job import select_text
    try:
        select_text(resources)
    except ValueError as exc:
        _require(False, str(exc))


def preview(config, queue, spec, *, parent_run=None):
    """The exact plan of one request. ``parent_run`` is the verified output folder of the job it continues from."""
    spec = normalize_spec(spec)
    _require(('continue_from' in spec) == (parent_run is not None), 'The job to continue from was not verified')
    _require(spec['node_id'] == config['node_id'] and spec['queue_id'] == queue['queue_id'], 'Submission targets a different enrolled node or queue')
    _require(spec['storage'] in config['storages'] and spec['profile'] in config['profiles'], 'Required destination storage/runtime profile is not enrolled')
    aliases = [alias for alias, record in config['queues'].items() if record['queue_id'] == queue['queue_id']]
    _require(len(aliases) == 1, 'Destination queue identity is ambiguous')
    _require_walltime(config, spec)
    if _scheduled(config):
        # The backend has just verified this request's host, runtime and queue.
        readiness = check_pbs_submission(config, spec['storage'], spec['profile'])
    else:
        readiness = check_node(config, operation='execution', queue_alias=aliases[0],
                               profile_aliases=[spec['profile']], storage_aliases=[spec['storage']])
    _require(readiness['ready'], 'Destination preflight failed: ' + '; '.join(readiness['errors']), 'NOT_READY')
    profile = config['profiles'][spec['profile']]
    _require(profile['engine'] == spec['engine'], 'Submission engine differs from target runtime profile')
    _require(spec['resources']['cpus'] <= profile['max_cpus'] and spec['resources']['mpi_ranks'] <= profile['max_ranks'],
             'Requested resources exceed the pinned profile limits')
    limit = profile.get('max_nodes', 1)
    _require(spec['resources'].get('nodes', 1) <= limit, f'Requested nodes exceed the pinned profile limit of {limit}')
    bundle, work, native = _paths(config, spec)
    molecular = spec['engine'] in {'ORCA', 'Multiwfn'}
    if molecular:
        from .molecular import check
        checked = check(config, queue, spec, bundle, work)
        argv = None
    else:
        checked = None
        argv = _argv(spec, profile, bundle, work, native, parent_run=parent_run)
    scheduler_request = {}
    if _scheduled(config):
        from .pbs_job import request_text
        from .scheduler_report import space_text
        from .storage import free_space
        scheduler_request.update(scheduler_request=request_text(spec['resources'], profile.get('chunk')),
                                 free_space=space_text(free_space(spec['storage'], config['storages'][spec['storage']])))
    return {'status': 'PREVIEW', 'intent': 'Hold', 'specification': spec, 'digest': submission_digest(spec),
            **scheduler_request,
            'argv': argv, 'cwd': str(work), 'input_bundle': str(bundle), 'native_output': str(native),
            'resources': spec['resources'], 'runtime_id': config['runtime']['fingerprint'],
            'qualification': profile['qualification'], 'preflight': checked,
            'execution': ('Not authorized by submission; release to PBS remains a separate explicit action'
                          if _scheduled(config) else
                          'Not authorized by submission; release and start/resume dispatch remain explicit'),
            'queue_order': ('PBS orders released jobs; a held job blocks no other job' if _scheduled(config) else
                            'A held queue head blocks later entries under the existing order contract')}


def register_held(backend, spec, request_id, job_manifest=None):
    from .transfer import lookup_transfer
    spec = normalize_spec(spec)
    _require(request_id == spec['request_id'], 'Registration request ID differs from the persisted portable request')
    digest = submission_digest(spec)
    previous = backend.store.request_lookup(request_id)
    if previous is not None:
        _require(previous['operation'] == 'submit' and previous['digest'] == digest,
                 'Request ID already belongs to a different semantic request', 'REQUEST_CONFLICT')
        return {'status': 'REGISTERED', 'replayed': True, 'job': previous['result'], 'request_id': request_id}
    from .continuation import verify as verify_parent
    plan = preview(backend.config, backend.queue, spec, parent_run=verify_parent(backend, spec))
    receipt = lookup_transfer(backend.config, spec['storage'], request_id)
    _require(receipt and receipt['status'] == 'PUBLISHED', 'Verified published bundle is required before registration')
    from .transfer import manifest_digest
    _require(receipt['manifest_digest'] == manifest_digest(spec['manifest']), 'Published bundle belongs to a different manifest')
    bundle, work, native = _paths(backend.config, spec)
    _require(Path(receipt['published_root']) == bundle, 'Transfer published path differs from the destination plan')
    if spec['engine'] == 'VASP':
        from cmw.periodic.vasp.inputs import check_inputs
        from cmw.periodic.vasp.result_runner import RESTART_FILES
        carried = RESTART_FILES[spec['vasp']['restart']] if 'continue_from' in spec else None
        checked = check_inputs(bundle / 'inputs', carried=carried)
        _require(checked['status'] == 'valid', 'Published VASP inputs fail the existing four-file checker')
        _require(not native.exists() and not native.is_symlink(), 'VASP runner output must remain absent until its own staging')
        if _scheduled(backend.config):
            from .pbs_vasp import require_inputs
            require_inputs({name: (bundle / 'inputs' / name).read_bytes() for name in checked['identities']},
                           spec['resources'], spec['vasp'])
    molecular = spec['engine'] in {'ORCA', 'Multiwfn'}
    native_raw = None
    if 'native' in spec:
        from cmw.jobs.manifests import accept_remote
        native_raw = accept_remote(config=backend.config, spec=spec, plan=plan, bundle=bundle, job=job_manifest)
    elif job_manifest is not None:
        _require(False, 'A job.json requires a native submission')
    resolved, checked = None, None
    if molecular:
        from .molecular import resolved_spec
        from cmw.jobs.molecular import check as check_molecular
        resolved = resolved_spec(backend.config, backend.queue, spec, bundle, work)
        checked = check_molecular(resolved)
        _require(checked['status'] == 'READY', 'Destination molecular preflight refused: ' + json.dumps(checked['findings']), 'MOLECULAR_PREFLIGHT')
    runs = work.parent
    if native_raw is not None:
        runs.parent.mkdir(mode=0o700, exist_ok=True)
    runs.mkdir(mode=0o700, exist_ok=True)
    _require(runs.resolve() == runs and runs.stat().st_dev == bundle.stat().st_dev, 'Run directory must remain on the registered local volume')
    try:
        work.mkdir(mode=0o700)
    except FileExistsError:
        # A native retry may find only its own job.json, which publish_remote compares byte for byte.
        allowed = {'.cmw-manifest'} if native_raw is not None else set()
        _require(work.is_dir() and work.resolve() == work and {item.name for item in work.iterdir()} <= allowed,
                 'Unregistered request working directory is not empty; inspect retained evidence')
    _require(stat.S_IMODE(work.stat().st_mode) & 0o077 == 0, 'Working directory must be private')
    manifest_record = None
    if native_raw is not None:
        import hashlib
        from cmw.jobs.manifests import publish_remote
        with backend.store.read_transaction() as con:
            _require(not any((job.get('manifest') or {}).get('root') == str(runs.parent)
                             and job['manifest'].get('id') == spec['native']['id'] for job in backend.store.rows(con)),
                     'This native ID is already registered in this queue', 'REQUEST_CONFLICT')
        publish_remote(project_dir=runs.parent, work=work, native=spec['native'], raw=native_raw,
                       request_id=request_id, queue_id=backend.queue['queue_id'])
        manifest_record = {'project': spec['native']['project']['project_key'], 'id': spec['native']['id'],
                           'root': str(runs.parent), 'job_sha256': hashlib.sha256(native_raw).hexdigest()}
    profile = backend.config['profiles'][spec['profile']]
    molecular_binding, environment = None, None
    actual_work = work
    if molecular:
        from cmw.jobs.molecular import prepare, binding
        prepared = prepare(resolved, checked)
        runner_argv = prepared['argv']
        if spec['engine'] == 'Multiwfn':
            _require(runner_argv[:1] == ['/bin/bash'] and len(runner_argv) > 1, 'Multiwfn requires its reviewed Bash foreground wrapper')
            runner_argv = runner_argv[1:]
        _require(Path(runner_argv[0]).resolve() == Path(profile['runner']).resolve(), 'Prepared molecular runner differs from the enrolled route')
        molecular_binding = binding(resolved, prepared)
        actual_work = Path(prepared['cwd'])
        plan['argv'], environment = prepared['argv'], prepared['env']
        source_values = prepared['progress_sources']
        sources = tuple(SourceDescriptor(**source) for source in source_values)
        with (work / 'cmw-submission.json').open('x') as handle:
            json.dump(molecular_binding, handle, indent=2, allow_nan=False)
    else:
        sources = tuple(SourceDescriptor(source['role'], _resolve_argument(source['path'], bundle, work, profile, spec['manifest']),
                    stage=source.get('stage'), optional=source.get('optional', False)) for source in spec['progress_sources'])
        if 'vasp' in profile:
            from .pbs_vasp import environment as site_environment
            environment = site_environment(profile, spec.get('continue_from'))
    metadata = {'schema': 1, 'node_id': spec['node_id'], 'queue_id': spec['queue_id'],
                'request_id': request_id, 'digest': digest, 'config_root': str(backend.config_root),
                'storage_alias': spec['storage'], 'storage_id': backend.config['storages'][spec['storage']]['storage_id'],
                'profile': spec['profile'], 'transfer_request_id': request_id,
                'manifest_digest': receipt['manifest_digest'], 'published_root': str(bundle),
                'runtime_id': backend.config['runtime']['fingerprint'], 'target_profile_digest': stable_hash(profile),
                'queue_state': str(backend.store.root), 'working_directory': str(actual_work),
                'working_identity': _working_identity(backend.config, actual_work)}
    if molecular:
        metadata['molecular_spec'] = spec
    if 'continue_from' in spec:
        metadata['continued_from'] = spec['continue_from']
    # Recheck storage after directory preparation and immediately before the sole
    # queue transaction. The worker repeats this at final admission.
    storage = backend.config['storages'][spec['storage']]
    _require((check_storage(storage, network=True) if _scheduled(backend.config) else check_storage(storage))['ready'],
             'Storage disappeared before registration')
    # A PBS job's logs and evidence live on the storage, because compute nodes cannot read the queue root (S08).
    attempts = {'attempts_root': bundle.parent.parent / 'attempts'} if _scheduled(backend.config) else {}

    def pinned():
        current = load_node(backend.config_root)
        _require(current['runtime'] == backend.config['runtime'] and current['profiles'].get(spec['profile']) == profile,
                 'Node runtime or profile changed before registration')

    job = backend.store.add(argv=plan['argv'], cwd=actual_work, env=environment, name=spec['name'], engine=spec['engine'],
                            **spec['resources'], hold=True, note=spec['note'], progress_sources=sources,
                            remote_request={'request_id': request_id, 'digest': digest}, node_submission=metadata,
                            molecular_submission=molecular_binding, manifest=manifest_record, admission=pinned,
                            **attempts)
    return {'status': 'REGISTERED', 'replayed': False, 'job': job, 'request_id': request_id}


def launch_blocker(job, *, final=False):
    """Destination-local preflight for enrolled jobs; no alternate dispatcher."""
    if 'study' in job.get('node_submission', {}):
        from cmw.jobs.study import launch_blocker as study_blocker
        return study_blocker(job)
    if 'successor' in job.get('node_submission', {}):
        from cmw.jobs.successor import launch_blocker as successor_blocker
        return successor_blocker(job)
    try:
        from .transfer import lookup_transfer
        binding = job['node_submission']
        config = load_node(binding['config_root'])
        aliases = [alias for alias, record in config['queues'].items() if record['queue_id'] == binding['queue_id']]
        _require(len(aliases) == 1, 'Original destination queue identity is ambiguous')
        if _scheduled(config):
            readiness = check_pbs_submission(config, binding['storage_alias'], binding['profile'])
            _require_walltime(config, {'resources': job['resources']})  # The enrolled maximum may be lower now.
        else:
            readiness = check_node(config, operation='execution', queue_alias=aliases[0],
                profile_aliases=[binding['profile']], storage_aliases=[binding['storage_alias']])
        _require(readiness['ready'], 'Node readiness failed: ' + '; '.join(readiness['errors']))
        _require(config['node_id'] == binding['node_id'] and config['runtime']['fingerprint'] == binding['runtime_id'], 'Node/runtime identity changed')
        queues = [item for item in config['queues'].values() if item['queue_id'] == binding['queue_id']]
        _require(len(queues) == 1 and queues[0]['state'] == binding['queue_state'], 'Original destination queue enrollment changed')
        work = Path(binding['working_directory'])
        _require(job['cwd'] == str(work) and work.resolve(strict=True) == work and work.is_dir()
                 and _working_identity(config, work) == binding['working_identity'],
                 'Destination working directory identity changed')
        storage = config['storages'][binding['storage_alias']]
        _require(storage['storage_id'] == binding['storage_id'], 'Storage enrollment changed')
        _require(stable_hash(config['profiles'][binding['profile']]) == binding['target_profile_digest'], 'Runtime profile changed')
        receipt = lookup_transfer(config, binding['storage_alias'], binding['transfer_request_id'])
        _require(receipt and receipt['status'] == 'PUBLISHED' and receipt['manifest_digest'] == binding['manifest_digest']
                 and receipt['published_root'] == binding['published_root'], 'Published input identity changed')
        if 'molecular_spec' in binding and final:
            from .molecular import resolved_spec
            original = job['molecular_submission']['spec']
            resolved = resolved_spec(config, queues[0], binding['molecular_spec'], Path(binding['published_root']), Path(original['workdir']))
            _require(resolved == {key: value for key, value in original.items() if key != 'note'}, 'Destination molecular source authority changed')
        if 'continued_from' in binding:
            from .continuation import launch_blocker as parent_blocker
            blocker = parent_blocker(job)
            _require(blocker is None, blocker)
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return 'Node submission preflight: ' + str(exc)


def dispatch(backend, operation, params, *, request_id):
    from .transfer import begin_transfer, publish_transfer, lookup_transfer
    if operation == 'request':
        _require(set(params) == {'request_id'}, 'Request lookup needs one original request ID')
        identifier(params['request_id'], 'request ID')
        return {'request': backend.store.request_lookup(params['request_id'])}
    if operation in {'submit.check', 'submit.preview', 'submit'}:
        _require(set(params) == {'spec'} or (operation == 'submit' and set(params) == {'spec', 'job_manifest'}),
                 'Submission requires one portable specification (and, for native jobs, its job.json)')
        if operation in {'submit.check', 'submit.preview'}:
            from .continuation import verify as verify_parent
            spec = normalize_spec(params['spec'])
            planned = preview(backend.config, backend.queue, spec, parent_run=verify_parent(backend, spec))
            if operation == 'submit.check':
                return planned['preflight'] or {'status': 'UNASSESSED', 'findings': [{'domain': 'input', 'status': 'UNASSESSED', 'message': 'Generic command inputs have no engine-specific validator'}]}
            return planned
        return register_held(backend, params['spec'], request_id, params.get('job_manifest'))
    allowed = {'storage', 'request_id'} | ({'manifest'} if operation == 'transfer.begin' else {'manifest_digest'} if operation == 'transfer.publish' else set())
    _require(set(params) == allowed, 'Transfer parameters differ from the negotiated schema')
    identifier(params['request_id'], 'transfer request ID')
    _require(isinstance(params['storage'], str) and params['storage'] in backend.config['storages'], 'Unknown destination storage')
    if operation == 'transfer.begin':
        from .transfer import normalize_manifest
        params = {**params, 'manifest': normalize_manifest(params['manifest'])}
        _require(params['manifest'].get('node_id') == backend.config['node_id'] and params['manifest'].get('queue_id') == backend.queue['queue_id'], 'Transfer targets another node or queue')
        return begin_transfer(backend.config, params['storage'], params['request_id'], params['manifest'])
    receipt = lookup_transfer(backend.config, params['storage'], params['request_id'])
    _require(receipt.get('status') == 'NOT_FOUND' or receipt['queue_id'] == backend.queue['queue_id'],
             'Transfer belongs to another enrolled queue', 'WRONG_QUEUE')
    if operation == 'transfer.publish':
        from .continuation import structure_source
        return publish_transfer(backend.config, params['storage'], params['request_id'], params['manifest_digest'],
                                parent_source=lambda item: structure_source(backend, item))
    return {'transfer': receipt}
