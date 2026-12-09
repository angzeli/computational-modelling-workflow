"""Keep short ORCA workflow commands independent of unused analysis imports."""
import subprocess
import sys
import unittest


class CliImportTests(unittest.TestCase):
    def run_isolated(self, script):
        result = subprocess.run([sys.executable, '-B', '-c', script],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stage_cli_does_not_load_unrequested_analysis(self):
        for module in ('cmw.molecular.orca.cli', 'cmw.molecular.workflows.cli'):
            with self.subTest(module=module):
                self.run_isolated(
                    f'import importlib, sys; importlib.import_module({module!r}); '
                    "unrelated = {'cmw.molecular.orca.led', 'cmw.molecular.orca.properties', "
                    "'cmw.molecular.orca.excited_states', 'cmw.molecular.multiwfn.excited_states', "
                    "'cmw.molecular.workflows.intermolecular_led'}; "
                    "loaded = {name for name in sys.modules if name in unrelated "
                    "or name.startswith('cmw.molecular.multiwfn.excited_states.')}; "
                    "assert not loaded, loaded")

    def test_cli_loads_layout_migration_only_for_its_command(self):
        self.run_isolated("""
import contextlib, io, json, sys, tempfile
from cmw import cli
cli.build_parser()
loaded = sorted(name for name in sys.modules if name.startswith('cmw.maintenance'))
assert not loaded, loaded
output = io.StringIO()
with tempfile.TemporaryDirectory() as campaign, contextlib.redirect_stdout(output):
    code = cli.main(['migrate-execution-layout', '--campaign', campaign, '--resume', '--json'])
payload = json.loads(output.getvalue())
assert (code, payload['code']) == (2, 'TRANSACTION_REQUIRED'), (code, payload)
from cmw.maintenance.mutable_metadata import MutableBackupPolicy, MutableBackupStrategy
assert cli._LARGE_RECORD_POLICIES == (
    MutableBackupStrategy.STRUCTURED_INVERSE_PATCH.value,
    MutableBackupStrategy.BLOCK_UNSAFE_LARGE_RECORD.value,
)
assert set(cli._MUTABLE_POLICY_OPTIONS) <= set(MutableBackupPolicy.__dataclass_fields__)
""")

    def test_parser_does_not_load_scientific_stack(self):
        # Every non-delegated command, including the node endpoint, builds
        # this parser; ASE-backed work must load only when a command runs.
        self.run_isolated("""
import sys
from cmw import cli
cli.build_parser()
heavy = ('ase', 'scipy', 'numpy', 'gemmi', 'cmw.structure.conversion')
loaded = sorted(name for name in heavy if name in sys.modules)
assert not loaded, loaded
from cmw.structure import cell_modes, conversion, embedding
assert conversion.CELL_MODES is cell_modes.CELL_MODES
assert conversion.DEFAULT_VACUUM_ANGSTROM == cell_modes.DEFAULT_VACUUM_ANGSTROM == 10.0
assert {'CELL_MODES', 'DEFAULT_VACUUM_ANGSTROM'} <= set(conversion.__all__)
""")

    def test_public_analysis_exports_keep_identity_and_star_imports(self):
        self.run_isolated("""
import importlib
checks = {
    'cmw.molecular.orca': {
        'properties': ('AtomicCharge', 'parse_ground_state_properties'),
        'excited_states': ('ORCA_EXCITED_STATE_GRAMMAR', 'parse_orca_tda_excited_states'),
        'led': ('OrcaLEDError', 'assemble_interfragment_led'),
    },
    'cmw.molecular.workflows': {
        'intermolecular_led': ('INTERMOLECULAR_LED_CONTRACT', 'build_intermolecular_led_plan'),
    },
}
for package_name, modules in checks.items():
    package = importlib.import_module(package_name)
    assert set(package.__all__) | set(modules) <= set(dir(package))
    for module_name, names in modules.items():
        module = getattr(package, module_name)
        assert module is importlib.import_module(package_name + '.' + module_name)
        for name in names:
            assert getattr(package, name) is getattr(module, name), name
            assert getattr(package, name) is getattr(package, name), name
    namespace = {}
    exec('from ' + package_name + ' import *', namespace)
    assert set(namespace) - {'__builtins__'} == set(package.__all__)
    for name in package.__all__:
        assert namespace[name] is getattr(package, name), name
    try:
        getattr(package, 'no_such_analysis_export')
    except AttributeError:
        pass
    else:
        raise AssertionError('unknown public name was accepted')
""")
