"""An invented cluster site: a module system, an MPI launcher and VASP, all shell scripts (#81 Phase 3)."""
from cmw.jobs.runner_assets import file_identity
from tests.periodic.vasp.result_fixtures import native_texts

MODULES = ['tools/base', 'compiler/1.2']
INIT = r'''
: "$A_VARIABLE_MODULE_SYSTEMS_MAY_READ_UNSET"
ulimit() { echo "$*" >>"SITE/ulimit"; }  # A test host may not allow the real one.
module() {
  case $1 in
    purge) LOADEDMODULES='' ;;
    load) shift
      for name; do
        [[ -d SITE/modules/$name ]] || { echo "unknown module $name" >&2; return "$(cat "SITE/load-status")"; }
        export LOADEDMODULES="${LOADEDMODULES:+$LOADEDMODULES:}$name" PATH="SITE/modules/$name/bin:$PATH"
      done ;;
  esac
}
false  # As some working init files end.
'''
MPIRUN = r'''#!/bin/bash
[[ $1 == --version ]] && { echo 'Invented MPI 1.0'; echo 'second line'; exit 0; }
[[ $1 == -np ]] || exit 99
echo "$2" >"SITE/np"
shift 2
exec "$@"
'''
VASP = r'''#!/bin/bash
echo "running $(grep -c . "$PBS_NODEFILE") mpi-ranks"
echo 'a warning' >&2
env >seen.env
cp "SITE/OUTCAR" OUTCAR
. "SITE/behaviour"
'''
# Each behaviour is what one invented VASP does after it wrote OUTCAR.
CONVERGES = 'cp POSCAR CONTCAR; echo density >CHGCAR; echo waves >WAVECAR; exit 0'
WAITS = r'''
until grep -qs '^LABORT = .TRUE.$' STOPCAR; do sleep .05; done
rm STOPCAR
''' + CONVERGES


class InventedSite:
    """The files of one site under ``root``; ``SITE`` in a script stands for that directory."""

    def __init__(self, root):
        self.root = root
        root.mkdir(mode=0o700)
        for name in MODULES:
            (root / 'modules' / name / 'bin').mkdir(parents=True)
        self.tool('init.sh', INIT)
        self.tool('load-status', '1')
        self.tool('ldd.txt', '\tlibinvented.so => /lib/libinvented.so (0x1)\n')
        self.tool(f'modules/{MODULES[1]}/bin/mpirun', MPIRUN)
        self.tool(f'modules/{MODULES[1]}/bin/ldd', '#!/bin/bash\ncat "SITE/ldd.txt"\n')
        self.tool('vasp_gam', VASP)
        self.tool('vasp_std', VASP + '# std\n')
        self.behave(CONVERGES)
        self.write_outcar('6.4.3')

    def tool(self, name, text):
        path = self.root / name
        path.write_text(text.replace('SITE', str(self.root)))
        path.chmod(0o755)

    def behave(self, text):
        (self.root / 'behaviour').write_text(text)

    def write_outcar(self, version):
        (self.root / 'OUTCAR').write_text(native_texts(version=version)['OUTCAR'])

    def values(self):
        """The site values an owner enrolls."""
        return {'version': '6.4.3', 'module_init': str(self.root / 'init.sh'), 'modules': list(MODULES),
                'launcher': 'mpirun', 'binaries': {name: str(self.root / f'vasp_{name}') for name in ('std', 'gam')}}

    def document(self):
        """The same values as the runner receives them."""
        values = self.values()
        return {'schema': 1, **values, 'binaries': {name: file_identity(path) for name, path in values['binaries'].items()}}
