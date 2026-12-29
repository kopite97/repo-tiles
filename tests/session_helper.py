"""Use the real sign-in route for the disposable accounts of each test DB."""
from tiles import access

ORIGIN = "https://127.0.0.1:8765"
LOCAL = {"origin": ORIGIN, "x-repotiles": "local"}


def codes(path):
    return dict(s.split() for s in path.with_name("mock-accounts.txt").read_text(encoding="utf-8").splitlines()
                if s.strip() and not s.startswith("#"))


async def authenticate(client, path, user="admin"):
    access.bootstrap(path)
    login = await client.post("/api/v1/session/login", headers=LOCAL,
                              json={"username":user, "code":codes(path)[user]})
    assert login.status_code == 200, login.status_code
    client.headers["X-CSRF-Token"] = login.json()["csrf"]
    return login.json()
