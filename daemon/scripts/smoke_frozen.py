"""Smoke-test a frozen daemon binary: what CI builds is what ships (#78).

    python daemon/scripts/smoke_frozen.py dist/cloud-drive-sync-daemon [--expect-version 2.7.1]

Checks, in order, each one against the binary itself:

1. ``--version`` prints the expected version, when one is given.
2. ``self-check --require-all``: every provider's SDK and the MCP server work
   offline (see cloud_drive_sync/selfcheck.py).
3. The daemon starts in demo mode with the HTTP API and the MCP server, both
   bound to 127.0.0.1, answers ``/api/status``, and answers an MCP
   ``initialize`` over streamable HTTP. A request without the token is refused.
4. A file created in the demo folder while it runs reaches the demo remote.

It never touches the real installation. HOME, USERPROFILE and the XDG folders
point into one new temporary folder, which is removed at the end. On Windows the
data folder comes from the shell folders, not from the environment, so the
script refuses to run there unless CI is set or --disposable is given.

Standard library only, so it runs on any CI runner before anything is installed.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _isolated_env(root: Path) -> dict[str, str]:
    home = root / "home"
    for sub in ("home", "config", "data", "cache", "run", "tmp"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "run").chmod(0o700)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "CDS_"))}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        XDG_CONFIG_HOME=str(root / "config"),
        XDG_DATA_HOME=str(root / "data"),
        XDG_CACHE_HOME=str(root / "cache"),
        XDG_RUNTIME_DIR=str(root / "run"),
        # The onefile bootloader unpacks here, so the cleanup removes it too.
        TMPDIR=str(root / "tmp"),
        TMP=str(root / "tmp"),
        TEMP=str(root / "tmp"),
    )
    return env


def _run(binary: Path, args: list[str], env: dict[str, str], timeout: float = 180) -> subprocess.CompletedProcess:
    return subprocess.run([str(binary), *args], env=env, capture_output=True, text=True, timeout=timeout, check=False)


def _http(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def _until(check, what: str, deadline: float) -> None:
    end = time.monotonic() + deadline
    last: Exception | None = None
    while time.monotonic() < end:
        try:
            if check():
                return
        except (OSError, urllib.error.URLError) as e:
            last = e
        time.sleep(0.5)
    raise AssertionError(f"timed out: {what}" + (f" (last error: {last})" if last else ""))


def smoke(binary: Path, expect_version: str | None) -> None:
    # Under /tmp on POSIX: macOS limits a Unix socket path to 104 bytes, and the
    # default temporary folder there is already long.
    base = "/tmp" if os.name == "posix" else None
    root = Path(tempfile.mkdtemp(prefix="cds-smoke-test-", dir=base))
    env = _isolated_env(root)
    proc: subprocess.Popen | None = None
    log = root / "daemon.log"
    try:
        out = _run(binary, ["--version"], env)
        print(out.stdout.strip())
        assert out.returncode == 0, out.stderr
        if expect_version:
            assert expect_version in out.stdout, f"expected version {expect_version}, got {out.stdout!r}"

        out = _run(binary, ["self-check", "--require-all"], env)
        print(out.stdout.rstrip())
        assert out.returncode == 0, f"self-check failed:\n{out.stdout}\n{out.stderr}"

        http_port, mcp_port, token = _free_port(), _free_port(), secrets.token_urlsafe(24)
        args = [
            "--config", str(root / "config" / "cds-smoke-test.toml"),
            "start", "--foreground", "--demo",
            "--http-host", "127.0.0.1", "--http-port", str(http_port),
            "--mcp-host", "127.0.0.1", "--mcp-port", str(mcp_port), "--mcp-token", token,
        ]
        with log.open("w") as fh:
            proc = subprocess.Popen([str(binary), *args], env=env, stdout=fh, stderr=subprocess.STDOUT)

        status = f"http://127.0.0.1:{http_port}/api/status"
        _until(lambda: _http("GET", status)[0] == 200, "the HTTP API never answered", 120)
        print("http: /api/status 200")

        mcp = f"http://127.0.0.1:{mcp_port}/mcp"
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "cds-smoke-test", "version": "0"}},
        }
        accept = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        _until(lambda: _http("POST", mcp, init, accept)[0] in (401, 403), "the MCP server never answered", 60)
        code, _ = _http("POST", mcp, init, accept)
        assert code == 401, f"MCP accepted a request without the token: {code}"
        code, body = _http("POST", mcp, init, {**accept, "Authorization": f"Bearer {token}"})
        assert code == 200 and "serverInfo" in body, f"MCP initialize failed: {code} {body[:300]}"
        print("mcp: initialize 200, unauthenticated 401")

        demo = root / "home" / "cloud-drive-sync-demo"
        _until(lambda: (demo / "local").is_dir(), "the demo folder was never created", 30)
        time.sleep(2)  # the watcher starts after the initial sync
        (demo / "local" / "cds-smoke-test.txt").write_text("frozen smoke")
        _until(
            lambda: (demo / "remote" / "cds-smoke-test.txt").is_file()
            and (demo / "remote" / "cds-smoke-test.txt").read_text() == "frozen smoke",
            "a file created while the daemon ran never reached the remote",
            60,
        )
        print("sync: a live file reached the demo remote")
        print("SMOKE OK")
    except Exception:
        if log.exists():
            print("---- daemon log ----", file=sys.stderr)
            print(log.read_text(errors="replace")[-8000:], file=sys.stderr)
        raise
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=20)
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("binary", type=Path)
    parser.add_argument("--expect-version")
    parser.add_argument("--disposable", action="store_true", help="Allow a run on Windows outside CI.")
    ns = parser.parse_args()
    if sys.platform == "win32" and not (os.environ.get("CI") or ns.disposable):
        parser.error("on Windows the daemon's data folder cannot be redirected; run this only in CI or with --disposable")
    smoke(ns.binary.resolve(), ns.expect_version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
