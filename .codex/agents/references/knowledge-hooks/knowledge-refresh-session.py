#!/usr/bin/env python3
"""Knowledge-refresh session hook for an agentteams team (emitted by agentteams; inert until wired).

One launcher, three modes, chosen by the first command-line argument:

* ``stop`` (the default): runs ``python -m agentteams.knowledge_refresh --stop-hook`` for the project
  and passes on its answer. That command regenerates the team topology graph and, when the agent's
  own notes cite a file that has gone or moved, asks the agent once to revise them. It asks again
  only when the set of such places changes, so it does not fire at the end of every turn.
* ``session-end``: runs ``--event session-end --apply`` (refreshes the graph) and passes the
  report to stderr. It prints nothing on stdout and never blocks.
* ``session-start``: runs ``--event manual`` (report only, writes nothing) and passes the report
  to stderr. It prints nothing on stdout and never blocks.

Everything that decides what is asked lives in the agentteams package, not here: this file only
finds the project and an interpreter that can import the package. If none can, or anything fails,
the session proceeds.

**The project root** is the nearest ancestor of this file's own location that holds ``.git``. The
directory the hook was started in is never trusted for it: ``CLAUDE_PROJECT_DIR`` and a ``cwd`` field
in the JSON payload on stdin are used only as cross-checks, and the launcher refuses when either is
present and does not resolve to the root or a path inside it.

The package is run in isolated mode (``-I``) from a directory outside the project, so nothing in
the project can shadow it: not an ``agentteams/`` directory in the working tree, not ``PYTHONPATH``,
not the user site directory. An interpreter that lives inside the project is refused for the same
reason, and so is an installation whose ``agentteams`` package resolves to a directory inside the
project (an editable install of the project itself). A session hook runs outside the sandbox; it
must not run code an agent in this project could have written. Each refusal prints one line to
stderr.

Switch it off without unwiring: ``AGENTTEAMS_KNOWLEDGE_HOOK=off``. Name the interpreter that has
agentteams installed with ``AGENTTEAMS_PYTHON`` when ``python3`` on PATH does not.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

TIMEOUT_SECONDS = 25
MAX_RELAY_BYTES = 16384
_OFF = ("off", "0", "false", "no")
_MODES = ("stop", "session-end", "session-start")


_FIND_PACKAGE = "import importlib.util as u; s = u.find_spec('agentteams'); print(s.origin if s and s.origin else '')"


def _refuse(why: str) -> int:
    """Say why nothing was run (stderr is shown to the operator, not to the agent) and let the session proceed."""
    sys.stderr.write(f"agentteams knowledge-refresh hook did not run: {why}\n")
    return 0


def _inside(path: str, root: str) -> bool:
    """True when the real path of *path* is *root* or lies inside it."""
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def _find_roots() -> tuple[str, str]:
    """Return ``(nearest, outermost)``: the real paths of the closest and the furthest ancestor holding ``.git``.

    ``("", "")`` when there is none, or when the launcher or a directory between it and the outermost root is a
    symlink. The nearest root is the project the refresh reads. The outermost is what "inside the project"
    is measured against, so a ``.git`` planted beside the launcher cannot shrink the project and let an
    interpreter or a package inside the real project through.
    """
    here = globals().get("__file__") or ""
    if not here:
        return "", ""
    here = os.path.abspath(here)
    if os.path.islink(here):
        return "", ""
    chain: list[str] = []
    found: list[int] = []
    current = os.path.dirname(here)
    while True:
        chain.append(current)
        if os.path.lexists(os.path.join(current, ".git")):
            found.append(len(chain) - 1)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    if not found:
        return "", ""
    if any(os.path.islink(d) for d in chain[:found[-1]]):  # below the outermost root; the root itself may be one
        return "", ""
    return os.path.realpath(chain[found[0]]), os.path.realpath(chain[found[-1]])


def _cross_check(claim: object, root: str) -> bool:
    """True when a claimed project directory is an absolute, clean path inside *root*."""
    if not isinstance(claim, str) or not os.path.isabs(claim):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in claim):
        return False
    return _inside(claim, root)


def main() -> int:
    """Run the refresh for this project in the requested mode. Always returns 0."""
    if os.environ.get("AGENTTEAMS_KNOWLEDGE_HOOK", "").strip().lower() in _OFF:
        return 0
    mode = sys.argv[1] if len(sys.argv) > 1 else "stop"
    if mode not in _MODES:
        return _refuse("unknown mode (expected stop, session-end or session-start)")
    root, outer = _find_roots()
    if not root:
        return _refuse("no project root (.git) above the launcher's own location, or a symlink on the way to it")
    if root != outer:
        # A ``.git`` between the launcher and the real project root (planted beside the launcher, say) would
        # make git run in a directory whose config an agent wrote. A project nested in another repository
        # hits this too and is not supported: it fails closed.
        return _refuse("more than one .git above the launcher; the project root is ambiguous")
    if not _inside(os.getcwd(), outer):
        return _refuse("the working directory is not inside the project that holds the launcher")
    payload = sys.stdin.read(1 << 20)
    try:
        parsed = json.loads(payload) if payload.strip() else {}
    except ValueError:
        parsed = {}
    claimed_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if claimed_dir is not None and not _cross_check(claimed_dir, outer):
        return _refuse("CLAUDE_PROJECT_DIR is not inside the project that holds the launcher")
    if isinstance(parsed, dict) and "cwd" in parsed and not _cross_check(parsed["cwd"], outer):
        return _refuse("the hook payload's cwd is not inside the project that holds the launcher")
    python = os.environ.get("AGENTTEAMS_PYTHON") or sys.executable or ""
    real_python = os.path.realpath(python) if python else ""
    if not real_python or not os.path.isabs(python) or _inside(real_python, outer):
        return _refuse("no absolute interpreter outside the project (set AGENTTEAMS_PYTHON)")
    outside = os.path.dirname(real_python)
    try:
        where = subprocess.run(
            [python, "-I", "-c", _FIND_PACKAGE], capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
            cwd=outside, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _refuse("the interpreter could not be run")
    origin = os.path.realpath((where.stdout or "").strip()) if where.returncode == 0 and where.stdout.strip() else ""
    if not origin:
        return _refuse("this interpreter cannot import agentteams")
    if _inside(origin, outer):
        return _refuse("agentteams is installed from inside this project")
    command = [python, "-I", "-m", "agentteams.knowledge_refresh"]
    if mode == "stop":
        command += ["--stop-hook", "--repo", root]
    elif mode == "session-end":
        command += ["--event", "session-end", "--apply", "--repo", root]
    else:
        command += ["--event", "manual", "--repo", root]
    try:
        proc = subprocess.run(
            command, input=payload if mode == "stop" else "", capture_output=True, text=True,
            timeout=TIMEOUT_SECONDS, cwd=outside, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if mode != "stop":
        err = (proc.stderr or "")[:MAX_RELAY_BYTES]
        if err.strip():
            sys.stderr.write(err if err.endswith("\n") else err + "\n")
        return 0
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out.startswith("{") and out.endswith("}"):
        sys.stdout.write(out + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
