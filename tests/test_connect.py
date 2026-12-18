"""Offline regression tests for scripts/connect.py (no COROS account required)."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse


ROOT = Path(__file__).resolve().parents[1]


def load_connect(data_dir):
    """Load the real script with all file I/O redirected to a temp directory."""
    with mock.patch.dict(os.environ, {"COROS_DATA_DIR": data_dir}):
        # The user's real gateway override must not affect these offline cases.
        for name in ("COROS_ISSUER_URL", "MCP_ISSUER_URL"):
            os.environ.pop(name, None)
        spec = importlib.util.spec_from_file_location("coros_connect_tested", ROOT / "scripts" / "connect.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None):
        self.body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self.body

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ct = load_connect(self.temp.name)
        self.ct._set_gateway("https://mcpcn.coros.com")
        self.addCleanup(lambda: os.environ.pop("COROS_NO_BROWSER", None))
        os.environ["COROS_NO_BROWSER"] = "1"

    def test_pkce_challenge_is_s256_and_verifier_is_valid(self):
        verifier, challenge = self.ct.pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        self.assertRegex(verifier, r"^[A-Za-z0-9_-]+$")
        expected = (
            __import__("base64").urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode().rstrip("=")
        )
        self.assertEqual(challenge, expected)

    def test_gateway_discovery_uses_regional_official_origin(self):
        self.ct._GATEWAY_BASE = None
        response = FakeResponse(json.dumps({"issuer": "https://mcpcn.coros.com/"}))
        with mock.patch.object(self.ct.urllib.request, "urlopen", return_value=response) as open_url:
            self.assertEqual(self.ct.resolve_gateway(), "https://mcpcn.coros.com")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://mcp.coros.com/.well-known/openid-configuration")
        self.assertEqual(self.ct.MCP_URL, "https://mcpcn.coros.com/mcp")
        self.assertEqual(self.ct.TOKEN_URL, "https://mcpcn.coros.com/oauth2/token")
        self.assertEqual(self.ct.REGISTER_URL, "https://mcpcn.coros.com/connect/register")
        self.assertEqual(self.ct.LOGIN_SESSIONS_URL, "https://mcpcn.coros.com/api/v1/cli/login-sessions")

    def test_gateway_discovery_failure_falls_back_to_default(self):
        for error in (urllib.error.URLError("offline"), TimeoutError("slow")):
            with self.subTest(error=error):
                self.ct._GATEWAY_BASE = None
                with mock.patch.object(self.ct.urllib.request, "urlopen", side_effect=error):
                    self.assertEqual(self.ct.resolve_gateway(), "https://mcp.coros.com")

    def test_gateway_discovery_rejects_unsigned_or_empty_issuer(self):
        for issuer in ("", "http://mcpcn.coros.com", "https://mcpcn.coros.com.evil.example"):
            with self.subTest(issuer=issuer):
                self.ct._GATEWAY_BASE = None
                response = FakeResponse(json.dumps({"issuer": issuer}))
                with mock.patch.object(self.ct.urllib.request, "urlopen", return_value=response):
                    with self.assertRaises(self.ct.McpError):
                        self.ct.resolve_gateway()

    def test_gateway_rejects_other_hosts_credentials_and_paths(self):
        invalid = [
            "http://mcpcn.coros.com", "https://mcpcn.coros.com.evil.example",
            "https://evil.example/mcpcn.coros.com", "https://user@mcpcn.coros.com",
            "https://mcpcn.coros.com:8443", "https://mcpcn.coros.com/proxy",
            "https://mcpcn.coros.com/?a=1", "https://mcpcn.coros.com/#x", "",
        ]
        for origin in invalid:
            with self.subTest(origin=origin):
                with self.assertRaises(self.ct.McpError):
                    self.ct._set_gateway(origin)
        self.assertEqual(self.ct._set_gateway("https://mcpcn.coros.com:443/"), "https://mcpcn.coros.com")

    def test_token_response_normalizes_and_keeps_refresh_token_on_refresh(self):
        before = int(time.time())
        tok = self.ct._token_set({
            "access_token": "a", "refresh_token": "r", "expires_in": 900,
            "token_type": "Bearer", "scope": "openid offline_access mcp.tools",
        }, "client")
        self.assertGreaterEqual(tok["expires_at_epoch"], before + 900)
        self.assertEqual(tok["issuer"], self.ct.AUTH_BASE)
        renewed = self.ct._token_set({"access_token": "b", "expires_in": "120"}, "client", tok)
        self.assertEqual(renewed["refresh_token"], "r")
        self.assertEqual(renewed["scope"], tok["scope"])
        for bad in ({"access_token": "a"}, {"access_token": "a", "refresh_token": "r", "token_type": "MAC"}):
            with self.subTest(bad=bad):
                with self.assertRaises(self.ct.McpError):
                    self.ct._token_set(bad, "client")

    def test_token_save_roundtrip_uses_private_temp_atomic_replace(self):
        tok = {"access_token": "a", "refresh_token": "r", "note": "中文"}
        self.ct.save_token(tok)
        self.assertEqual(self.ct.load_token(), tok)
        self.assertEqual(os.listdir(os.path.dirname(self.ct.TOKEN_FILE)), ["coros_token.json"])

    def test_refresh_token_uses_tok_issuer_and_saves_new_token(self):
        tok = self.ct._token_set({"access_token": "old", "refresh_token": "r1"}, "client")
        tok["issuer"] = "https://mcpeu.coros.com"
        self.ct.save_token(tok)
        response = {"access_token": "new", "expires_in": 3600, "token_type": "Bearer"}
        with mock.patch.object(self.ct, "post_json", return_value=response) as post:
            renewed = self.ct.refresh_token(tok)
        self.assertEqual(renewed["access_token"], "new")
        self.assertEqual(renewed["refresh_token"], "r1")
        self.assertEqual(renewed["issuer"], "https://mcpeu.coros.com")
        self.assertEqual(post.call_args.args[0], "https://mcpeu.coros.com/oauth2/token")
        self.assertEqual(post.call_args.args[1], {
            "grant_type": "refresh_token", "refresh_token": "r1", "client_id": "client",
        })
        self.assertTrue(post.call_args.kwargs["form"])
        self.assertEqual(self.ct.load_token(), renewed)

    def test_mcp_refreshes_once_and_reinitializes_with_new_bearer(self):
        tok = {"access_token": "old", "refresh_token": "r", "client_id": "client",
               "issuer": "https://mcpcn.coros.com"}
        calls = []

        def fake_post(instance, payload, timeout):
            calls.append((instance.token, payload["method"]))
            if instance.token == "old":
                raise self.ct.McpAuthError("401")
            if payload["method"] == "initialize":
                return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}})
            return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "content": [{"type": "text", "text": "Nickname: Runner"}],
            }})

        new = dict(tok, access_token="new")
        with mock.patch.object(self.ct.Mcp, "_post_raw", fake_post), \
                mock.patch.object(self.ct, "refresh_token", return_value=new) as refresh:
            client = self.ct.Mcp(tok)
            self.assertEqual(client.whoami(), "Nickname: Runner")
            self.assertEqual(client.token_data, new)
        refresh.assert_called_once_with(tok)
        self.assertEqual(calls, [("old", "initialize"), ("new", "initialize"), ("new", "tools/call")])

    def test_mcp_tool_auth_error_retries_once(self):
        client = self.ct.Mcp({"access_token": "old", "issuer": "https://mcpcn.coros.com"})
        replies = [
            {"content": [{"type": "text", "text": "token expired"}], "isError": True},
            {"content": [{"type": "text", "text": "\"Nickname: Runner\""}]},
        ]

        def renew():
            client.token = client.token_data["access_token"] = "new"

        with mock.patch.object(self.ct.Mcp, "_call", side_effect=replies) as call, \
                mock.patch.object(client, "_renew", side_effect=renew) as renew_mock:
            self.assertEqual(client.tool("queryUserInfo"), "Nickname: Runner")
        self.assertEqual(call.call_count, 2)
        renew_mock.assert_called_once_with()

    def test_mcp_non_auth_tool_error_is_not_retried(self):
        client = self.ct.Mcp({"access_token": "ok", "issuer": "https://mcpcn.coros.com"})
        reply = {"content": [{"type": "text", "text": "invalid argument"}], "isError": True}
        with mock.patch.object(client, "_call", return_value=reply) as call, \
                mock.patch.object(client, "_renew") as renew:
            with self.assertRaisesRegex(self.ct.McpError, "invalid argument"):
                client.tool("querySportRecords")
        call.assert_called_once()
        renew.assert_not_called()

    def test_sse_response_accepts_jsonrpc_and_empty_stream_is_error(self):
        raw = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"method":"progress","params":{}}\n\n' \
              'event: message\ndata: {"jsonrpc":"2.0","id":1,\ndata: "result":{"ok":true}}\n\n'
        self.assertEqual(self.ct._decode_mcp_messages(raw), [
            {"jsonrpc": "2.0", "id": 1, "method": "progress", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
        ])
        for raw in ("", "event: ping\n\n", "not json"):
            with self.subTest(raw=raw):
                with self.assertRaises(self.ct.McpError):
                    self.ct._decode_mcp_messages(raw)

    def test_mcp_http_401_is_auth_error_without_leaking_token(self):
        client = self.ct.Mcp({"access_token": "secret-value", "issuer": "https://mcpcn.coros.com"})
        error = urllib.error.HTTPError(
            self.ct.MCP_URL, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"invalid_token"}'))
        with mock.patch.object(self.ct.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(self.ct.McpAuthError) as raised:
                client._post_raw({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, 10)
        self.assertNotIn("secret-value", str(raised.exception))

    def test_write_guard_requires_allow_write(self):
        for name in sorted(self.ct.WRITE_TOOLS | self.ct.SENSITIVE_TOOLS):
            with self.subTest(tool=name), contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(self.ct.guard_tool(name, False))
                self.assertTrue(self.ct.guard_tool(name, True))
        self.assertTrue(self.ct.guard_tool("queryUserInfo", False))

    def test_login_poll_urllib_pending_until_ticket(self):
        payload = {"loginUrl": "https://mcpcn.coros.com/cli/login/example",
                   "sessionId": "a/b", "pollToken": "poll"}
        replies = [{"status": "pending"}, {"status": "pending"}, {"status": "authorized", "loginTicket": "ticket"}]
        with mock.patch.object(self.ct, "post_json", side_effect=replies) as post, \
                mock.patch.object(self.ct.time, "sleep") as sleep:
            self.assertEqual(self.ct._poll_login_session(payload, 2), "ticket")
        self.assertEqual(post.call_count, 3)
        for call in post.call_args_list:
            self.assertEqual(call.args[0], "https://mcpcn.coros.com/api/v1/cli/login-sessions/a%2Fb/claim")
            self.assertIsNone(call.args[1])
            self.assertEqual(call.kwargs["headers"], {"X-Poll-Token": "poll"})
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(2)])

    def test_login_poll_retries_transient_failure(self):
        payload = {"loginUrl": "https://mcpcn.coros.com/cli/login/example",
                   "sessionId": "id", "pollToken": "poll"}
        unavailable = self.ct.McpError("temporarily unavailable")
        unavailable.http_status = 503
        with mock.patch.object(self.ct, "post_json", side_effect=[unavailable, {"status": "authorized", "loginTicket": "t"}]), \
                mock.patch.object(self.ct.time, "monotonic", side_effect=[0, 1]), \
                mock.patch.object(self.ct.time, "sleep") as sleep:
            self.assertEqual(self.ct._poll_login_session(payload, 2), "t")
        sleep.assert_called_once_with(2)

    def test_login_poll_rejects_expired_failed_claimed_unknown_and_incomplete(self):
        payload = {"loginUrl": "https://mcpcn.coros.com/cli/login/example",
                   "sessionId": "id", "pollToken": "poll"}
        for status in ("failed", "expired", "claimed", "mystery"):
            with self.subTest(status=status), \
                    mock.patch.object(self.ct, "post_json", return_value={"status": status}):
                with self.assertRaisesRegex(self.ct.McpError, "重新授权|回调与注册的地址不符"):
                    self.ct._poll_login_session(payload, 1)
        with mock.patch.object(self.ct, "post_json", return_value={"status": "authorized"}):
            with self.assertRaisesRegex(self.ct.McpError, "loginTicket"):
                self.ct._poll_login_session(payload, 1)
        with mock.patch.object(self.ct, "post_json") as post:
            with self.assertRaisesRegex(self.ct.McpError, "会话响应不完整"):
                self.ct._poll_login_session({"loginUrl": payload["loginUrl"]}, 1)
            post.assert_not_called()

    def test_login_poll_times_out(self):
        payload = {"loginUrl": "https://mcpcn.coros.com/cli/login/example",
                   "sessionId": "id", "pollToken": "poll"}
        with mock.patch.object(self.ct, "LOGIN_TIMEOUT", 0), \
                mock.patch.object(self.ct, "post_json", return_value={"status": "pending"}) as post, \
                mock.patch.object(self.ct.time, "sleep") as sleep:
            with self.assertRaisesRegex(self.ct.McpError, "超时"):
                self.ct._poll_login_session(payload, 1)
        post.assert_called_once()
        sleep.assert_not_called()

    def test_login_page_rejects_non_official_https(self):
        for url in ("http://mcpcn.coros.com/login", "https://coros.com.evil.example/login",
                    "https://mcpcn.coros.com@evil.example/login", "javascript:alert(1)"):
            with self.subTest(url=url):
                with self.assertRaises(self.ct.McpError):
                    self.ct._login_page({"loginUrl": url})

    def test_exchange_appends_ticket_and_pkce_verifier_without_visiting_callback(self):
        verifier, _ = self.ct.pkce_pair()
        state = "expected-state"
        client = {"client_id": "client", "redirect_uri": self.ct.LOGIN_REDIRECT_URI}
        authorize_url = "https://mcpcn.coros.com/oauth2/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": "client", "state": state, "redirect_uri": client["redirect_uri"],
        })
        location = self.ct.LOGIN_REDIRECT_URI + "?" + urllib.parse.urlencode({"code": "grant", "state": state})
        with mock.patch.object(self.ct, "_no_redirect_request",
                               return_value=FakeResponse(status=302, headers={"Location": location})) as bounce, \
                mock.patch.object(self.ct, "post_json", return_value={
                    "access_token": "a", "refresh_token": "r", "token_type": "Bearer",
                }) as post:
            tok = self.ct._exchange_authorization_code(authorize_url, "ticket", client, verifier, state)
        sent_authorize = urllib.parse.urlsplit(bounce.call_args.args[0])
        self.assertEqual(urllib.parse.parse_qs(sent_authorize.query)["login_ticket"], ["ticket"])
        self.assertEqual(sent_authorize.netloc, "mcpcn.coros.com")
        self.assertEqual(post.call_args.args[0], "https://mcpcn.coros.com/oauth2/token")
        self.assertEqual(post.call_args.args[1]["code_verifier"], verifier)
        self.assertEqual(post.call_args.args[1]["code"], "grant")
        self.assertEqual(tok["access_token"], "a")

    def test_exchange_rejects_wrong_callback_or_state_without_token_request(self):
        client = {"client_id": "client", "redirect_uri": self.ct.LOGIN_REDIRECT_URI}
        state = "expected-state"
        for location in (
            "http://127.0.0.1:43123/callback?code=a&state=other",
            "http://127.0.0.1:43124/callback?code=a&state=" + state,
            "https://evil.example/callback?code=a&state=" + state,
            "http://127.0.0.1:43123/callback?error=access_denied&state=" + state,
            "http://127.0.0.1:43123/callback?state=" + state,
        ):
            with self.subTest(location=location), \
                    mock.patch.object(self.ct, "_no_redirect_request",
                                      return_value=FakeResponse(status=303, headers={"Location": location})), \
                    mock.patch.object(self.ct, "post_json") as post:
                with self.assertRaisesRegex(self.ct.McpError, "重新授权|回调与注册的地址不符"):
                    self.ct._exchange_authorization_code(
                        "https://mcpcn.coros.com/oauth2/authorize", "ticket", client, "verifier", state)
                post.assert_not_called()

    def test_register_client_caches_by_issuer_and_redirect(self):
        registered = {"client_id": "abc", "redirect_uris": [self.ct.LOGIN_REDIRECT_URI]}
        with mock.patch.object(self.ct, "post_json", return_value=registered) as post:
            first = self.ct.register_client(self.ct.LOGIN_REDIRECT_URI)
            second = self.ct.register_client(self.ct.LOGIN_REDIRECT_URI)
        post.assert_called_once()
        self.assertEqual(first, second)
        self.assertEqual(first["issuer"], self.ct.AUTH_BASE)
        self.assertEqual(first["redirect_uri"], self.ct.LOGIN_REDIRECT_URI)
        self.ct._set_gateway("https://mcpeu.coros.com")
        with mock.patch.object(self.ct, "post_json", return_value=dict(registered, client_id="eu")) as post:
            eu = self.ct.register_client(self.ct.LOGIN_REDIRECT_URI)
        post.assert_called_once()
        self.assertEqual(eu["issuer"], "https://mcpeu.coros.com")

    def test_serve_full_official_flow_saves_token_and_only_then_marks_verified(self):
        token = {"access_token": "a", "refresh_token": "r", "issuer": "https://mcpcn.coros.com", "client_id": "client"}
        login = {"loginUrl": "https://mcpcn.coros.com/cli/login/session", "sessionId": "s", "pollToken": "p", "intervalSeconds": 2}
        cli = {"client_id": "client", "redirect_uri": self.ct.LOGIN_REDIRECT_URI, "issuer": "https://mcpcn.coros.com"}
        stdout = io.StringIO()
        with mock.patch.object(self.ct, "load_token", return_value=None), \
                mock.patch.object(self.ct, "register_client", return_value=cli), \
                mock.patch.object(self.ct, "pkce_pair", return_value=("verifier", "challenge")), \
                mock.patch.object(self.ct, "post_json", return_value=login) as post, \
                mock.patch.object(self.ct, "_poll_login_session", return_value="ticket") as poll, \
                mock.patch.object(self.ct, "_exchange_authorization_code", return_value=token) as exchange, \
                mock.patch.object(self.ct, "fetch_profile", return_value={"ok": True, "who": "Runner", "rec": "12-17 · 5km"}), \
                mock.patch.object(self.ct, "_open_provider_browser", return_value=True) as opened, \
                contextlib.redirect_stdout(stdout):
            os.environ.pop("COROS_NO_BROWSER")
            result = self.ct.run_serve()
        self.assertEqual(result, 0)
        post.assert_called_once_with("https://mcpcn.coros.com/api/v1/cli/login-sessions", {"clientId": "client"})
        poll.assert_called_once_with(login, 2.0)
        opened.assert_called_once_with(login["loginUrl"])
        self.assertEqual(self.ct.load_token(), token)
        auth_url = urllib.parse.urlsplit(exchange.call_args.args[0])
        self.assertEqual(auth_url.netloc, "mcpcn.coros.com")
        self.assertEqual(urllib.parse.parse_qs(auth_url.query)["code_challenge"], ["challenge"])
        self.assertEqual(urllib.parse.parse_qs(auth_url.query)["redirect_uri"], [self.ct.LOGIN_REDIRECT_URI])
        self.assertEqual(exchange.call_args.args[1:3], ("ticket", cli))
        self.assertEqual(exchange.call_args.args[3], "verifier")
        output = stdout.getvalue()
        self.assertIn("[AUTH_URL] https://mcpcn.coros.com/cli/login/session", output)
        self.assertLess(output.index("[AUTH_URL]"), output.index("[VERIFIED]"))
        self.assertLess(output.index("[VERIFIED]"), output.index("[READY]"))
        self.assertIn("12-17 · 5km", output)

    def test_serve_always_requests_fresh_browser_login_even_with_valid_saved_token(self):
        token = {"access_token": "a", "refresh_token": "r", "issuer": "https://mcpcn.coros.com", "client_id": "client"}
        login = {"loginUrl": "https://mcpcn.coros.com/cli/login/fresh", "sessionId": "fresh", "pollToken": "p"}
        cli = {"client_id": "client", "redirect_uri": self.ct.LOGIN_REDIRECT_URI, "issuer": "https://mcpcn.coros.com"}
        with mock.patch.object(self.ct, "load_token", return_value=dict(token)), \
                mock.patch.object(self.ct, "register_client", return_value=cli), \
                mock.patch.object(self.ct, "post_json", return_value=login) as post, \
                mock.patch.object(self.ct, "_poll_login_session", return_value="ticket") as poll, \
                mock.patch.object(self.ct, "_exchange_authorization_code", return_value=token), \
                mock.patch.object(self.ct, "fetch_profile", return_value={"ok": True, "who": "Runner", "rec": ""}), \
                mock.patch.object(self.ct, "_open_provider_browser", return_value=True) as opened, \
                mock.patch.object(self.ct.Mcp, "whoami") as cached, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            os.environ.pop("COROS_NO_BROWSER")
            result = self.ct.run_serve()
        self.assertEqual(result, 0)
        post.assert_called_once_with("https://mcpcn.coros.com/api/v1/cli/login-sessions", {"clientId": "client"})
        poll.assert_called_once()
        opened.assert_called_once_with(login["loginUrl"])
        cached.assert_not_called()
        self.assertIn("[VERIFIED] Runner", output.getvalue())

    def test_serve_requires_profile_read_for_success(self):
        token = {"access_token": "a", "refresh_token": "r", "issuer": "https://mcpcn.coros.com", "client_id": "client"}
        login = {"loginUrl": "https://mcpcn.coros.com/cli/login/session", "sessionId": "s", "pollToken": "p"}
        cli = {"client_id": "client", "redirect_uri": self.ct.LOGIN_REDIRECT_URI, "issuer": "https://mcpcn.coros.com"}
        with mock.patch.object(self.ct, "register_client", return_value=cli), \
                mock.patch.object(self.ct, "post_json", return_value=login), \
                mock.patch.object(self.ct, "_poll_login_session", return_value="ticket"), \
                mock.patch.object(self.ct, "_exchange_authorization_code", return_value=token), \
                mock.patch.object(self.ct, "fetch_profile", return_value={"ok": False, "err": "unauthorized"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.ct.run_serve(), 1)
        self.assertEqual(self.ct.load_token(), token)
        self.assertIn("[CONNECTED]", output.getvalue())
        self.assertIn("[FAIL]", output.getvalue())
        self.assertNotIn("[VERIFIED]", output.getvalue())
        self.assertNotIn("[READY]", output.getvalue())

    def test_fetch_profile_rejects_empty_or_missing_nickname_without_record_claim(self):
        token = {"access_token": "a", "issuer": "https://mcpcn.coros.com"}
        for info in ("", "No such field", "Nickname:   ", "Height: 180\nWeight: 70"):
            with self.subTest(info=info), \
                    mock.patch.object(self.ct.Mcp, "tool", return_value=info):
                profile = self.ct.fetch_profile(token)
            self.assertFalse(profile["ok"])
            self.assertTrue(profile["err"])
            self.assertNotIn("rec", profile)

    def test_fetch_profile_accepts_name_even_when_no_recent_runs(self):
        token = {"access_token": "a", "issuer": "https://mcpcn.coros.com"}
        with mock.patch.object(self.ct.Mcp, "tool", side_effect=["Nickname: Runner\nHeight: 180\nWeight: 70", "No runs"]):
            profile = self.ct.fetch_profile(token)
        self.assertTrue(profile["ok"])
        self.assertEqual(profile["who"], "Runner · 180cm · 70kg")
        self.assertEqual(profile.get("rec", ""), "")

    def test_check_distinguishes_network_error_from_expired_login(self):
        self.ct.save_token({"access_token": "a", "refresh_token": "r", "issuer": "https://mcpcn.coros.com"})
        for error, marker in ((self.ct.McpError("offline"), "[FAIL]"), (self.ct.McpAuthError("401"), "[EXPIRED]")):
            with self.subTest(marker=marker), \
                    mock.patch.object(self.ct.Mcp, "whoami", side_effect=error), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(self.ct.run_check(), 1)
            self.assertTrue(output.getvalue().startswith(marker))


if __name__ == "__main__":
    unittest.main()
