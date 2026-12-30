"""Export's leak scan judges the strings a sealed JSON document holds, not their escaped spelling. No network."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from support import case

from polyfax_agent.cli import main
from polyfax_agent.export import packager
from polyfax_agent.schemas.design import BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import SecurityError
from polyfax_agent.storage.manifest import MANIFEST_NAME, write_manifest

UNC = r"\\server\share"


def cli(project: Path, *args: str) -> int:
    with pytest.raises(SystemExit) as found:
        main(["--project", str(project), *args])
    return found.value.code


def certify(tmp_path: Path, value, field_type: str = "string", **design) -> Path:
    """A certified run of an emitted echo codec whose one locked case holds `value`."""
    unit = UnitDesign(name="echo", language="python", signature="echo(Msg) -> Msg", spec="Return the input.",
                      emitter_kind="DATA_SCHEMA_CODEC")
    spec = BuildSpec(title="echo", types={"Msg": {"text": field_type}}, units=(unit,),
                     cases=(case("echo", 1, "ok", {"text": value}, {"ok": {"text": value}}),), **design)
    path = tmp_path / "design.json"
    path.write_text(spec.model_dump_json())
    assert cli(tmp_path, "run", "--design", str(path), "--budget", "1") == 0
    return next((tmp_path / ".polyfax" / "runs").iterdir())


def reseal(run_dir: Path, name: str, text: str) -> None:
    """Write a file and seal the run again with it, so that the leak scan is what judges the change."""
    (run_dir / name).write_text(text, encoding="utf-8")
    body = json.loads((run_dir / MANIFEST_NAME).read_text())
    del body["manifest_digest_0x15"], body["schema_version"]
    sealed = [*set(body.pop("sealed_files")) | {name}]
    write_manifest(run_dir, body.pop("run_id"), body.pop("verdict"), sealed, body)


@pytest.mark.parametrize("value", ["a\n\nb", "a\r\nb", "a\t\nb", "a\u2028\u2029b", "a\b\fb", 'a\\n"\n\nb'])
def test_consecutive_escapes_are_not_a_unc_path(tmp_path, value):
    run_dir = certify(tmp_path, value)
    assert cli(tmp_path, "export", run_dir.name, "--mode", "archive", "--out", str(tmp_path / "a.zip")) == 0
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        archive.extractall(tmp_path / "unzipped")
    assert cli(tmp_path, "audit", str(tmp_path / "unzipped")) == 0


@pytest.mark.parametrize(("value", "field_type"), [
    (UNC, "string"),
    ("see " + UNC + "\n\nthen", "string"),
    (r'open("\\\\server\\share")', "string"),  # a source-escaped literal held as data
    (json.dumps({"path": UNC}), "string"),  # JSON text held as data
    ({UNC: 1}, "map<int>"),  # a JSON key
    ({r"a_jcs": UNC}, "map<string>"),  # a data key that looks like one of the document's JSON fields
])
def test_a_unc_path_in_a_case_is_refused(tmp_path, capsys, value, field_type):
    run_dir = certify(tmp_path, value, field_type)
    capsys.readouterr()
    assert cli(tmp_path, "export", run_dir.name, "--mode", "archive", "--out", str(tmp_path / "a.zip")) == 6
    assert "HOST_OR_UNC_PATH_LEAK: unc_path at design.json:1" in capsys.readouterr().err
    assert not (tmp_path / "a.zip").exists()


@pytest.mark.parametrize(("name", "text"), [
    ("workspace/py/units/echo.py", 'SHARE = r"' + UNC + '"\n'),
    ("workspace/py/units/echo.py", 'SHARE = "\\\\\\\\server\\\\share"\n'),
    ("workspace/settings.json", json.dumps({"share": UNC})),  # a source file, scanned as it stands
    ("design.json", json.dumps({UNC: 1})),
    ("design.json", '{"a":' + json.dumps(UNC) + ',"a":""}'),  # a repeated key hides no value
    ("design.json", json.dumps({"input_jcs": "not JSON " + UNC})),
    ("run_summary.json", "not JSON " + UNC),
])
def test_a_unc_path_in_any_sealed_file_is_refused(tmp_path, name, text):
    run_dir = certify(tmp_path, "plain")
    reseal(run_dir, name, text)
    with pytest.raises(SecurityError, match=f"unc_path at {name}:1"):
        packager.export_archive(run_dir, tmp_path / "a.zip")


def test_other_patterns_also_see_the_strings_of_a_document(tmp_path):
    # In design.json this secret is spelled `password = \\\"...`, which the pattern does not match as text.
    run_dir = certify(tmp_path, 'password = "abcdefgh12345678"')
    with pytest.raises(SecurityError, match="SECRET_LEAK: assigned_secret"):
        packager.export_archive(run_dir, tmp_path / "a.zip")
