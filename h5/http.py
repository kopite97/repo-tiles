"""The ingress terminates HTTPS. Never accept forwarded host overrides or log request URLs."""

import uvicorn


def run(app, *, hooks=False):
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        access_log=False,
        proxy_headers=False,
        ws="none",
        lifespan="off" if hooks else "on",
        server_header=False,
        timeout_keep_alive=4,
        timeout_graceful_shutdown=10,
        limit_concurrency=64,
        log_level="critical",
    )
