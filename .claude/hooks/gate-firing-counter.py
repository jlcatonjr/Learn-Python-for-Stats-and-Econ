#!/usr/bin/env python3
"""Count agent calls, so a process review has a firing count for each gate.

Wire it as a Claude Code ``PreToolUse`` hook on the Agent tool (see
``settings.gatefirings.example.json``). Each time an agent is called it appends one row to a CSV file
outside the project::

    timestamp,agent,session
    2026-11-28T14:03:07Z,conflict-auditor,3f9a1c2e

* ``agent`` is the called agent's name reduced to a slug (``"Conflict Auditor — My Project"`` becomes
  ``conflict-auditor``). Nothing else about the call is kept: no prompt, no description, no path.
* ``session`` is the first 8 hex digits of the SHA-256 of the session id, so calls in one session can
  be grouped without storing the id.

``python -m agentteams.gate_catch_ledger`` reads the file and reports calls per gate.

It records and does nothing else. It never blocks a call, prints nothing and always exits 0: a
failure to write is ignored. It starts no process and opens no network connection.

Where the file is: ``AGENTTEAMS_GATE_FIRINGS_LOG`` if set, otherwise
``<claude config dir>/logs/agentteams-gate-firings/<project>-<hash>/firings.csv``. It stops growing at
8 MB, and a path that is a symbolic link or not a regular file is never written to. Hook input
longer than 4 MB is not counted. To switch the hook off without unwiring it: ``AGENTTEAMS_GATE_FIRINGS_DISABLE=1``.

Standard library only. Emitted by agentteams; ``--update --merge`` replaces it.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

AGENT_TOOLS = frozenset({"Agent", "Task"})
HEADER = "timestamp,agent,session"
MAX_BYTES = 8 * 1024 * 1024
MAX_INPUT = 4 * 1024 * 1024
_SUFFIX_RE = re.compile(r"\s+[—–-]\s+.*$")  # " — <project name>" after an agent's display name
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


def agent_slug(name: object) -> str:
    """Reduce an agent's name to a slug.

    Args:
        name: The ``subagent_type`` of the call (a display name or a slug); anything else gives
            ``unspecified``.

    Returns:
        Lower-case letters, digits and hyphens, at most 64 characters; ``unspecified`` when empty.
    """
    if not isinstance(name, str):
        return "unspecified"
    slug = _NON_SLUG_RE.sub("-", _SUFFIX_RE.sub("", name.strip()).lower()).strip("-")[:64]
    return slug or "unspecified"


def firings_log(root: Path) -> Path:
    """Return the file agent calls for the project at ``root`` are recorded in.

    Args:
        root: The project root, already resolved (the folder name and hash are taken from it as given).

    Returns:
        The path (not created here).
    """
    override = os.environ.get("AGENTTEAMS_GATE_FIRINGS_LOG")
    if override:
        return Path(override).expanduser()
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:8]
    return config / "logs" / "agentteams-gate-firings" / f"{root.name}-{digest}" / "firings.csv"


def record(payload: object, now: datetime.datetime | None = None) -> bool:
    """Append one row for an agent call.

    Args:
        payload: The hook's input, as parsed JSON.
        now: The time to record (defaults to the current UTC time).

    Returns:
        True when a row was written; False when the event is not an agent call, the hook is
        disabled, the file is full or it cannot be written.
    """
    if os.environ.get("AGENTTEAMS_GATE_FIRINGS_DISABLE") == "1" or not isinstance(payload, dict):
        return False
    if payload.get("tool_name") not in AGENT_TOOLS:
        return False
    tool_input = payload.get("tool_input")
    name = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
    session = payload.get("session_id")
    tag = hashlib.sha256(session.encode("utf-8", "replace")).hexdigest()[:8] if isinstance(session, str) and session else ""
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{stamp},{agent_slug(name)},{tag}\n"
    try:
        path = firings_log(Path(os.environ.get("CLAUDE_PROJECT_DIR") or str(payload.get("cwd") or "") or os.getcwd()).resolve())
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Never through a symbolic link, and never waiting on a FIFO: this runs outside the sandbox.
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size >= MAX_BYTES:
                return False
            handle.write((HEADER + "\n" if info.st_size == 0 else "") + line)
    except (OSError, RuntimeError, ValueError):  # unwritable, a link loop, or a path that is not one
        return False
    return True


def main() -> int:
    """Read the hook's input from standard input and record it.

    Returns:
        0, always.
    """
    try:
        payload = json.loads(sys.stdin.read(MAX_INPUT))
    except (ValueError, RecursionError):  # not JSON, not text, or nested too deep: nothing to count
        return 0
    record(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
