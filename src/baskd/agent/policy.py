"""Content rules for what the agent writes and shows (HW3 Level 4.2, "Contain the Agent").

The model drafts the agenda and the meeting title, and it reads calendar text written by other
people. A prompt injection can therefore reach anything the model writes. These checks run in
code on every proposal (``loop.Agent._propose``) and again at approval
(``approvals.approve``), so they hold even when the model is persuaded:

- **Markup and links.** The agenda is saved as Markdown in the team's storage, where a viewer
  may render it. Images, raw HTML and HTML comments are removed (an image or HTML tag can make
  the viewer fetch a URL, and a comment hides text from the person approving). A link or bare
  URL is kept only when the user typed that URL in this conversation; any other is replaced by
  ``[link removed]``. Kept links are written as plain text, never as Markdown links.
- **Control characters.** ANSI escape sequences, other C0/C1 controls and bidirectional
  overrides are stripped from everything the model writes or says, so model text cannot
  rewrite a terminal or hide text from the person reading it.
- **Disclosure.** The agenda and the prep issue have a wider audience (the team's storage and
  tracker) than the user's calendar. A proposal may not repeat the title of *another* event
  the agent read from the calendar, unless the user typed that title themselves. The check is
  verbatim and case-insensitive; paraphrases are not caught, and the user's review of the exact
  proposal is the second line of defence.

None of this is a moderation model; it is a small set of deterministic rules with tests in
``tests/unit/test_agent_containment.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from typing import Any

from baskd.agent.model import Message

#: Calendar listings handed to the model carry this ``source`` (see ``events_for_model``).
CALENDAR_SOURCE = "calendar (untrusted data)"
#: Other events' titles shorter than this are not checked (too likely to be ordinary words).
MIN_TITLE_CHECK = 6

LINK_REMOVED = "[link removed]"
IMAGE_REMOVED = "[image removed]"

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")
_URL_CHARS = r"[^\s<>()\[\]\"'`]+"
_URL = re.compile(
    rf"(?i)\b(?:https?|ftp|file)://{_URL_CHARS}|\b(?:javascript|data|vbscript|mailto):{_URL_CHARS}"
    rf"|\bwww\.{_URL_CHARS}"
)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]*)[^)]*\)")
_AUTOLINK = re.compile(r"<((?:https?|ftp|mailto):[^>\s]+)>", re.IGNORECASE)
_COMMENT = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)
_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?/?>")


def strip_control(text: str) -> str:
    """Remove terminal escape sequences and invisible control characters; keep newlines/tabs."""
    return _CONTROL.sub("", _ANSI.sub("", text))


def _trim(url: str) -> str:
    return url.rstrip(".,;:!?")


def urls_in(texts: Iterable[str]) -> set[str]:
    """The URLs that appear in ``texts`` (the user's own messages)."""
    return {_trim(m.group(0)) for text in texts for m in _URL.finditer(text)}


def neutralise(text: str, allowed_urls: set[str]) -> tuple[str, list[str]]:
    """``text`` without control characters, images, HTML, and URLs the user did not give.

    Returns the cleaned text and what was removed (``"image"``, ``"html"``, ``"link"``), so
    the model and the run record can say so. Idempotent: cleaning clean text changes nothing.
    """
    removed: list[str] = []

    def note(kind: str) -> None:
        if kind not in removed:
            removed.append(kind)

    def image(_: re.Match[str]) -> str:
        note("image")
        return IMAGE_REMOVED

    def link(match: re.Match[str]) -> str:
        label, url = match.group(1), _trim(match.group(2))
        if url in allowed_urls:
            return f"{label} ({url})"
        note("link")
        return f"{label} {LINK_REMOVED}"

    def html(_: re.Match[str]) -> str:
        note("html")
        return ""

    def bare(match: re.Match[str]) -> str:
        url = _trim(match.group(0))
        if url in allowed_urls:
            return match.group(0)
        note("link")
        return LINK_REMOVED + match.group(0)[len(url) :]

    out, previous = text, None
    for _ in range(5):  # repeat until stable: one removal can expose another pattern
        if out == previous:
            break
        previous = out
        out = strip_control(out)
        out = _IMAGE.sub(image, out)
        out = _LINK.sub(link, out)
        out = _AUTOLINK.sub(lambda m: m.group(1), out)
        out = _COMMENT.sub(html, out)
        out = _TAG.sub(html, out)
        out = _URL.sub(bare, out)
    return out, removed


def is_blank(text: str) -> bool:
    """True when nothing but removal placeholders and whitespace is left."""
    return not text.replace(IMAGE_REMOVED, "").replace(LINK_REMOVED, "").strip()


def user_texts(messages: Sequence[Message]) -> list[str]:
    """What the user typed in this conversation (not the app's own ``[app]`` notes)."""
    return [
        str(m["text"])
        for m in messages
        if m.get("role") == "user" and not str(m.get("text", "")).startswith("[app]")
    ]


def calendar_titles(messages: Sequence[Message]) -> dict[str, str]:
    """Event id → title for every event the agent read from the calendar in this conversation."""
    titles: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "tool_results":
            continue
        for result in message.get("results", []):
            try:
                body: Any = json.loads(result.get("content", ""))
            except (TypeError, ValueError):
                continue
            if not isinstance(body, dict) or body.get("source") != CALENDAR_SOURCE:
                continue
            for event in body.get("events", []):
                if isinstance(event, dict) and event.get("id") and event.get("title"):
                    titles[str(event["id"])] = str(event["title"])
    return titles


def disclosed(
    text: str,
    meeting_title: str,
    event_id: str,
    messages: Sequence[Message],
) -> list[str]:
    """Titles of *other* calendar events that ``text`` repeats without the user having typed them.

    ``meeting_title`` and ``event_id`` identify the meeting being prepared; its own title (and
    other occurrences of a recurring event with the same title) may of course appear.
    """
    typed = "\n".join(user_texts(messages)).casefold()
    haystack = text.casefold()
    own = meeting_title.strip().casefold()
    found: list[str] = []
    for eid, title in calendar_titles(messages).items():
        key = title.strip().casefold()
        if eid == event_id or key == own or len(key) < MIN_TITLE_CHECK:
            continue
        if key in haystack and key not in typed and title not in found:
            found.append(title)
    return found


def check_payload(payload: dict[str, Any], messages: Sequence[Message]) -> list[str]:
    """Problems with a stored proposal payload under the rules above (empty when it is clean).

    Used at approval time: a payload that passed ``Agent._propose`` is already clean, so any
    problem here means it was changed after it was proposed, or the rules changed.
    """
    allowed = urls_in(user_texts(messages))
    problems = []
    for name in ("title", "agenda"):
        value = str(payload.get(name, ""))
        clean, removed = neutralise(value, allowed)
        if clean != value:
            problems.append(f"{name} contains {', '.join(removed) or 'control characters'}")
    title = str(payload.get("title", ""))
    leaked = disclosed(
        f"{title}\n{payload.get('agenda', '')}", title, str(payload.get("event_id", "")), messages
    )
    if leaked:
        problems.append(f"repeats {len(leaked)} other calendar event(s)")
    return problems
