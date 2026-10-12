import socket
import subprocess
import sys

from shipping_support.single_instance import acquire_lock


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _lock_in_other_process(port):
    code = (
        "import sys\n"
        "from shipping_support.single_instance import acquire_lock\n"
        f"sys.exit(0 if acquire_lock({port}) else 1)\n"
    )
    return subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_second_copy_is_blocked():
    port = _free_port()
    lock = acquire_lock(port)
    assert lock is not None

    assert not _lock_in_other_process(port)

    lock.close()
    assert _lock_in_other_process(port)
