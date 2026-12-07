"""Freeze Multiwfn excited-state render, parse and finalize records byte for byte.

Each record is the repository's canonical JSON. Checkout and temporary paths,
and the hashes and sizes derived only from them, become placeholders so that the
digests are machine independent.
"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest

from cmw.core.execution_layout import ExecutionLayout
from cmw.core.provenance import canonical_json_bytes, file_hash
from cmw.molecular.multiwfn.excited_states import (
    Multiwfn38HoleElectronRenderer,
    Multiwfn38NtoRenderer,
    Multiwfn2026HoleElectronRenderer,
    Multiwfn2026IfctRenderer,
    Multiwfn2026NtoRenderer,
    finalize_multiwfn_hole_electron_artifact,
    finalize_multiwfn_nto_artifact,
    parse_multiwfn38_hole_electron_session_file,
    parse_multiwfn38_nto_session_file,
    parse_multiwfn2026_hole_electron_session_file,
    parse_multiwfn2026_ifct_session,
    parse_multiwfn2026_ifct_session_file,
    parse_multiwfn2026_nto_session_file,
)
from cmw.molecular.multiwfn.runtime import MENU_CONTRACT
from cmw.molecular.stacking.hole_electron import FragmentDefinition
from tests.molecular.multiwfn import test_excited_states as base
from tests.molecular.stacking.test_multiwfn_excited_state_artifacts import (
    MultiwfnArtifactFixtureMixin,
)


REPOSITORY = Path(__file__).resolve().parents[3]
IFCT_LABELS = ("fragment_A", "fragment_B")
EXPECTED = {
    "finalize/2026/nto/s1": "1de8345335828585ee5d6b7d7ff91bb5066f5e4135a0ce3b9c9676809bc909ea",
    "finalize/3.8/hea/s1": "03cc7c1249179d6496d07c292ccd5a04ea500f34a235635dea45f8d1bf2279da",
    "finalize/3.8/nto/t2": "935616d360a2f1eb23317bbbab875f002f55ba66de9b118074d800017e8b955f",
    "parse/ifct/file": "491181c579ce4a8d18092d1f599e17d80ef409cdadb9168cef30732a9a053ff6",
    "parse/ifct/text": "bd7b20aae1d319bb4cf27a6d93044b9259a6dee41a9da546e6f2a08e96027142",
    "parse/multiwfn_2026_7_15_s1_hea.session.log": "cba5c75ed3b263006b77d7fe5c3455de06c4417f3f4c4d843235a0357f1af344",
    "parse/multiwfn_2026_7_15_s1_nto.session.log": "70d4a3a9522a8625791810a62c8f3cf8fef07ea2c05263a8265435b01eb0d747",
    "parse/multiwfn_2026_7_15_t2_hea.session.log": "0a254fab628ad7051009df8b5386e0f6b9cc23cb8799ec3afcd42b055bb79608",
    "parse/multiwfn_2026_7_15_t2_nto.session.log": "020e59d9db68ce89b1674385da10daafa644a73464cc2fc504ab500814388609",
    "parse/multiwfn_3_8_s1_hea.session.log": "d5a6950fec162bb2a7f62176f9f76b27385a4a801962a4adba4ec142046bedc3",
    "parse/multiwfn_3_8_s1_nto.session.log": "b66dc2d4f97db5e1414ad525073255cf0eaaadad05721b17e4c74a8f85aa86cb",
    "parse/multiwfn_3_8_t1_hea.session.log": "72bd2949b62b000f5f4e442e3fcae828b6958c3a1836a4d941c237999a32dfba",
    "parse/multiwfn_3_8_t2_hea.session.log": "e46b43d4c91cb9c8fb37c542c14c745b12fd8a229bc0a01c00973c96c765c478",
    "parse/multiwfn_3_8_t2_nto.session.log": "1caacb506b7c27d9b52e43a1a89e9d69c4b96758b18c23514d9211ab7cb9390d",
    "render/2026/hea/s1": "3c8694e4994cd740e7585c5f0f2f02a7056c2c363cfdea982d91474592b436b6",
    "render/2026/hea/t2": "86730e7fbc2e3dd12e99fd6925992a2c50508fe5b209d953352ea5997fa54aed",
    "render/2026/ifct/s1": "fa241cd26320bbe7f9c465a1fdd65dfece276c8498d6aad22191aadd1e03b2fd",
    "render/2026/ifct/t2": "6bf93d3693d303406a4dc75208cab44a739de2bf91ec837fcef3932151b02567",
    "render/2026/nto/s1": "ba7622c698ba660a51fb2d67f50ba6aa708c9ded113ab86efbf0439ac43eb16b",
    "render/2026/nto/t2": "8d41107797f321bd50e9e5bad02ae5eabe4169c1f52a137c147395f2b1847ddf",
    "render/3.8/hea/s1": "752402123980c03f74cad2487691e71403670aae6cf9fd9138e4ffb5263d9870",
    "render/3.8/hea/t2": "7b88a83bae3aae3ff96b0008b1d5edd96cc174f0b315275fdac12dafc3c56e45",
    "render/3.8/nto/s1": "d9917cfef8ed2cfc320b63e6032251a77e64cff35af756ebbb9d0c1b5f18d6a7",
    "render/3.8/nto/t2": "22e5fed6d495978d2531e79650992ad828814a7936ce7e7f91055765a757aa3b",
}


def record_digest(
    value: object,
    paths: dict[Path, str],
    fragments: dict[str, str] | None = None,
) -> str:
    """Hash canonical JSON after replacing machine-specific text."""

    text = canonical_json_bytes(value).decode("ascii")
    for old, new in (fragments or {}).items():
        text = text.replace(old, new)
    replacements = {
        json.dumps(form)[1:-1]: label
        for path, label in paths.items()
        for form in {str(path), str(path.resolve())}
    }
    for old in sorted(replacements, key=len, reverse=True):
        text = text.replace(old, replacements[old])
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def derived_file_fragments(path: Path, label: str) -> dict[str, str]:
    """Placeholders for the hash and size of a file that embeds a temporary path."""

    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    sha256, size = f'"<{label}-sha256>"', f'"<{label}-size>"'
    return {
        f'"{digest}","size_bytes":{len(data)}': f'{sha256},"size_bytes":{size}',
        f'"{digest}","session_log_size_bytes":{len(data)}': (
            f'{sha256},"session_log_size_bytes":{size}'
        ),
        digest: sha256.strip('"'),
    }


class FrozenRecordsMixin:
    prefixes: tuple[str, ...]

    def assert_frozen(self, records: dict[str, str]) -> None:
        self.assertEqual(
            set(records), {key for key in EXPECTED if key.startswith(self.prefixes)}
        )
        for name, digest in records.items():
            with self.subTest(record=name):
                self.assertEqual(digest, EXPECTED[name])


class RenderParseCharacterizationTests(
    FrozenRecordsMixin, base.MultiwfnFixtureMixin, unittest.TestCase
):
    prefixes = ("render/", "parse/")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cmw multiwfn freeze ")
        self.root = Path(self.temporary.name)
        self.layout = ExecutionLayout(
            self.root, "pdi", "multiwfn_excited_state", "state-analysis", "attempt_001"
        )
        self.layout.create_working_directory()
        self.wavefunction = self.root / "source.molden.input"
        self.wavefunction.write_text("[Molden Format]\n", encoding="utf-8")
        settings = self.root / "settings.ini"
        settings.write_text("nthreads= 8\n", encoding="utf-8")
        self.settings_identity = {
            "settings_path": str(settings.resolve()),
            "settings_sha256": file_hash(settings),
            "settings_source_sha256": "a" * 64,
            "requested_nthreads": 8,
        }
        self.paths = {REPOSITORY: "<repo>", self.root: "<tmp>"}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def rendered_records(self) -> dict[str, str]:
        orca = {
            "s1": base.ORCA_ROOT / "orca_6_1_1_tda_singlets.out",
            "t2": base.ORCA_ROOT / "orca_6_1_1_tda_mixed.out",
        }
        renderers = {
            "3.8/nto": (Multiwfn38NtoRenderer(), None),
            "3.8/hea": (Multiwfn38HoleElectronRenderer(), None),
            "2026/nto": (Multiwfn2026NtoRenderer(), self.settings_identity),
            "2026/hea": (Multiwfn2026HoleElectronRenderer(), self.settings_identity),
            "2026/ifct": (Multiwfn2026IfctRenderer(), self.settings_identity),
        }
        fragments = (
            FragmentDefinition("fragment_A", (0, 1, 3)),
            FragmentDefinition("fragment_B", (2, 4)),
        )
        records: dict[str, str] = {}
        for name, (renderer, settings) in renderers.items():
            for label, state in (("s1", self.s1), ("t2", self.t2)):
                request = {
                    "orca_output_path": orca[label],
                    "source_wavefunction_path": self.wavefunction,
                    "scientific_protocol_hash": "protocol-hash",
                    "source_geometry_hash": "b" * 64,
                    "execution_layout": self.layout.to_dict(),
                    "execution_attempt": {"attempt_id": "attempt_001"},
                }
                if settings is not None:
                    request["settings_identity"] = settings
                if name.endswith("ifct"):
                    request.update(fragment_definitions=fragments, atom_count=5)
                try:
                    rendered = renderer.render(state, **request)
                except ValueError as exc:
                    value: object = {"error": type(exc).__name__, "message": str(exc)}
                else:
                    value = {"stdin": rendered.stdin_text, "record": rendered.to_dict()}
                records[f"render/{name}/{label}"] = record_digest(value, self.paths)
        return records

    def parsed_records(self) -> dict[str, str]:
        parsers = {
            ("3_8", "nto"): parse_multiwfn38_nto_session_file,
            ("3_8", "hea"): parse_multiwfn38_hole_electron_session_file,
            ("2026_7_15", "nto"): parse_multiwfn2026_nto_session_file,
            ("2026_7_15", "hea"): parse_multiwfn2026_hole_electron_session_file,
        }
        states = {"s1": self.s1, "t1": self.t1, "t2": self.t2}
        records: dict[str, str] = {}
        for path in sorted(base.MULTIWFN_ROOT.glob("*.session.log")):
            match = re.fullmatch(r"multiwfn_(.+)_(s1|t1|t2)_(nto|hea)\.session\.log", path.name)
            version, state, analysis = match.groups()
            options = (
                {"cumulative_weight_cutoff": 0.90}
                if analysis == "nto"
                else {"expected_grid_quality": "medium"}
            )
            parsed = parsers[version, analysis](path, expected_state=states[state], **options)
            records[f"parse/{path.name}"] = record_digest(parsed.to_dict(), self.paths)
        session = base.Multiwfn2026IfctParserTests._session(self)
        log = self.root / "ifct.session.log"
        log.write_text(session, encoding="utf-8")
        for name, parsed in (
            ("text", parse_multiwfn2026_ifct_session(
                session, expected_state=self.s1, fragment_labels=IFCT_LABELS
            )),
            ("file", parse_multiwfn2026_ifct_session_file(
                log, expected_state=self.s1, fragment_labels=IFCT_LABELS
            )),
        ):
            records[f"parse/ifct/{name}"] = record_digest(asdict(parsed), self.paths)
        return records

    def test_rendered_and_parsed_records_are_frozen(self) -> None:
        self.assert_frozen(self.rendered_records() | self.parsed_records())


class FinalizedRecordCharacterizationTests(
    FrozenRecordsMixin, MultiwfnArtifactFixtureMixin, unittest.TestCase
):
    prefixes = ("finalize/",)

    def finalized_records(self) -> dict[str, str]:
        paths = {REPOSITORY: "<repo>", self.root: "<tmp>"}
        records: dict[str, str] = {}

        excited, state, output = self._excited_artifact("triplet", 2)
        rendered = Multiwfn38NtoRenderer().render(
            state,
            orca_output_path=output,
            source_wavefunction_path=self.wavefunction,
            scientific_protocol_hash=excited.metadata["scientific_protocol_hash"],
            source_geometry_hash=excited.metadata["source_geometry_hash"],
            execution_layout=self._layout("multiwfn_nto").to_dict(),
            execution_attempt={"attempt_id": "attempt_001"},
        )
        files = self._materialize_outputs(
            rendered,
            self._historical_session_with_current_wavefunction(
                "multiwfn_3_8_t2_nto.session.log"
            ),
        )
        parsed = parse_multiwfn38_nto_session_file(
            Path(files["session_log"]),
            expected_state=state,
            output_mwfn_path=files["nto_mwfn"],
            cumulative_weight_cutoff=0.90,
        )
        artifact = finalize_multiwfn_nto_artifact(
            excited, rendered, parsed,
            process_exit_code=0, files=files, runtime_provenance=self.runtime,
        )
        records["finalize/3.8/nto/t2"] = record_digest(
            artifact.to_dict(),
            paths,
            derived_file_fragments(Path(files["session_log"]), "session")
            | {artifact.artifact_id: "<artifact-id>", excited.artifact_id: "<parent-id>"},
        )

        excited, state, output = self._excited_artifact("singlet", 1)
        rendered = Multiwfn38HoleElectronRenderer().render(
            state,
            orca_output_path=output,
            source_wavefunction_path=self.wavefunction,
            scientific_protocol_hash=excited.metadata["scientific_protocol_hash"],
            source_geometry_hash=excited.metadata["source_geometry_hash"],
            execution_layout=self._layout("multiwfn_hea").to_dict(),
            execution_attempt={"attempt_id": "attempt_001"},
        )
        files = self._materialize_outputs(
            rendered,
            self._historical_session_with_current_wavefunction(
                "multiwfn_3_8_s1_hea.session.log"
            ),
        )
        parsed = parse_multiwfn38_hole_electron_session_file(
            Path(files["session_log"]),
            expected_state=state,
            expected_grid_quality="medium",
        )
        artifact = finalize_multiwfn_hole_electron_artifact(
            excited, rendered, parsed,
            process_exit_code=0, files=files, runtime_provenance=self.runtime,
        )
        records["finalize/3.8/hea/s1"] = record_digest(
            artifact.to_dict(),
            paths,
            derived_file_fragments(Path(files["session_log"]), "session")
            | {artifact.artifact_id: "<artifact-id>", excited.artifact_id: "<parent-id>"},
        )

        excited, state, output = self._excited_artifact("singlet", 1)
        layout = self._layout("multiwfn_2026_nto")
        settings = self.root / "settings.ini"
        settings.write_text("nthreads= 8\n", encoding="utf-8")
        settings_identity = {
            "settings_path": str(settings.resolve()),
            "settings_sha256": file_hash(settings),
            "settings_source_sha256": "a" * 64,
            "requested_nthreads": 8,
        }
        rendered = Multiwfn2026NtoRenderer().render(
            state,
            orca_output_path=output,
            source_wavefunction_path=self.wavefunction,
            scientific_protocol_hash=excited.metadata["scientific_protocol_hash"],
            source_geometry_hash=excited.metadata["source_geometry_hash"],
            execution_layout=layout.to_dict(),
            execution_attempt={"attempt_id": "attempt_001"},
            settings_identity=settings_identity,
        )
        source_alias = "/tmp/cmw-multiwfn.fixture/source-wavefunction"
        text = re.sub(
            r"(?m)^(\s*Loaded\s+).+?(\s+successfully!\s*)$",
            rf"\g<1>{source_alias}\g<2>",
            (base.MULTIWFN_ROOT / "multiwfn_2026_7_15_s1_nto.session.log").read_text(),
            count=1,
        )
        files = self._materialize_outputs(rendered, text)
        parsed = parse_multiwfn2026_nto_session_file(
            Path(files["session_log"]),
            expected_state=state,
            output_mwfn_path=files["nto_mwfn"],
        )
        manifest = layout.working_directory / "multiwfn-runtime-alias.txt"
        manifest.write_text(
            "settings=/tmp/cmw-multiwfn.fixture/runtime\n"
            f"settings_target={settings.parent.resolve()}\n"
            f"source={source_alias}\n"
            f"source_target={self.wavefunction.resolve()}\n",
            encoding="utf-8",
        )
        runtime = {
            "program": "Multiwfn",
            "version": "2026.7.15",
            "menu_contract": MENU_CONTRACT,
            "executable": "/fixture/Multiwfn",
            **settings_identity,
            "alias_manifest_path": str(manifest),
            "alias_manifest_sha256": file_hash(manifest),
        }
        artifact = finalize_multiwfn_nto_artifact(
            excited, rendered, parsed,
            process_exit_code=0, files=files, runtime_provenance=runtime,
        )
        records["finalize/2026/nto/s1"] = record_digest(
            artifact.to_dict(),
            paths,
            derived_file_fragments(manifest, "manifest")
            | {artifact.artifact_id: "<artifact-id>", excited.artifact_id: "<parent-id>"},
        )
        return records

    def test_finalized_records_are_frozen(self) -> None:
        self.assert_frozen(self.finalized_records())


if __name__ == "__main__":
    unittest.main()
