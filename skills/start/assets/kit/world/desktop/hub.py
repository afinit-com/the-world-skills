"""DesktopHub — what the desktop companion sees, as one in-process event stream.

The harness already says everything worth showing: a persona posts (PostingMixin.post),
a person talks to it (SlackListener._dispatch_human), a turn starts using tools
(ToolTrail), an approval card goes up (ApprovalMixin.post_approval_buttons). Each of
those calls `publish`, and every connected desktop window gets the event.

Deliberately NOT a second source of truth. The hub keeps a short ring buffer so a
window that reconnects can catch up (`since`), and nothing else; what is pending, who
exists, what was decided stay in state.json and the ledger, and the snapshot reads them
from there.

Publishing never fails the caller. A slow or vanished window loses its own events (its
queue is bounded and dropped when full); the Slack turn that produced them never waits.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

RECENT_EVENTS = 200   # what a reconnecting window can catch up on
SUBSCRIBER_QUEUE = 100  # per window; past this the window is too slow and is dropped


class DesktopHub:
    def __init__(self) -> None:
        self._next_id = 1
        self.recent: deque[dict] = deque(maxlen=RECENT_EVENTS)
        self._subscribers: set[asyncio.Queue] = set()
        # One human message arrives as both `message` and `app_mention`; the listener's
        # own dedup only covers deliveries it dispatches, so the hub keeps its own.
        self._seen: deque[tuple[str, str]] = deque(maxlen=RECENT_EVENTS)

    def publish(self, kind: str, *, dedup: str | None = None, **fields) -> dict | None:
        """Record one event and hand it to every window. `dedup` (e.g. a Slack ts) makes
        a second publish of the same (kind, dedup) a no-op. Returns the event, or None
        when it was a duplicate."""
        if dedup:
            key = (kind, dedup)
            if key in self._seen:
                return None
            self._seen.append(key)
        event = {"id": self._next_id, "type": kind, "at": time.time(), **fields}
        self._next_id += 1
        self.recent.append(event)
        for queue in list(self._subscribers):
            if queue.qsize() >= SUBSCRIBER_QUEUE:
                # This window stopped reading. Closing its stream is kinder than
                # silently skipping events it will believe it saw; it reconnects with
                # `since` and catches up from `recent`. The queue keeps one slot
                # spare, so the close marker always fits.
                self._subscribers.discard(queue)
                queue.put_nowait(None)
                continue
            queue.put_nowait(event)
        return event

    def since(self, last_id: int) -> list[dict]:
        return [e for e in self.recent if e["id"] > last_id]

    def subscribe(self) -> asyncio.Queue:
        # +1 so the close marker always fits behind a full queue.
        queue: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE + 1)
        self._subscribers.add(queue)
        return queue

    def close(self) -> None:
        """End every window's stream: the server is stopping, and an open stream would
        otherwise hold the shutdown until it timed out."""
        for queue in list(self._subscribers):
            self._subscribers.discard(queue)
            queue.put_nowait(None)

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)


def hub_of(harness) -> DesktopHub | None:
    """The harness's hub, or None when no desktop is configured — or for a test double
    without the attribute. A call site whose fields cost something to compute checks
    this first, so a harness without a desktop does no work for it."""
    return getattr(harness, "desktop_hub", None)


def publish(harness, kind: str, **fields) -> None:
    hub = hub_of(harness)
    if hub is not None:
        hub.publish(kind, **fields)


def bash_conflict(harness, agents) -> str:
    """Why `agents` may not run in this harness, or "" when they may.

    🔒 The window approves with the token in .the-world/desktop.json, and an agent with raw
    Bash runs as the user who can read that file. With both on, an agent could approve its
    own request, so the harness has one or the other. Harness asks this when an agent is
    registered and again at startup, and run_agent_oneshot before each run."""
    if getattr(harness, "desktop", None) is None:
        return ""
    names = ", ".join(agent.name for agent in agents if agent.allow_bash)
    if not names:
        return ""
    return (f"desktop= and allow_bash=True cannot be on together ({names}): an agent with Bash "
            "can read the desktop token and approve its own request. Give the agent scoped "
            "tools instead of Bash, or remove desktop= (docs/desktop.md)")


def pending_view(state: dict) -> list[dict]:
    """What a window shows of state["pending_approvals"] — the ask, never the grant.

    `summary` is the text on the Slack card, files included (`request_summary`). The
    entry's own `summary` is cut to 300 characters, which can lose the file list a person
    is meant to read before approving."""
    return [
        {**{k: p.get(k) for k in ("msg_ts", "thread_ts", "requester", "ts")},
         "summary": p.get("request_summary") or p.get("summary")}
        for p in state.get("pending_approvals", [])
    ]


def publish_pending(harness, state: dict) -> None:
    """The whole pending list, after any change to it. A window replaces its list rather
    than patching it, so the three places that add or remove an ask cannot drift."""
    publish(harness, "approvals", pending=pending_view(state))
