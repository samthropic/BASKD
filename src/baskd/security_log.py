"""Security event log: who did what, and how it ended. Never a secret.

One JSON line per event on the ``baskd.security`` logger, for example::

    {"event": "security", "action": "session.revoke", "outcome": "success",
     "actor": "acct_3f...", "credential": "sess_91..."}

``actor`` is an account id (or ``"anonymous"``), ``credential`` the *id* of the session or
token used (never its value). Extra fields are restricted to the names in ``_ALLOWED`` and to
short scalar values, so a caller cannot log a token, an email body or a provider response by
accident. It does not replace the request log; it records decisions, not traffic.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("baskd.security")

#: The only extra fields an event may carry.
_ALLOWED = frozenset({"credential", "provider", "reason", "kind", "target", "count"})
_MAX_VALUE = 120


def security_event(action: str, outcome: str, actor: str | None = None, **fields: Any) -> None:
    """Record one decision. ``outcome`` is ``success``, ``denied`` or ``failure``."""
    unknown = set(fields) - _ALLOWED
    if unknown:
        raise ValueError(f"security events cannot carry {sorted(unknown)}")
    entry: dict[str, Any] = {
        "event": "security",
        "action": action,
        "outcome": outcome,
        "actor": actor or "anonymous",
    }
    for name, value in fields.items():
        if value is not None:
            entry[name] = value if isinstance(value, bool | int) else str(value)[:_MAX_VALUE]
    level = logging.INFO if outcome == "success" else logging.WARNING
    logger.log(level, json.dumps(entry), extra={"fields": entry})
