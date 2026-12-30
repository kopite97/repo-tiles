"""Bind both loopback ports before starting either service."""

import argparse
import socket
from threading import Thread
from contextlib import ExitStack

import uvicorn

from .demo import create_demo


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open-signup", action="store_true", help="초대 없는 가입 모의 시험")
    args = parser.parse_args()
    with ExitStack() as stack:
        sockets = []
        for port in (8775, 8776):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", port))
            sock.listen()
            sockets.append(sock)
        admin, public = create_demo(open_signup=args.open_signup)

        def server(app, port):
            return uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=port,
                    proxy_headers=False,
                    access_log=False,
                    ws="none",
                    timeout_graceful_shutdown=5,
                )
            )

        reader = server(public, 8776)
        thread = Thread(target=reader.run, kwargs={"sockets": [sockets[1]]}, daemon=True)
        thread.start()
        try:
            server(admin, 8775).run(sockets=[sockets[0]])
        finally:
            reader.should_exit = True
            thread.join()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
