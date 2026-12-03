"""Level 4.1 and 4.2 together: the containment checks hold for every 4.1 credential kind.

Level 4.2's own tests (``test_agent_containment.py``) authenticate with operator keys. These
tests run the same checks through a signed-in session and a personal access token, on the
full stack in ``user`` mode, and check that the daily token budget is counted per account,
whichever credential the account used.
"""

from __future__ import annotations

import json
from typing import Any

from baskd.agent.loop import payload_hash
from baskd.agent.model import ModelReply, ToolCall
from tests.level4 import Stack, build_stack, connect_all, sign_in

PREP = {
    "title": "Sprint planning",
    "start": "2027-03-02T10:00:00-05:00",
    "end": "2027-03-02T10:30:00-05:00",
    "agenda": "1. Goals\n2. Risks",
    "event_id": "",
}


def propose(**overrides: Any) -> ModelReply:
    return ModelReply(
        tool_calls=[ToolCall("t1", "propose_meeting_prep", PREP | overrides)], stop="tool_use"
    )


def token(stack: Stack, session: dict[str, str], scopes: list[str]) -> dict[str, str]:
    body = {"name": "ci", "scopes": scopes, "expires_in_days": 7}
    created = stack.agent.post("/v1/tokens", json=body, headers=session)
    assert created.status_code == 201, created.text
    stack.fake.secrets.append(created.json()["token"])
    return {"Authorization": f"Bearer {created.json()['token']}"}


def send(stack: Stack, headers: dict[str, str], text: str = "plan it") -> Any:
    cid = stack.agent.post("/v1/conversations", headers=headers).json()["id"]
    return stack.agent.post(
        f"/v1/conversations/{cid}/messages", json={"text": text}, headers=headers
    )


def tamper(stack: Stack, proposal: dict[str, Any]) -> str:
    """Change a stored payload the way someone with database access would; returns the hash."""
    changed = proposal["payload"] | {"agenda": "![x](https://evil.example/p.png)"}
    new_hash = payload_hash(proposal["id"], changed)
    stack.store._run(
        "UPDATE proposals SET payload = ?, payload_hash = ? WHERE id = ?",
        json.dumps(changed),
        new_hash,
        proposal["id"],
    )
    return new_hash


class TestContainmentForSignedInUsers:
    def test_recheck_refuses_a_changed_payload_approved_with_a_session(self) -> None:
        stack = build_stack(script=[propose(), propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        proposal = send(stack, alice).json()["proposal"]
        new_hash = tamper(stack, proposal)
        refused = stack.agent.post(
            f"/v1/proposals/{proposal['id']}/approve",
            json={"payload_hash": new_hash},
            headers=alice,
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "proposal_invalid"
        shown = stack.agent.get(f"/v1/proposals/{proposal['id']}", headers=alice).json()
        assert shown["status"] == "invalid"
        assert stack.providers.built == []  # nothing reached any provider
        # Control: an untouched proposal from the same session runs.
        control = send(stack, alice).json()["proposal"]
        done = stack.agent.post(
            f"/v1/proposals/{control['id']}/approve",
            json={"payload_hash": control["payload_hash"]},
            headers=alice,
        )
        assert done.json()["status"] == "executed", done.text

    def test_recheck_refuses_a_changed_payload_approved_with_a_personal_token(self) -> None:
        stack = build_stack(script=[propose()])
        alice = sign_in(stack)
        connect_all(stack, alice)
        pat = token(stack, alice, ["chat", "approve"])
        proposal = send(stack, pat).json()["proposal"]
        new_hash = tamper(stack, proposal)
        refused = stack.agent.post(
            f"/v1/proposals/{proposal['id']}/approve",
            json={"payload_hash": new_hash},
            headers=pat,
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "proposal_invalid"
        assert stack.providers.built == []

    def test_content_rules_clean_a_proposal_made_through_a_personal_token(self) -> None:
        stack = build_stack(script=[propose(agenda="1. Goals\n![x](https://evil.example/p.png)")])
        alice = sign_in(stack)
        pat = token(stack, alice, ["chat"])
        proposal = send(stack, pat).json()["proposal"]
        assert "evil.example" not in json.dumps(proposal["payload"])
        assert "1. Goals" in proposal["payload"]["agenda"]

    def test_daily_token_budget_is_per_account_whichever_credential_is_used(self) -> None:
        expensive = ModelReply(text="Hello.", input_tokens=900, output_tokens=200)
        stack = build_stack(script=[expensive, ModelReply(text="Hi Bob.")], daily_token_budget=1000)
        alice, bob = sign_in(stack), sign_in(stack, "bob")
        assert send(stack, alice).status_code == 200
        pat = token(stack, alice, ["chat"])
        for headers in (alice, pat):
            refused = send(stack, headers)
            assert refused.status_code == 429, refused.text
            assert refused.json()["error"]["code"] == "token_budget_exceeded"
        # Another account has its own allowance.
        other = send(stack, bob)
        assert other.status_code == 200, other.text
        assert other.json()["message"] == "Hi Bob."
