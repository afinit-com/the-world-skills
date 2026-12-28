"""The call an approval covers: a gated tool's name and its exact input.

The input comes from the call itself. An agent that wants something approved calls the tool
first; the gate blocks the call and keeps its input, and the request that ends the turn is
tied to it (ApprovalMixin._requested_call). Input the agent only described in its request
would be a second copy, and the two can differ.

Two views of one input live here. `canonical` is what the gate compares: the whole value,
key order aside. `card_lines` is what the approver reads: one line per argument, long
values cut with the number of characters left out.
"""

from __future__ import annotations

import json
from typing import Any

from ..env import redact

MAX_ARGS_SHOWN = 12
MIN_VALUE_CHARS = 60
MAX_VALUE_CHARS = 400


def canonical(args: Any) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def recorded(args: Any) -> Any:
    """A copy of `args` that state.json can hold and that compares equal to the original."""
    return json.loads(canonical(args))


def one_line(value: Any) -> str:
    """`value` as JSON on one line. Backticks and every character that does not show (line
    breaks, zero-width, direction marks) are written as \\u escapes, so a value can neither
    leave its code span nor look like another line of the card. Still valid JSON."""
    return "".join(
        c if c.isprintable() and c != "`"
        else "".join(f"\\u{unit:04x}" for unit in _utf16(c))
        for c in json.dumps(value, ensure_ascii=False, default=str)
    )


def _utf16(char: str) -> list[int]:
    raw = char.encode("utf-16-be", "surrogatepass")
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw), 2)]


def _cut(text: str, limit: int, more: str) -> str:
    """`text` in a code span, or its start and end around a count of what is missing."""
    if len(text) <= limit:
        return f"`{text}`"
    head = limit * 3 // 4
    tail = limit - head
    return f"`{text[:head]}` {more.format(n=len(text) - limit)} `{text[-tail:]}`"


def card_lines(tool: str, args: dict | None, phrases, budget: int = 2400) -> str:
    """What an approval of this call will run, for the approver to read. `args` is None when
    no call was recorded: the card then says that any input will be allowed. `budget` is
    roughly how many characters the values may take together."""
    if not tool:
        return ""
    if args is None:
        return phrases.call_any_input.format(tool=tool)
    if not args:
        return phrases.call_no_input.format(tool=tool)
    names = list(args)
    shown, rest = names[:MAX_ARGS_SHOWN], names[MAX_ARGS_SHOWN:]
    limit = min(MAX_VALUE_CHARS, max(MIN_VALUE_CHARS, budget // len(shown)))
    lines = [phrases.call_input.format(tool=tool)]
    lines += [f"• {_cut(one_line(name)[1:-1], MIN_VALUE_CHARS, phrases.more_chars)}: "
              f"{_cut(redact(one_line(args[name])), limit, phrases.more_chars)}" for name in shown]
    if rest:
        lines.append(phrases.more_args.format(
            n=len(rest), names=_cut(", ".join(one_line(n)[1:-1] for n in rest), 200, phrases.more_chars)))
    return "\n".join(lines)


def _around(text: str, at: int) -> str:
    start = max(0, at - 40)
    part = text[start:start + 200]
    return f"`{'…' if start else ''}{part}{'…' if start + 200 < len(text) else ''}`"


def differences(approved: dict, attempted: dict) -> str:
    """Which arguments differ, for the agent whose call was refused. A long value is shown
    from just before the first character that differs."""
    out = []
    for name in sorted({*approved, *attempted}):
        sides = [one_line(side[name]) if name in side else "" for side in (approved, attempted)]
        if sides[0] == sides[1] and canonical(approved.get(name)) == canonical(attempted.get(name)):
            continue
        at = next((i for i, (a, b) in enumerate(zip(*sides, strict=False)) if a != b), min(map(len, sides)))
        was, now = (_around(side, at) if side else "not given" for side in sides)
        out.append(f"`{one_line(name)[1:-1][:60]}`: approved {was}, attempted {now}")
    more = f"; and {len(out) - 5} more" if len(out) > 5 else ""
    return "; ".join(out[:5]) + more
