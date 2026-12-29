import base64
from dataclasses import replace
import json
import shutil
import socket
import subprocess
import unittest
from unittest.mock import patch

import httpx

from github_pilot.__main__ import run
from github_pilot.api import Denied, GitHub, ReleasePending, app_jwt
from github_pilot.fixture import BASE, TARGET, Fixture, fake_sign
from tiles.source import SourceError


class AppContract(unittest.TestCase):
    def setUp(self):
        self.origin = Fixture()
        self.delays = []

    def api(self, handler=None, *, history=False):
        return GitHub(TARGET, httpx.MockTransport(handler or self.origin), fake_sign,
                      history=history, clock=lambda: self.origin.now, sleep=self.delays.append)

    def test_cli_modes_never_open_sockets(self):
        with (patch.object(socket, "getaddrinfo", side_effect=AssertionError),
              patch.object(socket.socket, "connect", side_effect=AssertionError),
              patch("httpx.HTTPTransport", side_effect=AssertionError)):
            self.assertEqual(run("connect")["connection"]["requests"], 6)
            data = run("drill")
            self.assertEqual(data["repeat_added"], 0)
            self.assertEqual(data["incremental"]["unique"], 109)
            self.assertEqual(data["reconciled"]["unique"], 110)
            self.assertTrue(data["revoked"])
            self.assertEqual(data["open_tokens"], 0)
            with self.assertRaises(ValueError):
                run("live")

    def test_missing_config_and_live_transport_fail_closed(self):
        for changes in ({"app_id": True}, {"client_id": ""}, {"installation_id": 0},
                        {"owner_id": None}, {"repo_id": -1}, {"repo": "../other"},
                        {"owner": "name:other"}, {"repo": ".."}, {"visibility": None}):
            with self.subTest(changes=changes), self.assertRaises(Denied):
                replace(TARGET, **changes)
        for transport, signer in ((None, fake_sign), (object(), fake_sign),
                                  (httpx.MockTransport(self.origin), None)):
            with self.assertRaises(Denied):
                GitHub(TARGET, transport, signer)
        with self.assertRaises(Denied):
            app_jwt(TARGET.client_id, lambda _: b"", self.origin.now)
        self.assertFalse(self.origin.events)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for the in-memory signature check")
    def test_rs256_signer_with_disposable_in_memory_key(self):
        # Only the public verification result and signature leave the Node process.
        def sign(data):
            script = """
                const crypto = require("node:crypto");
                const input = require("node:fs").readFileSync(0);
                const pair = crypto.generateKeyPairSync("rsa", {modulusLength: 2048});
                const signature = crypto.sign("RSA-SHA256", input, pair.privateKey);
                if (!crypto.verify("RSA-SHA256", input, pair.publicKey, signature)) process.exit(2);
                process.stdout.write(signature);
            """
            self.signed = data
            return subprocess.check_output(["node", "-e", script], input=data)

        def decode(value):
            return base64.urlsafe_b64decode(value + "=" * (-len(value)%4))

        now = self.origin.now
        header, claims, signature = app_jwt(TARGET.client_id, sign, now).split(".")
        self.assertEqual(self.signed, f"{header}.{claims}".encode())
        self.assertEqual(json.loads(decode(header)), {"alg":"RS256", "typ":"JWT"})
        self.assertEqual(json.loads(decode(claims)),
                         {"iss": TARGET.client_id, "iat": now-60, "exp": now+300})
        self.assertEqual(len(decode(signature)), 256)

    def test_connect_is_metadata_only_and_revokes_on_exit(self):
        with self.api() as api:
            self.assertEqual(api.metadata(TARGET.repo_id), (TARGET.name, "main"))
            self.assertEqual(list(self.origin.tokens.values()), [{"metadata": "read"}])
            with self.assertRaises(Denied):
                api.branches(TARGET.name, 1, 100)
            with self.assertRaises(Denied):
                api.metadata(999)
        self.assertTrue(api.released)
        self.assertFalse(self.origin.tokens)
        self.assertEqual([(m, p) for m, p, _ in self.origin.events], [
            ("GET", "/app"), ("GET", BASE+"/installation"),
            ("POST", "/app/installations/6100/access_tokens"),
            ("GET", "/installation/repositories"), ("GET", BASE), ("DELETE", "/installation/token")])
        with self.assertRaises(Denied):
            api.metadata(TARGET.repo_id)

    def test_binding_rejected_at_each_boundary_even_for_public_responses(self):
        for endpoint, change in [
                ("/app", {"id": 1}), ("/app", {"client_id": "other"}),
                ("/app", {"owner": {"id": 1, "login": TARGET.owner}}),
                ("/installation", {"id": TARGET.installation_id+1}),
                ("/installation", {"app_id": 99}), ("/installation", {"account": None}),
                ("/installation", {"suspended_at": "now"}),
                ("/installation", {"repository_selection": "all"}),
                ("/installation", {"permissions":{"metadata":"read","contents":"write"}}),
                ("/installation", {"permissions":{"metadata":"read","contents":"read","issues":"read"}}),
                ("/access_tokens", {"permissions":{"metadata":"read","contents":"read"}}),
                ("/access_tokens", {"expires_at":"2020-01-01T00:00:00Z"}),
                ("/access_tokens", {"repositories":[{"id":88}]}),
                ("/repositories", {"total_count":2}),
                ("/repositories", {"repositories":[{"id":88}]}),
                (BASE, {"id": TARGET.repo_id+1}), (BASE, {"owner": {"id": 71}}),
                (BASE, {"full_name":"other/sample"}), (BASE, {"visibility":"public"})]:
            def handler(req):
                res = self.origin(req)
                if req.url.path.endswith(endpoint):
                    return httpx.Response(res.status_code, json={**res.json(), **change})
                return res
            with self.subTest(endpoint=endpoint, keys=list(change)):
                self.origin.events.clear()
                with self.assertRaises(Denied), self.api(handler):
                    self.fail("unexpected authorization")
                self.assertFalse(self.origin.tokens)
                self.assertFalse(any(p.endswith(("/branches", "/commits")) for _,p,_ in self.origin.events))

    def test_history_scoped_paths_and_non_replayable_post(self):
        with self.api(history=True) as api:
            self.assertEqual(list(self.origin.tokens.values()), [{"metadata":"read","contents":"read"}])
            with self.assertRaises(Denied):
                api.branches("other/sample", 1, 100)
            with self.assertRaises(SourceError):
                api.commits(TARGET.name, "main", 1, 100)
        calls = []
        def timeout(req):
            if req.method == "POST":
                calls.append(req.method)
                raise httpx.ReadTimeout("fixture-raw-timeout")
            return self.origin(req)
        with self.assertRaises(SourceError) as caught, self.api(timeout):
            self.fail()
        self.assertNotIn("fixture-raw", str(caught.exception))
        self.assertEqual(calls, ["POST"])

    def test_retry_once_then_stop_and_no_redirects(self):
        for status in (301, 307, 401, 403, 404, 503):
            def failure(req):
                if req.url.path == BASE+"/branches":
                    calls.append(req.method)
                    return httpx.Response(status, text="fixture-raw-error",
                                          headers={"Location":"https://example.invalid/bad"})
                return self.origin(req)
            calls = []
            self.delays.clear()
            with self.subTest(status=status), self.assertRaises(SourceError) as error, self.api(failure, history=True) as api:
                api.branches(TARGET.name, 1, 100)
            self.assertNotIn("fixture-raw", str(error.exception))
            self.assertEqual(len(calls), {401:2, 503:3}.get(status, 1))
            self.assertEqual(len(self.delays), 2 if status == 503 else 0)
            self.assertFalse(self.origin.tokens)

    def test_renewal_rechecks_installation_then_resumes(self):
        for expired in (True, False):
            self.origin.events.clear()
            def reject_once(req):
                if req.url.path == BASE+"/branches" and not expired and len(self.origin.events) == 5:
                    return httpx.Response(401)
                return self.origin(req)
            with self.api(reject_once, history=True) as api:
                if expired:
                    self.origin.now += 3601
                self.assertEqual(len(api.branches(TARGET.name, 1, 100)[0]), 3)
            self.assertEqual(sum(p==BASE+"/installation" for _, p, _ in self.origin.events), 2)
            self.assertFalse(self.origin.tokens)

    def test_release_failure_is_not_reported_as_success(self):
        def failed(req):
            return httpx.Response(503) if req.method == "DELETE" else self.origin(req)
        with self.assertRaises(ReleasePending):
            with self.api(failed) as api:
                pass
        self.assertFalse(api.released)
        self.assertIsNone(api._token)
        self.assertEqual(len(self.origin.tokens), 1)

    def test_expired_bearer_cannot_authenticate_delete(self):
        # Simulate expiry between issuance and the first repository check.
        def expired(req):
            if req.url.path == "/installation/repositories" and len(self.origin.events) == 3:
                self.origin.tokens.clear()
            return self.origin(req)
        with self.api(expired) as api:
            self.assertEqual(api.metadata(TARGET.repo_id), (TARGET.name, "main"))
        self.assertEqual(sum(m=="POST" for m, _, _ in self.origin.events), 2)
        self.assertFalse(self.origin.tokens)

    def test_invalid_next_urls_are_never_followed(self):
        for rewrite in (lambda url:url.replace("api.github.com","example.invalid"),
                        lambda url:url.replace("https:", "http:"),
                        lambda url:url.replace(BASE,"/repos/foreign/fork"),
                        lambda url:url.replace("page=2", "page=5"),
                        lambda url:url+"&sha=other",
                        lambda url:url.replace("sha=", "sha=0"),
                        lambda url:url+"&per_page=100"):
            def wrong(req):
                res = self.origin(req)
                if "link" in res.headers:
                    res.headers["Link"] = rewrite(res.headers["Link"])
                return res
            with self.subTest(rewrite=rewrite), self.api(wrong, history=True) as api:
                with self.assertRaises(SourceError):
                    api.commits(TARGET.name, self.origin.refs["main"], 1, 100)
        self.assertFalse(self.origin.tokens)
