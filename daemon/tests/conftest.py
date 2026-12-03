"""Shared test fixtures."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _never_write_the_real_config(tmp_path_factory, monkeypatch):
    """Point Config's default location at a temp file for every test.

    ``Config.save()`` with no path writes the user's real config.toml. Any test
    that built ``Config()`` and reached a saving code path (emergency stop,
    pair edits) replaced the developer's own config with its fixture, including
    a pair that syncs a pytest temp folder to the Drive root.
    """
    isolated = tmp_path_factory.mktemp("config") / "config.toml"
    monkeypatch.setattr("cloud_drive_sync.config.config_path", lambda: isolated)


@pytest.fixture
def short_tmp(tmp_path: Path):
    """Provide a short temp directory suitable for Unix sockets.

    macOS has a 104-char limit for Unix socket paths.  pytest's default
    ``tmp_path`` lives under ``/var/folders/…`` and can easily exceed that,
    so on macOS we create a directory under ``/tmp`` instead.
    """
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory(prefix="cds", dir="/tmp") as d:
            yield Path(d)
    else:
        yield tmp_path
