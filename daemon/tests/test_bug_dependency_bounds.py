"""Dependency bounds that protect a provider from an upstream removal (#103)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _extra(name: str, package: str) -> SpecifierSet:
    extras = tomllib.loads(PYPROJECT.read_text())["project"]["optional-dependencies"]
    [spec] = [s for s in extras[name] if s.split(">")[0].split("<")[0].split("=")[0].strip() == package]
    return SpecifierSet(spec[len(package):])


def test_nc_py_api_stays_below_the_release_that_drops_the_sync_client():
    """0.31.0 still has nc_py_api.Nextcloud but warns it will be removed."""
    spec = _extra("nextcloud", "nc-py-api")
    assert Version("0.31.0") in spec, "the version measured to work must stay allowed"
    assert Version("0.32.0") not in spec, "an unchecked release could remove the class the provider uses"
