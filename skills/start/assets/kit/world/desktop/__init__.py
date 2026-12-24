"""The desktop companion's side of the harness: an event hub the Slack path publishes
to, and a loopback server a desktop window reads it from. Off unless the harness is
built with `desktop=DesktopConfig()`."""

from .hub import DesktopHub, hub_of, publish, publish_pending

__all__ = ["DesktopHub", "hub_of", "publish", "publish_pending"]
