"""``prepd`` account commands: against a fake transport, and end to end against both services."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from prepd import auth
from prepd.auth import (
    AuthorizationFailed,
    FileCredentials,
    KeyringCredentials,
    LoopbackAuthorizer,
    default_credentials,
    pkce_pair,
)
from prepd.cli import main
from tests.fake_oauth import LIST_B
from tests.level4 import Stack, build_stack
from tests.prepd.test_cli import FakeTransport

AGENT = "http://agent.test"
ENV = {"PREPD_AGENT_URL": AGENT}


class MemoryCredentials:
    def __init__(self, token: str | None = None) -> None:
        self.tokens: dict[str, str] = {AGENT: token} if token else {}

    def load(self, service_url: str) -> str | None:
        return self.tokens.get(service_url)

    def save(self, service_url: str, token: str) -> None:
        self.tokens[service_url] = token

    def clear(self, service_url: str) -> None:
        self.tokens.pop(service_url, None)

    def describe(self) -> str:
        return "memory"


class ThroughStack:
    """A CLI transport that calls the in-memory agent service."""

    def __init__(self, stack: Stack) -> None:
        self.stack = stack

    def send(
        self, method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        assert url.startswith(AGENT)
        response = self.stack.agent.request(
            method, url.removeprefix(AGENT), headers=headers, json=body
        )
        return response.status_code, response.json()


def run(
    args: list[str],
    transport: Any,
    credentials: MemoryCredentials,
    *,
    stdin: str = "",
    env: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        args,
        transport=transport,
        env=ENV if env is None else env,
        stdin=io.StringIO(stdin),
        stdout=out,
        stderr=err,
        credentials=credentials,
        **kwargs,
    )
    return code, out.getvalue(), err.getvalue()


def browser_for(stack: Stack, user: str = "alice", **kwargs: Any) -> Any:
    def authorize(url: str, redirect_uri: str) -> dict[str, str]:
        assert redirect_uri == "http://127.0.0.1:8765/callback"
        answer: dict[str, str] = stack.fake.browser(url, user, **kwargs)
        return answer

    return authorize


class TestEndToEnd:
    """The getting-started path, typed into the real CLI against both services."""

    def test_login_connect_everything_return_later_disconnect_and_logout(self) -> None:
        stack = build_stack()
        via, creds = ThroughStack(stack), MemoryCredentials()
        opened: list[str] = []

        code, out, _ = run(["login"], via, creds, authorize=browser_for(stack))
        assert code == 0 and "Signed in as alice@example.test" in out
        assert out.startswith(f"Contacting {AGENT}")  # not silent while the service wakes
        token = creds.tokens[AGENT]
        assert token.startswith("prepd_s_") and token not in out

        code, out, _ = run(["connections"], via, creds)
        assert out.count("not connected") == 3 and "prepd connect google" in out

        for provider in ("google", "dropbox"):
            code, out, _ = run(["connect", provider], via, creds, authorize=browser_for(stack))
            assert code == 0 and "connected as alice@" in out
        trello = stack.fake.trello_token("alice")
        code, out, _ = run(
            ["connect", "trello"],
            via,
            creds,
            stdin="2\n",
            open_browser=opened.append,
            read_secret=lambda prompt: trello + "\n",
        )
        assert code == 0, out
        assert "1. Team board / To do" in out and "(list: Doing)" in out
        assert opened and opened[0].startswith("https://trello.com/1/authorize")
        assert trello not in out

        # "Return later": a new CLI process with only what the credential store kept.
        code, out, _ = run(["whoami"], via, MemoryCredentials(token))
        assert code == 0 and "alice@example.test" in out and "session" in out
        code, out, _ = run(["connections"], via, MemoryCredentials(token))
        assert out.count("✓") == 3
        code, out, _ = run(["sessions"], via, creds)
        assert "(this one)" in out

        code, out, _ = run(["disconnect", "dropbox"], via, creds)
        assert code == 0 and "access was revoked at Dropbox" in out
        code, out, _ = run(["disconnect", "dropbox"], via, creds)
        assert "was not connected" in out

        code, out, _ = run(["logout"], via, creds)
        assert code == 0 and creds.tokens == {}
        # The token the client threw away is dead on the server too.
        assert (
            stack.agent.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code
            == 401
        )
        code, _, err = run(["connections"], via, creds)
        assert code == 2 and "prepd login" in err

    def test_tokens_from_the_cli(self) -> None:
        stack = build_stack()
        via, creds = ThroughStack(stack), MemoryCredentials()
        run(["login"], via, creds, authorize=browser_for(stack))

        code, out, _ = run(["token", "create", "--name", "ci", "--scope", "chat"], via, creds)
        assert code == 0 and "shown once" in out
        secret = next(line.strip() for line in out.splitlines() if "prepd_pat_" in line)
        token_id = out.split()[1]

        # A script uses it through PREPD_KEY, with no saved session at all.
        script_env = ENV | {"PREPD_KEY": secret}
        code, out, _ = run(["whoami"], via, MemoryCredentials(), env=script_env)
        assert code == 0 and "token" in out
        code, out, _ = run(["token", "list"], via, creds)
        assert "ci" in out and "[chat]" in out and secret not in out

        code, out, _ = run(["token", "revoke", token_id], via, creds)
        assert code == 0 and "revoked" in out
        code, out, _ = run(["whoami"], via, MemoryCredentials(), env=script_env)
        assert code == 1 and "unauthorized" in out
        code, out, _ = run(["token", "list"], via, creds)
        assert "revoked" in out
        code, _, err = run(["token", "create", "--name", "x", "--days", "0"], via, creds)
        assert code == 2 and "--days" in err
        code, out, _ = run(["token", "create", "--name", "x", "--days", "400"], via, creds)
        assert code == 1 and "at most 90 days" in out

    def test_logout_all(self) -> None:
        stack = build_stack()
        via, here, there = ThroughStack(stack), MemoryCredentials(), MemoryCredentials()
        run(["login"], via, here, authorize=browser_for(stack))
        run(["login"], via, there, authorize=browser_for(stack))
        code, out, _ = run(["logout", "--all"], via, here)
        assert code == 0 and "2 sessions ended" in out
        code, out, _ = run(["logout"], via, there)  # already ended on the service
        assert code == 0 and "already ended" in out and there.tokens == {}
        code, out, _ = run(["logout"], via, there)
        assert "not signed in" in out

    def test_connect_with_list_id_flag_and_without_a_choice(self) -> None:
        stack = build_stack()
        via, creds = ThroughStack(stack), MemoryCredentials()
        run(["login"], via, creds, authorize=browser_for(stack))
        token = stack.fake.trello_token("alice")
        secret = lambda prompt: token  # noqa: E731

        code, out, _ = run(
            ["connect", "trello"], via, creds, stdin="9\n", open_browser=print, read_secret=secret
        )
        assert code == 1 and "No list chosen" in out
        code, out, _ = run(["connections"], via, creds)
        assert "choose the Trello list for prep issues: prepd connect trello" in out
        code, out, _ = run(
            ["connect", "trello", "--list-id", LIST_B],
            via,
            creds,
            open_browser=print,
            read_secret=secret,
        )
        assert code == 0 and "(list: Doing)" in out

        stack.fake.trello_lists["alice"] = []
        code, out, _ = run(
            ["connect", "trello"], via, creds, open_browser=print, read_secret=secret
        )
        assert code == 1 and "no open lists" in out
        code, out, _ = run(
            ["connect", "trello"], via, creds, open_browser=print, read_secret=lambda prompt: " "
        )
        assert code == 1 and "No token given" in out

    def test_refusals_leave_nothing_saved(self) -> None:
        stack = build_stack()
        via, creds = ThroughStack(stack), MemoryCredentials()

        def other_state(url: str, redirect_uri: str) -> dict[str, str]:
            return stack.fake.browser(url) | {"state": "someone-elses-state"}

        code, out, _ = run(["login"], via, creds, authorize=other_state)
        assert code == 1 and "different sign-in" in out and creds.tokens == {}

        def refuses(url: str, redirect_uri: str) -> dict[str, str]:
            raise AuthorizationFailed("the provider refused: access_denied")

        code, _, err = run(["login"], via, creds, authorize=refuses)
        assert code == 1 and "access_denied" in err and creds.tokens == {}

        run(["login"], via, creds, authorize=browser_for(stack))
        code, out, _ = run(["connect", "google"], via, creds, authorize=other_state)
        assert code == 1 and "different request" in out
        stack.fake.google_grants = "openid email"
        code, out, _ = run(["connect", "google"], via, creds, authorize=browser_for(stack))
        assert code == 1 and "scope_not_granted" in out and "NEXT STEP" in out
        code, out, _ = run(["connections"], via, creds)
        assert out.count("not connected") == 3


class TestAgainstFakeTransport:
    def test_service_errors_are_rendered_with_a_next_step(self) -> None:
        error = {"error": {"code": "signin_not_configured", "message": "Not set up"}}
        creds = MemoryCredentials("prepd_s_x")
        for args in (
            ["login"],
            ["whoami"],
            ["sessions"],
            ["connections"],
            ["connect", "google"],
            ["disconnect", "google"],
            ["token", "create", "--name", "x"],
            ["token", "list"],
            ["token", "revoke", "pat_1"],
            ["logout"],
        ):
            code, out, _ = run(args, FakeTransport([(503, error)]), creds)
            assert code == 1, args
            assert "Not set up" in out and "NEXT STEP" in out
        assert creds.tokens  # a failed logout keeps the token, so it can be revoked later

    def test_complete_errors(self) -> None:
        error = {"error": {"code": "oauth_state_mismatch", "message": "Nope"}}
        started = {
            "authorization_url": "https://x",
            "state": "s1",
            "redirect_uri": "http://127.0.0.1:8765/callback",
        }
        back = lambda url, redirect: {"state": "s1", "code": "c1"}  # noqa: E731
        fake = FakeTransport([(200, started), (400, error)])
        code, out, _ = run(["login"], fake, MemoryCredentials(), authorize=back)
        assert code == 1 and "start again" in out
        sent = fake.sent[1].body or {}
        assert sent["state"] == "s1" and sent["code"] == "c1" and len(sent["code_verifier"]) >= 43

        fake = FakeTransport([(200, started | {"kind": "code"}), (400, error)])
        code, out, _ = run(["connect", "google"], fake, MemoryCredentials("t"), authorize=back)
        assert code == 1

        pending = {"provider": "trello", "status": "needs_attention", "choices": []}
        fake = FakeTransport([(200, started | {"kind": "token"}), (200, pending), (400, error)])
        code, out, _ = run(
            ["connect", "trello", "--list-id", "a" * 24],
            fake,
            MemoryCredentials("t"),
            open_browser=print,
            read_secret=lambda prompt: "tok",
        )
        assert code == 1 and fake.sent[2].method == "PATCH"

    def test_disconnect_without_confirmed_revocation_says_what_to_do(self) -> None:
        answer = {"provider": "google", "removed": True, "revoked": False}
        code, out, _ = run(
            ["disconnect", "google"], FakeTransport([(200, answer)]), MemoryCredentials("t")
        )
        assert code == 0 and "did not confirm the revocation" in out

    def test_account_commands_need_a_session_not_a_key(self) -> None:
        env = ENV | {"PREPD_KEY": "prepd_pat_x"}
        for args in (["connect", "google"], ["disconnect", "google"], ["token", "revoke", "x"]):
            code, _, err = run(args, FakeTransport([]), MemoryCredentials(), env=env)
            assert code == 2 and "prepd login" in err

    def test_secret_is_read_from_stdin_when_there_is_no_terminal(self) -> None:
        started = {"authorization_url": "https://trello", "state": "s1", "kind": "token"}
        done = {"provider": "trello", "status": "connected", "account": "alice"}
        fake = FakeTransport([(200, started), (200, done)])
        code, out, _ = run(
            ["connect", "trello"],
            fake,
            MemoryCredentials("t"),
            stdin="tok123\n",
            open_browser=print,
        )
        assert code == 0 and "Paste the token" in out
        assert (fake.sent[1].body or {})["token"] == "tok123"

    def test_empty_token_list(self) -> None:
        _, out, _ = run(
            ["token", "list"], FakeTransport([(200, {"items": []})]), MemoryCredentials("t")
        )
        assert "No tokens." in out


class TestPkce:
    def test_pair_matches_the_servers_s256(self) -> None:
        from baskd.oauth_client import s256_challenge

        verifier, challenge = pkce_pair()
        assert 43 <= len(verifier) <= 128 and len(challenge) == 43
        assert s256_challenge(verifier) == challenge
        assert pkce_pair()[0] != verifier


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestLoopbackAuthorizer:
    def test_receives_the_redirect_on_the_loopback_address(self) -> None:
        port = free_port()
        said: list[str] = []
        pages: list[bytes] = []

        def browser(url: str) -> None:
            def visit() -> None:
                base = f"http://127.0.0.1:{port}"
                try:
                    urllib.request.urlopen(f"{base}/favicon.ico", timeout=5)
                except urllib.error.HTTPError as error:
                    assert error.code == 404
                with urllib.request.urlopen(f"{base}/callback?code=c1&state=s1", timeout=5) as page:
                    pages.append(page.read())

            threading.Thread(target=visit, daemon=True).start()

        authorizer = LoopbackAuthorizer(browser, said.append, timeout=10)
        answer = authorizer("https://accounts.example/auth", f"http://127.0.0.1:{port}/callback")
        assert answer == {"code": "c1", "state": "s1"}
        assert "https://accounts.example/auth" in said[0]
        deadline = threading.Event()
        deadline.wait(0.2)
        assert pages and b"close this tab" in pages[0]

    def test_provider_error_and_missing_code(self) -> None:
        for query, message in (
            ("error=access_denied&state=s", "access_denied"),
            ("state=s", "no code"),
        ):
            port = free_port()

            def browser(url: str, query: str = query, port: int = port) -> None:
                target = f"http://127.0.0.1:{port}/callback?{query}"
                threading.Thread(
                    target=lambda: urllib.request.urlopen(target, timeout=5).read(), daemon=True
                ).start()

            authorizer = LoopbackAuthorizer(browser, lambda line: None, timeout=10)
            with pytest.raises(AuthorizationFailed, match=message):
                authorizer("https://x", f"http://127.0.0.1:{port}/callback")

    def test_times_out_refuses_remote_redirects_and_busy_ports(self) -> None:
        quiet = LoopbackAuthorizer(lambda url: None, lambda line: None, timeout=0.2)
        with pytest.raises(AuthorizationFailed, match="no answer"):
            quiet("https://x", f"http://127.0.0.1:{free_port()}/callback")
        for redirect in (
            "https://evil.example/callback",
            "http://evil.example:80/cb",
            "http://127.0.0.1/cb",
        ):
            with pytest.raises(AuthorizationFailed, match="not a local address"):
                quiet("https://x", redirect)
        import socket

        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            with pytest.raises(AuthorizationFailed, match="cannot listen"):
                quiet("https://x", f"http://127.0.0.1:{busy.getsockname()[1]}/callback")


class TestCredentialStores:
    def test_file_store_is_private_and_per_service(self, tmp_path: Path) -> None:
        path = tmp_path / "prepd" / "credentials.json"
        store = FileCredentials(path)
        assert store.load(AGENT) is None
        store.save(AGENT, "t1")
        store.save("http://other", "t2")
        assert (store.load(AGENT), store.load("http://other")) == ("t1", "t2")
        assert path.stat().st_mode & 0o777 == 0o600
        store.clear(AGENT)
        store.clear(AGENT)
        assert store.load(AGENT) is None and store.load("http://other") == "t2"
        assert str(path) in store.describe()
        path.write_text("[]")
        assert store.load(AGENT) is None
        path.write_text("not json")
        assert store.load(AGENT) is None

    def test_keyring_store_uses_the_os_backend(self, tmp_path: Path) -> None:
        class Backend:
            def __init__(self) -> None:
                self.items: dict[tuple[str, str], str] = {}

            def get_password(self, service: str, name: str) -> str | None:
                return self.items.get((service, name))

            def set_password(self, service: str, name: str, value: str) -> None:
                self.items[(service, name)] = value

            def delete_password(self, service: str, name: str) -> None:
                del self.items[(service, name)]

        backend = Backend()
        store = KeyringCredentials(backend, FileCredentials(tmp_path / "c.json"))
        store.save(AGENT, "t1")
        assert backend.items == {("prepd", AGENT): "t1"} and store.load(AGENT) == "t1"
        assert "operating system" in store.describe()
        store.clear(AGENT)
        store.clear(AGENT)
        assert store.load(AGENT) is None and not (tmp_path / "c.json").exists()

        headless = KeyringCredentials(None, FileCredentials(tmp_path / "c.json"))
        headless.save(AGENT, "t2")
        assert headless.load(AGENT) == "t2" and "c.json" in headless.describe()
        headless.clear(AGENT)
        assert headless.load(AGENT) is None

    def test_default_store_choice(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        forced = default_credentials({"PREPD_CREDENTIALS_FILE": str(tmp_path / "f.json")})
        assert isinstance(forced, FileCredentials)
        monkeypatch.setattr(auth, "_keyring_backend", lambda: None)
        fallback = default_credentials({"XDG_CONFIG_HOME": str(tmp_path)})
        fallback.save(AGENT, "t")
        assert json.loads((tmp_path / "prepd" / "credentials.json").read_text()) == {AGENT: "t"}
