"""``account add --provider nextcloud`` must send the credentials to the daemon (#81).

The CLI sent only ``provider`` and ``headless``. Nextcloud's auth falls back to a
terminal prompt only when the *daemon* has a TTY, which a background daemon, a
systemd service and a container never have, so the command failed with
"Nextcloud credentials required: server_url, username, app_password" — while
``docs/CLI.md`` said it prompts for them.

The CLI now asks for them itself (the password hidden), or takes them as options
for scripts, and sends them as the same flat keys the web UI sends. The last test
runs those params through the real IPC handler, so a key the handler filters out
cannot pass here unnoticed.

The daemon is not started: ``_run_client_call`` is replaced with a recorder.
"""

from __future__ import annotations

import asyncio

import pytest
from click.testing import CliRunner

from cloud_drive_sync import cli as cli_mod

SECRET = "claude-test-app-pass-XyZ"


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def calls(monkeypatch):
    recorded: list[tuple[str, dict]] = []

    def fake(method, params=None):
        recorded.append((method, params or {}))
        return {"status": "ok", "email": "alice@example.com"}

    monkeypatch.setattr(cli_mod, "_run_client_call", fake)
    monkeypatch.delenv("CDS_NEXTCLOUD_APP_PASSWORD", raising=False)
    return recorded


def _add_account_params(calls):
    return next(p for m, p in calls if m == "add_account")


def test_it_prompts_for_the_credentials_and_sends_them(runner, calls):
    result = runner.invoke(
        cli_mod.cli,
        ["account", "add", "--provider", "nextcloud"],
        input=f"https://cloud.example.com/\nalice\n{SECRET}\n",
    )

    assert result.exit_code == 0, result.output
    params = _add_account_params(calls)
    assert params["server_url"] == "https://cloud.example.com"
    assert params["username"] == "alice"
    assert params["app_password"] == SECRET
    assert "Account added: alice@example.com" in result.output


def test_the_password_prompt_does_not_echo(runner, calls):
    result = runner.invoke(
        cli_mod.cli,
        ["account", "add", "--provider", "nextcloud"],
        input=f"https://cloud.example.com\nalice\n{SECRET}\n",
    )

    assert result.exit_code == 0, result.output
    assert "app password" in result.output.lower()
    assert SECRET not in result.output


def test_options_skip_the_prompts(runner, calls):
    result = runner.invoke(
        cli_mod.cli,
        [
            "account", "add", "--provider", "nextcloud",
            "--server-url", "https://cloud.example.com",
            "--username", "alice",
            "--app-password", SECRET,
        ],
        input="",
    )

    assert result.exit_code == 0, result.output
    params = _add_account_params(calls)
    assert (params["server_url"], params["username"], params["app_password"]) == (
        "https://cloud.example.com", "alice", SECRET,
    )


def test_the_password_can_come_from_the_environment(runner, calls, monkeypatch):
    """So a script does not have to put the password in the process list."""
    monkeypatch.setenv("CDS_NEXTCLOUD_APP_PASSWORD", SECRET)

    result = runner.invoke(
        cli_mod.cli,
        [
            "account", "add", "--provider", "nextcloud",
            "--server-url", "https://cloud.example.com", "--username", "alice",
        ],
        input="",
    )

    assert result.exit_code == 0, result.output
    assert _add_account_params(calls)["app_password"] == SECRET


def test_nextcloud_options_are_refused_for_another_provider(runner, calls):
    result = runner.invoke(
        cli_mod.cli,
        ["account", "add", "--provider", "gdrive", "--server-url", "https://x.example"],
    )

    assert result.exit_code == 2, result.output
    assert "nextcloud" in result.output.lower()
    assert not calls, "the daemon was called despite the usage error"


def test_the_environment_password_does_not_leak_into_another_provider(runner, calls, monkeypatch):
    monkeypatch.setenv("CDS_NEXTCLOUD_APP_PASSWORD", SECRET)

    result = runner.invoke(cli_mod.cli, ["account", "add", "--provider", "gdrive"])

    assert result.exit_code == 0, result.output
    assert _add_account_params(calls) == {"provider": "gdrive", "headless": False}


def test_a_blank_answer_is_refused_before_the_daemon_is_called(runner, calls):
    """Whitespace passes click's own non-empty check, and the daemon's error is vaguer."""
    result = runner.invoke(
        cli_mod.cli,
        ["account", "add", "--provider", "nextcloud"],
        input=f"https://cloud.example.com\n   \n{SECRET}\n",
    )

    assert result.exit_code == 2, result.output
    assert "username is required" in result.output.lower()
    assert not [m for m, _ in calls if m == "add_account"]


def test_the_params_reach_the_auth_flow_through_the_real_handler(runner, calls):
    """The CLI must use the keys the IPC handler forwards, as the web UI does."""
    from cloud_drive_sync.config import Config
    from cloud_drive_sync.ipc.handlers import RequestHandler

    runner.invoke(
        cli_mod.cli,
        ["account", "add", "--provider", "nextcloud"],
        input=f"https://cloud.example.com\nalice\n{SECRET}\n",
    )
    params = _add_account_params(calls)

    seen = {}

    def auth_callback(provider, headless, extra):
        seen.update(provider=provider, extra=extra)
        return {"status": "ok", "email": "alice@example.com"}

    handler = RequestHandler(engine=None, config=Config())
    handler.set_auth_callback(auth_callback)
    asyncio.run(handler._add_account(params))

    assert seen["provider"] == "nextcloud"
    assert seen["extra"] == {
        "server_url": "https://cloud.example.com",
        "username": "alice",
        "app_password": SECRET,
    }
