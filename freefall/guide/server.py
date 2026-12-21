"""Local Unix-socket server for Guide requests: one JSON line in, one JSON line out, per connection.

The socket lives in a directory only the user can open (0700) and is itself 0600, so only the
user's own processes (Hermes and its plugin) can draw on their screen.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
from pathlib import Path
from typing import Callable

MAX_REQUEST = 64 * 1024


def default_socket_path() -> Path:
    env = os.environ.get("FREEFALL_GUIDE_SOCKET")
    return Path(env).expanduser() if env else Path.home() / ".freefall" / "guide.sock"


class GuideServer:
    def __init__(self, handle: Callable[[object], dict], path: str | os.PathLike | None = None):
        self.handle = handle
        self.path = Path(path) if path else default_socket_path()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        self._check_dir(self.path.parent)
        if self.path.exists() or self.path.is_symlink():
            if not stat.S_ISSOCK(self.path.lstat().st_mode):
                raise RuntimeError(f"{self.path} exists and is not a socket; not removing it")
            if self._alive():
                raise RuntimeError(f"another Freefall overlay is already listening on {self.path}")
            self.path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            sock.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        sock.listen(8)
        sock.settimeout(0.2)
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, name="guide-server", daemon=True)
        self._thread.start()

    @staticmethod
    def _check_dir(parent: Path) -> None:
        """Use a directory only the user can open. Create it private; never chmod an existing one."""
        if not parent.exists():
            parent.mkdir(mode=0o700, parents=True)
            return
        st = parent.stat()
        if st.st_uid != os.getuid():
            raise RuntimeError(f"{parent} belongs to another user; choose a socket path in your own folder")
        if st.st_mode & 0o022:
            raise RuntimeError(
                f"{parent} is writable by other users; choose a private folder (default ~/.freefall)")

    def _alive(self) -> bool:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(str(self.path))
            return True
        except OSError:
            return False

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stopping.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(2.0)
            buf = b""
            try:
                while b"\n" not in buf and len(buf) <= MAX_REQUEST:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError:
                return
            if len(buf) > MAX_REQUEST:
                reply = {"ok": False, "error": "request too large"}
            else:
                try:
                    msg = json.loads(buf.split(b"\n", 1)[0])
                except ValueError:
                    reply = {"ok": False, "error": "request is not JSON"}
                else:
                    try:
                        reply = self.handle(msg)
                    except Exception as exc:  # report, keep serving
                        reply = {"ok": False, "error": str(exc)}
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    def stop(self) -> None:
        self._stopping.set()
        if self._sock is not None:
            self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        try:
            if stat.S_ISSOCK(self.path.lstat().st_mode):
                self.path.unlink()
        except OSError:
            pass
