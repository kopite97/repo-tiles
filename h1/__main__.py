import uvicorn

from .server import create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=8772, proxy_headers=False,
                log_level="info", access_log=False, ws="none")
