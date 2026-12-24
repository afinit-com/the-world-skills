"""The desktop companion's side of the harness: an event hub the Slack path publishes
to, and a loopback server a desktop window reads it from. Off unless the harness is
built with `desktop=DesktopConfig()`."""

from .hub import DesktopHub, bash_conflict, hub_of, publish, publish_pending

__all__ = ["DesktopHub", "bash_conflict", "hub_of", "publish", "publish_pending"]
