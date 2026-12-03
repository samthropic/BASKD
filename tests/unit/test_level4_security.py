"""Level 4.1 verification: two users against the whole stack, offline.

Each class is one line of the handout's verification list. Every refusal is paired with an
authorized request that succeeds, so "reject everything" cannot pass.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from baskd.agent.auth import hash_secret
from baskd.agent.keys import new_key
from baskd.agent.model import ModelReply, ToolCall
from baskd.identity import ActingUser, AssertionSigner, generate_keypair
from prepd.auth import pkce_pair
from tests.fake_oauth import LIST_A, LIST_B
from tests.level4 import (
    PG_URL,
    Stack,
    account_of,
    build_stack,
    connect,
    connect_all,
    database,
    sign_in,
    unique_user,
)

PREP = {
    "title": "Sprint planning",
    "start": "2027-03-02T10:00:00-05:00",
    "end": "2027-03-02T10:30:00-05:00",
    "agenda": "1. Goals\n2. Risks",
    "event_id": "",
}
WINDOW = {"from": "2027-03-01T00:00:00Z", "to": "2027-03-08T00:00:00Z"}
EVENT = {"title": "Private 1:1", "start": "2027-03-02T15:00:00Z", "end": "2027-03-02T15:30:00Z"}


def propose(**overrides: Any) -> ModelReply:
    return ModelReply(
        text="I propose a meeting.",
        tool_calls=[ToolCall("t1", "propose_meeting_prep", PREP | overrides)],
        stop="tool_use",
    )


def list_week() -> ModelReply:
    args = {"window_start": WINDOW["from"], "window_end": WINDOW["to"]}
    return ModelReply(tool_calls=[ToolCall("l1", "list_events", args)], stop="tool_use")


def ask(stack: Stack, headers: dict[str, str], text: str = "plan it") -> dict[str, Any]:
    cid = stack.agent.post("/v1/conversations", headers=headers).json()["id"]
    reply = stack.agent.post(
        f"/v1/conversations/{cid}/messages", json={"text": text}, headers=headers
    )
    assert reply.status_code == 200, reply.text
    body: dict[str, Any] = reply.json()
    return body


def approve(stack: Stack, headers: dict[str, str], proposal: dict[str, Any]) -> Any:
    return stack.agent.post(
        f"/v1/proposals/{proposal['id']}/approve",
        json={"payload_hash": proposal["payload_hash"]},
        headers=headers,
    )


@pytest.fixture(params=["sqlite", "postgres"])
def location(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "postgres" and not PG_URL:
        pytest.skip("BASKD_AGENT_TEST_DATABASE_URL is not set")
    return database(request.param, tmp_path)


class TestScenario:
    """The control: a new user signs in, connects three providers and completes a scenario."""

    def test_sign_in_connect_and_prepare_a_meeting_on_the_users_own_accounts(self) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack, "alice")
        connect_all(stack, alice, "alice")

        status = {
            c["provider"]: c
            for c in stack.agent.get("/v1/connections", headers=alice).json()["items"]
        }
        assert {p: c["status"] for p, c in status.items()} == {
            "google": "connected",
            "dropbox": "connected",
            "trello": "connected",
        }
        assert status["google"]["account"] == "alice@example.test"
        assert status["dropbox"]["account"] == "alice@dropbox.test"
        assert status["trello"]["account"] == "alice"
        assert status["trello"]["settings"]["list_name"] == "To do"
        assert "https://www.googleapis.com/auth/calendar.events" in status["google"]["scopes"]

        reply = ask(stack, alice)
        done = approve(stack, alice, reply["proposal"])
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "executed"
        account = account_of(stack, alice)
        # Every provider object was built from alice's own tokens, for alice's account.
        assert {(a, owner) for a, _, owner in stack.providers.built} == {(account, "alice")}
        assert {p for _, p, _ in stack.providers.built} == {"google", "dropbox", "trello"}

    def test_sign_in_does_not_grant_calendar_access(self) -> None:
        stack = build_stack(script=[list_week(), ModelReply(text="Connect your calendar.")])
        alice = sign_in(stack)
        reply = ask(stack, alice, "what is on my calendar")
        # Signed in with Google, but the calendar was never connected: nothing is read.
        assert reply["tool_calls"] == [
            {"name": "list_events", "ok": False, "summary": "provider_not_connected"}
        ]
        assert stack.providers.built == []


class TestIsolation:
    def test_user_b_cannot_read_or_act_on_user_a_conversation_or_proposal(self) -> None:
        stack = build_stack(script=[propose(), ModelReply(text="hi bob")])
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        connect_all(stack, alice, "alice")
        connect_all(stack, bob, "bob")
        reply = ask(stack, alice)
        cid, proposal = reply["conversation_id"], reply["proposal"]

        for response in (
            stack.agent.post(f"/v1/conversations/{cid}/messages", json={"text": "x"}, headers=bob),
            stack.agent.post(f"/v1/conversations/{cid}/cancel", headers=bob),
            stack.agent.get(f"/v1/proposals/{proposal['id']}", headers=bob),
            approve(stack, bob, proposal),
            stack.agent.post(f"/v1/proposals/{proposal['id']}/reject", headers=bob),
        ):
            assert response.status_code == 404, response.text
            assert "Sprint planning" not in response.text
        # Nothing ran for anyone, and alice's proposal is untouched and still hers to approve.
        assert (
            stack.agent.get(f"/v1/proposals/{proposal['id']}", headers=alice).json()["status"]
            == "pending"
        )
        assert approve(stack, alice, proposal).json()["status"] == "executed"
        assert "bob" not in {owner for _, _, owner in stack.providers.built}

    def test_direct_api_calls_reach_only_the_callers_own_calendar(self) -> None:
        stack = build_stack()
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        connect(stack, alice, "google", "alice")
        connect(stack, bob, "google", "bob")
        a, b = account_of(stack, alice), account_of(stack, bob)

        created = stack.api.post("/events", json=EVENT, headers=stack.assertion(a))
        assert created.status_code == 201, created.text
        event_id = created.json()["id"]

        assert stack.api.get(f"/events/{event_id}", headers=stack.assertion(a)).status_code == 200
        for response in (
            stack.api.get(f"/events/{event_id}", headers=stack.assertion(b)),
            stack.api.put(f"/events/{event_id}", json=EVENT, headers=stack.assertion(b)),
            stack.api.delete(f"/events/{event_id}", headers=stack.assertion(b)),
        ):
            assert response.status_code == 404
        listed = stack.api.get("/events", params=WINDOW, headers=stack.assertion(b))
        assert listed.json()["items"] == []
        assert stack.api.get(f"/events/{event_id}", headers=stack.assertion(a)).status_code == 200

    def test_a_user_id_in_the_request_is_ignored(self) -> None:
        stack = build_stack()
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        connect(stack, alice, "google", "alice")
        a, b = account_of(stack, alice), account_of(stack, bob)
        stack.api.post("/events", json=EVENT, headers=stack.assertion(a))

        # Bob claims to be alice every way a client can, except the signed assertion.
        response = stack.api.get(
            "/events",
            params=WINDOW | {"user_id": a, "account_id": a},
            headers=stack.assertion(b) | {"X-User-Id": a, "X-Account-Id": a},
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "provider_not_connected"

    def test_connections_are_per_account(self) -> None:
        stack = build_stack()
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        connect_all(stack, alice, "alice")

        bobs = stack.agent.get("/v1/connections", headers=bob).json()["items"]
        assert {c["status"] for c in bobs} == {"not_connected"}
        assert all(c["account"] is None for c in bobs)
        # Bob "disconnecting" touches nothing of alice's.
        assert stack.agent.delete("/v1/connections/google", headers=bob).json() == {
            "provider": "google",
            "removed": False,
            "revoked": False,
        }
        alices = stack.agent.get("/v1/connections", headers=alice).json()["items"]
        assert {c["status"] for c in alices} == {"connected"}

    def test_a_connect_flow_started_by_user_a_cannot_be_finished_by_user_b(self) -> None:
        stack = build_stack()
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        flow = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        back = stack.fake.browser(flow["authorization_url"], "alice")

        stolen = stack.agent.post("/v1/connections/google/complete", json=back, headers=bob)
        assert stolen.status_code == 400
        assert stolen.json()["error"]["code"] == "oauth_state_mismatch"
        for headers in (alice, bob):  # alice's calendar is linked to nobody
            items = stack.agent.get("/v1/connections", headers=headers).json()["items"]
            assert {c["status"] for c in items} == {"not_connected"}

    def test_user_without_connections_never_gets_another_users_or_a_shared_account(self) -> None:
        stack = build_stack(script=[propose()])
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        connect_all(stack, alice, "alice")
        built = len(stack.providers.built)

        reply = ask(stack, bob)
        refused = approve(stack, bob, reply["proposal"])
        assert refused.status_code == 409
        error = refused.json()["error"]
        assert error["code"] == "provider_not_connected"
        assert "prepd connect google" in error["message"]
        assert len(stack.providers.built) == built  # no provider object was even built
        # The work is not lost: the proposal is still pending for after bob connects.
        connect_all(stack, bob, "bob")
        assert approve(stack, bob, reply["proposal"]).json()["status"] == "executed"

    def test_workflow_names_every_missing_connection_before_any_step_runs(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect(stack, alice, "google")
        a = account_of(stack, alice)
        body = {k: v for k, v in PREP.items() if k != "event_id"}
        response = stack.api.post("/workflows/meeting-prep", json=body, headers=stack.assertion(a))
        assert response.status_code == 409
        assert response.json()["error"]["message"].startswith("Not connected: dropbox, trello")
        events = stack.api.get("/events", params=WINDOW, headers=stack.assertion(a)).json()
        assert events["items"] == []  # the calendar step did not run


class TestApiTrustsOnlyTheAssertion:
    def test_missing_forged_expired_and_wrong_audience_assertions_are_refused(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect(stack, alice, "google")
        a = account_of(stack, alice)
        other_private, _ = generate_keypair()
        user = ActingUser(a, "sess_x", "session")
        forged = AssertionSigner(other_private).sign(user)
        expired = AssertionSigner(stack.crypto["private"], clock=lambda: 1_000_000).sign(user)
        good = stack.signer.sign(user)
        header, claims, signature = good.split(".")
        tampered = f"{header}.{claims[:-2]}xx.{signature}"

        assert stack.api.get("/events", params=WINDOW).status_code == 401
        for bad in (forged, expired, tampered, "not-a-token", ""):
            response = stack.api.get(
                "/events", params=WINDOW, headers={"X-Prepd-User-Assertion": bad}
            )
            assert response.status_code == 401, bad
            assert response.json()["error"]["code"] == "unauthorized"
        ok = stack.api.get("/events", params=WINDOW, headers={"X-Prepd-User-Assertion": good})
        assert ok.status_code == 200
        # The health check still needs no user.
        health = stack.api.get("/health").json()
        assert health["provider"] == "per-user:memory"
        assert health["auth_mode"] == "user"  # what the deploy smoke check keys on
        assert stack.api.get("/ready").status_code == 200

    def test_an_access_token_assertion_cannot_manage_connections_on_the_api(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        a = account_of(stack, alice)
        as_token = stack.assertion(a, kind="token")
        for response in (
            stack.api.post("/connections/google/start", headers=as_token),
            stack.api.post(
                "/connections/google/complete",
                json={"state": "s" * 20, "code": "c"},
                headers=as_token,
            ),
            stack.api.patch("/connections/trello", json={"list_id": LIST_A}, headers=as_token),
            stack.api.delete("/connections/google", headers=as_token),
        ):
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "session_required"
        assert stack.api.get("/connections", headers=as_token).status_code == 200


class TestCredentialLifecycle:
    def test_missing_invalid_and_unknown_credentials(self) -> None:
        stack = build_stack()
        for headers in (
            {},
            {"Authorization": "Basic abc"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer prepd_s_" + "x" * 43},
            {"Authorization": "Bearer prepd_pat_" + "x" * 43},
            {"Authorization": "Bearer something-else"},
        ):
            response = stack.agent.post("/v1/conversations", headers=headers)
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "unauthorized"
            assert response.headers["WWW-Authenticate"] == "Bearer"
        assert stack.agent.post("/v1/conversations", headers=sign_in(stack)).status_code == 201

    def test_logout_revokes_on_the_server_and_a_replay_is_refused(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        other_device = sign_in(stack)
        assert stack.agent.get("/v1/me", headers=alice).status_code == 200

        assert stack.agent.post("/v1/auth/logout", headers=alice).json() == {"revoked": 1}
        for _ in range(2):  # the same token, replayed
            assert stack.agent.get("/v1/me", headers=alice).status_code == 401
            assert stack.agent.post("/v1/conversations", headers=alice).status_code == 401
        # Signing out one device does not sign out the other.
        assert stack.agent.get("/v1/me", headers=other_device).status_code == 200

    def test_logout_all_ends_a_lost_devices_session(self) -> None:
        stack = build_stack()
        lost, here = sign_in(stack), sign_in(stack)
        listed = stack.agent.get("/v1/auth/sessions", headers=here).json()["items"]
        assert [s["current"] for s in listed] == [False, True]

        assert stack.agent.post("/v1/auth/logout-all", headers=here).json() == {"revoked": 2}
        assert stack.agent.get("/v1/me", headers=lost).status_code == 401
        assert stack.agent.get("/v1/me", headers=here).status_code == 401

    def test_one_session_can_be_revoked_by_id_but_only_by_its_account(self) -> None:
        stack = build_stack()
        lost, here, bob = sign_in(stack), sign_in(stack), sign_in(stack, "bob")
        lost_id = stack.agent.get("/v1/me", headers=lost).json()["credential"]["id"]

        assert stack.agent.delete(f"/v1/auth/sessions/{lost_id}", headers=bob).status_code == 404
        assert stack.agent.get("/v1/me", headers=lost).status_code == 200
        assert stack.agent.delete(f"/v1/auth/sessions/{lost_id}", headers=here).status_code == 200
        assert stack.agent.get("/v1/me", headers=lost).status_code == 401
        assert stack.agent.get("/v1/me", headers=here).status_code == 200

    def test_expired_idle_and_disabled_sessions_are_refused(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        account = account_of(stack, alice)
        now = datetime.now(UTC)

        def session(expires: timedelta, last_used: timedelta) -> dict[str, str]:
            secret = "prepd_s_" + hash_secret(str(expires) + str(last_used))[:43]
            sid = stack.accounts.create_session(
                account, hash_secret(secret), "test", now + expires, now
            )
            stack.accounts.touch_session(sid, now + last_used)
            return {"Authorization": f"Bearer {secret}"}

        live = session(timedelta(days=1), timedelta(0))
        expired = session(timedelta(seconds=-1), timedelta(0))
        idle = session(timedelta(days=10), timedelta(days=-15))
        assert stack.agent.get("/v1/me", headers=live).status_code == 200
        assert stack.agent.get("/v1/me", headers=expired).status_code == 401
        assert stack.agent.get("/v1/me", headers=idle).status_code == 401

        stack.accounts.set_disabled(account, True)
        assert stack.agent.get("/v1/me", headers=live).status_code == 401
        assert stack.agent.get("/v1/me", headers=alice).status_code == 401
        stack.accounts.set_disabled(account, False)
        assert stack.agent.get("/v1/me", headers=alice).status_code == 200


class TestPersonalAccessTokens:
    def make(self, stack: Stack, session: dict[str, str], **body: Any) -> dict[str, Any]:
        body = {"name": "ci", "scopes": ["chat"], "expires_in_days": 7} | body
        created = stack.agent.post("/v1/tokens", json=body, headers=session)
        assert created.status_code == 201, created.text
        token: dict[str, Any] = created.json()
        stack.fake.secrets.append(token["token"])
        return token

    def test_named_token_shown_once_stored_hashed_and_scoped(self) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        token = self.make(stack, alice)
        pat = {"Authorization": f"Bearer {token['token']}"}

        listed = stack.agent.get("/v1/tokens", headers=alice).json()["items"]
        assert [(t["name"], t["scopes"], t["revoked"]) for t in listed] == [("ci", ["chat"], False)]
        assert "token" not in listed[0]
        rows = stack.accounts._all("SELECT token_hash FROM access_tokens")
        assert rows == [(hash_secret(token["token"]),)]

        # The chat scope works, and acts as alice.
        assert stack.agent.get("/v1/me", headers=pat).json()["account_id"] == account_of(
            stack, alice
        )
        reply = ask(stack, pat)
        # Insufficient scope: this token may not approve, so it cannot bypass approval.
        refused = approve(stack, pat, reply["proposal"])
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "insufficient_scope"
        reject = stack.agent.post(f"/v1/proposals/{reply['proposal']['id']}/reject", headers=pat)
        assert reject.status_code == 403
        assert approve(stack, alice, reply["proposal"]).json()["status"] == "executed"
        used = stack.agent.get("/v1/tokens", headers=alice).json()["items"][0]["last_used_at"]
        assert used is None or isinstance(used, str)

    def test_token_with_approve_scope_can_approve_and_acts_with_its_owners_connections(
        self,
    ) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        token = self.make(stack, alice, scopes=["chat", "approve"])
        pat = {"Authorization": f"Bearer {token['token']}"}
        reply = ask(stack, pat)
        assert approve(stack, pat, reply["proposal"]).json()["status"] == "executed"

    def test_a_token_cannot_manage_the_account(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        token = self.make(stack, alice, scopes=["chat", "approve"])
        pat = {"Authorization": f"Bearer {token['token']}"}
        for response in (
            stack.agent.post("/v1/tokens", json={"name": "x", "scopes": ["chat"]}, headers=pat),
            stack.agent.delete(f"/v1/tokens/{token['id']}", headers=pat),
            stack.agent.post("/v1/auth/logout", headers=pat),
            stack.agent.post("/v1/auth/logout-all", headers=pat),
            stack.agent.post("/v1/connections/google/start", headers=pat),
            stack.agent.delete("/v1/connections/google", headers=pat),
        ):
            assert response.status_code == 403, response.text
            assert response.json()["error"]["code"] == "session_required"
        assert stack.agent.get("/v1/connections", headers=pat).status_code == 200

    def test_expired_and_revoked_tokens_are_refused(self) -> None:
        stack = build_stack()
        alice, bob = sign_in(stack), sign_in(stack, "bob")
        token = self.make(stack, alice)
        pat = {"Authorization": f"Bearer {token['token']}"}
        assert stack.agent.get("/v1/me", headers=pat).status_code == 200

        # Another account cannot revoke it.
        assert stack.agent.delete(f"/v1/tokens/{token['id']}", headers=bob).status_code == 404
        assert stack.agent.get("/v1/me", headers=pat).status_code == 200
        assert stack.agent.delete(f"/v1/tokens/{token['id']}", headers=alice).status_code == 200
        assert stack.agent.get("/v1/me", headers=pat).status_code == 401
        assert stack.agent.get("/v1/tokens", headers=alice).json()["items"][0]["revoked"] is True

        account = account_of(stack, alice)
        now = datetime.now(UTC)
        secret = "prepd_pat_" + "e" * 43
        stack.accounts.create_token(
            account, hash_secret(secret), "old", ("chat",), now - timedelta(seconds=1), now
        )
        assert (
            stack.agent.get("/v1/me", headers={"Authorization": f"Bearer {secret}"}).status_code
            == 401
        )

    def test_token_limits(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        too_long = stack.agent.post(
            "/v1/tokens",
            json={"name": "x", "scopes": ["chat"], "expires_in_days": 91},
            headers=alice,
        )
        assert too_long.status_code == 422
        bad_scope = stack.agent.post(
            "/v1/tokens", json={"name": "x", "scopes": ["admin"]}, headers=alice
        )
        assert bad_scope.status_code == 422
        for n in range(10):
            self.make(stack, alice, name=f"t{n}")
        full = stack.agent.post("/v1/tokens", json={"name": "x", "scopes": ["chat"]}, headers=alice)
        assert full.status_code == 409


class TestOperatorKeys:
    def test_a_static_key_still_authenticates_but_gets_no_shared_account(self) -> None:
        key, entry = new_key("carol")
        stack = build_stack(script=[list_week(), ModelReply(text="Connect first.")], keys=entry)
        carol = {"Authorization": f"Bearer {key}"}

        me = stack.agent.get("/v1/me", headers=carol).json()
        assert (me["account_id"], me["credential"]["kind"]) == ("carol", "static")
        reply = ask(stack, carol, "what is on my calendar")
        assert reply["tool_calls"][0]["summary"] == "provider_not_connected"
        assert stack.providers.built == []
        # An operator key is not a sign-in: it cannot link provider accounts.
        refused = stack.agent.post("/v1/connections/google/start", headers=carol)
        assert refused.json()["error"]["code"] == "session_required"


class TestSignInIntegrity:
    def start(self, stack: Stack) -> tuple[str, dict[str, Any]]:
        verifier, challenge = pkce_pair()
        started = stack.agent.post("/v1/auth/login/start", json={"code_challenge": challenge})
        assert started.status_code == 200
        return verifier, started.json()

    def complete(self, stack: Stack, **body: Any) -> Any:
        return stack.agent.post("/v1/auth/login/complete", json=body)

    def no_sessions(self, stack: Stack) -> bool:
        return stack.accounts._all("SELECT id FROM sessions") == []

    def test_mismatched_state_creates_no_session(self) -> None:
        stack = build_stack()
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        response = self.complete(stack, state="A" * 48, code=back["code"], code_verifier=verifier)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "oauth_state_mismatch"
        assert "token" not in response.json()
        assert self.no_sessions(stack)

    def test_a_code_and_state_seen_in_the_browser_are_not_enough(self) -> None:
        stack = build_stack()
        _, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        attacker_verifier, _ = pkce_pair()  # the attacker never had the client's verifier
        response = self.complete(
            stack, state=back["state"], code=back["code"], code_verifier=attacker_verifier
        )
        assert response.status_code == 400
        assert self.no_sessions(stack)

    def test_reused_state_and_reused_code(self) -> None:
        stack = build_stack()
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        first = self.complete(stack, **back, code_verifier=verifier)
        assert first.status_code == 200
        # The same answer replayed: the state is spent.
        again = self.complete(stack, **back, code_verifier=verifier)
        assert again.status_code == 400
        assert again.json()["error"]["code"] == "oauth_state_mismatch"
        # A fresh sign-in with the old code: the provider refuses it.
        verifier2, flow2 = self.start(stack)
        reused = self.complete(
            stack, state=flow2["state"], code=back["code"], code_verifier=verifier2
        )
        assert reused.status_code == 400
        assert reused.json()["error"]["code"] == "signin_failed"
        assert "SECRET-DESCRIPTION" not in reused.text
        assert len(stack.accounts._all("SELECT id FROM sessions")) == 1

    def test_expired_flow(self) -> None:
        stack = build_stack()
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        stack.accounts._run("UPDATE login_flows SET expires_at = ?", past)
        assert self.complete(stack, **back, code_verifier=verifier).status_code == 400
        assert self.no_sessions(stack)

    @pytest.mark.parametrize(
        "claims",
        [
            {"audience": "another-client"},
            {"issuer": "https://evil.example"},
            {"expires_in": -3600},
            {"nonce": "not-the-nonce-we-sent"},
            {"forged_key": True},
        ],
    )
    def test_an_id_token_that_does_not_validate_creates_no_session(
        self, claims: dict[str, Any]
    ) -> None:
        from joserfc.jwk import RSAKey

        stack = build_stack()
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        real = stack.fake.id_token

        def bad_token(user: str, **kwargs: Any) -> str:
            kwargs = kwargs | claims
            if kwargs.pop("forged_key", False):
                kwargs["key"] = RSAKey.generate_key(2048, {"kid": "test-key-1"}, private=True)
            return real(user, **kwargs)

        stack.fake.id_token = bad_token  # type: ignore[method-assign]
        response = self.complete(stack, **back, code_verifier=verifier)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "signin_failed"
        assert self.no_sessions(stack)
        assert stack.accounts._all("SELECT id FROM accounts") == []

    def test_same_google_subject_is_the_same_account_and_same_email_is_not(self) -> None:
        stack = build_stack()
        first, second = sign_in(stack, "alice"), sign_in(stack, "alice")
        assert account_of(stack, first) == account_of(stack, second)
        assert account_of(stack, first).startswith("acct_")

        # A different Google account whose address is the same is a different person.
        impostor = sign_in(stack, "mallory")
        stack.accounts._run(
            "UPDATE accounts SET email = ? WHERE id = ?",
            "alice@example.test",
            account_of(stack, impostor),
        )
        assert account_of(stack, sign_in(stack, "mallory")) == account_of(stack, impostor)
        assert account_of(stack, impostor) != account_of(stack, first)
        assert len(stack.accounts._all("SELECT id FROM accounts")) == 2

    def test_invite_list(self) -> None:
        stack = build_stack(signup_allowlist="alice@example.test, @staff.test")
        sign_in(stack, "alice")
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"], "mallory")
        refused = self.complete(stack, **back, code_verifier=verifier)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_invited"
        assert len(stack.accounts._all("SELECT id FROM accounts")) == 1

    def test_sign_in_unavailable_and_unconfigured(self) -> None:
        stack = build_stack()
        verifier, flow = self.start(stack)
        back = stack.fake.browser(flow["authorization_url"])
        stack.fake.down = True
        down = self.complete(stack, **back, code_verifier=verifier)
        assert down.status_code == 503
        assert down.json()["error"] == {
            "code": "signin_unavailable",
            "message": "Google could not be reached; try again",
            "retryable": True,
        }
        assert self.no_sessions(stack)

        from baskd.agent.app import AgentSettings, create_agent_app

        bare = create_agent_app(AgentSettings(_env_file=None), api=object())  # type: ignore[call-arg]
        from fastapi.testclient import TestClient

        _, challenge = pkce_pair()
        response = TestClient(bare).post("/v1/auth/login/start", json={"code_challenge": challenge})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "signin_not_configured"


class TestConnectIntegrity:
    def test_state_mismatch_reuse_and_reused_code_store_nothing(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        flow = stack.agent.post("/v1/connections/dropbox/start", headers=alice).json()
        back = stack.fake.browser(flow["authorization_url"])

        wrong = stack.agent.post(
            "/v1/connections/dropbox/complete",
            json={"state": "Z" * 48, "code": back["code"]},
            headers=alice,
        )
        assert wrong.json()["error"]["code"] == "oauth_state_mismatch"
        # A state issued for dropbox does not work for google (and is spent by the attempt).
        crossed = stack.agent.post("/v1/connections/google/complete", json=back, headers=alice)
        assert crossed.json()["error"]["code"] == "oauth_state_mismatch"
        spent = stack.agent.post("/v1/connections/dropbox/complete", json=back, headers=alice)
        assert spent.json()["error"]["code"] == "oauth_state_mismatch"

        connect(stack, alice, "dropbox")
        flow2 = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        back2 = stack.fake.browser(flow2["authorization_url"])
        assert (
            stack.agent.post(
                "/v1/connections/google/complete", json=back2, headers=alice
            ).status_code
            == 200
        )
        flow3 = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        reused = stack.agent.post(
            "/v1/connections/google/complete",
            json={"state": flow3["state"], "code": back2["code"]},
            headers=alice,
        )
        assert reused.status_code == 400
        assert reused.json()["error"]["code"] == "oauth_exchange_failed"
        assert "SECRET-DESCRIPTION" not in reused.text

    def test_a_session_from_another_device_cannot_finish_the_flow(self) -> None:
        stack = build_stack()
        here, elsewhere = sign_in(stack), sign_in(stack)
        flow = stack.agent.post("/v1/connections/google/start", headers=here).json()
        back = stack.fake.browser(flow["authorization_url"])
        other = stack.agent.post("/v1/connections/google/complete", json=back, headers=elsewhere)
        assert other.json()["error"]["code"] == "oauth_state_mismatch"

    def test_expired_flow_and_refused_consent(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        flow = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        back = stack.fake.browser(flow["authorization_url"])
        stack.clock.now += timedelta(minutes=11)
        late = stack.agent.post("/v1/connections/google/complete", json=back, headers=alice)
        assert late.json()["error"]["code"] == "oauth_state_mismatch"

        stack.fake.google_grants = "openid email"  # the user unticked calendar access
        flow = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        back = stack.fake.browser(flow["authorization_url"])
        partial = stack.agent.post("/v1/connections/google/complete", json=back, headers=alice)
        assert partial.json()["error"]["code"] == "scope_not_granted"
        assert stack.fake.revoked  # the useless grant was handed back
        items = stack.agent.get("/v1/connections", headers=alice).json()["items"]
        assert {c["status"] for c in items} == {"not_connected"}

    def test_only_narrow_scopes_are_requested_and_the_redirect_is_fixed(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        google = stack.agent.post("/v1/connections/google/start", headers=alice).json()
        dropbox = stack.agent.post("/v1/connections/dropbox/start", headers=alice).json()
        trello = stack.agent.post("/v1/connections/trello/start", headers=alice).json()
        assert (
            "scope=openid+email+https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fcalendar.events&"
            in (google["authorization_url"])
        )
        assert "access_type=offline" in google["authorization_url"]
        assert "token_access_type=offline" in dropbox["authorization_url"]
        assert "files.content.write" in dropbox["authorization_url"]
        assert "sharing" not in dropbox["authorization_url"]
        assert (
            "scope=read,write" in trello["authorization_url"]
            and "account" not in trello["authorization_url"].split("scope=")[1].split("&")[0]
        )
        assert google["redirect_uri"] == dropbox["redirect_uri"] == "http://127.0.0.1:8765/callback"
        # A caller cannot choose the redirect or any other field.
        extra = stack.agent.post(
            "/v1/connections/google/complete",
            json={"state": google["state"], "code": "c", "redirect_uri": "https://evil.example"},
            headers=alice,
        )
        assert extra.status_code == 422

    def test_trello_token_flow(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        flow = stack.agent.post("/v1/connections/trello/start", headers=alice).json()
        assert flow["kind"] == "token"
        bad = stack.agent.post(
            "/v1/connections/trello/complete",
            json={"state": flow["state"], "token": "f" * 64},
            headers=alice,
        )
        assert bad.json()["error"]["code"] == "invalid_provider_token"

        flow = stack.agent.post("/v1/connections/trello/start", headers=alice).json()
        token = stack.fake.trello_token("alice")
        pending = stack.agent.post(
            "/v1/connections/trello/complete",
            json={"state": flow["state"], "token": token},
            headers=alice,
        ).json()
        assert pending["status"] == "needs_attention"
        assert [c["id"] for c in pending["choices"]] == [LIST_A, LIST_B]
        assert token not in json.dumps(pending)

        foreign = stack.agent.patch(
            "/v1/connections/trello", json={"list_id": "c" * 24}, headers=alice
        )
        assert foreign.json()["error"]["code"] == "invalid_list"
        chosen = stack.agent.patch(
            "/v1/connections/trello", json={"list_id": LIST_B}, headers=alice
        ).json()
        assert (chosen["status"], chosen["settings"]["list_name"]) == ("connected", "Doing")
        access = stack.connections.access(account_of(stack, alice), "trello")
        assert (access.token, access.settings["list_id"]) == (token, LIST_B)

        stack.clock.now += timedelta(days=31)  # Trello tokens were requested for 30 days
        listed = stack.agent.get("/v1/connections", headers=alice).json()["items"][2]
        assert (listed["status"], listed["detail"]) == (
            "needs_attention",
            "the Trello token expired",
        )


class TestPersistenceAndRenewal:
    def test_restart_keeps_sessions_conversations_and_connections(self, location: str) -> None:
        user = unique_user()
        stack = build_stack(location, script=[propose()])
        alice = sign_in(stack, user)
        connect_all(stack, alice, user)
        reply = ask(stack, alice)
        account = account_of(stack, alice)

        # Both services restart: new processes on the same database, same secrets.
        after = build_stack(location, fake=stack.fake, crypto=stack.crypto)
        assert account_of(after, alice) == account
        items = after.agent.get("/v1/connections", headers=alice).json()["items"]
        assert {c["status"] for c in items} == {"connected"}
        assert (
            after.agent.get(f"/v1/proposals/{reply['proposal']['id']}", headers=alice).json()[
                "status"
            ]
            == "pending"
        )
        done = approve(after, alice, reply["proposal"])
        assert done.json()["status"] == "executed", done.text
        assert {owner for _, _, owner in after.providers.built} == {user}

    def test_tokens_are_encrypted_at_rest_and_useless_without_the_key(self, location: str) -> None:
        user = unique_user()
        stack = build_stack(location)
        alice = sign_in(stack, user)
        connect_all(stack, alice, user)
        account = account_of(stack, alice)
        rows = stack.connection_store._all(
            "SELECT access_token, refresh_token FROM provider_connections WHERE account_id = ?",
            account,
        )
        stored = " ".join(str(value) for row in rows for value in row)
        assert len(rows) == 3
        assert not any(secret in stored for secret in stack.fake.secrets)
        assert stack.fake.owner_of(stack.connections.access(account, "google").token) == user

        # The same database opened with a different key: nothing usable, and no fallback.
        from baskd.connections.vault import generate_key

        wrong = build_stack(
            location, fake=stack.fake, crypto=stack.crypto | {"fernet": generate_key()}
        )
        response = wrong.api.get("/events", params=WINDOW, headers=wrong.assertion(account))
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "provider_reconnect_required"
        assert wrong.providers.built == []

    def test_refresh_persists_the_replacement_tokens(self, location: str) -> None:
        user = unique_user()
        stack = build_stack(location)
        stack.fake.rotate_refresh = True
        alice = sign_in(stack, user)
        connect(stack, alice, "dropbox", user)
        account = account_of(stack, alice)
        first = stack.connections.access(account, "dropbox").token
        refreshes_before = len(stack.fake.refresh)

        stack.clock.now += timedelta(hours=2)  # the access token (1 h) has expired
        second = stack.connections.access(account, "dropbox").token
        assert second != first and stack.fake.owner_of(second) == user
        assert len(stack.fake.refresh) == refreshes_before  # old refresh token replaced

        # A restarted service must find the *replacement* refresh token, or it is locked out.
        after = build_stack(location, fake=stack.fake, crypto=stack.crypto)
        after.clock.now = stack.clock.now + timedelta(hours=2)
        third = after.connections.access(account, "dropbox").token
        assert third not in (first, second) and after.fake.owner_of(third) == user
        token_calls = [c for c in stack.fake.calls if c[1].endswith("/oauth2/token")]
        assert len(token_calls) == 3  # one exchange, two refreshes

    def test_a_valid_token_is_not_refreshed_and_a_stale_writer_does_not_overwrite(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect(stack, alice, "google")
        account = account_of(stack, alice)
        calls = len(stack.fake.calls)
        token = stack.connections.access(account, "google").token
        assert stack.connections.access(account, "google").token == token
        assert len(stack.fake.calls) == calls

        stored = stack.connection_store.get(account, "google")
        assert stored is not None
        now = datetime.now(UTC)
        assert stack.connection_store.replace_tokens(
            account,
            "google",
            stored.version,
            access_token="new",
            refresh_token="r",
            expires_at=None,
            now=now,
        )
        assert not stack.connection_store.replace_tokens(
            account,
            "google",
            stored.version,
            access_token="stale",
            refresh_token="r",
            expires_at=None,
            now=now,
        )
        current = stack.connection_store.get(account, "google")
        assert current is not None and current.access_token == "new"

    def test_provider_side_revocation_leads_to_reconnect_without_losing_work(self) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        reply = ask(stack, alice)
        account = account_of(stack, alice)

        stack.fake.revoke_everything_of("alice")  # removed Prepd in Google's settings
        stack.clock.now += timedelta(hours=2)
        refused = approve(stack, alice, reply["proposal"])
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "provider_reconnect_required"
        assert "prepd connect google" in refused.json()["error"]["message"]
        google = stack.agent.get("/v1/connections", headers=alice).json()["items"][0]
        assert google["status"] == "needs_attention"
        assert google["account"] == "alice@example.test"

        # While it needs attention nothing is tried again, and nothing else is used.
        built = len(stack.providers.built)
        again = stack.api.get("/events", params=WINDOW, headers=stack.assertion(account))
        assert again.json()["error"]["code"] == "provider_reconnect_required"
        assert len(stack.providers.built) == built

        connect_all(stack, alice)
        done = approve(stack, alice, reply["proposal"])  # the same proposal, still pending
        assert done.json()["status"] == "executed", done.text

    def test_a_token_rejected_mid_request_marks_the_connection(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        account = account_of(stack, alice)
        stack.fake.revoke_everything_of("alice")  # access tokens still look unexpired to us

        listed = stack.api.get("/events", params=WINDOW, headers=stack.assertion(account))
        assert listed.status_code == 409
        assert listed.json()["error"]["code"] == "provider_reconnect_required"
        assert stack.agent.get("/v1/connections", headers=alice).json()["items"][0]["status"] == (
            "needs_attention"
        )

    def test_a_workflow_step_refused_by_its_provider_names_the_connection(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        account = account_of(stack, alice)
        # Only Dropbox access is revoked at the provider.
        for token in [t for t, o in stack.fake.access.items() if o == ("dropbox", "alice")]:
            del stack.fake.access[token]
        body = {k: v for k, v in PREP.items() if k != "event_id"}
        response = stack.api.post(
            "/workflows/meeting-prep", json=body, headers=stack.assertion(account)
        )
        error = response.json()["error"]
        assert (response.status_code, error["code"]) == (409, "provider_reconnect_required")
        assert error["failed_step"] == "save_agenda"
        assert [s["step"] for s in error["completed"]] == ["create_event"]
        statuses = {
            c["provider"]: c["status"]
            for c in stack.agent.get("/v1/connections", headers=alice).json()["items"]
        }
        assert statuses == {
            "google": "connected",
            "dropbox": "needs_attention",
            "trello": "connected",
        }

    def test_a_provider_outage_during_refresh_is_retryable_and_changes_nothing(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect(stack, alice, "google")
        account = account_of(stack, alice)
        stack.clock.now += timedelta(hours=2)
        stack.fake.down = True
        response = stack.api.get("/events", params=WINDOW, headers=stack.assertion(account))
        assert response.status_code == 503
        stack.fake.down = False
        assert (
            stack.api.get("/events", params=WINDOW, headers=stack.assertion(account)).status_code
            == 200
        )


class TestDisconnect:
    def test_disconnect_deletes_revokes_and_stops_new_work_then_reconnect_works(self) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        account = account_of(stack, alice)
        reply = ask(stack, alice)
        old_token = stack.connections.access(account, "google").token

        gone = stack.agent.delete("/v1/connections/google", headers=alice).json()
        assert gone == {"provider": "google", "removed": True, "revoked": True}
        assert stack.connection_store.get(account, "google") is None  # no usable credential kept
        assert stack.fake.owner_of(old_token) is None  # and Google no longer honours it
        # The product account and the other connections are untouched.
        assert stack.agent.get("/v1/me", headers=alice).status_code == 200
        statuses = [
            c["status"] for c in stack.agent.get("/v1/connections", headers=alice).json()["items"]
        ]
        assert statuses == ["not_connected", "connected", "connected"]

        refused = approve(stack, alice, reply["proposal"])  # pending work stops, is not lost
        assert refused.json()["error"]["code"] == "provider_not_connected"
        assert (
            stack.agent.delete("/v1/connections/google", headers=alice).json()["removed"] is False
        )

        connect(stack, alice, "google")
        assert approve(stack, alice, reply["proposal"]).json()["status"] == "executed"

    def test_disconnect_each_provider(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        for provider in ("dropbox", "trello"):
            gone = stack.agent.delete(f"/v1/connections/{provider}", headers=alice).json()
            assert gone == {"provider": provider, "removed": True, "revoked": True}
        assert stack.fake.trello_tokens == {}
        assert not [o for o in stack.fake.access.values() if o[0] == "dropbox"]

    def test_disconnect_still_deletes_when_the_provider_cannot_be_reached(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        account = account_of(stack, alice)
        stack.clock.now += timedelta(hours=5)  # dropbox access expired: revoke needs a refresh
        stack.fake.down = True
        for provider in ("google", "dropbox", "trello"):
            gone = stack.agent.delete(f"/v1/connections/{provider}", headers=alice).json()
            assert gone == {"provider": provider, "removed": True, "revoked": False}
            assert stack.connection_store.get(account, provider) is None

    def test_sign_out_and_disconnect_are_different_operations(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        stack.agent.post("/v1/auth/logout", headers=alice)
        back = sign_in(stack)  # signing out kept the connections for the next sign-in
        items = stack.agent.get("/v1/connections", headers=back).json()["items"]
        assert {c["status"] for c in items} == {"connected"}


class TestAbuseBounds:
    def test_login_rate_limit_per_client(self) -> None:
        stack = build_stack(login_rate_per_minute=3)
        _, challenge = pkce_pair()
        codes = [
            stack.agent.post("/v1/auth/login/start", json={"code_challenge": challenge}).status_code
            for _ in range(5)
        ]
        assert codes == [200, 200, 200, 429, 429]
        limited = stack.agent.post(
            "/v1/auth/login/complete",
            json={"state": "s" * 20, "code": "c", "code_verifier": "v" * 43},
        )
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) >= 1
        assert limited.json()["error"]["retryable"] is True

    def test_request_limit_is_per_account_and_denial_changes_nothing(self) -> None:
        stack = build_stack(request_rate_per_minute=6)
        alice, bob = sign_in(stack, "alice"), sign_in(stack, "bob")
        made = [stack.agent.post("/v1/conversations", headers=alice) for _ in range(8)]
        assert [r.status_code for r in made] == [201] * 6 + [429] * 2
        account = account_of(stack, bob)  # bob is not slowed down by alice
        assert account.startswith("acct_")
        rows = stack.store._all("SELECT id FROM conversations")
        assert len(rows) == 6  # the refused requests created nothing

    def test_model_calls_have_their_own_smaller_limit(self) -> None:
        stack = build_stack(
            script=[ModelReply(text="one"), ModelReply(text="two")], message_rate_per_minute=2
        )
        alice = sign_in(stack)
        cid = stack.agent.post("/v1/conversations", headers=alice).json()["id"]
        codes = [
            stack.agent.post(
                f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=alice
            ).status_code
            for _ in range(3)
        ]
        assert codes == [200, 200, 429]
        assert len(stack.store.runs(account_of(stack, alice), cid)) == 2  # no third model call

    def test_request_size_limits_on_both_services(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        account = account_of(stack, alice)
        big = "x" * 70_000
        agent = stack.agent.post("/v1/conversations", content=big, headers=alice)
        assert agent.status_code == 413
        assert agent.json()["error"]["code"] == "payload_too_large"

        def chunks() -> Any:  # no Content-Length: the body is counted as it arrives
            for _ in range(70):
                yield b"x" * 1000

        cid = stack.agent.post("/v1/conversations", headers=alice).json()["id"]
        streamed = stack.agent.post(
            f"/v1/conversations/{cid}/messages",
            content=chunks(),
            headers=alice | {"Content-Type": "application/json"},
        )
        assert streamed.status_code == 413
        assert streamed.json()["error"]["code"] == "payload_too_large"
        assert stack.store.history(cid) == []
        api = stack.api.post(
            "/events", json=EVENT | {"description": big}, headers=stack.assertion(account)
        )
        assert api.status_code == 413
        assert len(stack.store._all("SELECT id FROM conversations")) == 1
        assert stack.agent.post("/v1/conversations", headers=alice).status_code == 201


class TestSecretHandling:
    def test_no_secret_reaches_logs_or_the_model(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        stack = build_stack(script=[list_week(), propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        token = stack.agent.post(
            "/v1/tokens", json={"name": "ci", "scopes": ["chat"]}, headers=alice
        ).json()
        stack.fake.secrets.append(token["token"])
        reply = ask(stack, alice, "plan it")
        approve(stack, alice, reply["proposal"])
        stack.agent.get("/v1/me", headers={"Authorization": "Bearer prepd_s_" + "w" * 43})
        stack.fake.revoke_everything_of("alice")
        stack.clock.now += timedelta(hours=2)
        stack.api.get("/events", params=WINDOW, headers=stack.assertion(account_of(stack, alice)))
        stack.agent.delete("/v1/connections/dropbox", headers=alice)
        stack.agent.post("/v1/auth/logout", headers=alice)

        secrets = [
            *stack.fake.secrets,
            stack.crypto["fernet"],
            "google-client-secret",
            "dropbox-app-secret",
            alice["Authorization"].removeprefix("Bearer "),
            "w" * 43,
        ]
        logged = "\n".join(
            [record.getMessage() for record in caplog.records]
            + [json.dumps(getattr(record, "fields", {}), default=str) for record in caplog.records]
        )
        assert len(stack.fake.secrets) > 10 and logged
        for secret in secrets:
            assert secret not in logged
        # What the model saw: the conversation history. No token, key or assertion in it.
        history = json.dumps(stack.store.history(reply["conversation_id"]))
        for secret in secrets:
            assert secret not in history
        assert "eyJ" not in history  # no JWT of any kind

    def test_security_events_name_actor_action_and_outcome(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger="baskd.security")
        stack = build_stack()
        alice = sign_in(stack)
        account = account_of(stack, alice)
        connect(stack, alice, "google")
        stack.agent.get("/v1/me", headers={"Authorization": "Bearer nope"})
        stack.api.get("/events", params=WINDOW)
        stack.agent.delete("/v1/connections/google", headers=alice)
        stack.agent.post("/v1/auth/logout", headers=alice)

        events = [r.fields for r in caplog.records if r.name == "baskd.security"]  # type: ignore[attr-defined]
        seen = {(e["action"], e["outcome"], e["actor"]) for e in events}
        assert {
            ("login.complete", "success", account),
            ("connection.start", "success", account),
            ("connection.complete", "success", account),
            ("authenticate", "denied", "anonymous"),
            ("api.authenticate", "denied", "anonymous"),
            ("connection.disconnect", "success", account),
            ("session.revoke", "success", account),
        } <= seen
        assert all(
            set(e)
            <= {
                "event",
                "action",
                "outcome",
                "actor",
                "credential",
                "provider",
                "reason",
                "kind",
                "target",
                "count",
            }
            for e in events
        )

    def test_error_responses_do_not_leak_tokens_or_internals(self) -> None:
        stack = build_stack()
        alice = sign_in(stack)
        connect_all(stack, alice)
        for response in (
            stack.agent.get("/v1/connections", headers=alice),
            stack.agent.get("/v1/tokens", headers=alice),
            stack.agent.get("/v1/auth/sessions", headers=alice),
            stack.agent.get("/v1/me", headers=alice),
        ):
            assert response.status_code == 200
            for secret in stack.fake.secrets:
                assert secret not in response.text
