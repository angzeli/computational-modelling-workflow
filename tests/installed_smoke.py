"""Copied outside the checkout to test a fresh installation and owned fake jobs.

Only synthetic test helpers accompany this file. Its observers use fixture PIDs
and fixed idle host samples; every cmw module comes from the installation under test.
"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tests.python_fixture import vasp_environment
import time
from unittest.mock import patch

import cmw
from cmw.jobs import runtime
from cmw.jobs.ownership import owner_alive
from cmw.jobs.store import ACTIVE, Store
from tests.jobs.isolated_runtime import environment, install
from tests.jobs.lifecycle_evidence import capture


def wait_for(predicate, seconds=12):
    deadline = time.monotonic()+seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError('Installed synthetic lifecycle timed out')


def command(argv, expected=0):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=15, env=environment())
    assert result.returncode == expected, (argv, result.returncode, result.stderr[-4000:])
    return result.stdout+result.stderr


def structure_extra_absent_surface(root, cli):
    """Core installs omit ASE/Gemmi: structure and VASP result commands refuse with an install hint."""
    from tests.periodic.vasp.result_fixtures import write_run
    root.mkdir()
    absent = [name for name in ('ase', 'gemmi', 'scipy', 'matplotlib') if importlib.util.find_spec(name) is not None]
    assert not absent, absent
    molecule, cif, scratch, run = root/'molecule.xyz', root/'ordered.cif', root/'scratch', root/'run'
    molecule.write_text('2\nsynthetic\nH 0 0 0\nH 0 0 0.74\n')
    cif.write_text('data_synthetic\n')
    scratch.mkdir()
    run.mkdir()
    write_run(run)
    before = sorted(str(path) for path in root.rglob('*'))
    publication = ['--scratch-root', str(scratch), '--record-directory', 'record', '--json']
    cases = {
        'embed-molecule': ([cli, 'structure', 'embed-molecule', '--input', str(molecule),
                            '--output', str(root/'embedded.POSCAR'), *publication], 2),
        'import-cif': ([cli, 'structure', 'import-cif', '--input', str(cif),
                        '--output', str(root/'imported.POSCAR'), *publication], 2),
        'xyz-to-poscar': ([cli, 'structure', 'xyz-to-poscar', str(molecule), '--output', str(root/'converted.POSCAR')], 64),
        'inspect-result': ([cli, 'vasp', 'inspect-result', str(run)], 2),
    }
    for name, (argv, code) in cases.items():
        output = command(argv, expected=code)
        assert 'DEPENDENCY_MISSING' in output and '[structure]' in output, (name, output[-2000:])
    assert sorted(str(path) for path in root.rglob('*')) == before
    return {'refused_with_install_hint': sorted(cases), 'written': False}


def annotation_surface(root):
    """Exercise installed annotation commands against one held, inert job."""
    root.mkdir()
    state_root = root/'state'
    cli = [sys.executable, '-m', 'tests.jobs.isolated_runtime', 'cli',
           'jobs', '--state', str(state_root)]
    refused = json.loads(command([*cli, 'annotate', 'J1.1', '--note', 'missing', '--json'], expected=2))
    assert refused['code'] == 'JOBS_ERROR' and not state_root.exists()
    name = 'Installed annotation fixture 備註 [literal]'
    original = 'First line: q/p/h/x/o/l/b/n\n第二行 [literal]'
    job = json.loads(command([*cli, 'add', '--name', name, '--cwd', str(root),
                              '--hold', '--note', original, '--json', '--',
                              sys.executable, '-c', 'raise AssertionError("held fixture must not run")']))
    assert job['note'] == original and job['status'] == 'Hold'
    job_id = job['display_id']
    status = command([*cli, 'status'])
    assert 'NAME' in status and name in status
    saved = json.loads(command([*cli, 'show', job_id, '--json']))
    assert saved['name'] == name and saved['note'] == original
    assert json.loads(command([*cli, 'show', job_id]))['note'] == original
    updated = json.loads(command([*cli, 'annotate', job_id, '--note', 'Updated\nUnicode 繁體',
                                  '--expected-revision', str(saved['note_revision']), '--json']))
    assert updated['note'] == 'Updated\nUnicode 繁體'
    assert updated['note_revision'] == saved['note_revision']+1
    stale = json.loads(command([*cli, 'annotate', job_id, '--note', 'stale',
                                '--expected-revision', str(saved['note_revision']), '--json'], expected=2))
    assert stale['code'] == 'JOBS_ERROR'
    cleared = json.loads(command([*cli, 'annotate', job_id, '--clear-note', '--json']))
    assert cleared['note'] == '' and cleared['note_revision'] == updated['note_revision']+1
    final = json.loads(command([*cli, 'status', '--json']))
    assert final['jobs'][0]['note'] == '' and final['jobs'][0]['status'] == 'Hold'
    assert final['jobs'][0]['attempt_id'] == job['attempt_id']
    assert not final['controller']['online'] and not final['controller']['dispatch']
    return {'add_show_replace_clear': 'PASS', 'expected_revision_conflict': 'PASS',
            'human_name_and_json': 'PASS', 'controller': 'offline', 'held_fixture_executed': False}


def lifecycle(root, mode):
    root.mkdir()
    store = Store(root/'state')
    gates, owners = [], []
    started = time.time()
    with install():
        try:
            if mode == 'bounded-sharing':
                store.configure_sharing(mode, cpu_budget=2, memory_gib=2,
                                        cpu_reserve=0, min_available_gib=0)
            for index in range(2):
                cwd = root/str(index)
                cwd.mkdir()
                gate, ready = cwd/'release', cwd/'ready'
                gates.append(gate)
                code = ("from pathlib import Path; import time; "
                        f"Path({str(ready)!r}).touch(); gate=Path({str(gate)!r}); "
                        "deadline=time.monotonic()+15\n"
                        "while not gate.exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                        "assert gate.exists(), 'fixture deadline exceeded'\n")
                declaration = {}
                if mode == 'bounded-sharing':
                    declaration = ({'role': 'auxiliary', 'independent': True,
                                    'resource_contract': 'trusted-declared'} if index
                                   else {'allow_auxiliary': True})
                store.add(argv=[sys.executable, '-c', code], cwd=cwd,
                          name=f'installed-synthetic-{index}', cpus=1, memory_gib=1, **declaration)
            runtime.start(store)
            wait_for(lambda: (root/'0/ready').exists())
            if mode == 'bounded-sharing':
                wait_for(lambda: (root/'1/ready').exists())
                assert [job['status'] for job in store.snapshot()['jobs']] == ['Run', 'Run']
            else:
                assert not (root/'1/ready').exists()
                assert store.snapshot()['jobs'][1]['status'] == 'Queue'
            running = store.snapshot()['jobs'][0]
            note = 'Installed annotation while the same synthetic attempt runs'
            store.annotate(running['id'], note, expected_revision=running['note_revision'],
                           expected_attempt_id=running['attempt_id'])
            after_note = store.snapshot()['jobs'][0]
            assert after_note['status'] == 'Run' and after_note['group'] == running['group']
            assert after_note['attempt_id'] == running['attempt_id']
            for gate in gates:
                gate.touch()
            wait_for(lambda: all(job['status'] == 'Done' for job in store.snapshot()['jobs']))
            state = store.snapshot()
            if mode == 'sequential':
                assert state['jobs'][0]['finished_at'] <= state['jobs'][1]['started_at']
            assert state['schema'] == 2
            assert state['jobs'][0]['note'] == note
        except BaseException as exc:
            try:
                capture(store, root/'failure', outcome=str(exc), started_at=started)
            except Exception as capture_error:
                print(f'Additional failure capture unavailable: {capture_error}', file=sys.stderr)
            raise
        finally:
            for gate in gates:
                gate.touch()
            if store.path.exists():
                store.dispatch(False)
                state = store.snapshot()
                owners = [state['controller'].get('owner')]
                for job in state['jobs']:
                    owners.extend((job.get('worker'), job.get('group')))
                try:
                    wait_for(lambda: not any(job['status'] in ACTIVE for job in store.snapshot()['jobs']))
                finally:
                    state = store.snapshot()
                    owners.append(state['controller'].get('owner'))
                    for job in state['jobs']:
                        owners.extend((job.get('worker'), job.get('group')))
                    runtime.stop(store)
                    try:
                        for process in list(runtime._CHILDREN):
                            process.wait(timeout=8)
                    finally:
                        runtime.reap_detached()
                        wait_for(lambda: not any(owner_alive(owner) for owner in owners if owner))
                assert not store.snapshot()['controller']['online']
                assert not runtime._CHILDREN
    return {'mode': mode, 'statuses': ['Done', 'Done'], 'live_recorded_owners_after_cleanup': 0}


def preparation_surface(root, cli):
    """Exercise installed preparation commands with invented data, without Jobs."""
    root.mkdir()
    sources, project, scratch = root/'sources', root/'project', root/'scratch'
    for directory in (sources, project, scratch):
        directory.mkdir()
    library = sources/'library'
    (library/'H').mkdir(parents=True)
    potential = library/'H'/'POTCAR'
    potential.write_bytes(b'TITEL = PAW_PBE H 01Jan2001\nVRHFIN = H: invented\n'
                          b'ENTIRELY INVENTED TEST DATA\nEnd of Dataset\n')
    structure = sources/'source.POSCAR'
    structure.write_text('invented two-block model\n1\n6 0 0\n0 6 0\n0 0 6\n'
                         'H H\n1 1\nDirect\n0 0 0\n0.5 0.5 0.5\n')
    molecule = sources/'molecule.xyz'
    molecule.write_text('2\ninvented molecule\nH 0 0 0\nH 0 0 0.75\n')
    periodic_xyz = sources/'periodic.xyz'
    periodic_xyz.write_text('1\nLattice="6 0 0 0 6 0 0 0 6" pbc="T T T"\nH 0 0 0\n')
    cif = sources/'ordered.cif'
    cif.write_text('data_synthetic\n_cell_length_a 6\n_cell_length_b 7\n_cell_length_c 8\n'
                   '_cell_angle_alpha 90\n_cell_angle_beta 90\n_cell_angle_gamma 90\n'
                   "_space_group_name_H-M_alt 'P -1'\n_space_group_IT_number 2\n"
                   'loop_\n_space_group_symop_id\n_space_group_symop_operation_xyz\n'
                   "1 'x,y,z'\n2 '-x,-y,-z'\n"
                   'loop_\n_atom_site_label\n_atom_site_type_symbol\n_atom_site_fract_x\n'
                   '_atom_site_fract_y\n_atom_site_fract_z\n_atom_site_occupancy\n'
                   'H1 H 0.1 0.2 0.3 1\n')
    profile = {
        'name': 'invented-smoke-profile',
        'incar': {'GGA': 'PE', 'ENCUT': 300, 'PREC': 'Normal', 'ISPIN': 1,
                  'ISMEAR': 0, 'SIGMA': 0.05, 'EDIFF': 1e-5, 'NELM': 20,
                  'ALGO': 'Normal', 'ISTART': 0, 'ICHARG': 2},
        'kpoints': {'mode': 'Gamma', 'mesh': [1, 1, 1], 'shift': [0, 0, 0]},
        'potentials': {'root': 'library', 'variants': {'H': 'H'},
                       'requirements': {'family': 'PAW_PBE'}},
    }
    specs = {}
    for mode in ('static', 'fixed-cell-relaxation'):
        specification = {'schema_version': 1, 'calculation': mode,
                         'structure': 'source.POSCAR', 'profile': profile}
        if mode == 'fixed-cell-relaxation':
            specification['overrides'] = {'incar': {'IBRION': 2, 'NSW': 3, 'EDIFFG': -0.05, 'POTIM': 0.5}}
        path = sources/(mode+'.json')
        path.write_text(json.dumps(specification))
        specs[mode] = path
    source_snapshot = {path: path.read_bytes() for path in sources.rglob('*') if path.is_file()}
    queue = root/'unexpected-jobs-state'
    child_env = dict(os.environ)
    child_env.pop('PYTHONPATH', None)
    child_env.update(PYTHONDONTWRITEBYTECODE='1', CMW_JOBS_STATE=str(queue))
    guard = '''import sys
def forbid(*args, **kwargs):
    raise AssertionError("Preparation attempted execution or Jobs mutation")
def audit(event, args):
    if event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork"}:
        forbid()
sys.addaudithook(audit)
from cmw.jobs.store import Store
from cmw.jobs import runtime
Store.add = forbid
runtime.start = runtime.stop = forbid
from cmw.cli import main
raise SystemExit(main(sys.argv[1:]))
'''

    def invoke(arguments, expected=0, guarded=False):
        prefix = [sys.executable, '-c', guard] if guarded else [cli]
        result = subprocess.run([*prefix, *map(str, arguments)], cwd=project, env=child_env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == expected, (arguments, result.returncode,
                                                result.stdout[-4000:], result.stderr[-4000:])
        assert not queue.exists(), 'Preparation unexpectedly created Jobs state'
        return json.loads(result.stdout)

    standalone = project/'standalone.POTCAR'
    potcar_args = ['vasp', 'potcar', 'build', structure, '--potcar-root', library,
                  '--output', standalone, '--strict-identity', '--json']
    preview = invoke([*potcar_args, '--dry-run'])
    assert not preview['written'] and not standalone.exists()
    built = invoke(potcar_args)
    assert built['written'] and built['selection']['species'] == ['H', 'H']
    checked = invoke(['vasp', 'potcar', 'check', structure, '--potcar', standalone,
                      '--strict-identity', '--json'])
    assert checked['identity_valid'] and checked['dataset_count'] == 2
    assert checked['library_release']['basis'] == 'unestablished'

    bundles = {}
    for mode, spec in specs.items():
        output, record_dir = project/mode, scratch/mode
        arguments = ['vasp', 'prepare', '--spec', spec, '--output', output,
                     '--scratch-root', scratch, '--record-directory', mode, '--json']
        planned = invoke([*arguments, '--dry-run'])
        assert planned['dry_run'] and not output.exists() and not record_dir.exists()
        invoke(arguments)
        assert {path.name for path in output.iterdir()} == {'INCAR', 'KPOINTS', 'POSCAR', 'POTCAR'}
        assert (output/'POSCAR').read_bytes() == source_snapshot[structure]
        record = record_dir/'preparation.json'
        assert record.is_file()
        assessment = invoke(['vasp', 'check-inputs', output, '--preparation-record', record, '--json'])
        assert assessment['status'] == 'valid'
        assert invoke(['vasp', 'check-inputs', output, '--json'])['status'] == 'valid'
        bundles[mode] = output
    invoke(['vasp', 'prepare', '--spec', specs['static'], '--output', project/'guarded-static',
            '--scratch-root', scratch, '--record-directory', 'guarded-static', '--json'], guarded=True)

    for case in ('invalid', 'unsupported'):
        directory = project/case
        directory.mkdir()
        for source in bundles['static'].iterdir():
            (directory/source.name).write_bytes(source.read_bytes())
        if case == 'invalid':
            (directory/'POSCAR').write_text('malformed POSCAR\n')
        else:
            (directory/'KPOINTS').write_text('invented line path\n2\nLine-mode\nReciprocal\n0 0 0\n0.5 0 0\n')
        before = {path.name: path.read_bytes() for path in directory.iterdir()}
        assessment = invoke(['vasp', 'check-inputs', directory, '--json'], expected=1 if case == 'invalid' else 2)
        assert assessment['status'] == case
        assert {path.name: path.read_bytes() for path in directory.iterdir()} == before

    embedding_dir = project/'embedding'
    embedding_dir.mkdir()
    embedded = embedding_dir/'POSCAR'
    embed_args = ['structure', 'embed-molecule', '--input', molecule, '--output', embedded,
                  '--scratch-root', scratch, '--record-directory', 'embedding', '--json']
    invoke([*embed_args, '--dry-run'])
    assert not embedded.exists() and not (scratch/'embedding').exists()
    invoke(embed_args)
    assert {path.name for path in embedding_dir.iterdir()} == {'POSCAR'}
    embedding = json.loads((scratch/'embedding'/'preparation.json').read_text())
    assert embedding['record_kind'] == 'molecular-embedding'
    assert embedding['mapping']['poscar_to_original'] == {'0': 0, '1': 1}
    invoke(embed_args, expected=2)
    invoke(['structure', 'embed-molecule', '--input', periodic_xyz, '--output', embedding_dir/'periodic.POSCAR',
            '--scratch-root', scratch, '--record-directory', 'periodic-unsupported', '--json'], expected=2)
    assert not (embedding_dir/'periodic.POSCAR').exists()
    assert not (scratch/'periodic-unsupported').exists()

    import_dir = project/'cif-import'
    import_dir.mkdir()
    imported_poscar = import_dir/'POSCAR'
    import_args = ['structure', 'import-cif', '--input', cif, '--output', imported_poscar,
                   '--scratch-root', scratch, '--record-directory', 'cif-import',
                   '--block', 'synthetic', '--json']
    planned = invoke([*import_args, '--dry-run'])
    assert planned['dry_run'] and not imported_poscar.exists() and not (scratch/'cif-import').exists()
    imported = invoke(import_args, guarded=True)
    assert {path.name for path in import_dir.iterdir()} == {'POSCAR'}
    import_record = scratch/'cif-import'/'preparation.json'
    assert {path.name for path in import_record.parent.iterdir()} == {'preparation.json'}
    assert imported['record_kind'] == 'periodic-structure-import'
    assert imported['publication']['state'] == 'complete'
    assert imported['structure']['structure_id'] == planned['structure']['structure_id']
    assert len(imported['structure']['atoms']) == 2
    assert {item['source_site_index'] for item in imported['structure']['atoms']} == {0}
    assert {item['expanded_index'] for item in imported['structure']['atoms']} == {0, 1}
    assert imported['structure']['cell'][0] == [6.0, 0.0, 0.0]
    invoke(import_args, expected=2)

    # This specification is outside the calculation inputs and uses the
    # previously accepted profile with a separately identified import record.
    imported_spec = root/'imported-static.json'
    imported_profile = {**profile, 'potentials': {**profile['potentials'], 'root': str(library)}}
    imported_spec.write_text(json.dumps({'schema_version': 1, 'calculation': 'static',
                                        'structure': str(imported_poscar), 'profile': imported_profile,
                                        'source_record': str(import_record)}))
    imported_bundle = project/'imported-static'
    prepared = invoke(['vasp', 'prepare', '--spec', imported_spec, '--output', imported_bundle,
                       '--scratch-root', scratch, '--record-directory', 'imported-static',
                       '--json'], guarded=True)
    assert {path.name for path in imported_bundle.iterdir()} == {'INCAR', 'KPOINTS', 'POSCAR', 'POTCAR'}
    assert (imported_bundle/'POSCAR').read_bytes() == imported_poscar.read_bytes()
    assert 'periodic_structure_import' in {source['role'] for source in prepared['sources']}
    assert {path.name for path in (scratch/'imported-static').iterdir()} == {'preparation.json'}
    assert invoke(['vasp', 'check-inputs', imported_bundle, '--preparation-record',
                   scratch/'imported-static'/'preparation.json', '--json'])['status'] == 'valid'
    assert not list(project.rglob('preparation.json'))
    assert not list(project.rglob('atom_mapping.json'))
    assert not list(project.rglob('conversion_metadata.json'))
    assert {path: path.read_bytes() for path in sources.rglob('*') if path.is_file()} == source_snapshot
    assert not queue.exists()
    return {'potcar_identity_preview_build_check': 'PASS', 'input_checker': 'PASS',
            'static_and_fixed_cell': 'PASS', 'four_files_and_scratch_only_records': 'PASS',
            'molecular_embedding': 'PASS', 'invalid_and_unsupported': 'PASS',
            'ordered_cif_import_and_preparation_lineage': 'PASS',
            'sources_unchanged': 'PASS', 'execution_and_jobs_guard': 'PASS',
            'pythonpath_removed': True}


def result_surface(root, cli):
    """Exercise native evidence and saved runner records without execution."""
    from cmw.core.artifacts import EnergyArtifact, StructureArtifact, artifact_from_dict
    from cmw.core.preparation_publication import PublicationError
    from cmw.core.provenance import stable_hash
    from cmw.periodic.vasp.result_finalization import finalize_result
    from tests.periodic.vasp.result_case import make_case, write_json
    from tests.periodic.vasp.runner_case import add_runner

    root.mkdir()
    cases = {'static': make_case(root/'static'),
             'constrained': make_case(root/'constrained', relaxation=True, constrained=True),
             'external-record': make_case(root/'external-record', relaxation=True, constrained=True)}
    external = cases['external-record']
    add_runner(external['root'], external['run'], external['spec']['execution'])
    write_json(external['spec_path'], external['spec'])
    strict = make_case(root/'strict-force', relaxation=True, constrained=True)
    strict['policy']['force'] = {'criterion': 'explicit', 'scope': 'free',
                                'threshold_ev_per_angstrom': 0.001}
    strict['spec']['policy_id'] = stable_hash(strict['policy'])
    write_json(strict['policy_path'], strict['policy'])
    write_json(strict['spec_path'], strict['spec'])
    all_cases = [*cases.values(), strict]
    protected = {path: path.read_bytes() for case in all_cases
                 for path in case['root'].rglob('*') if path.is_file()}
    queue = root/'unexpected-jobs-state'
    child_env = dict(os.environ)
    child_env.pop('PYTHONPATH', None)
    child_env.update(PYTHONDONTWRITEBYTECODE='1', CMW_JOBS_STATE=str(queue))
    guard = '''import sys
def forbid(*args, **kwargs):
    raise AssertionError("Result evidence attempted execution or mutable Jobs access")
def audit(event, args):
    if event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork"}:
        forbid()
sys.addaudithook(audit)
from cmw.jobs.store import Store
from cmw.jobs import runtime
Store.__init__ = Store.add = forbid
runtime.start = runtime.stop = forbid
from cmw.cli import main
raise SystemExit(main(sys.argv[1:]))
'''

    def invoke(arguments, expected=0, *, guarded=False, as_json=True):
        prefix = [sys.executable, '-c', guard] if guarded else [cli]
        result = subprocess.run([*prefix, *map(str, arguments)], cwd=root, env=child_env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == expected, (arguments, result.returncode,
                                               result.stdout[-4000:], result.stderr[-4000:])
        assert not queue.exists(), 'Result evidence unexpectedly created Jobs state'
        if not as_json:
            return result.stdout
        def invalid_constant(value):
            raise AssertionError('Nonfinite JSON literal: '+value)
        return json.loads(result.stdout, parse_constant=invalid_constant)

    for name, case in cases.items():
        diagnostic = ['vasp', 'inspect-result', case['run']]
        evidence = invoke([*diagnostic, '--json'], guarded=True)
        assert evidence['status'] == 'inspected' and evidence['policy_assessment'] is None
        assert evidence['execution']['exit_code'] is None
        assert evidence['selected_segment']['termination']['normal_footer']
        assert evidence['electronic_table_correspondence'] == 'matched'
        assert evidence['coverage']['full_electronic_history']
        human = invoke(diagnostic, as_json=False)
        assert 'Process exit: unobserved' in human and 'Native electronic convergence:' in human
        assert 'Numeric electronic convergence:' in human and 'Policy ' not in human
        assessment_args = [*diagnostic, '--policy', case['policy_path'], '--spec', case['spec_path']]
        accepted = invoke([*assessment_args, '--json'])
        assert accepted['policy_assessment']['status'] == 'PASS'
        assert accepted['binding']['valid']
        assert accepted['binding']['execution']['status'] == 'eligible'
        if name == 'external-record':
            execution = accepted['binding']['execution']
            assert execution['binding']['wrapper_cwd'] != execution['binding']['payload_cwd']
            assert set(execution['runner']['input_identities']) == {'INCAR', 'POSCAR', 'KPOINTS', 'POTCAR'}
        assert 'Policy '+case['policy']['name']+': PASS' in invoke(assessment_args, as_json=False)
        if name == 'constrained':
            forces = accepted['endpoint']['force_summary']
            assert forces['free']['count'] == forces['fixed']['count'] == 1
            assert forces['fixed']['maximum_norm'] == .5
            assert forces['free']['maximum_norm'] < .02
        finalize_args = ['vasp', 'finalize-result', case['run'], '--policy', case['policy_path'],
                         '--spec', case['spec_path'], '--scratch-root', case['scratch'],
                         '--record-directory', 'accepted', '--json']
        preview = invoke([*finalize_args, '--dry-run'])
        assert preview['publication']['state'] == 'preview'
        assert list(case['scratch'].iterdir()) == []
        record = invoke(finalize_args, guarded=True)
        assert record['publication']['state'] == 'complete'
        assert record['artifact_bundle']['status'] == 'FINALIZED'
        assert record['artifact_bundle']['artifact_count'] == 1
        artifact = artifact_from_dict(record['artifact_bundle']['artifacts'][0])
        assert artifact.validation.passed
        if name == 'static':
            assert isinstance(artifact, EnergyArtifact)
            assert artifact.metadata['energy_kind'] == 'sigma_to_zero'
            assert artifact.metadata['energy']['value'] == -2.995
        else:
            assert isinstance(artifact, StructureArtifact)
            assert artifact.charge is None and artifact.multiplicity is None
            assert artifact.metadata['periodic_geometry']['constraints'] == [[True]*3, [False]*3]
            assert artifact.metadata['periodic_geometry']['cartesian'][0][0] == .54
        record_path = case['scratch']/'accepted'/'finalization.json'
        assert {path.name for path in record_path.parent.iterdir()} == {'finalization.json'}
        assert json.loads(record_path.read_text()) == record
        checked = invoke(['vasp', 'verify-result-record', record_path, '--policy', case['policy_path'], '--json'])
        assert checked['valid'] and checked['artifacts'][0]['artifact_id'] == artifact.artifact_id
        invoke(finalize_args, expected=2)

    unknown = invoke(['vasp', 'inspect-result', cases['static']['run'], '--policy',
                      cases['static']['policy_path'], '--json'], expected=2)
    assert unknown['policy_assessment']['status'] == 'UNKNOWN'
    rejected = invoke(['vasp', 'inspect-result', strict['run'], '--policy', strict['policy_path'],
                       '--spec', strict['spec_path'], '--json'], expected=1)
    assert rejected['policy_assessment']['status'] == 'FAIL'
    refusal = invoke(['vasp', 'finalize-result', strict['run'], '--policy', strict['policy_path'],
                      '--spec', strict['spec_path'], '--scratch-root', strict['scratch'],
                      '--record-directory', 'refused', '--json'], expected=2)
    assert refusal['code'] == 'FINALIZATION_REFUSED' and not list(strict['scratch'].iterdir())

    # A revalidation failure after Scratch intent must retain a failed record,
    # never publish an accepted artifact bundle as a completed finalization.
    case = cases['static']
    with (patch('subprocess.Popen', side_effect=AssertionError('must not launch')),
            patch('cmw.jobs.store.Store', side_effect=AssertionError('must not open Jobs')),
            patch('cmw.periodic.vasp.result_finalization.revalidate_sources', return_value={'valid': False})):
        try:
            finalize_result(case['run'], policy_path=case['policy_path'], spec_path=case['spec_path'],
                            scratch_root=case['scratch'], record_directory='failed-publication')
        except PublicationError as error:
            assert error.code == 'PUBLICATION_FAILED' and not error.incomplete
        else:
            raise AssertionError('Failed source revalidation unexpectedly finalized')
    failed_path = case['scratch']/'failed-publication'/'finalization.json'
    assert json.loads(failed_path.read_text())['publication']['state'] == 'failed'
    assert invoke(['vasp', 'verify-result-record', failed_path, '--json'], expected=2)['valid'] is False

    for case in all_cases:
        assert {path.name for path in case['inputs'].iterdir()} == {'INCAR', 'KPOINTS', 'POSCAR', 'POTCAR'}
        assert not list(case['run'].glob('*finalization*'))
        assert not list(case['inputs'].glob('*finalization*'))
        assert {path for path in case['state'].rglob('*') if path.is_file()} <= set(protected)
    assert all(path.read_bytes() == data for path, data in protected.items())
    new_files = {path for path in root.rglob('*') if path.is_file()} - set(protected)
    assert new_files == {case['scratch']/'accepted'/'finalization.json' for case in cases.values()} | {failed_path}
    assert not queue.exists()
    return {'static_and_constrained_native_evidence': 'PASS', 'explicit_policy_pass_fail_unknown': 'PASS',
            'core_energy_and_periodic_structure_artifacts': 'PASS', 'dry_run_and_scratch_only_finalization': 'PASS',
            'record_reuse_and_no_clobber': 'PASS', 'failed_publication_semantics': 'PASS',
            'explicit_external_runner_binding': 'PASS',
            'sources_four_inputs_and_saved_jobs_unchanged': 'PASS', 'execution_and_jobs_guard': 'PASS',
            'pythonpath_removed': True}


def runner_interface_surface(root, cli):
    """Exercise installed static diagnostics without importing a runner."""
    root.mkdir()
    scripts = root/'port'/'scripts'
    scripts.mkdir(parents=True)
    runner = scripts/'run-vasp.sh'
    runner.write_text('#!/usr/bin/env bash\nset -euo pipefail\n. "$(dirname -- "$0")/environment.sh"\nexec "${CMW_MANAGED_PYTHON:-python3}" -B "$PORT_ROOT/scripts/run_vasp.py" "$@"\n')
    (scripts/'environment.sh').write_text(vasp_environment())
    for name in ('launch.py', 'observables.py'):
        (scripts/name).write_text('# Inert synthetic source declaration\n')
    options = ['--input', '--output', '--binary', '--ranks', '--ncore', '--kpar', '--mpi-mode', '--restart', '--timeout', '--stop-before']
    source = 'import argparse\ndef parser():\n    p = argparse.ArgumentParser()\n'
    source += ''.join('    p.add_argument('+repr(option)+')\n' for option in options)
    managed = '    p.add_argument("--managed-foreground", action="store_true")\n'
    module = scripts/'run_vasp.py'
    inputs = root/'inputs'; inputs.mkdir()
    output = root/'never-created'
    arguments = ['--input',str(inputs),'--output',str(output),'--binary','std','--ranks','2','--ncore','1','--kpar','1','--mpi-mode','native','--restart','none','--timeout','60','--stop-before','0','--managed-foreground']
    env = dict(os.environ); env.pop('PYTHONPATH',None)
    state = root/'unexpected-jobs-state'; env['CMW_JOBS_STATE'] = str(state)
    for declaration, expected, status in ((managed,0,'COMPATIBLE'),('',2,'INCOMPATIBLE')):
        module.write_text(source+declaration+'    return p\n')
        before = {path:path.read_bytes() for path in scripts.iterdir()}
        result = subprocess.run([cli,'vasp','check-runner','--runner',str(runner),'--json','--',*arguments],env=env,cwd=root,capture_output=True,text=True,timeout=30)
        assert result.returncode == expected, (result.stdout,result.stderr)
        report = json.loads(result.stdout)
        assert report['interface_compatibility']['status'] == status
        if expected:
            assert any('managed-foreground' in item for item in report['missing_requirements'])
        assert not state.exists()
        assert report['managed_lifecycle_qualification']['status'] == 'NOT_ESTABLISHED'
        assert report['result_binding_qualification']['status'] == 'NOT_ESTABLISHED'
        assert report['side_effects_performed'] == []
        assert before == {path:path.read_bytes() for path in scripts.iterdir()}
        assert not output.exists()
    return {'declared_compatible_and_missing_option': 'PASS', 'qualified_runtime': False, 'pythonpath_removed': True}


def handoff_surface(root, cli):
    """Installed producer/consumer composition with genuine owned fake-job receipts.

    The compatible protocol fixture is not the external VASP port. Child runtime
    helpers live beside this copied driver; scientific CLI calls remove PYTHONPATH.
    """
    from contextlib import closing
    import sqlite3
    from tests.periodic.vasp.handoff_case import bind_completed_case, prepare_case

    root.mkdir()
    child_env = dict(os.environ)
    child_env.pop('PYTHONPATH', None)
    rows = []
    for name, relaxation in (('static', False), ('fixed-cell', True)):
        case = prepare_case(root/name, relaxation=relaxation)
        store = Store(case['root']/'state')
        owners = []
        with install():
            try:
                store.add(argv=case['argv'], cwd=case['inputs'], name='installed benign handoff',
                          env={'OMP_NUM_THREADS': '1'})
                runtime.start(store)
                wait_for(lambda: all(j['status'] in {'Done', 'Fail'} for j in store.snapshot()['jobs']))
                state = store.snapshot()
                assert state['jobs'][0]['status'] == 'Done', state['jobs']
                bind_completed_case(case, state, quiet_seconds=2, timeout=5)
                arguments = ['vasp', 'finalize-result', str(case['run']), '--policy', str(case['policy_path']),
                             '--spec', str(case['spec_path']), '--scratch-root', str(case['scratch']),
                             '--record-directory', 'accepted', '--json']
                finalized = subprocess.run([cli, *arguments], cwd=root, env=child_env,
                                           capture_output=True, text=True, timeout=30)
                assert finalized.returncode == 0, (finalized.stdout, finalized.stderr)
                record = json.loads(finalized.stdout)
                assert record['publication']['state'] == 'complete'
                assert record['artifact_bundle']['artifact_count'] == (2 if relaxation else 1)
                record_path = record['publication']['record_path']
                verified = subprocess.run([cli, 'vasp', 'verify-result-record', record_path, '--json'],
                                          cwd=root, env=child_env, capture_output=True, text=True, timeout=30)
                assert verified.returncode == 0, (verified.stdout, verified.stderr)
                assert json.loads(verified.stdout)['valid']
                assert {p.name for p in case['inputs'].iterdir()} == {'INCAR', 'POSCAR', 'POTCAR', 'KPOINTS'}
                rows.append({'case': name, 'job_id': state['jobs'][0]['id'],
                             'attempt_id': state['jobs'][0]['attempt_id'], 'receipt': str(case['receipt']),
                             'finalization_record': record_path, 'reverification': 'PASS'})
            finally:
                if store.path.exists():
                    state = store.snapshot()
                    owners.append(state['controller'].get('owner'))
                    store.dispatch(False)
                    for job in state['jobs']:
                        owners.extend((job.get('worker'), job.get('group')))
                        if job['status'] in {'Run', 'Starting'}:
                            store.change(job['id'], 'cancel', confirm=True)
                    try:
                        wait_for(lambda: not any(j['status'] in ACTIVE for j in store.snapshot()['jobs']))
                    finally:
                        runtime.stop(store)
                        for process in list(runtime._CHILDREN):
                            process.wait(timeout=8)
                        runtime.reap_detached()
                    wait_for(lambda: not any(owner_alive(owner) for owner in owners if owner))
                    assert not store.snapshot()['controller']['online'] and not runtime._CHILDREN
        if name == 'static':
            # Hold the real fixture queue only after its controller has stopped.
            with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
                writer.execute('BEGIN EXCLUSIVE')
                locked = subprocess.run([cli, 'vasp', 'verify-result-record', record_path, '--json'],
                                        cwd=root, env=child_env, capture_output=True, text=True, timeout=30)
            assert locked.returncode == 75, (locked.stdout, locked.stderr)
            verdict = json.loads(locked.stdout)
            assert verdict['status'] == 'UNVERIFIABLE' and verdict['valid'] is None
            assert verdict['artifacts'] == [] and verdict['live_queue']['status'] == 'UNAVAILABLE'
            rows[-1]['locked_queue_exit'] = locked.returncode
    return {'compatible_fixture_only': True, 'actual_external_port_qualified': False,
            'prepared_managed_finalized_reverified': rows, 'cli_pythonpath_removed': True,
            'live_recorded_owners_after_cleanup': 0}


def settle_installed_runtime(output):
    """Fixture setup only: observe a quiet epoch before any runtime binding."""
    from cmw.nodes.identity import runtime_identity
    from tests.periodic.vasp.handoff_case import wait_for_fixture_sources

    root = Path(cmw.__file__).resolve().parent
    def files():
        return sorted(path for path in root.rglob('*') if path.is_file()
            and '__pycache__' not in path.parts and path.suffix not in {'.pyc', '.pyo'}
            and path.name != '.DS_Store')
    def epoch(path):
        value = path.lstat()
        return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]
    paths = files()
    assert 0 < len(paths) <= 4096
    before = {str(path.relative_to(root)): epoch(path) for path in paths}
    assert sum(value[2] for value in before.values()) <= 128 * 1024**2
    initial_bytes = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    report = {'package_origin': str(root), 'quiet_seconds': 12, 'timeout_seconds': 40,
        'file_count': len(paths), 'bytes': sum(value[2] for value in before.values()),
        'scope': 'Pre-binding fixture setup; no refused operation is retried. Metadata actor is unproven.'}
    started = time.monotonic()
    try:
        wait_for_fixture_sources(paths, quiet_seconds=12, timeout=40)
        assert files() == paths, 'Installed package members changed during setup'
        after = {str(path.relative_to(root)): epoch(path) for path in paths}
        report['epoch_deltas'] = [{'path': name, 'before': before[name], 'after': value}
            for name, value in after.items() if before[name] != value]
        changed = [str(path.relative_to(root)) for path in paths
            if hashlib.sha256(path.read_bytes()).hexdigest() != initial_bytes[str(path.relative_to(root))]]
        report['changed_byte_paths'], report['bytes_match'] = changed, not changed
        assert not changed, 'Installed package bytes changed during setup'
        report['runtime'] = runtime_identity()
    except BaseException as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        report['seconds'] = time.monotonic()-started
        output.write_text(json.dumps(report, indent=2)+'\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kind', choices=('core', 'jobs', 'sdist', 'editable'), required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    origin = Path(cmw.__file__).resolve()
    expected = args.source_root.resolve()/'src' if args.kind == 'editable' else Path(sys.prefix).resolve()
    assert origin.is_relative_to(expected), (origin, expected)
    assert not Path.cwd().resolve().is_relative_to(args.source_root.resolve())
    assert Path(runtime.__file__).with_name('payload.sh').is_file()
    assert 'textual' not in sys.modules and 'rich' not in sys.modules
    assert (importlib.util.find_spec('textual') is not None) == (args.kind != 'core')
    assert (importlib.util.find_spec('rich') is not None) == (args.kind != 'core')
    structure = args.kind != 'core'
    assert (importlib.util.find_spec('ase') is not None) == structure
    assert (importlib.util.find_spec('gemmi') is not None) == structure
    if structure:  # The extra makes the ASE-backed converter importable.
        importlib.import_module('cmw.structure.conversion')
    setup = (settle_installed_runtime(args.output/'runtime-setup.json')
             if os.environ.get('CMW_ARTIFACT_QUIET') == '1' else None)
    from tests.nodes.bytecode_acceptance import installed_bytecode_surface
    stock = None
    if args.kind == 'core':
        from tests.nodes.stock_bytecode_acceptance import installed_stock_surface
        stock = installed_stock_surface(args.output/'stock-bytecode.json')
    bytecode = installed_bytecode_surface(args.output/'runtime-bytecode.json', kind=args.kind)
    lazy_probe = """import importlib.abc, sys
class NoConsole(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'textual', 'rich'}:
            raise AssertionError('Core observation imported optional UI: '+fullname)
sys.meta_path.insert(0, NoConsole())
from cmw.progress.models import RunContext
from cmw.progress.service import ObservationService
service = ObservationService()
try:
    assert service.poll(RunContext('unknown-installed', 'UNKNOWN-INSTALLED')).status == 'ADAPTER_UNAVAILABLE'
finally:
    service.close()
assert 'cmw.progress.orca' not in sys.modules
assert 'cmw.molecular.orca.status' not in sys.modules
print('Lazy non-ORCA core observation: PASS')
"""
    assert 'PASS' in command([sys.executable, '-c', lazy_probe])
    cli = str(Path(sys.executable).parent/'cmw')
    assert 'jobs' in command([cli, '--help'])
    assert 'Bounded Sharing' in command([cli, 'jobs', '--help'])
    missing = args.output/'missing-state'
    fixture_cli = [sys.executable, '-m', 'tests.jobs.isolated_runtime', 'cli',
                   'jobs', '--state', str(missing)]
    assert 'CMW / JOBS' in command([*fixture_cli, 'status'])
    state = json.loads(command([*fixture_cli, 'status', '--json']))
    assert not state['jobs'] and not missing.exists()
    if args.kind == 'core':
        assert 'Console dependency missing' in command([*fixture_cli, 'watch'], expected=2)
    else:
        from cmw.jobs.tui import JobsApp
        async def tui():
            with patch.object(JobsApp, 'collect_activity'):
                app = JobsApp(Store(missing))
                async with app.run_test(size=(100, 32)) as pilot:
                    await pilot.pause()
                    assert app.query_one('#table') is not None
        asyncio.run(tui())
        assert not missing.exists()
    from tests.nodes.acceptance import node_surface
    from tests.jobs.suspension_acceptance import suspension_surface
    from tests.jobs.progress_acceptance import progress_surface
    progress = progress_surface(args.output/'progress', console=args.kind != 'core')
    report = {'kind': args.kind, 'python': sys.version, 'package_origin': str(origin),
              'cli_json_asset_optional_boundary': 'PASS', 'runtime_setup': setup,
              'runtime_bytecode_boundary': bytecode, 'stock_bytecode': stock,
              'tui': 'not installed (expected)' if args.kind == 'core' else 'PASS',
              'progress_locations_history': progress,
              'node_workflow': node_surface(args.output/'node-workflow'),
              'controlled_suspension': suspension_surface(args.output/'controlled-suspension', console=args.kind != 'core'),
              'annotations': annotation_surface(args.output/'annotations'),
              'vasp_preparation': (preparation_surface(args.output/'vasp-preparation', cli)
                                   if structure else 'structure extra not installed (expected)'),
              'vasp_result_evidence': (result_surface(args.output/'vasp-results', cli)
                                       if structure else 'structure extra not installed (expected)'),
              'vasp_runner_interface': runner_interface_surface(args.output/'vasp-runner-interface', cli),
              'vasp_composed_handoff': (handoff_surface(args.output/'vasp-handoff', cli)
                                        if structure else 'structure extra not installed (expected)'),
              'structure_extra_absent': (structure_extra_absent_surface(args.output/'structure-absent', cli)
                                         if not structure else 'not applicable (extra installed)'),
              'lifecycle': [lifecycle(args.output/mode, mode)
                            for mode in ('sequential', 'bounded-sharing')]}
    (args.output/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
