"""Run the regression suite with numeric loopback and private test sockets."""

import os
import runpy
import socket
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def install_offline_guard(unix_root=None):
    loopback = {"127.0.0.1", "::1"}

    def private_unix_path(address):
        if unix_root is None or not isinstance(address, (str, bytes)):
            return False
        name = os.fsdecode(address)
        if "\x00" in name:
            return False
        path = Path(name)
        if unix_root not in path.parents or ".." in path.parts:
            return False
        try:
            # resolve() also checks parents and permits a missing leaf for bind().
            return path.resolve() == path
        except (OSError, RuntimeError, ValueError):
            return False

    def deny_network_or_subprocess(event, args):
        if event in {"socket.bind", "socket.connect", "socket.sendto", "socket.sendmsg"}:
            sock, address = args
            if sock.family == socket.AF_UNIX:
                if event in {"socket.bind", "socket.connect"} and private_unix_path(address):
                    return
            elif (sock.family in {socket.AF_INET, socket.AF_INET6}
                  and isinstance(address, tuple) and address[0] in loopback):
                return
        elif event == "socket.getaddrinfo" and args[0] in loopback:
            return
        elif event == "socket.__new__" and args[1] in {socket.AF_INET, socket.AF_INET6, socket.AF_UNIX}:
            return
        elif not event.startswith("socket.") and event not in {
            "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty", "os.startfile",
        }:
            return
        raise PermissionError("only numeric loopback and private test Unix sockets are allowed, with no child processes")

    sys.addaudithook(deny_network_or_subprocess)


def run_offline_tests():
    with tempfile.TemporaryDirectory(prefix="sc-test-") as directory:
        root = Path(directory).resolve(strict=True)
        info = root.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("the regression runner requires an owned mode-0700 temp root")
        original_tempdir = tempfile.tempdir
        tempfile.tempdir = str(root)
        try:
            install_offline_guard(root)
            sys.argv = ["unittest", "discover", "-s", "tests", "-v"]
            runpy.run_module("unittest", run_name="__main__")
        finally:
            tempfile.tempdir = original_tempdir


if __name__ == "__main__":
    run_offline_tests()
