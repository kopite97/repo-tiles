"""One framed request per Unix socket connection. No filenames, SQL or HTTP from clients."""

import os
from pathlib import Path
import socket
import socketserver
import signal
import time
import stat

PING = b"?"
OK = b"+"
MISSING = b"-"
UNAVAILABLE = b"!"


def receive(sock, limit):
    payload = bytearray()
    deadline = time.monotonic() + (sock.gettimeout() or 3)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Read deadline exceeded")
        sock.settimeout(remaining)
        part = sock.recv(min(4096, limit + 1 - len(payload)))
        if not part:
            if not payload:
                raise OSError("Empty response")
            return bytes(payload)
        payload.extend(part)
        if len(payload) > limit:
            raise OSError("Message too large")


def call(path, data, limit=8192):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(str(path))
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        return receive(sock, limit)


def probe(path):
    if call(path, PING, 1) != OK:
        raise OSError("Dependency unavailable")


def serve(sock):
    # PID 1 must handle termination explicitly. Finish the bounded in-flight request.
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    sock.timeout = 0.3
    while not stopping:
        sock.handle_request()


def server(path, handler, limit, ready=lambda: None):
    class Request(socketserver.BaseRequestHandler):
        def handle(self):
            conn = self.request
            conn.settimeout(2)
            try:
                body = receive(conn, limit)
                if body == PING:
                    ready()
                    result = OK
                else:
                    result = handler(body)
            except Exception:
                result = UNAVAILABLE
            try:
                conn.sendall(result)
            except OSError:
                pass

    class Server(socketserver.UnixStreamServer):
        request_queue_size = 32

    path = Path(path)
    if os.path.lexists(path):
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise ValueError("Expected a Unix socket")
        path.unlink()
    sock = Server(str(path), Request)
    path.chmod(0o600)
    return sock
