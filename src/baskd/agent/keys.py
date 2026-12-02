"""Make an access key for the agent service: ``python -m baskd.agent.keys <user id>``.

Prints the key once (give it to the user) and the ``user:hash`` entry to add to
``BASKD_AGENT_KEYS``. The service never stores the key itself, so a lost key is replaced,
not recovered; removing the entry revokes it.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sys


def new_key(user: str) -> tuple[str, str]:
    """A fresh key and its ``user:sha256`` configuration entry."""
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", user):
        raise ValueError("user ids are 1-64 letters, digits or _.@-")
    key = "prepd_" + secrets.token_urlsafe(32)
    return key, f"{user}:{hashlib.sha256(key.encode()).hexdigest()}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m baskd.agent.keys <user id>", file=sys.stderr)
        return 2
    key, entry = new_key(args[0])
    print(f"key (give to the user, shown once): {key}")
    print(f"add to BASKD_AGENT_KEYS:            {entry}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
