"""Disposable ``quipu-server`` processes for the HTTP store tests (loopback, temporary stores)."""

from __future__ import annotations

import re
import secrets
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

HAVE_SERVER = shutil.which("quipu-server") is not None


@dataclass
class Server:
    url: str
    token_file: Path
    process: subprocess.Popen[bytes]

    @property
    def token(self) -> str:
        return self.token_file.read_text().strip()

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(10)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start(root: Path, *, bearer_reads: bool = True) -> Server:
    """One writable store on its own server, with its own bearer in a 0600 file."""
    version = subprocess.run(
        ["quipu-server", "--version"], check=True, capture_output=True, text=True
    ).stdout
    match = re.search(r"quipu-server (\d+)\.(\d+)\.(\d+)", version)
    if match is None or tuple(map(int, match.groups())) < (0, 19, 11):
        raise RuntimeError("HTTP store tests require quipu-server >= 0.19.11 for bearer reads")
    print(version.strip())
    print(f"bearer_reads={bearer_reads}")
    root.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    token = "FAKE_" + secrets.token_hex(24)
    token_file = root / "token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    db = root / "store.db"
    (root / ".bobbin").mkdir(exist_ok=True)
    (root / ".bobbin" / "config.toml").write_text(
        f'[quipu]\ndb = "{db}"\n'
        f'[quipu.server]\nenabled = true\nbind = "127.0.0.1:{port}"\nauth_token = "{token}"\n'
        + ('read_auth = "bearer"\n' if bearer_reads else "")
    )
    process = subprocess.Popen(
        ["quipu-server", "--db", str(db), "--bind", f"127.0.0.1:{port}"],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server = Server(f"http://127.0.0.1:{port}", token_file, process)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"quipu-server exited {process.returncode} during startup")
        try:
            if (
                httpx.get(
                    server.url + "/watermark",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=1,
                ).status_code
                == 200
            ):
                return server
        except httpx.HTTPError:
            pass
        time.sleep(0.05)
    server.stop()
    raise RuntimeError("quipu-server did not become ready")
