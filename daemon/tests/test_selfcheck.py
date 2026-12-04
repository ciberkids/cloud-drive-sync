"""The self-check that tells a build what it can do (#78).

The probes import each feature's SDK modules from a fixed list, so a list that
falls behind the code would pass while the frozen build lacks a module. The
first test reads the imports out of the sources and fails when one is missing.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from click.testing import CliRunner

from cloud_drive_sync import selfcheck
from cloud_drive_sync.cli import cli

SRC = Path(selfcheck.__file__).parent

# For each feature: the source trees that implement it, and the top-level names
# of the third-party packages it may import.
SOURCES = {
    "tls": ([], set()),  # used by every provider through requests and httpx
    "gdrive": (["providers/gdrive", "auth", "drive"], {"googleapiclient", "google", "google_auth_oauthlib"}),
    "dropbox": (["providers/dropbox"], {"dropbox"}),
    "onedrive": (["providers/onedrive"], {"msal", "azure", "msgraph", "httpx"}),
    "nextcloud": (["providers/nextcloud"], {"nc_py_api", "httpx"}),
    "box": (["providers/box"], {"box_sdk_gen"}),
    "mcp": (["mcp"], {"mcp", "uvicorn", "starlette"}),
}


def _imported_modules(paths: list[str], packages: set[str]) -> set[str]:
    found: set[str] = set()
    for rel in paths:
        for file in sorted((SRC / rel).rglob("*.py")):
            for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                else:
                    continue
                found.update(n for n in names if n.split(".")[0] in packages)
    return found


@pytest.mark.parametrize("key", sorted(SOURCES))
def test_the_probe_imports_every_sdk_module_the_code_imports(key):
    feature = next(f for f in selfcheck.FEATURES if f.key == key)
    paths, packages = SOURCES[key]

    missing = _imported_modules(paths, packages) - set(feature.modules)

    assert not missing, (
        f"{key}: the code imports {sorted(missing)}, which the self-check never imports, "
        "so a frozen build without them would pass the check. Add them to FEATURES."
    )


def test_every_feature_has_its_sources_declared():
    assert {f.key for f in selfcheck.FEATURES} == set(SOURCES)


def test_a_missing_sdk_is_reported_not_raised(monkeypatch):
    def boom():
        raise ImportError("No module named 'dropbox'")

    feature = selfcheck.Feature("dropbox", "Dropbox", (), boom)
    monkeypatch.setattr(selfcheck, "FEATURES", (feature,))

    [result] = selfcheck.run()

    assert not result.ok
    assert "No module named 'dropbox'" in result.detail


def test_a_module_in_the_list_that_cannot_be_imported_fails_the_feature(monkeypatch):
    feature = selfcheck.Feature("x", "X", ("claude_test_no_such_module",), lambda: None)
    monkeypatch.setattr(selfcheck, "FEATURES", (feature,))

    [result] = selfcheck.run()

    assert not result.ok
    assert "claude_test_no_such_module" in result.detail


def test_google_drive_passes_in_the_dev_environment():
    """The one provider whose SDK is a core dependency must always pass."""
    gdrive = next(r for r in selfcheck.run() if r.feature.key == "gdrive")
    assert gdrive.ok, gdrive.detail


def test_the_command_exits_non_zero_with_require_all_when_something_is_missing(monkeypatch):
    feature = selfcheck.Feature("x", "Thing", (), lambda: (_ for _ in ()).throw(ImportError("gone")))
    monkeypatch.setattr(selfcheck, "FEATURES", (feature,))

    lenient = CliRunner().invoke(cli, ["self-check"])
    strict = CliRunner().invoke(cli, ["self-check", "--require-all"])

    assert lenient.exit_code == 0, lenient.output
    assert strict.exit_code == 1, strict.output
    assert "Thing" in strict.output and "gone" in strict.output


def test_the_command_exits_zero_with_require_all_when_everything_works(monkeypatch):
    monkeypatch.setattr(selfcheck, "FEATURES", (selfcheck.Feature("x", "Thing", (), lambda: None),))

    result = CliRunner().invoke(cli, ["self-check", "--require-all"])

    assert result.exit_code == 0, result.output
