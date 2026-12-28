"""What an approval actually covers — the changed files under a thread's worktree.

The gap this closes: a grant used to mean "the approver clicked approve in thread T",
and `thread_approved()` asked exactly one question — is T in the grants dict. Nothing
looked at WHAT was approved. So an approval survived its own subject changing: the
approver says yes to a migration that adds a column, the agent regenerates the file
before the gated tool fires, and the tool runs against whatever is on disk now. The
human approved one thing and the harness did another, with no error anywhere.

A grant is therefore fingerprinted at approve time and re-checked at spend time.

Why the scope is computed HERE and not declared by the tool: the approval is requested
BEFORE any tool is called — the agent ends its turn with `APPROVAL_REQUEST:` and stops,
so at grant time no tool has run and there are no arguments to read. The harness must
derive the scope from something it can see on its own. That is the agent's worktree,
which is also the only place a mutating agent is allowed to write (see worktrees.py).

Deriving it from the repository, rather than from anything the agent says it will do,
is the point: a scope the agent declares is a promise in a prompt, which is the failure
mode this whole kit exists to avoid.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .task import compute_scope_hash

MAX_LISTED = 8
GIT_TIMEOUT_S = 30


class ScopeUnreadableError(RuntimeError):
    """The thread has a worktree, and its changed files could not be listed. Never read
    this as "nothing changed": an approval would then cover files nobody compared."""


def changed_files(worktree: Path) -> list[str]:
    """Paths git reports as changed in `worktree`, relative to it. Untracked included —
    a brand-new migration file is exactly the kind of thing being approved.

    Raises ScopeUnreadableError on any failure (not a repo, git missing, timeout), so an
    empty list always means git looked and found nothing changed.
    """
    # Without the ceiling, a worktree whose own .git is broken is answered by whatever
    # repository encloses it, which usually ignores the worktree and reports it clean.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(Path(worktree).resolve().parent)}
    try:
        done = subprocess.run(
            ["git", "-C", str(worktree), "status", "--porcelain=v1", "-z",
             "--untracked-files=all"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S, check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScopeUnreadableError(f"git status could not run in {worktree}: {exc}") from exc
    if done.returncode != 0:
        raise ScopeUnreadableError(
            f"git status failed in {worktree} (exit {done.returncode}): {done.stderr.strip()[:200]}"
        )

    out: list[str] = []
    fields = [f for f in done.stdout.split("\0") if f]
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        out.append(path)
        # A rename or copy spends a SECOND NUL field on the source path. Not consuming
        # it would read that bare path as the next entry and slice its first 3 chars off
        # as a status code, producing a garbage filename in the fingerprint.
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            index += 1
    return sorted(out)


def fingerprint(worktree: Path | None) -> tuple[str, list[str]]:
    """(scope_hash, changed paths). ("", []) when there is nothing to pin: the thread has
    no worktree, or git found nothing changed in it. Raises ScopeUnreadableError when the
    thread has a worktree that cannot be read, its folder being gone included (the hourly
    sweep then drops the entry, and the thread counts as having no worktree again)."""
    if worktree is None:
        return "", []
    if not Path(worktree).is_dir():
        raise ScopeUnreadableError(f"the worktree folder {worktree} is missing")
    files = changed_files(Path(worktree))
    if not files:
        return "", []
    return compute_scope_hash(Path(worktree), files, []), files


def describe(files: list[str], phrases=None) -> str:
    """The line a human reads under the approval buttons. Names, not a hash: the
    fingerprint is for the code to compare, the file list is what makes the ask
    reviewable. `phrases` is the ask's ApprovalPhrases (scope_files, more_files);
    without one the line is the default Korean."""
    if not files:
        return ""
    line = getattr(phrases, "scope_files", "대상 {n}개 파일: {shown}")
    more = getattr(phrases, "more_files", " 외 {n}개")
    shown = ", ".join(f"`{f}`" for f in files[:MAX_LISTED])
    if len(files) > MAX_LISTED:
        shown += more.format(n=len(files) - MAX_LISTED)
    return line.format(n=len(files), shown=shown)
