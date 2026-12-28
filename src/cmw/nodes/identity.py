"""Explicit node enrollment and read-only host/runtime/queue readiness."""
from __future__ import annotations

from copy import deepcopy
from importlib import metadata
from functools import lru_cache, partial
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from uuid import UUID, uuid4

from cmw.core.fs_identity import DEVICE, STATFS, filesystem_id
from cmw.core.fsio import StrictJSONError, loads_strict
from cmw.core.provenance import canonical_json_bytes, stable_hash
from cmw.periodic.vasp.result_runner import MAX_MPI_RANKS

from .storage import identify_storage, check_storage, validate_storage
from .runtime_observation import (RuntimeRefusal, RuntimeVerifier, file_epoch, inventory,
                                  observation, validate_observation, RuntimeCollection,
                                  MAX_ENROLLED_OBSERVATION_SECONDS, MAX_OBSERVATION_SECONDS)
from .runner_profiles import (interpreter_observation, pin_interpreter, profile_version,
                              validate_interpreter)


MAX_CONFIG_BYTES = 1024 * 1024
_ALIAS = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,47}\Z')
# Scheduler-backed nodes (#81) record only node, host, runtime, one queue
# identity and the pinned read-only PBS client tools: no Store, storage or
# runner profile, because PBS, not CMW, executes on them.
_PBS_CONFIG_FIELDS = {'schema', 'kind', 'node_id', 'host_id', 'host', 'runtime', 'queues', 'scheduler'}
_PBS_TOOLS = ('qselect', 'qstat')
# Schema 4 adds what submission needs (#81 Phase 2), all or nothing: the queue
# Store at an explicit state root, one network storage, typed profiles, the
# qsub/qdel clients and the owner's walltime limit. Its paths sit on a network
# filesystem whose device number is not stable, so they are pinned by statfs ID.
_PBS_SUBMIT_FIELDS = {'filesystem_identity', 'storages', 'profiles'}
_PBS_SUBMIT_SPEC = {'state', 'storages', 'profiles'}
_PBS_SUBMIT_TOOLS = ('qsub', 'qdel')
_PBS_QUEUE_FIELDS = {'schema', 'node_id', 'host_id', 'queue_id', 'state_root', 'state',
                     'root_identity', 'database_identity', 'identity', 'scheduler'}
_PBS_PROFILE_FIELDS = {'engine', 'runner', 'max_cpus', 'max_ranks', 'runner_identity',
                       'dependencies', 'runtime_fingerprint', 'qualification'}
# Roots appear in #PBS directives and job scripts, so they use a plain alphabet.
_PBS_PATH = re.compile(r'(?:/[A-Za-z0-9._+-]+)+\Z')
MAX_PBS_ROOT = 512
PBS_PROBE_RUNNER = 'pbs/probe.sh'
_CONFIG_FIELDS = {'schema', 'node_id', 'host_id', 'host', 'runtime', 'queues', 'storages', 'profiles'}
_PROFILE_FIELDS = {'engine', 'runner', 'max_cpus', 'max_ranks', 'dependencies', 'runtime',
                   'binary_manifests', 'schema', 'runner_interpreter'}
MAX_PROFILE_FILE_BYTES = 2 * 1024**3
_CONFIGURED_ONLY = {'implementation': 'configured', 'synthetic_tested': False,
                    'real_engine': False, 'suspend_continue': False}


def _object(value, allowed, required, label):
    if not isinstance(value, dict) or set(value) - allowed or required - set(value):
        raise ValueError(f'Malformed {label}: unexpected or missing fields')
    return value


def _uuid(value, label):
    if not isinstance(value, str) or re.fullmatch(r'[0-9a-f]{32}', value) is None:
        raise ValueError(f'{label} must be a lowercase 32-hex UUID')
    return value


def _aliases(value, label):
    if not isinstance(value, dict) or not value or len(value) > 32 or any(
            not isinstance(key, str) or _ALIAS.fullmatch(key) is None for key in value):
        raise ValueError(f'{label} must contain 1..32 named entries')
    if len({key.casefold() for key in value}) != len(value):
        raise ValueError(f'{label} contains ambiguous aliases')
    return value


def _absolute(value, label):
    if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
        raise ValueError(f'{label} must be an absolute path')
    path = Path(value)
    if not path.is_absolute() or path != path.resolve():
        raise ValueError(f'{label} must be canonical without symlinks')
    return path


def _host(value):
    _object(value, {'platform', 'hardware_id'}, {'platform', 'hardware_id'}, 'host evidence')
    if value['platform'] not in {'darwin', 'linux'} or not isinstance(value['hardware_id'], str):
        raise ValueError('Unsupported host identity evidence')
    hardware = value['hardware_id']
    if value['platform'] == 'darwin':
        if str(UUID(hardware)) != hardware or UUID(hardware).int == 0:
            raise ValueError('Platform hardware identity must be a canonical nonzero UUID')
    elif not re.fullmatch(r'[0-9a-f]{32}', hardware) or hardware == '0' * 32:
        raise ValueError('Linux machine-id is unavailable or invalid')
    return value


def host_evidence():
    """Use persistent local platform evidence, never a hostname or network probe."""
    if sys.platform == 'darwin':
        result = subprocess.run(['/usr/sbin/ioreg', '-rd1', '-c', 'IOPlatformExpertDevice'],
                                check=True, capture_output=True, timeout=5)
        if len(result.stdout) > 128 * 1024:
            raise ValueError('Hardware evidence exceeds 128 KiB')
        matches = re.findall(rb'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]+)"', result.stdout)
        if len(matches) != 1:
            raise ValueError('One platform hardware UUID is required')
        return _host({'platform': 'darwin', 'hardware_id': matches[0].decode().lower()})
    if sys.platform.startswith('linux'):
        with Path('/etc/machine-id').open('rb') as handle:
            raw = handle.read(129)
        return _host({'platform': 'linux', 'hardware_id': raw.decode('ascii').strip()})
    raise ValueError('Node enrollment supports macOS and Linux only')


def _package_digest(root, epoch, collection):
    """Keep the semantic hash domain while verifying every selected member once."""
    digest = hashlib.sha256()
    for name, _ in epoch:
        data, _ = collection.read(root / name)
        encoded = name.encode('utf-8')
        digest.update(len(encoded).to_bytes(4, 'big') + encoded + len(data).to_bytes(8, 'big') + data)
    return digest.hexdigest()


def runtime_observed(*, diagnostics=None, request_boundary=None, observation_seconds=None):
    """Policy-3 bounded sequential member verification, never replacement trust."""
    import cmw
    source = Path(cmw.__file__).absolute()
    if source.is_symlink() or source.parent != source.parent.resolve(strict=True):
        raise RuntimeRefusal('path_replacement', phase='origin', path=str(source))
    root = source.parent
    collection = RuntimeCollection(root, diagnostics, seconds=observation_seconds)
    try:
        return _collect_runtime(root, collection, request_boundary=request_boundary)
    except RuntimeRefusal as exc:
        exc.evidence.update(policy=3, generation=collection.generation,
                            bytes_read=collection.bytes_read,
                            content_reads=dict(collection.reads))
        collection.evidence.update(status='REFUSED', refusal=exc.evidence)
        raise
    except OSError as exc:
        refused = RuntimeRefusal('runtime_member_unavailable', phase=collection.generation,
            path=exc.filename, errno=exc.errno, security_state='incomplete')
        refused.evidence.update(policy=3, generation=collection.generation,
                               bytes_read=collection.bytes_read, content_reads=dict(collection.reads))
        collection.evidence.update(status='REFUSED', refusal=refused.evidence)
        raise refused from exc


def _collect_runtime(root, collection, *, request_boundary=None):
    executable = Path(sys.executable).resolve(strict=True)
    executable_before = file_epoch(executable)
    first_directories = {} if request_boundary is not None else None
    after_directories = {} if request_boundary is not None else None
    first_auxiliary = {} if request_boundary is not None else None
    after_auxiliary = {} if request_boundary is not None else None
    first = inventory(root, collection=collection, directory_epochs=first_directories,
                      auxiliary=first_auxiliary)
    collection.generation = 'content'
    package_digest = _package_digest(root, first[1], collection)
    if first_auxiliary is not None:
        for name in first_auxiliary['members']:
            collection.read(root / name)
    collection.generation = 'final-inventory'
    after = inventory(root, collection=collection, final=True, directory_epochs=after_directories,
                      auxiliary=after_auxiliary)
    if first[0] != after[0]:
        collection.refuse('root_replacement', root, first[0], after[0])
    if first[2] != after[2]:
        collection.refuse('directory_identity_or_security_changed', root, first[2], after[2])
    if dict(first[1]).keys() != dict(after[1]).keys():
        collection.refuse('membership_changed', root)
    if first_directories != after_directories:
        collection.refuse('directory_changed', root, first_directories, after_directories)
    if first_auxiliary != after_auxiliary:
        collection.refuse('auxiliary_changed', root, first_auxiliary, after_auxiliary)
    executable_after = file_epoch(executable)
    if executable_before != executable_after:
        collection.refuse('interpreter_changed', executable, executable_before, executable_after)
    collection.check()
    root_epoch, epoch, directories = after
    record = _runtime_record(root, package_digest)
    # Auxiliary cache/artifact bytes are request evidence, never an enrollment
    # hash-domain or schema change.
    observed = observation(root, root_epoch, epoch, directories, package_digest,
                           {name: collection.hashes[name] for name, _ in epoch})
    if observed['executable_epoch'] != list(executable_before):
        collection.refuse('interpreter_changed', executable, executable_before, observed['executable_epoch'])
    collection.check()
    collection.evidence['status'] = 'COMPLETE'
    if request_boundary is not None:
        from .runtime_observation import _request_imports_coherent
        after_auxiliary['member_sha256'] = {name: collection.hashes[name]
                                            for name in after_auxiliary['members']}
        if not _request_imports_coherent(observed, after_auxiliary):
            collection.refuse('fresh_isolated_observer_required', root, phase='loaded-code')
        _check_request_directories(collection, after_directories)
        request_boundary.update(observation=observed, directory_epochs=after_directories,
                                auxiliary=after_auxiliary)
    return record, observed


def _check_request_directories(collection, directories):
    from .native_security import object_epoch
    for name, before in directories.items():
        after = object_epoch(Path(name).lstat())
        if before != after:
            collection.refuse('directory_changed', name, before, after)


def _runtime_record(root, package_digest):
    """Re-observe the existing interpreter/version/dependency identity domain."""
    import cmw
    dependencies = {}
    for name in ('ase', 'gemmi', 'numpy', 'PyYAML', 'psutil', 'textual', 'rich'):
        try:
            dependencies[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            dependencies[name] = None
    try:
        version = metadata.version('computational-modelling-workflow')
    except metadata.PackageNotFoundError:
        version = getattr(cmw, '__version__', 'uninstalled')
    record = {'algorithm': 'cmw-runtime-sha256-v1', 'package_sha256': package_digest,
              'version': version, 'python': sys.version, 'dependencies': dependencies,
              'package_origin': str(root), 'executable': sys.executable}
    # Locators are disclosed separately; identical installed bytes do not acquire
    # another node's filesystem/process authority.
    record['fingerprint'] = stable_hash({key: value for key, value in record.items()
                                      if key not in {'package_origin', 'executable'}})
    return record


def runtime_boundary_observed(snapshot, *, observation_seconds=None):
    """Re-observe every authority/epoch without a second package-content read.

    The digest is the request's already verified digest, not a cached trust
    decision: RuntimeVerifier accepts it only with exact complete epoch equality.
    """
    import cmw
    source = Path(cmw.__file__).absolute()
    root = source.parent
    collection = RuntimeCollection(root, seconds=observation_seconds)
    collection.generation = 'response-boundary'
    try:
        if source.is_symlink() or root != root.resolve(strict=True):
            collection.refuse('path_replacement', source)
        executable = Path(sys.executable).resolve(strict=True)
        executable_before = file_epoch(executable)
        record_before = _runtime_record(root, snapshot['record']['package_sha256'])
        directory_epochs = {}
        auxiliary = {}
        root_epoch, epoch, directories = inventory(root, collection=collection,
                                                   directory_epochs=directory_epochs, auxiliary=auxiliary)
        previous_auxiliary = snapshot['auxiliary']
        # Membership is compared before hash completeness by the shared request
        # verifier; new files have no reused content proof and are refused there.
        auxiliary['member_sha256'] = dict(previous_auxiliary['member_sha256'])
        observed = observation(root, root_epoch, epoch, directories,
            snapshot['observation']['package_sha256'], dict(snapshot['observation']['member_sha256']))
        if observed['executable_epoch'] != list(executable_before):
            collection.refuse('interpreter_changed', executable, executable_before, observed['executable_epoch'])
        record = _runtime_record(root, snapshot['record']['package_sha256'])
        if record_before != record:
            collection.refuse('interpreter_or_dependency_changed', root, record_before, record)
        _check_request_directories(collection, directory_epochs)
        collection.check()
        return record, observed, directory_epochs, auxiliary
    except RuntimeRefusal:
        raise
    except OSError as exc:
        raise RuntimeRefusal('runtime_member_unavailable', phase='response-boundary',
            path=exc.filename, errno=exc.errno, security_state='incomplete') from exc


def runtime_identity():
    """Fingerprint actual package bytes, interpreter and installed dependencies."""
    return runtime_observed()[0]


@lru_cache(maxsize=128)
def _profile_file_digest(value, epoch):
    path = Path(value)
    digest, total = hashlib.sha256(), 0
    with path.open('rb') as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != epoch:
            raise ValueError('Profile dependency changed while opening')
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            total += len(chunk)
            if total > MAX_PROFILE_FILE_BYTES:
                raise ValueError('Profile dependency exceeds its 2 GiB identity bound')
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != epoch or total != epoch[2]:
        raise ValueError('Profile dependency changed while fingerprinting')
    return digest.hexdigest()


def _file_identity(value, kind=DEVICE):
    if not isinstance(value, str) or not Path(value).is_absolute() or '\0' in value:
        raise ValueError('Profile dependency paths must be absolute')
    path = Path(value)
    resolved = path.resolve(strict=True)
    before = resolved.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_PROFILE_FILE_BYTES:
        raise ValueError('Profile dependency must be a bounded regular file')
    epoch = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    digest = _profile_file_digest(str(resolved), epoch)
    after = resolved.stat()
    identity = [before.st_dev if kind == DEVICE else filesystem_id(resolved),
                before.st_ino, before.st_size, before.st_mtime_ns]
    if epoch != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or path.resolve(strict=True) != resolved:
        raise ValueError('Profile dependency changed during fingerprinting')
    return {'path': str(path), 'resolved_path': str(resolved), 'identity': identity,
            'bytes': before.st_size, 'sha256': digest}


def _runtime_spec(engine, value):
    common = {'executable', 'sha256', 'version', 'qualification'}
    required = common | ({'settings_source', 'settings_sha256', 'threads', 'menu_contract'} if engine == 'Multiwfn' else set())
    _object(value, required | {'contract'}, required, 'molecular runtime')
    if not isinstance(value['qualification'], str) or value['qualification'] not in {'recorded', 'synthetic'}:
        raise ValueError('Runtime qualification must be recorded or explicitly synthetic')
    for key in ('sha256', 'settings_sha256'):
        if key in value and (not isinstance(value[key], str) or re.fullmatch(r'[a-f0-9]{64}', value[key]) is None):
            raise ValueError('Runtime identity requires an exact SHA-256 digest')
    from .molecular import RUNTIME_PATH_FIELDS
    for key in RUNTIME_PATH_FIELDS[engine] & value.keys():
        if not isinstance(value[key], str) or not Path(value[key]).is_absolute():
            raise ValueError('Molecular runtime paths must be target-local absolute paths')
    if not isinstance(value['version'], str) or not value['version'] or len(value['version']) > 128:
        raise ValueError('Molecular runtime needs its recorded native version')
    if engine == 'Multiwfn' and (type(value['threads']) is not int or not 1 <= value['threads'] <= 256
                               or not isinstance(value['menu_contract'], str)):
        raise ValueError('Multiwfn runtime needs explicit threads and menu contract')
    return dict(value)


def _profile(spec, runtime):
    _object(spec, _PROFILE_FIELDS, {'engine', 'runner', 'max_cpus'}, 'runner profile')
    version = profile_version(spec)
    interpreter = ({'schema': 2, 'runner_interpreter': pin_interpreter(spec.get('runner_interpreter'))}
                   if version == 2 else {})
    if not isinstance(spec['engine'], str) or spec['engine'] not in {'Command', 'VASP', 'ORCA', 'Multiwfn'}:
        raise ValueError('Profile engine must be Command, VASP, ORCA or Multiwfn')
    cpus = spec['max_cpus']
    if type(cpus) is not int or not 1 <= cpus <= 256:
        raise ValueError('Profile max_cpus must be an integer in 1..256')
    ranks = spec.get('max_ranks', min(8, cpus) if spec['engine'] == 'VASP' else cpus if spec['engine'] == 'ORCA' else 1)
    if type(ranks) is not int or not 1 <= ranks <= (MAX_MPI_RANKS if spec['engine'] == 'VASP' else cpus) or ranks > cpus:
        raise ValueError('Profile ranks must fit CPU resources and VASP supports at most 16 ranks')
    runner = _file_identity(spec['runner'])
    if not os.access(spec['runner'], os.R_OK if spec['engine'] == 'Multiwfn' else os.X_OK):
        raise ValueError('Configured runner is not executable')
    dependencies = spec.get('dependencies', [])
    if (not isinstance(dependencies, list) or len(dependencies) > 32
            or any(not isinstance(item, str) for item in dependencies)
            or len(set(dependencies)) != len(dependencies)):
        raise ValueError('Profile dependencies must be an explicit unique list of at most 32 files')
    if spec['engine'] == 'VASP':
        if Path(spec['runner']).name != 'run-vasp.sh':
            raise ValueError('VASP profile requires the recognized run-vasp.sh entry point')
        required = [str(Path(spec['runner']).parent / name)
                    for name in ('run_vasp.py', 'environment.sh', 'launch.py', 'observables.py')]
        from cmw.periodic.vasp.runner_compatibility import toolchain_sources
        required += [str(path) for path in toolchain_sources(spec['runner'])]
        manifests = spec.get('binary_manifests', [])
        if not isinstance(manifests, list) or len(manifests) > 4 or len(set(manifests)) != len(manifests):
            raise ValueError('binary_manifests must be an explicit unique list of at most four names')
        from cmw.periodic.vasp import backend_evidence
        for name in manifests:
            if not isinstance(name, str) or backend_evidence.NAME.fullmatch(name) is None:
                raise ValueError('binary_manifests entries must be plain manifest names')
            # Pin the manifest, the selected executable, its aggregator and libraries.
            required += [str(path) for path in backend_evidence.manifest_sources(spec['runner'], name)]
        dependencies = sorted(set(dependencies + required))
    runtime_record = {}
    if spec['engine'] in {'ORCA', 'Multiwfn'}:
        from .molecular import RUNTIME_PATH_FIELDS
        from cmw.jobs.runner_assets import runner_dependencies, runner_path
        permitted = ({'orca/run_orca.sh', 'workflows/run_opt_freq_sp.sh'} if spec['engine'] == 'ORCA' else
                     {'workflows/generate_homo_lumo_cubes.sh', 'workflows/generate_esp_cubes.sh',
                      'workflows/generate_igmh_cubes.sh', 'multiwfn/run_ifct.sh'})
        matching = [name for name in permitted if Path(runner_path(name)).resolve() == Path(spec['runner']).resolve()]
        if len(matching) != 1:
            raise ValueError('Molecular profile requires its packaged reviewed foreground runner')
        engine_runtime = _runtime_spec(spec['engine'], spec.get('runtime'))
        dependencies = sorted(set(dependencies + [item['path'] for item in runner_dependencies(matching[0])]
                                  + [engine_runtime[key] for key in RUNTIME_PATH_FIELDS[spec['engine']] if key in engine_runtime]))
        if spec['engine'] == 'Multiwfn':
            dependencies = sorted(set(dependencies + ['/bin/bash']))
        runtime_record['runtime'] = engine_runtime
    elif 'runtime' in spec:
        raise ValueError('Command/VASP profiles cannot carry a molecular runtime')
    return {**runtime_record, **interpreter, 'engine': spec['engine'], 'runner': spec['runner'], 'max_cpus': cpus, 'max_ranks': ranks,
            'runner_identity': runner, 'dependencies': [_file_identity(path) for path in dependencies],
            'runtime_fingerprint': runtime['fingerprint'], 'qualification': dict(_CONFIGURED_ONLY)}


def _pbs_profile(spec, runtime):
    """A typed profile for a PBS node (S16): the packaged probe or the packaged VASP runner.

    A ``Command`` profile would let a job script run anything, so PBS nodes
    refuse it. The probe takes one CPU and no arguments. The VASP profile adds
    the site's values (``pbs_vasp``). Every file is pinned by statfs ID, like
    every PBS path.
    """
    from cmw.jobs.runner_assets import runner_dependencies, runner_path
    from . import pbs_vasp
    vasp = isinstance(spec, dict) and spec.get('engine') == 'VASP'
    required = {'engine', 'runner', 'max_cpus'}
    _object(spec, required | {'max_ranks'} | (pbs_vasp.FIELDS if vasp else set()),
            required | (pbs_vasp.REQUIRED if vasp else set()), 'PBS runner profile')
    if not vasp and spec['engine'] != 'Probe':
        raise ValueError('PBS nodes accept only typed profiles: the packaged Probe and VASP runners')
    if not vasp and any(type(spec.get(key, 1)) is not int or spec.get(key, 1) != 1 for key in ('max_cpus', 'max_ranks')):
        raise ValueError('The Probe profile runs one process on one CPU')
    asset = pbs_vasp.RUNNER if vasp else PBS_PROBE_RUNNER
    if not isinstance(spec['runner'], str) or Path(runner_path(asset)).resolve() != Path(spec['runner']).resolve():
        raise ValueError(f"The {spec['engine']} profile requires its packaged runner")
    runner = _file_identity(spec['runner'], STATFS)
    if not os.access(spec['runner'], os.X_OK):
        raise ValueError('Configured runner is not executable')
    own, files = pbs_vasp.pin(spec) if vasp else ({'max_cpus': 1, 'max_ranks': 1}, [])
    dependencies = sorted({item['path'] for item in runner_dependencies(asset)} | set(files))
    profile = {'engine': spec['engine'], 'runner': spec['runner'], **own,
               'runner_identity': runner, 'dependencies': [_file_identity(path, STATFS) for path in dependencies],
               'runtime_fingerprint': runtime['fingerprint'], 'qualification': dict(_CONFIGURED_ONLY)}
    if vasp:
        pbs_vasp.check_profile(profile)
    return profile


def _private_root(config_root, *, create=False):
    path = _absolute(str(config_root), 'Node configuration root')
    if create:
        path.mkdir(mode=0o700)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError('Node configuration root must be owner-only (0700)')
    return path


def _decode(raw):
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError('Node configuration exceeds 1 MiB')
    try:
        return loads_strict(raw)
    except StrictJSONError as exc:
        raise ValueError('Duplicate node configuration key' if exc.kind == 'duplicate'
                         else 'Nonfinite JSON value') from None


def _validate_file(value):
    fields = {'path', 'resolved_path', 'identity', 'bytes', 'sha256'}
    _object(value, fields, fields, 'profile file identity')
    for key in ('path', 'resolved_path'):
        if (not isinstance(value[key], str) or not Path(value[key]).is_absolute()
                or len(value[key]) > 4096 or '\0' in value[key]):
            raise ValueError('Profile file paths must be bounded absolute paths')
    if (type(value['bytes']) is not int or not 0 <= value['bytes'] <= MAX_PROFILE_FILE_BYTES
            or not isinstance(value['sha256'], str)
            or re.fullmatch(r'[0-9a-f]{64}', value['sha256']) is None):
        raise ValueError('Malformed pinned profile digest or size')
    identity = value['identity']
    if (not isinstance(identity, list) or len(identity) != 4
            or any(type(item) is not int or item < 0 for item in identity)
            or identity[2] != value['bytes']):
        raise ValueError('Malformed pinned profile file identity')


def _validate_runtime(value):
    fields = {'algorithm', 'package_sha256', 'version', 'python', 'dependencies',
              'package_origin', 'executable', 'fingerprint'}
    _object(value, fields, fields, 'runtime identity')
    if value['algorithm'] != 'cmw-runtime-sha256-v1':
        raise ValueError('Unsupported runtime fingerprint algorithm')
    for key in ('fingerprint', 'package_sha256'):
        if not isinstance(value[key], str) or re.fullmatch(r'[0-9a-f]{64}', value[key]) is None:
            raise ValueError('Node runtime fingerprint is invalid')
    for key in ('version', 'python', 'package_origin', 'executable'):
        if not isinstance(value[key], str) or not value[key] or len(value[key]) > 4096 or '\0' in value[key]:
            raise ValueError('Malformed runtime identity field')
    dependencies = value['dependencies']
    if (not isinstance(dependencies, dict) or len(dependencies) > 32
            or any(not isinstance(key, str) or not key or len(key) > 128
                   or not (item is None or isinstance(item, str) and len(item) <= 128)
                   for key, item in dependencies.items())):
        raise ValueError('Malformed dependency version evidence')


def _validate_tool(value, label):
    _object(value, {'path', 'resolved_path'}, {'path', 'resolved_path'}, label)
    path = value['path']
    if not isinstance(path, str) or not path.startswith('/') or len(path) > 4096 or '\0' in path:
        raise ValueError(f'{label} must be an absolute path')
    _absolute(value['resolved_path'], label)
    return value


def _pbs_path(value, label):
    """A canonical absolute root safe to write into a PBS directive."""
    path = _absolute(value, label)
    if len(value) > MAX_PBS_ROOT or _PBS_PATH.fullmatch(value) is None:
        raise ValueError(f'{label} may use only letters, digits and . _ + - between slashes, '
                         f'in at most {MAX_PBS_ROOT} characters')
    return path


def _validate_pbs_queue(alias, queue, value):
    _object(queue, _PBS_QUEUE_FIELDS, _PBS_QUEUE_FIELDS, 'PBS queue enrollment')
    if (type(queue['schema']) is not int or queue['schema'] != 2 or queue['identity'] != STATFS
            or queue['scheduler'] != 'pbs'):
        raise ValueError('Unsupported PBS queue identity schema')
    for key in ('root_identity', 'database_identity'):
        if (not isinstance(queue[key], list) or len(queue[key]) != 2
                or any(type(item) is not int or item < 0 for item in queue[key]) or queue[key][0] == 0):
            raise ValueError('Malformed enrolled queue filesystem identity')
    if queue['node_id'] != value['node_id'] or queue['host_id'] != value['host_id']:
        raise ValueError(f'Queue {alias} belongs to another node or host')
    _uuid(queue['queue_id'], 'Queue identity')
    if queue['state'] != queue['state_root']:
        raise ValueError('Queue state root contradicts enrollment')
    return _pbs_path(queue['state'], 'PBS queue state root')


def _validate_pbs_storages(storages, state):
    if len(storages) != 1:
        raise ValueError('A PBS node enrolls exactly one storage')
    for storage in storages.values():
        validate_storage(storage, network=True)
        root = _pbs_path(storage['root'], 'PBS storage root')
        if state.is_relative_to(root) or root.is_relative_to(state):
            raise ValueError('The queue state root and the storage root must not contain each other')


def _validate_pbs_submission(value, state):
    """Schema 4's storage, profiles, clients and walltime limit (#81 Phase 2)."""
    from . import pbs_vasp
    from .contracts import scheduler_max_walltime
    if value['filesystem_identity'] != STATFS:
        raise ValueError('Unsupported PBS filesystem identity')
    scheduler_max_walltime(value['scheduler']['max_walltime_seconds'])
    _validate_pbs_storages(_aliases(value['storages'], 'Storages'), state)
    for profile in _aliases(value['profiles'], 'Profiles').values():
        vasp = isinstance(profile, dict) and profile.get('engine') == 'VASP'
        fields = _PBS_PROFILE_FIELDS | (pbs_vasp.PINNED_FIELDS if vasp else set())
        _object(profile, fields, fields, 'pinned PBS runner profile')
        if profile['runtime_fingerprint'] != value['runtime']['fingerprint']:
            raise ValueError('Profile runtime does not match the node pin')
        if not vasp and (profile['engine'] != 'Probe' or any(type(profile[key]) is not int or profile[key] != 1
                                                             for key in ('max_cpus', 'max_ranks'))):
            raise ValueError('Unsupported pinned PBS runner profile')
        _validate_pins(profile)
        if vasp:
            pbs_vasp.check_profile(profile)


def _validate_pbs_config(value, *, pending_state=None):
    """Validate a PBS node configuration.

    `pending_state` checks a submitting node before its queue is enrolled: the
    queue record does not exist yet, so its state root stands in for it.
    """
    submitting = isinstance(value, dict) and type(value.get('schema')) is int and value['schema'] == 4
    fields = _PBS_CONFIG_FIELDS | (_PBS_SUBMIT_FIELDS if submitting else set())
    _object(value, fields | {'runtime_observation', 'runtime_observation_seconds'}, fields, 'PBS node configuration')
    if 'runtime_observation_seconds' in value:
        _observation_seconds(value['runtime_observation_seconds'])
    if 'runtime_observation' in value:
        validate_observation(value['runtime_observation'])
        if value['runtime_observation']['package_sha256'] != value['runtime']['package_sha256']:
            raise ValueError('Original runtime observation contradicts enrolled digest')
    if type(value['schema']) is not int or value['schema'] not in {3, 4} or value['kind'] != 'pbs':
        raise ValueError('Unsupported scheduler-backed node kind')
    _uuid(value['node_id'], 'Node identity')
    host = _host(value['host'])
    if host['platform'] != 'linux' or value['host_id'] != host['platform'] + ':' + host['hardware_id']:
        raise ValueError('PBS node host identity must be Linux machine-id evidence')
    _validate_runtime(value['runtime'])
    queues = _aliases(value['queues'], 'Queues')
    if len(queues) != 1:
        raise ValueError('A PBS node enrolls exactly one scheduler-backed queue')
    state = None
    for alias, queue in queues.items():
        if submitting:
            state = pending_state if pending_state is not None else _validate_pbs_queue(alias, queue, value)
            continue
        fields = {'schema', 'kind', 'node_id', 'host_id', 'queue_id'}
        _object(queue, fields, fields, 'PBS queue enrollment')
        if type(queue['schema']) is not int or queue['schema'] != 1 or queue['kind'] != 'pbs':
            raise ValueError('Unsupported PBS queue identity schema')
        if queue['node_id'] != value['node_id'] or queue['host_id'] != value['host_id']:
            raise ValueError(f'Queue {alias} belongs to another node or host')
        _uuid(queue['queue_id'], 'Queue identity')
    scheduler = value['scheduler']
    tools, limits = _pbs_tools(value), {'max_walltime_seconds'} if submitting else set()
    _object(scheduler, {'kind', 'poll_interval_seconds', *tools, *limits}, {'kind', *tools, *limits},
            'PBS scheduler tools')
    if scheduler['kind'] != 'pbs':
        raise ValueError('Unsupported scheduler kind')
    for tool in tools:
        _validate_tool(scheduler[tool], f'PBS {tool} tool')
    if 'poll_interval_seconds' in scheduler:
        from .contracts import scheduler_poll_interval
        scheduler_poll_interval(scheduler['poll_interval_seconds'])
    if submitting:
        _validate_pbs_submission(value, state)
    return value


def _pbs_tools(config):
    return _PBS_TOOLS + (_PBS_SUBMIT_TOOLS if config['schema'] == 4 else ())


def _validate_config(value):
    if isinstance(value, dict) and type(value.get('schema')) is int and value['schema'] in {3, 4}:
        return _validate_pbs_config(value)
    _object(value, _CONFIG_FIELDS | {'runtime_observation'}, _CONFIG_FIELDS, 'node configuration')
    if 'runtime_observation' in value:
        validate_observation(value['runtime_observation'])
        if value['runtime_observation']['package_sha256'] != value['runtime']['package_sha256']:
            raise ValueError('Original runtime observation contradicts enrolled digest')
    if type(value['schema']) is not int or value['schema'] not in {1, 2}:
        raise ValueError('Unsupported node configuration schema')
    _uuid(value['node_id'], 'Node identity')
    host = _host(value['host'])
    if value['host_id'] != host['platform'] + ':' + host['hardware_id']:
        raise ValueError('Node host identity contradicts its platform evidence')
    _validate_runtime(value['runtime'])
    for alias, queue in _aliases(value['queues'], 'Queues').items():
        fields = {'schema', 'node_id', 'host_id', 'queue_id', 'state_root', 'state',
                  'root_identity', 'database_identity'}
        _object(queue, fields, fields, 'queue enrollment')
        if type(queue['schema']) is not int or queue['schema'] != 1:
            raise ValueError('Unsupported queue identity schema')
        for key in ('root_identity', 'database_identity'):
            if (not isinstance(queue[key], list) or len(queue[key]) != 2
                    or any(type(item) is not int or item < 0 for item in queue[key])):
                raise ValueError('Malformed enrolled queue filesystem identity')
        if queue.get('node_id') != value['node_id'] or queue.get('host_id') != value['host_id']:
            raise ValueError(f'Queue {alias} belongs to another node or host')
        _uuid(queue.get('queue_id'), 'Queue identity')
        if queue.get('state') != queue.get('state_root'):
            raise ValueError('Queue state root contradicts enrollment')
        _absolute(queue['state'], 'Queue state')
    for storage in _aliases(value['storages'], 'Storages').values():
        validate_storage(storage)
    for profile in _aliases(value['profiles'], 'Profiles').values():
        fields = {'engine', 'runner', 'max_cpus', 'max_ranks', 'runner_identity',
                  'dependencies', 'runtime_fingerprint', 'qualification'}
        if profile_version(profile) == 2:
            if value['schema'] != 2:
                raise ValueError('Runner profile schema 2 requires node configuration schema 2')
            fields |= {'schema', 'runner_interpreter'}
            validate_interpreter(profile.get('runner_interpreter'))
        if isinstance(profile, dict) and isinstance(profile.get('engine'), str) and profile['engine'] in {'ORCA', 'Multiwfn'}:
            fields |= {'runtime'}
            _runtime_spec(profile['engine'], profile.get('runtime'))
        _object(profile, fields, fields, 'pinned runner profile')
        if profile['runtime_fingerprint'] != value['runtime']['fingerprint']:
            raise ValueError('Profile runtime does not match the node pin')
        if (not isinstance(profile['engine'], str) or profile['engine'] not in {'Command', 'VASP', 'ORCA', 'Multiwfn'} or type(profile['max_cpus']) is not int
                or not 1 <= profile['max_cpus'] <= 256 or type(profile['max_ranks']) is not int
                or not 1 <= profile['max_ranks'] <= profile['max_cpus']
                or profile['engine'] == 'VASP' and profile['max_ranks'] > MAX_MPI_RANKS):
            raise ValueError('Unsupported pinned runner resources')
        _validate_pins(profile)
    return value


def _validate_pins(profile):
    _validate_file(profile['runner_identity'])
    if profile['runner'] != profile['runner_identity']['path']:
        raise ValueError('Pinned runner path contradicts its identity')
    if not isinstance(profile['dependencies'], list) or len(profile['dependencies']) > 64:
        raise ValueError('Malformed pinned dependency list')
    for dependency in profile['dependencies']:
        _validate_file(dependency)
    if profile['qualification'] != _CONFIGURED_ONLY:
        raise ValueError('Configuration alone cannot establish scientific qualification')


def load_node(config_root):
    """Read only; a missing node or queue is never initialized or migrated."""
    root = _private_root(config_root)
    path = root / 'node.json'
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > MAX_CONFIG_BYTES):
        raise ValueError('Node configuration must be an owner-only regular file')
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
            raise ValueError('Node configuration changed while opening')
        raw = handle.read(MAX_CONFIG_BYTES + 1)
        after = os.fstat(handle.fileno())
        if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError('Node configuration changed while reading')
    return _validate_config(_decode(raw))


def enroll(config_root, spec, *, host_provider=None, runtime_provider=None,
           storage_provider=None, store_factory=None):
    """Explicitly create private node and queue identities; no execution occurs."""
    from cmw.jobs.store import Store
    if isinstance(spec, dict) and spec.get('kind') == 'pbs':
        return _enroll_pbs(config_root, spec, host_provider=host_provider, runtime_provider=runtime_provider,
                           storage_provider=storage_provider, store_factory=store_factory)
    _object(spec, {'node_id', 'queues', 'storages', 'profiles'}, {'queues', 'storages', 'profiles'}, 'node enrollment')
    node_id = _uuid(spec.get('node_id', uuid4().hex), 'Node identity')
    host = _host((host_evidence if host_provider is None else host_provider)())
    runtime, original = runtime_observed() if runtime_provider is None else (runtime_provider(), None)
    _validate_runtime(runtime)
    host_id = host['platform'] + ':' + host['hardware_id']
    queues = _aliases(spec['queues'], 'Queues')
    states = [_absolute(state, 'Queue state') for state in queues.values()]
    if len(set(states)) != len(states):
        raise ValueError('Each enrolled queue alias must name a distinct state root')
    storages = {alias: (identify_storage(root) if storage_provider is None else storage_provider(root))
                for alias, root in _aliases(spec['storages'], 'Storages').items()}
    for value in storages.values():
        validate_storage(value)
    if len({value['root'] for value in storages.values()}) != len(storages):
        raise ValueError('Each storage alias must name a distinct root')
    profiles = {alias: _profile(profile, runtime)
                for alias, profile in _aliases(spec['profiles'], 'Profiles').items()}
    root = _new_root(config_root)
    store_type = Store if store_factory is None else store_factory
    queue_records = {}
    for (alias, _), state in zip(queues.items(), states):
        record = store_type(state).enroll_queue(node_id, host_id)
        queue_records[alias] = {**record, 'state': str(state)}
    schema = 2 if any(profile_version(profile) == 2 for profile in profiles.values()) else 1
    value = _validate_config({'schema': schema, 'node_id': node_id, 'host_id': host_id, 'host': host,
                              'runtime': runtime, 'queues': queue_records, 'storages': storages,
                              'profiles': profiles, **({'runtime_observation': original} if original is not None else {})})
    return _write_config(root, value)


def _new_root(config_root):
    root = _absolute(str(config_root), 'Node configuration root')
    if root.exists():
        _private_root(root)
        if (root / 'node.json').exists():
            raise ValueError('Node is already enrolled; existing identity is never overwritten')
    else:
        _private_root(root, create=True)
    return root


def _write_config(root, value):
    content = canonical_json_bytes(value)
    if len(content) > MAX_CONFIG_BYTES:
        raise ValueError('Node configuration exceeds 1 MiB')
    descriptor = os.open(root / 'node.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(content + b'\n')
        handle.flush()
        os.fsync(handle.fileno())
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return value


def _pbs_tool(path):
    """Pin an operator-named PBS client by its resolved executable; never search PATH."""
    if not isinstance(path, str) or not path.startswith('/') or len(path) > 4096 or '\0' in path:
        raise ValueError('PBS tools must be named by absolute path')
    resolved = os.path.realpath(path)
    info = os.stat(resolved)
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise ValueError(f'PBS tool is not an executable regular file: {path}')
    return {'path': path, 'resolved_path': resolved}


def _observation_seconds(value):
    """An enrolled runtime-check bound in whole seconds, never below the local one (#191)."""
    if type(value) is not int or not MAX_OBSERVATION_SECONDS <= value <= MAX_ENROLLED_OBSERVATION_SECONDS:
        raise ValueError(f'runtime_observation_seconds must be an integer from {int(MAX_OBSERVATION_SECONDS)} '
                         f'to {MAX_ENROLLED_OBSERVATION_SECONDS}')
    return value


def _enroll_pbs(config_root, spec, *, host_provider=None, runtime_provider=None,
                storage_provider=None, store_factory=None):
    """Enroll a PBS-backed node; nothing is submitted and PBS is not contacted.

    Without ``state``, ``storages`` and ``profiles`` the node only observes
    (schema 3): identities and the read-only clients, no queue database. With
    all three it can submit (schema 4): its Store is created at the explicit
    state root and marked as owned by PBS, so no local command or controller
    can act on it.
    """
    submitting = isinstance(spec, dict) and bool(spec.keys() & _PBS_SUBMIT_SPEC)
    extra = _PBS_SUBMIT_SPEC if submitting else set()
    _object(spec, {'kind', 'node_id', 'queue', 'scheduler', 'runtime_observation_seconds', *extra},
            {'kind', 'queue', 'scheduler', *extra}, 'PBS node enrollment')
    seconds = {}
    if 'runtime_observation_seconds' in spec:
        seconds['runtime_observation_seconds'] = _observation_seconds(spec['runtime_observation_seconds'])
    node_id = _uuid(spec.get('node_id', uuid4().hex), 'Node identity')
    queue = spec['queue']
    _aliases({queue: None} if isinstance(queue, str) else None, 'Queues')
    names = _PBS_TOOLS + (_PBS_SUBMIT_TOOLS if submitting else ())
    limits = {'max_walltime_seconds'} if submitting else set()
    tools = _object(spec['scheduler'], {'poll_interval_seconds', *names, *limits}, {*names, *limits},
                    'PBS scheduler tools')
    scheduler = {'kind': 'pbs', **{tool: _pbs_tool(tools[tool]) for tool in names}}
    if submitting:
        from .contracts import scheduler_max_walltime
        scheduler['max_walltime_seconds'] = scheduler_max_walltime(tools['max_walltime_seconds'])
    if 'poll_interval_seconds' in tools:
        scheduler['poll_interval_seconds'] = tools['poll_interval_seconds']  # Else the S05 floor, 30 s.
    host = _host((host_evidence if host_provider is None else host_provider)())
    runtime, original = (runtime_observed(observation_seconds=seconds.get('runtime_observation_seconds'))
                         if runtime_provider is None else (runtime_provider(), None))
    _validate_runtime(runtime)
    host_id = host['platform'] + ':' + host['hardware_id']
    value = {'schema': 3, 'kind': 'pbs', 'node_id': node_id, 'host_id': host_id, 'host': host, 'runtime': runtime,
             'queues': {queue: {'schema': 1, 'kind': 'pbs', 'node_id': node_id, 'host_id': host_id,
                                'queue_id': uuid4().hex}},
             'scheduler': scheduler, **seconds,
             **({'runtime_observation': original} if original is not None else {})}
    if not submitting:
        return _write_config(_new_root(config_root), _validate_config(value))
    state = _pbs_path(spec['state'], 'PBS queue state root')
    aliases = _aliases(spec['storages'], 'Storages')
    if len(aliases) != 1:
        raise ValueError('A PBS node enrolls exactly one storage')
    storages = {alias: (identify_storage(root, network=True) if storage_provider is None else storage_provider(root))
                for alias, root in aliases.items()}
    profiles = {alias: _pbs_profile(profile, runtime)
                for alias, profile in _aliases(spec['profiles'], 'Profiles').items()}
    value.update(schema=4, filesystem_identity=STATFS, storages=storages, profiles=profiles)
    # Refuse every configuration error before anything is created: an enrolled queue keeps
    # this attempt's node identity, so it would refuse a corrected retry.
    _validate_pbs_config(value, pending_state=state)
    root = _new_root(config_root)
    from cmw.jobs.store import Store
    record = (Store if store_factory is None else store_factory)(state, scheduler='pbs').enroll_queue(node_id, host_id)
    value['queues'] = {queue: {**record, 'state': str(state)}}
    return _write_config(root, _validate_config(value))


def _observe_host(result, config, host_provider):
    try:
        result['host'] = _host((host_evidence if host_provider is None else host_provider)())
        if result['host'] != config['host']:
            raise ValueError('Node hardware identity changed or configuration was cloned')
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result['identity_errors'].append(str(exc))


def _observe_runtime(result, config, *, operation, runtime_provider, runtime_verifier,
                     runtime_request, runtime_response):
    try:
        verifier = runtime_verifier or RuntimeVerifier(config['runtime'], config.get('runtime_observation'))
        # Only a scheduler-backed node may carry an enrolled bound; others keep the local one.
        seconds = config.get('runtime_observation_seconds')
        observed = partial(runtime_observed, observation_seconds=seconds)
        if runtime_provider is not None:
            result['runtime'] = runtime_provider()
        elif runtime_request is not None:
            if operation != 'status':
                raise ValueError('Request-local runtime verification is restricted to status')
            result['runtime'] = verifier.verify_request(observed,
                partial(runtime_boundary_observed, observation_seconds=seconds),
                runtime_request, response=runtime_response)
        else:
            result['runtime'] = verifier.verify(observed)
        if result['runtime']['fingerprint'] != config['runtime']['fingerprint']:
            raise ValueError('Actual CMW runtime differs from the enrolled fingerprint')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        result['runtime_errors'].append(str(exc))
        if isinstance(exc, RuntimeRefusal):
            result['runtime_diagnostic'] = exc.evidence


def _check_pbs(config, *, host_provider, runtime_provider, operation, queue_alias,
               runtime_verifier, runtime_request, runtime_response, storage_provider=None,
               store_factory=None):
    """Readiness of a PBS-backed node: identity, runtime and its pinned PBS clients.

    A submitting node (schema 4) also needs its queue Store for every
    operation. An unscoped check adds its storage and profile pins; a
    submission checks only the ones it names (``check_pbs_submission``).
    """
    if operation is not None:
        from .protocol import OPERATIONS
        if operation not in OPERATIONS | {'execution'} or queue_alias not in config['queues']:
            raise ValueError('Scoped readiness requires a supported operation and enrolled queue')
    result = {'ready': False, 'identity_ready': True, 'runtime_ready': True, 'scheduler_ready': True,
              'identity_errors': [], 'runtime_errors': [], 'errors': [], 'host': None, 'runtime': None,
              'queues': {}, 'scheduler': {}}
    _observe_host(result, config, host_provider)
    _observe_runtime(result, config, operation=operation, runtime_provider=runtime_provider,
                     runtime_verifier=runtime_verifier, runtime_request=runtime_request,
                     runtime_response=runtime_response)
    if operation == 'execution':
        result['identity_errors'].append('PBS nodes do not run CMW executions; PBS owns dispatch')
    result['queues'] = deepcopy(config['queues'])
    if config['schema'] == 4:
        _check_pbs_queue(result, config, store_factory)
        if operation is None:
            _check_pbs_dependencies(result, config['storages'], config['profiles'], storage_provider)
    for tool in _pbs_tools(config):
        expected = config['scheduler'][tool]
        try:
            if _pbs_tool(expected['path']) != expected:
                raise ValueError(f'PBS {tool} now resolves to a different executable')
            result['scheduler'][tool] = {'ready': True, 'error': None}
        except (OSError, ValueError) as exc:
            result['scheduler_ready'] = False
            result['scheduler'][tool] = {'ready': False, 'error': str(exc)}
            result['errors'].append(f'{tool}: {exc}')
    result['identity_ready'] = not result['identity_errors']
    result['runtime_ready'] = not result['runtime_errors']
    result['errors'] += result['identity_errors'] + result['runtime_errors']
    if result.pop('_unreadable', 0) == len(result['errors']) > 0:
        result['queue_read_unavailable'] = True
    result['ready'] = (result['identity_ready'] and result['runtime_ready'] and result['scheduler_ready']
                       and result.get('storage_ready', True) and result.get('profiles_ready', True))
    return result


def _check_pbs_queue(result, config, store_factory):
    from cmw.jobs.lifecycle import queue_read_unavailable
    from cmw.jobs.store import Store
    store_type = Store if store_factory is None else store_factory
    for alias, expected in config['queues'].items():
        try:
            observed = store_type(expected['state'], scheduler='pbs').queue_identity()
            if observed != {key: value for key, value in expected.items() if key != 'state'}:
                raise ValueError('Queue identity changed or enrollment is unavailable')
            result['queues'][alias] = observed
        except (OSError, ValueError) as exc:
            result['_unreadable'] = result.get('_unreadable', 0) + int(queue_read_unavailable(exc))
            result['identity_errors'].append(f'{alias}: {exc}')


def check_pbs_submission(config, storage_alias, profile_alias, *, storage_provider=None):
    """The storage and profile pins one submission names; its request already checked the node."""
    result = {'errors': []}
    _check_pbs_dependencies(result, {storage_alias: config['storages'][storage_alias]},
                            {profile_alias: config['profiles'][profile_alias]}, storage_provider)
    result['ready'] = result['storage_ready'] and result['profiles_ready']
    return result


def _check_pbs_dependencies(result, storages, profiles, storage_provider):
    result.update(storage_ready=True, profiles_ready=True, storages={}, profiles={})
    for alias, expected in storages.items():
        observed = (check_storage(expected, network=True) if storage_provider is None
                    else storage_provider(expected))
        result['storages'][alias] = observed
        if observed.get('ready') is not True:
            result['storage_ready'] = False
            result['errors'].append(f'{alias}: {observed.get("error", "Storage unavailable")}')
    for alias, profile in profiles.items():
        try:
            _require_pins_current(profile, STATFS)
            result['profiles'][alias] = {'ready': True, 'error': None}
        except (OSError, ValueError, KeyError) as exc:
            result['profiles_ready'] = False
            result['profiles'][alias] = {'ready': False, 'error': str(exc)}
            result['errors'].append(f'{alias}: {exc}')


def _require_pins_current(profile, kind=DEVICE):
    for expected in [profile['runner_identity'], *profile['dependencies']]:
        if _file_identity(expected['path'], kind) != expected:
            raise ValueError('Pinned runner/dependency identity changed')
    if not os.access(profile['runner'], os.R_OK if profile['engine'] == 'Multiwfn' else os.X_OK):
        raise ValueError('Pinned runner is no longer executable')


def check_node(config, *, host_provider=None, runtime_provider=None,
               storage_provider=None, store_factory=None, operation=None, queue_alias=None,
               profile_aliases=None, storage_aliases=None, runtime_verifier=None,
               runtime_request=None, runtime_response=False):
    """Observe readiness; missing storage does not erase independent queue evidence."""
    from cmw.jobs.store import Store
    _validate_config(config)
    if config.get('kind') == 'pbs':
        return _check_pbs(config, host_provider=host_provider, runtime_provider=runtime_provider,
                          operation=operation, queue_alias=queue_alias, runtime_verifier=runtime_verifier,
                          runtime_request=runtime_request, runtime_response=runtime_response,
                          storage_provider=storage_provider, store_factory=store_factory)
    scoped = operation is not None
    if scoped:
        from .protocol import OPERATIONS
        if operation not in OPERATIONS | {'execution'} or queue_alias not in config['queues']:
            raise ValueError('Scoped readiness requires a supported operation and enrolled queue')
    elif profile_aliases is not None or storage_aliases is not None:
        raise ValueError('Dependency scope requires an explicit owning operation')
    profiles = config['profiles'] if not scoped else {
        alias: config['profiles'][alias] for alias in (profile_aliases or ())}
    storages = config['storages'] if not scoped else {
        alias: config['storages'][alias] for alias in (storage_aliases or ())}
    result = {'ready': False, 'identity_ready': True, 'runtime_ready': True,
              'storage_ready': True, 'profiles_ready': True, 'identity_errors': [],
              'runtime_errors': [], 'errors': [], 'host': None, 'runtime': None,
              'queues': {}, 'storages': {}, 'profiles': {}}
    _observe_host(result, config, host_provider)
    _observe_runtime(result, config, operation=operation, runtime_provider=runtime_provider,
                     runtime_verifier=runtime_verifier, runtime_request=runtime_request,
                     runtime_response=runtime_response)
    store_type = Store if store_factory is None else store_factory
    unreadable_queues = 0
    queues = {queue_alias: config['queues'][queue_alias]} if scoped else config['queues']
    for alias, expected in queues.items():
        try:
            observed = store_type(expected['state']).queue_identity()
            if observed != {key: value for key, value in expected.items() if key != 'state'}:
                raise ValueError('Queue identity changed or enrollment is unavailable')
            result['queues'][alias] = observed
        except (OSError, ValueError, RuntimeError) as exc:
            from cmw.jobs.lifecycle import queue_read_unavailable
            if queue_read_unavailable(exc):
                unreadable_queues += 1
            result['identity_errors'].append(f'{alias}: {exc}')
    if scoped:
        # Operation dependencies are derived on the owner, never a wire skip list.
        # Observation is not execution preflight: never hash runner payloads or
        # touch unrelated queue/storage roots to explain one selected endpoint.
        result['storage_ready'] = True if storages else None
        result['profiles_ready'] = True if profiles else None
        result['coverage'] = {'operation': operation, 'queue': queue_alias,
                              'storage': sorted(storages) if storages else 'NOT_CHECKED',
                              'profiles': sorted(profiles) if profiles else 'NOT_CHECKED'}
    for alias, expected in storages.items():
        observed = (check_storage(expected) if storage_provider is None else storage_provider(expected))
        result['storages'][alias] = observed
        if observed.get('ready') is not True:
            result['storage_ready'] = False
            result['errors'].append(f'{alias}: {observed.get("error", "Storage unavailable")}')
    for alias, profile in profiles.items():
        interpreter = interpreter_observation(profile, verify=True)
        try:
            if interpreter['status'] == 'mismatch':
                raise ValueError(interpreter['error'])
            if profile['engine'] == 'VASP':
                from cmw.periodic.vasp.runner_compatibility import toolchain_sources
                pinned = {item['path'] for item in profile['dependencies']}
                if any(str(path) not in pinned for path in toolchain_sources(profile['runner'])):
                    raise ValueError('VASP toolchain dependency is not pinned')
            _require_pins_current(profile)
            result['profiles'][alias] = {'ready': True, 'error': None, 'runner_interpreter': interpreter}
        except (OSError, ValueError, KeyError) as exc:
            result['profiles_ready'] = False
            result['profiles'][alias] = {'ready': False, 'error': str(exc), 'runner_interpreter': interpreter}
            result['errors'].append(f'{alias}: {exc}')
    result['identity_ready'] = not result['identity_errors']
    result['runtime_ready'] = not result['runtime_errors']
    result['errors'] += result['identity_errors'] + result['runtime_errors']
    if unreadable_queues and unreadable_queues == len(result['errors']):
        result['queue_read_unavailable'] = True
    required = ('identity_ready', 'runtime_ready') + (('storage_ready',) if storages else ()) + (('profiles_ready',) if profiles else ())
    result['ready'] = all(result[key] for key in required)
    return result
