"""
Stop a second copy of the app starting on the same machine.

Two copies running together could each create an Epic for the same
new shipment. The app holds a local TCP port while it runs; ports
are shared by all users on a machine, so this works across user
accounts too. Copies on different machines are not detected; see
README.md.
"""

import socket


def acquire_lock(port, host="127.0.0.1"):
    """
    Return the bound socket, or None if the port is already taken
    (another copy is running, or another program uses the port).
    Keep the returned socket open while the app runs; it is
    released when the process exits, even on a crash.
    """

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    # On Windows, stop any other socket from sharing the port
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)

    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        return None

    return sock
