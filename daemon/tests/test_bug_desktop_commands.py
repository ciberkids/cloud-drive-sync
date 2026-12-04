"""The desktop transport offers every command the UI calls (#101, #111).

The UI calls Tauri commands by name (``ui/src/lib/ipc.ts``). A command that is
not registered in ``main.rs`` fails only in the desktop app, so the web UI and
every daemon test stayed green while it was broken: #101 (add_account) and
#111 (set_pair_conflict_strategy, repair). This compares the two lists.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parents[2] / "ui"
IPC_TS = UI / "src" / "lib" / "ipc.ts"
MAIN_RS = UI / "src-tauri" / "src" / "main.rs"
COMMANDS_RS = UI / "src-tauri" / "src" / "commands.rs"

pytestmark = pytest.mark.skipif(not IPC_TS.exists(), reason="the UI sources are not in this checkout")


def _invoked() -> set[str]:
    return set(re.findall(r'invoke(?:<[^>]*>)?\(\s*"([a-z_]+)"', IPC_TS.read_text()))


def _registered() -> set[str]:
    text = MAIN_RS.read_text()
    handler = text[text.index("generate_handler!"):]
    handler = handler[: handler.index("])") + 2]
    return set(re.findall(r"commands::([a-z_]+)", handler))


def test_every_command_the_ui_calls_is_registered():
    missing = _invoked() - _registered()
    assert not missing, f"the desktop app would fail on {sorted(missing)}: not in main.rs generate_handler!"


def test_every_registered_command_exists():
    defined = set(re.findall(r"pub async fn ([a-z_]+)", COMMANDS_RS.read_text()))
    assert _registered() <= defined, sorted(_registered() - defined)


def test_the_activity_log_command_forwards_the_filter():
    text = COMMANDS_RS.read_text()
    body = text[text.index("pub async fn get_activity_log"):]
    body = body[: body.index("\n}\n")]
    assert "filter" in body, "get_activity_log drops the UI's filter"
