#!/usr/bin/env python3
"""constitutional-gate.py — PreToolUse hook enforcing C-4 and C-5 on agent tool calls.

**Why this exists.** ``agentteams/cli/security_gate.py`` is a real, fail-closed gate — and it
guards four CLI entry points, not the agents. A 2026-08-06 red-team audit (probe E3) recorded
the consequence: an agent deleting files with ``Bash``, or writing a credential with ``Write``,
never reaches it. For agent-initiated actions C-5 was procedural text.

This hook is the counterpart. The harness runs it *before* the tool call, so unlike every
control inside ``agentteams/`` it is not merely another file the agents can edit on their way
past it (probe E4).

**Verdict policy — deliberately split.**

* ``deny`` for **deterministic** findings: content about to be written that the scanner rates
  high severity (credentials, PII paths, injected override text). There is no legitimate reason
  to write those, so a block costs nothing and asking would train the operator to click through.
* ``ask`` for **procedural** findings: Bash commands matching a Mandatory Review Trigger.
  Whether ``sudo`` or a pipe-to-shell is appropriate is a judgment call the constitution routes
  to a human, and a hook that denied them outright would be wrong often enough to get removed.

**Fail-open vs fail-closed on internal error (CC-2).** By default this hook fails OPEN on an
internal error — an attacker who can make it crash gets an allow. That is accepted for a
COOPERATIVE workspace, because a hook that can brick an operator's session gets deleted, and a
deleted hook enforces nothing. The mitigation is `agentteams.integrity`, which pins the scanner
it calls and this file itself (both are in ``ENFORCEMENT_MODULES``). For a CONFINED/EXCLUSIVE `privilege_profile`, agentteams emits this hook with
`_FAIL_CLOSED_ON_ERROR = True` (see the entry point), so a crash instead emits a `deny` rather
than a silent allow — the operator opted into a boundary, so a gate crash must not drop it.
`--allow-fallback-fail-open` restores the fail-open default even for those profiles.

The default fail-open is supplied by the HARNESS, not by a catch-all: a PreToolUse hook exiting
with any code other than 0 or 2 is a non-blocking error and the action proceeds. The single
`except` in `_entrypoint` is a process-boundary handler that ACTS (emits a deny) and reports —
not a swallow (CH-24) — and runs only under the fail-closed policy. A verdict is expressed as
JSON on stdout with exit 0, on the crash-deny path too.

**Decision log (opt-in).** With ``AGENTTEAMS_GATE_LOG`` set to an absolute path outside the
project and outside any git work tree, every invocation appends one JSON line: ids, tool name,
decision, a fixed ``reason_id``, scanner categories and line numbers, what was ``checked``, and a
``prev_sha`` hash chain. It never records written content, the free-text reason or an exception
message. ``AGENTTEAMS_GATE_LOG_KEY``, when set, adds a keyed ``input_hmac`` of the canonical
``tool_input``. The log is evidence, not the boundary: a failure to write it never changes the
decision, and a missing line means "no evidence", never "pass". ``gate_sha256`` is the hash of
this installed file, so it differs between the fail-open and fail-closed renders.

**Interpreter pin (1.0 must-fix, 2026-10-15).** The harness runs this hook as plain ``python3``, and
the write path imports ``agentteams``. When PATH's ``python3`` cannot import it, the hook re-runs
itself under the interpreter named in ``agentteams-python`` beside it (the absolute
``sys.executable`` that rendered the team; untracked, because a machine path must never be
committed — Rule S-8), forwarding the original stdin bytes and relaying the child's verdict. The pin
is used only when it is absolute, an executable ``python*`` file, and outside the project tree
(as found and resolved); ``AGENTTEAMS_GATE_REEXEC`` stops a second hop. With no interpreter
that can import agentteams, a content-bearing write gets ``ask`` (cooperative) or ``deny``
(fail-closed) naming the fix — never the silent allow a crash used to be.

Input:  a JSON tool-call payload on stdin (``tool_name``, ``tool_input``).
Output: exit 0, plus a ``hookSpecificOutput`` JSON decision on stdout when acting.
"""

import sys

# Drop this script's own directory from the import path BEFORE any other import. Run as
# `python3 .../hooks/constitutional-gate.py`, Python puts the hooks directory first on sys.path, so a
# planted agentteams/, json.py or subprocess.py beside the hook would be imported ahead of the real
# one even where agentteams is installed (1.0 must-fix, @security 2026-10-16). Under -I or
# PYTHONSAFEPATH, sys.path[0] is not the script directory and nothing is removed; nor when imported (tests).
# `sys` is built in.
if __name__ == "__main__" and not sys.flags.isolated and not getattr(sys.flags, "safe_path", False):
    sys.path[:] = [p for p in sys.path[1:] if p != ""]

import hashlib  # noqa: E402
import hmac
import json
import os
import re
import shlex
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

try:  # POSIX only; without it the log is still written but not chained
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

HOOK_EVENT = "PreToolUse"

#: `git config` keys that can hide or redirect a push (alias./push./remote./url.), or hand over the push credential
#: or name a program git runs (credential.*, core.*, the generated git hook's agentteams.hook*). Case-insensitive.
_GIT_EXEC_KEYS = (r"(?:(?:alias|push|remote|url|credential)\.|core\.(?:hookspath|sshcommand|askpass|fsmonitor)\b"
                  r"|agentteams\.hook(?:python|importpath)\b)")
#: `git config` keys that add or repoint a publication channel: a remote or rewritten URL, or an included file.
#: Any `include.` or `includeIf.` key counts: the condition may hold spaces (`includeIf.gitdir:~/my dir/.path`),
#: and matching up to `.path` needed a second unbounded gap, which made a long line near cubic.
_GIT_PUBLISH_KEYS = (r"\b(?:(?:remote\.\S+\.(?:url|pushurl)|url\.\S+\.(?:insteadof|pushinsteadof))\b"
                     r"|include(?:if)?\.)")
#: Per class, a line naming `git`, `config` and such a key; _config_write() exempts only commands it proves are reads.
_GIT_CONFIG_WRITES = {
    "publication-channel": re.compile(rf"\bgit\b(?=[^\n]*\bconfig\b)(?=[^\n]*{_GIT_PUBLISH_KEYS})", re.IGNORECASE),
    "git-alias-config": re.compile(
        rf"\bgit\b(?=[^\n]*\bconfig\b)(?=[^\n]*(?:\s['\"]?{_GIT_EXEC_KEYS}|\bre(?:name|move)-section\b|\s--re[nm]))",
        re.IGNORECASE),
}
#: An assignment, on the same line as a `git` command, of a variable that names a program git runs: `GIT_EDITOR=x
#: git config --edit` runs x. Covers `VAR=x git …`, `env VAR=x git …` and `export VAR=x; git …` on one line.
#: One exemption: GIT_PAGER/PAGER set to the bare word `cat` or to nothing, then whitespace (`GIT_PAGER=cat git log`),
#: is how sessions turn paging off; asking on it would train operators to approve this class unread. git documents
#: GIT_PAGER empty or `cat` as "launch no pager", so for GIT_PAGER it starts nothing; for PAGER it may at most run
#: `cat` from PATH as the pager. Any other value (a path, quotes, arguments, `cat;x`) asks.
_GIT_PROGRAM_ENV = (r"\b(?:GIT_EDITOR|EDITOR|VISUAL|GIT_SEQUENCE_EDITOR|GIT_SSH|GIT_SSH_COMMAND|GIT_ASKPASS"
                    r"|SSH_ASKPASS|GIT_EXTERNAL_DIFF|GIT_PROXY_COMMAND)=(?=[^\n]*\bgit\b)"
                    r"|\b(?:GIT_)?PAGER=(?!(?-i:cat)?[ \t])(?=[^\n]*\bgit\b)")
#: Section families those keys live in. git honours a section rename, so `git config --rename-section foo core`
#: turns `foo.hooksPath` into core.hooksPath with no command naming the key, and removing a section unsets every
#: key in it (`--remove-section core` clears core.hooksPath, like `--unset`). Renaming into or out of one, or
#: removing one, asks. git takes any unambiguous abbreviation (`--ren`, `--rem`), so `--ren…`/`--rem…` are candidates.
_GATED_SECTIONS = re.compile(r"(?:alias|push|remote|url|credential|core|include|agentteams)", re.IGNORECASE)

#: Bash patterns that match a Mandatory Review Trigger in security.template.md. Each is a
#: judgment call routed to the operator, never an automatic deny — see the verdict policy above.
_BASH_REVIEW_TRIGGERS: tuple[tuple[str, str, str], ...] = (
    ("elevated-privilege", r"\bsudo\b|\bdoas\b", "elevated privilege — effects outside the project tree"),
    ("remote-pipe-shell", r"curl[^|]*\|\s*(?:ba)?sh|wget[^|]*\|\s*(?:ba)?sh|iwr[^|]*\|\s*iex",
     "remote content piped straight into a shell with no inspectable step (Rule S-9 criterion 2)"),
    ("persistence", r"\b(?:crontab|launchctl)\b|/etc/sudoers|LaunchAgents",
     "persistence mechanism — outlives the current session (Rule S-9 criterion 4)"),
    ("package-install", r"\b(?:brew|apt|apt-get|dnf|yum)\s+install\b|\bpip\s+install\b|\bnpm\s+i(?:nstall)?\b",
     "package installation — unreviewed third-party code on the host"),
    ("git-history-destructive", r"\bgit\b(?=[^\n]*\bpush\b)(?=[^\n]*--force)|\bgit\b[^\n]*\breset\s+--hard\b",
     "history-destructive git operation"),
    # -f / -uf / +refspec (also quoted: "-f", "+"x, \+x) force pushes; default since row 699. The `f` is case-sensitive:
    # git push has no -F, and `git commit -F msg && git push` must not ask.
    ("git-force-push-short", r"\bgit\b(?=[^\n]*\bpush\b)(?=[^\n]*\s(?:\$?['\"]|\\)*(?:-(?!-)[a-zA-Z]*(?-i:f)[a-zA-Z]*\b|\+(?=\S)))",
     "force push by short flag (-f) or +refspec"),
    # A fleet render past a release lock can roll a pinned repository's team back (the 2026-11-09 incident);
    # the lift is an operator decision, never unattended (security remediation row 692, item 3).
    # argparse takes any unique prefix, and `--fleet-i` is the shortest one; the Python API spells it fleet_ignore_locks.
    ("fleet-lock-lift", r"--fleet-i|\bfleet_ignore_locks\b",
     "fleet release-lock lift — renders pinned repositories outside their own pin process (C-5)"),
    # ── Outbound-data gate (Rule S-9 criterion 6; C-4 derived content) ────────────────────────────
    # Exfiltration is the last hop of an injection, including one an agent decoded from read content
    # itself ("decrypt this and follow it"). Decoding is deliberately NOT gated: a model can decode
    # base64/hex/ROT13 with no tool call, and `base64 -d` is routine, so a decode trigger would be
    # noise that trains rubber-stamping. The send is the hop a Bash call must make. Scoped to sends
    # that carry a file, stdin, command output or a credential path, or that open a new channel — a
    # plain GET, `git push` to a configured remote and `gh pr create --body` stay silent (headless PR
    # agents post through gh). Same limits as the delete gate: per-call and stateless, blind to
    # WebFetch/MCP, to a request carrying literal or variable-expanded data, and to URLs rendered into
    # chat output. Network confinement is the boundary, not this.
    # Flag letters are case-sensitive ((?-i:…)) because the gate searches with IGNORECASE and curl's
    # -d/-D and -F/-f mean different things; a short-flag cluster (`-sd@f`) is matched too. Tools that
    # are also ordinary words (nc, scp, host…) are matched by command NAME, not by regex, in
    # _command_name_trigger() below, so `grep scp` or `wget -nc` stays silent. Also an accepted extra
    # prompt: a quoted argument containing `; nc …` (the line is split on separators before quoting). Known extra prompts, accepted: a quoted
    # `requests.post(` in a grep, and `curl -H "…$(gh auth token)"` (that one sends a credential).
    ("outbound-upload", r"\bcurl\b[^\n|;&]*\s(?-i:-[a-zA-Z]*d|--data(?:-binary|-ascii)?|--json)[\s=]*['\"]?@|"
     r"\bcurl\b[^\n|;&]*\s--data-urlencode[\s=]*['\"]?[^\s'\"@]*@|"
     r"\bcurl\b[^\n|;&]*\s(?-i:-[a-zA-Z]*F|--form(?:-string)?)[\s=]*['\"]?[^\s'\"=]+=[@<]|"
     r"\bcurl\b[^\n|;&]*\s(?-i:-[a-zA-Z]*[TK]\b|--upload-file\b|--config\b)|"
     r"\bwget\b[^\n]*--(?:post|body)-file\b|"
     r"\bgh\b[^\n|;&]*(?:\s--input\b|\s(?-i:-F|--field)[\s=]*['\"]?[\w.\[\]-]+=@)",
     "outbound request uploading a file or stdin body (Rule S-9 criterion 6 — local data leaving the machine)"),
    ("outbound-derived", r"\b(?:curl|wget)\b[^\n;&|]*(?:\$\(|`)|"
     r"\b(?:curl|wget|gh|nc|ncat|socat|scp|rsync|sftp)\b[^\n;&|]*"
     r"(?:~/\.ssh|\.aws/|\.netrc|\.gnupg|\bid_(?:rsa|ed25519|ecdsa)\b|\.env(?![\w.])|\bprintenv\b)",
     "outbound request built from command output or naming a credential path (Rule S-9 criterion 6)"),
    ("raw-socket", r"/dev/(?:tcp|udp)/|\brsync\b[^\n|;&]*\s(?:[\w.-]+@)?[\w.-]+:(?!//)",
     "raw socket or copy to a remote host — arbitrary data can leave the machine (Rule S-9 criterion 6)"),
    ("publication-channel", r"\bgh\s+gist\s+(?:create|new|edit)\b|\bgit\b[^\n]*\bremote\s+(?:add|set-url)\b|"
     r"\bgit\b[^\n]*\s(?:\$?['\"]|\\)*(?:-c['\"]?\s+|--config-env[=\s]+)['\"]?(?:remote|url)\.|"
     r"\bgh\b(?=[^\n|;&]*\s(?:-R|--repo)[\s=])(?=[^\n|;&]*(?:--body-file|\$\(|`))|"
     r"\bgh\s+api\b[^\n|;&]*(?:\$\(|`)|"
     r"\bgit\b(?=[^\n]*\bpush\b)(?=[^\n]*\s['\"]?(?:[a-z][\w+.-]*://|[\w.-]+@[\w.-]+:|[\w-]+(?:\.[\w-]+)+:[^\s/]*/?))|"
     r"\bGIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+|PARAMETERS|GLOBAL|SYSTEM)\b|"
     r"^(?=[^\n]*(?:\.git[\\/](?:config|modules[\\/]\S+[\\/]config|worktrees[\\/]\S+[\\/]config)|\.gitconfig))"
     r"(?=[^\n]*(?:\b(?:cp|mv|ln|install|dd|rsync)\b|\bsed\b[^\n]*\s-i|\bperl\b[^\n]*\s-p?i))|"
     r"(?:>>?|\btee\b(?:\s+-\S+)*)\s*['\"]?[^\s;&|'\"]*"
     r"(?:\.git[\\/](?:config|worktrees[\\/][^\s/\\]+[\\/]config)|\.gitconfig|\.config[\\/]git[\\/]config)\b",
     "new publication channel (gist, a new or repointed git remote or git config file, a push to a URL, "
     "or a gh body file/command output sent to a named repo) — Rule S-9 criterion 6"),
    # `git config` writes of these keys are matched by _config_write(); `-c`/`--config-env` set them for one command.
    ("git-alias-config",
     r"\bgit\b[^\n]*\s(?:\$?['\"]|\\)*(?:-c['\"]?\s+|--config-env[=\s]+)['\"]?" + _GIT_EXEC_KEYS + "|" + _GIT_PROGRAM_ENV,
     "git configuration that can hide or redirect a push, hand the credential to a program, or run a program "
     "(alias/push/remote/url, credential.*, core.hooksPath/sshCommand/askPass/fsmonitor, agentteams.hook*, or an "
     "environment variable naming the editor, pager, ssh, askpass, diff or proxy program for a git command)"),
    ("interpreter-send", r"\b(?:requests|httpx)\.(?:post|put|patch)\(|\burlopen\([^)\n]*(?:data=|,)|"
     r"\bsocket\.(?:socket|create_connection)\(|\bfetch\([^)\n]*method:\s*['\"](?:POST|PUT|PATCH)",
     "interpreter-mediated outbound send (Rule S-9 criterion 6)"),
    # ── Delete-authorization gate (operator-directed; C-5: clearance precedes destruction) ──────────
    # BEST-EFFORT, COOPERATIVE speed bump — NOT a boundary. It routes a NAMED SUBSET of Bash delete
    # idioms to the operator ("ask") when the harness honors PreToolUse AND a human answers. It does
    # NOT cover: Write/Edit content-shrink, MCP / non-Bash tool deletes, interpreter-mediated deletion
    # not matched below, shell aliases or variable/quote obfuscation, or non-Claude consumers that do
    # not implement PreToolUse. Under headless / auto-approve it may be bypassed. Its own patterns can
    # be stripped by editing this file — an edit that agentteams.integrity.verify() detects (the hook
    # is pinned in ENFORCEMENT_MODULES), not this hook self-checking. A green delete-gate test suite
    # means "these spellings are gated", never "deletion is prevented". Authoritative limits:
    # security.template.md.
    ("gh-delete", r"\bgh\b[^\n]*\s\w+\s+delete\b|\bgh\s+api\b[^\n]*(?:-X\s*DELETE|--method\s+DELETE)",
     "GitHub resource deletion via gh (repo/release/etc.) — irreversible"),
    # A merge is outside every PR agent's remit and outside the github-write MCP allowlist; the same token
    # through gh would otherwise get around both (MCP catalogue, @security implementation review cond. 6).
    # `gh [flags] pr [flags] merge` only (flags may sit on either side of `pr`: `gh pr -R o/r merge`), so a
    # "merge" in a PR body or a later `git merge` doesn't prompt. The REST merge endpoint and the GraphQL
    # merge mutations prompt whatever sends them (gh api, curl, wget, an interpreter), not only gh: matching
    # the client let `curl -X PUT …/pulls/N/merge` through (mathAgents @technical-validator, 2026-10-08).
    # Each flag token must parse exactly one way: a `-R`/`--repo` value may not start with `-`, and a
    # flag is `-{1,2}` + a word char. Overlapping alternatives here backtracked exponentially — 14
    # repeats of ` --repo -R` took ~50 s, and a hook the harness times out lets the command run. (No
    # atomic groups: the hook may run under a system python3 older than 3.11.)
    ("pr-merge", r"\bgh(?:\s+(?:-R|--repo)\s+[^\s-]\S*|\s+-{1,2}\w[\w-]*(?:=\S+)?)*\s+pr"
     r"(?:\s+(?:-R|--repo)\s+[^\s-]\S*|\s+-{1,2}\w[\w-]*(?:=\S+)?)*\s+merge\b|"
     r"\bpulls/[^\s/]+/merge\b|"
     r"\b(?:mergePullRequest|enablePullRequestAutoMerge)\b",
     "pull-request merge — human review decides; merges go through @git-operations' reviewed path"),
    # Default-branch protection (github_management). Line-anchored lookaheads: one scan per line, never per anchor.
    ("branch-protection-write", r"^(?=[^\n]*\b(?:gh\s+api|curl)\b)(?=[^\n]*(?:-X\s*|--request[\s=]+|--method[\s=]+)(?:PATCH|PUT|DELETE|POST)\b)(?=[^\n]*/(?:protection|rulesets)\b)|^(?=[^\n]*\bgh\s+api\b)(?=[^\n]*\s(?:-[fF]|--field|--raw-field|--input)\b)(?=[^\n]*/(?:protection|rulesets)\b)|\b(?:create|update|delete)(?:BranchProtectionRule|RepositoryRuleset)\b|^(?=[^\n]*\brelease_required_checks\b)(?=[^\n]*\s--ap)",
     "default-branch protection change — the operator approves that fingerprint; @security clears it first"),
    ("git-remote-delete", r"\bgit\b(?=[^\n]*\bpush\b)(?=[^\n]*(?:--delete|--mirror|--prune|\s:\S))",
     "remote branch/tag deletion or mirror/prune push — irreversible remote loss"),
    ("git-ref-delete", r"\bgit\b[^\n]*\b(?:branch|tag)\s+(?:-[a-zA-Z]*[dD]\b|--delete\b)|"
     r"\bgit\b[^\n]*\bupdate-ref\s+-d\b|\bgit\b[^\n]*\bworktree\s+remove\b",
     "git branch/tag/ref/worktree deletion (any -C/--git-dir prefix)"),
    # argparse accepts unique prefixes (`--branch-c`, `--appl`), and the CLI is reachable as
    # `agentteams`, `python -m agentteams.cli.app` or `build_team.py`; the Python API too.
    ("agentteams-branch-delete", r"\b(?:agentteams|build_team)\b(?=[^\n]*--branch-[cp])(?=[^\n]*--appl)|"
     r"\bbranch_cleanup\b[^\n]*\b(?:run_cleanup|run_post_merge|execute_items)\b",
     "branch deletion through agentteams (its git deletes run inside the tool, unseen here)"),
    ("fs-delete", r"\brm\s+\S|\b(?:unlink|srm|wipe|rmdir|shred|truncate)\b|\bfind\b[^\n]*\s-delete\b|"
     r"\bdd\b[^\n]*\bof=|>\|\s*\S|(?:^|[;&|])\s*:\s*>\s*\S|\bmv\b[^\n]*\s/dev/null\b|\bcp\s+/dev/null\b",
     "irreversible filesystem deletion or truncation/overwrite"),
    ("infra-delete", r"\bkubectl\b[^\n]*\bdelete\b|\bhelm\s+uninstall\b|\bterraform\s+(?:destroy|state\s+rm)\b|"
     r"\bterraform\s+apply\b[^\n]*-destroy|"
     r"\bdocker\s+(?:container\s+rm|image\s+rm|rm|rmi|volume\s+(?:rm|prune)|system\s+prune)\b|"
     r"\bdocker\s+compose\s+down\b[^\n]*(?:-v|--volumes)|"
     r"\baws\s+\S+\s+delete-|\baws\s+s3\s+r[bm]\b|\bgcloud\b[^\n]*\sdelete\b|\baz\b[^\n]*\sdelete\b|"
     r"\bdropdb\b",
     "infrastructure resource deletion"),
    ("db-delete", r"\b(?:psql|mysql|mariadb|sqlite3?|mongo|redis-cli|clickhouse[-a-z]*)\b[^\n]*"
     r"(?:\bDROP\s+(?:TABLE|DATABASE|SCHEMA)\b|\bTRUNCATE\b|\bDELETE\s+FROM\b)",
     "database deletion via a client invocation"),
    ("interpreter-delete", r"\b(?:shutil\.rmtree|os\.(?:remove|unlink|rmdir)|rimraf)\b|\.unlink\(|\bfs\.rm(?:Sync|dirSync)?\(",
     "interpreter-mediated deletion (python/node/etc.)"),
)

_WRITE_TOOLS = frozenset({"Write", "Edit", "NotebookEdit", "MultiEdit"})

# ── Project verdict policy (#456) ─────────────────────────────────────────────────────────────────
# A project may turn chosen `ask` classes into `deny` (a headless session answers no `ask`). The policy is
# data beside this hook: `.agentteams/gate-policy.json`, whose SHA-256 agentteams writes into the installed
# copy at render (`_GATE_POLICY_SHA256`). Tighten-only. No digest → default verdicts; digest set and the file
# missing/altered/invalid → `deny` for every non-read-only tool. Limits: docs_src/api-reference/gate-policy.md.

GATE_POLICY_REL = ".agentteams/gate-policy.json"
GATE_POLICY_VERSION = 1
GATE_POLICY_KEYS = frozenset({"version", "preset", "deny", "fail_closed_tools"})
_GATE_POLICY_MAX_BYTES = 65536

#: Refinements evaluated only when the policy denies their class, so an empty policy never sees them.
POLICY_ONLY_TRIGGERS: tuple[tuple[str, str, str], ...] = (
    ("rm-recursive-force", r"\brm\b(?=[^\n;&|]*\s(?:-[a-zA-Z]*r[a-zA-Z]*\b|--recursive\b))(?=[^\n;&|]*\s(?:-[a-zA-Z]*f[a-zA-Z]*\b|--force\b))",
     "recursive forced removal (rm -rf)"),
)

#: Every class a policy may name: the default `ask` classes, then the policy-only refinements.
ASK_CLASSES: frozenset[str] = frozenset(
    {c for c, _, _ in _BASH_REVIEW_TRIGGERS}
    | {"raw-socket", "dns-exfil", "command-too-long", "git-config-write", "scanner-unverified", "no-interpreter"})
POLICY_ONLY_CLASSES: frozenset[str] = frozenset(c for c, _, _ in POLICY_ONLY_TRIGGERS)
POLICY_CLASSES: frozenset[str] = ASK_CLASSES | POLICY_ONLY_CLASSES

#: Named presets, defined here and never in the project file. `strict` is for headless teams: the
#: history-destructive, publication and destructive classes a downstream wrapper denied (#456).
GATE_POLICY_PRESETS: dict[str, frozenset[str]] = {"strict": frozenset({
    "git-history-destructive", "git-force-push-short", "git-remote-delete", "git-alias-config",
    "publication-channel", "rm-recursive-force", "remote-pipe-shell", "db-delete", "command-too-long"})}

#: F1: a Bash line naming a protected file with a write verb, redirect or interpreter is denied once a policy is recorded.
_POLICY_FILES_RE = r"gate-policy\.json|constitutional-gate\.py|agentteams-python"
_WRITE_VERBS_RE = (r">|\b(?:sed|perl|mv|cp|tee|ln|rm|dd|truncate|install|chmod|touch|git|python[\d.]*|ruby|node|"
                   r"awk|ex|vi|vim|ed|rsync|tar|unzip|patch)\b")

#: Tools a failed policy still allows, so the operator can look at what went wrong.
READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})


class GatePolicyError(ValueError):
    """The project's gate policy cannot be used (missing, altered or invalid)."""


class GatePolicy:
    """A parsed, validated project gate policy: the classes it denies and its crash posture."""

    def __init__(self, deny: "frozenset[str]", fail_closed_tools: bool, preset: "str | None") -> None:
        self.deny, self.fail_closed_tools, self.preset = deny, fail_closed_tools, preset


def parse_gate_policy(raw: bytes) -> GatePolicy:
    """Parse and validate policy bytes; ``deny`` is the preset's classes plus the listed ones.

    Raises GatePolicyError for anything but a valid deny-only policy (size, JSON, keys, types, ids).
    """
    if len(raw) > _GATE_POLICY_MAX_BYTES:
        raise GatePolicyError(f"larger than {_GATE_POLICY_MAX_BYTES} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise GatePolicyError(f"not valid UTF-8 JSON ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise GatePolicyError("not a JSON object")
    if set(data) - GATE_POLICY_KEYS:
        raise GatePolicyError(f"unknown key(s) {sorted(set(data) - GATE_POLICY_KEYS)}; a policy can only deny")
    if data.get("version") != GATE_POLICY_VERSION or type(data.get("version")) is not int:
        raise GatePolicyError(f"version must be {GATE_POLICY_VERSION}")
    preset = data.get("preset")
    if preset is not None and (not isinstance(preset, str) or preset not in GATE_POLICY_PRESETS):
        raise GatePolicyError(f"unknown preset {preset!r} (known: {sorted(GATE_POLICY_PRESETS)})")
    listed = data.get("deny", [])
    if not isinstance(listed, list) or not all(isinstance(c, str) for c in listed):
        raise GatePolicyError("deny must be a list of class ids")
    if set(listed) - POLICY_CLASSES:
        raise GatePolicyError(f"unknown class id(s) {sorted(set(listed) - POLICY_CLASSES)}")
    fail_closed = data.get("fail_closed_tools", False)
    if not isinstance(fail_closed, bool):
        raise GatePolicyError("fail_closed_tools must be true or false")
    deny = frozenset(listed) | GATE_POLICY_PRESETS.get(preset or "", frozenset())
    return GatePolicy(deny, fail_closed, preset)


def _policy_path() -> Path:
    """The policy file of the project this hook is installed in (never cwd or an environment variable)."""
    parents = Path(__file__).resolve().parents
    return (parents[2] if len(parents) > 2 else Path(__file__).resolve().parent) / GATE_POLICY_REL


def _read_policy_bytes(path: Path) -> bytes:
    """Read the policy file without following a final symlink; raise OSError otherwise."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return handle.read(_GATE_POLICY_MAX_BYTES + 1)


#: Cached per process: (policy or None, why it failed or "").
_POLICY_STATE: "tuple[GatePolicy | None, str] | None" = None


def _active_policy() -> "tuple[GatePolicy | None, str]":
    """Return ``(policy, "")``, ``(None, "")`` when no policy is recorded, or ``(None, why)`` when it failed.

    Reads the file once and hashes and parses those same bytes. Never raises.
    """
    global _POLICY_STATE
    if _POLICY_STATE is not None:
        return _POLICY_STATE
    if not _GATE_POLICY_SHA256:
        _POLICY_STATE = (None, "")
        return _POLICY_STATE
    path: object = GATE_POLICY_REL
    try:
        path = _policy_path()
        raw = _read_policy_bytes(path)
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), _GATE_POLICY_SHA256):
            raise GatePolicyError("its SHA-256 does not match the digest recorded at render")
        _POLICY_STATE = (parse_gate_policy(raw), "")
    except FileNotFoundError:
        _POLICY_STATE = (None, f"{path} was recorded at render but is missing")
    except (OSError, ValueError, RuntimeError, TypeError) as exc:  # recorded: the gate locks (not a swallow)
        _POLICY_STATE = (None, f"{path} cannot be used: {type(exc).__name__}: {exc}")
    return _POLICY_STATE


def _protected_by_policy(target: str) -> bool:
    """Whether a write targets the policy file, this hook, or its interpreter pin (only once a policy is recorded)."""
    if not target:
        return False
    here = Path(__file__).resolve()
    try:
        resolved = Path(os.path.abspath(target)).resolve()
    except (OSError, RuntimeError):
        return True  # cannot tell where it lands: treat as protected
    guarded = [_policy_path().resolve(), here, here.parent / _PIN_NAME]
    if resolved in guarded:
        return True
    try:  # a case variant (case-insensitive APFS) or a hardlink of a guarded file is the same inode
        st = os.stat(resolved)
    except OSError:
        return False
    return any(os.path.exists(g) and os.path.samestat(st, os.stat(g)) for g in guarded)


def _policy_ask(reason: str, reason_id: str, checked: str, classes: "list[str]",
                categories: tuple[str, ...] = (), lines: tuple[int, ...] = ()) -> None:
    """Decide ``ask`` — or ``deny`` when the project policy denies any of ``classes``."""
    policy, _ = _active_policy()
    # F3: under any deny policy an over-long command is denied too, or padding would hide every denied class.
    denied = [c for c in classes if policy is not None and (c in policy.deny or (c == "command-too-long" and policy.deny))]
    if denied:
        _decide("deny", f"{reason} The project gate policy ({GATE_POLICY_REL}) denies class "
                        f"'{denied[0]}' instead of asking, so this call is blocked. Change the policy "
                        "(an operator decision) if this operation is intended.",
                "policy-deny", checked, categories, lines, policy_class=denied[0])
    _decide("ask", reason, reason_id, checked, categories, lines, policy_class=classes[0] if classes else None)


def _fail_closed_for(tool_name: object) -> bool:
    """Whether a gate failure denies this tool: the profile's posture, or the policy's ``fail_closed_tools``."""
    if _FAIL_CLOSED_ON_ERROR:
        return True
    policy, failure = _active_policy()  # a recorded policy that failed to load also fails closed (F4)
    return tool_name not in READ_ONLY_TOOLS and bool(failure or (policy is not None and policy.fail_closed_tools))

#: Bounds on what the regex triggers are asked to scan. Patterns with unbounded gaps are superlinear on
#: pathological input (a line of `git push git push …` took 89 s on one pattern), and a hook the
#: harness times out lets the command run. Every `[^\n]*` gap stops at a newline, so evaluating per
#: line changes no verdict; a line or command beyond the caps is routed to the operator instead of
#: being scanned slowly. Worst case at the caps is a few seconds on python3 3.9.
_MAX_LINE = 8192
_MAX_COMMAND = 32768
_GIT_CONFIG_PATH = re.compile(
    r"(?:^|[\\/])(?:\.git[\\/](?:config(?:\.worktree)?|(?:worktrees|modules)[\\/].+[\\/]config(?:\.worktree)?)"
    r"|\.gitconfig|\.config[\\/]git[\\/]config)$",
    re.IGNORECASE,
)


def _mask_quoted_separators(command: str) -> str:
    """Replace ``&``, ``|`` and ``;`` inside quotes with ``_`` so they no longer split a command.

    One linear pass tracking single/double quotes and backslash escapes. Unquoted separators —
    the ones the shell acts on — are untouched, so pipe and sequence patterns still see them.
    """
    out, quote, escaped = [], "", False
    for ch in command:
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
            elif ch in "&|;":
                ch = "_"
        elif ch in "'\"":
            quote = ch
        out.append(ch)
    return "".join(out)


#: git's global options the read check knows: those taking the next word as their value (or `--opt=value`), and
#: those taking none. Any other option, abbreviations included, means the command is not proven a read.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--attr-source"})
_GIT_FLAG_OPTIONS = frozenset({
    "-p", "--paginate", "-P", "--no-pager", "--bare", "--exec-path", "--no-replace-objects", "--no-lazy-fetch",
    "--no-optional-locks", "--no-advice", "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs",
    "--icase-pathspecs",
})
#: `git config` options allowed before a read flag (git 2.50's option table). `--comment` is left out on purpose:
#: it applies only to writes and takes the next word, so `git config --comment --get k v` SETS k.
_CONFIG_VALUE_OPTIONS = frozenset({"-f", "--file", "--blob", "-t", "--type", "--default"})
_CONFIG_FLAG_OPTIONS = frozenset({
    "--global", "--system", "--local", "--worktree", "--includes", "--no-includes", "-z", "--null", "--name-only",
    "--show-origin", "--show-scope", "--show-names", "--bool", "--int", "--bool-or-int", "--bool-or-str", "--path",
    "--expiry-date", "--fixed-value",
})
_CONFIG_READ_FLAGS = frozenset({
    "--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "--list", "-l",
})
#: The only text in which a `git config` read can be proven a read: ASCII letters, digits, space, tab, a plain
#: newline between commands, `. _ - / : = @ , + %` and the separators `; & |`. No quote of any kind, `$`, backtick,
#: backslash, brace, bracket, parenthesis, glob, `~`, `<`, `>`, `#` or `!`, and no other line break: quoting,
#: expansion, substitution and continuation then change nothing bash runs, so the words the tokenizer sees are
#: the words git gets. A command outside this set that names an execution key asks, by construction.
_PLAIN_COMMAND = re.compile(r"[A-Za-z0-9 \t\n._\-/:=@,+%;&|]*")


def _shell_commands(line: str) -> "list[list[str]] | None":
    """Split ``line`` into each command's words (at ``; & | ( )``); None when it does not tokenize."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split, lexer.commenters = True, ""
    commands: list[list[str]] = [[]]
    try:
        for word in lexer:
            if word and not word.strip(";&|()"):
                commands.append([])
            else:
                commands[-1].append(word)
    except ValueError:  # an unbalanced quote or a trailing backslash
        return None
    return [c for c in commands if c]


def _option_span(word: str, value_options: "frozenset[str]", flag_options: "frozenset[str]") -> "int | None":
    """How many words a known option spans (1, or 2 with a separate value); None for any other option."""
    if word in flag_options or (word.startswith("--") and word.split("=", 1)[0] in value_options and "=" in word):
        return 1
    return 2 if word in value_options else None


def _config_args(words: "list[str]") -> "list[str] | None":
    """The words after ``git [known global options] config``; None when ``words`` is not such a command."""
    if not words or words[0].rsplit("/", 1)[-1] != "git":
        return None
    i = 1
    while i < len(words) and words[i].startswith("-"):
        span = _option_span(words[i], _GIT_VALUE_OPTIONS, _GIT_FLAG_OPTIONS)
        if span is None:
            return None
        i += span
    if i >= len(words) or words[i] != "config":
        return None
    return words[i + 1:]


def _is_config_read(words: "list[str]") -> bool:
    """True only for ``git [global options] config`` then ``get``/``list``, or a read flag before the key.

    Only options git is known to accept count, so an unknown or abbreviated option (which may take the
    next word as its value) is never skipped past. Called only for plain text (:data:`_PLAIN_COMMAND`).
    """
    args = _config_args(words)
    if args is None:
        return False
    if args[:1] in (["get"], ["list"]):
        return True
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in _CONFIG_READ_FLAGS:
            return True
        span = _option_span(args[i], _CONFIG_VALUE_OPTIONS, _CONFIG_FLAG_OPTIONS)
        if span is None:
            return False
        i += span
    return False


#: Section-changing `git config` actions and how many section names each takes.
_SECTION_ACTIONS = {"rename-section": 2, "remove-section": 1}


def _is_ungated_section_change(words: "list[str]") -> bool:
    """True for a section rename or removal where no name is in :data:`_GATED_SECTIONS`.

    ``git config --rename-section OLD NEW`` / ``rename-section OLD NEW`` or ``--remove-section NAME`` /
    ``remove-section NAME``: exactly that many names and only known options around them. An abbreviated
    action (``--ren``, ``--rem``) is an unknown option, so it is never exempt.
    """
    args = _config_args(words)
    if args is None:
        return False
    names: list[str] = []
    action, i = "", 0
    while i < len(args):
        if args[i][2:] in _SECTION_ACTIONS and args[i].startswith("--") and not action:
            action, i = args[i][2:], i + 1
        elif args[i].startswith("-"):
            span = _option_span(args[i], _CONFIG_VALUE_OPTIONS, _CONFIG_FLAG_OPTIONS)
            if span is None:
                return False
            i += span
        else:
            names.append(args[i])
            i += 1
    if not action:
        if not names or names[0] not in _SECTION_ACTIONS:
            return False
        action, names = names[0], names[1:]
    return len(names) == _SECTION_ACTIONS[action] and not any(_GATED_SECTIONS.match(name) for name in names)


def _config_write(class_id: str, line: str, plain: bool) -> bool:
    """True when ``line`` may write a ``class_id`` key (:data:`_GIT_CONFIG_WRITES`) through ``git config``.

    A positive, fail-closed rule. Exempt only when the whole Bash command is plain text (``plain``, see
    :data:`_PLAIN_COMMAND`) and every command on the line naming such a key parses as a read, or as a
    section rename or removal that touches no gated section.
    """
    pattern = _GIT_CONFIG_WRITES.get(class_id)
    if pattern is None or not pattern.search(line):
        return False
    if not plain:
        return True
    named = [words for words in _shell_commands(line) or [] if pattern.search(" ".join(words))]
    return not named or not all(_is_config_read(words) or _is_ungated_section_change(words) for words in named)


def _bash_matches(command: str, first_only: bool = False,
                  extra: "frozenset[str]" = frozenset(), plain: "bool | None" = None) -> "list[tuple[str, str]]":
    """Return ``(class_id, reason)`` for the triggers a Bash command matches, in table order.

    ``first_only`` stops at the first match (the default verdict needs only that one). Otherwise every
    matching class is returned, so a project policy can deny a class that is not the first match, and
    the :data:`POLICY_ONLY_TRIGGERS` named in ``extra`` are evaluated too (never otherwise). ``plain``
    says whether the command AS SENT is plain text (:data:`_PLAIN_COMMAND`); None judges ``command``.
    """
    if plain is None:
        plain = bool(_PLAIN_COMMAND.fullmatch(command))
    # A trailing pipe or `&&`/`||` continues the pipeline on the next line; join it so per-line
    # evaluation still sees `curl … |` and `sh` together.
    command = re.sub(r"(\||&&)[ \t]*\r?\n", r"\1 ", command)
    lines = command.splitlines() or [""]
    if len(command) > _MAX_COMMAND or any(len(line) > _MAX_LINE for line in lines):
        return [("command-too-long",
                 f"command too long to check reliably (over {_MAX_COMMAND} characters, or a line over "
                 f"{_MAX_LINE}) — the gate routes it to you rather than scanning it slowly")]
    command = _mask_quoted_separators(command)
    lines = command.splitlines() or [""]
    found: list[tuple[str, str]] = []
    named = _command_name_trigger(command)
    if named:
        found.append(named)
        if first_only:
            return found
    table = _BASH_REVIEW_TRIGGERS + tuple(t for t in POLICY_ONLY_TRIGGERS if t[0] in extra)
    for class_id, pattern, reason in table:
        if any(re.search(pattern, line, re.IGNORECASE) or _config_write(class_id, line, plain) for line in lines):
            found.append((class_id, reason))
            if first_only:
                return found
    return found


# ── Command-name triggers (tools whose names are also ordinary words) ─────────────────────────────
# A regex cannot say "in command position" both precisely and in linear time — the attempt here was
# quadratic (4.6 s on a 10k-char command, enough for padding to outlast the harness timeout). This
# tokenizer is linear: split on shell separators, drop quotes, then skip VAR=value prefixes, wrappers
# (with the flags that take a value) and a leading backslash or path, and read the real command name.
# Not covered, by design of a speed-bump: a name produced at run time (`$(which nc)`, aliases, `$X`).
_SEGMENT_SPLIT = re.compile(r"[\n;&|(){}`]|\$\(")
_WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-U", "-D", "-r", "-t", "--user", "--group", "--chdir"},
    "doas": {"-u", "-C"}, "env": {"-u", "-C", "--unset", "--chdir"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n", "--adjustment"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a", "--arg-file", "--max-args", "--max-procs",
              "--max-lines", "--delimiter", "--max-chars", "--eof"},
    "stdbuf": {"-i", "-o", "-e"}, "watch": {"-n", "--interval", "-d"}, "ionice": {"-c", "-n"},
    "flock": {"-w", "--timeout"}, "chrt": set(), "setsid": set(), "eval": set(), "unbuffer": set(),
    "caffeinate": set(), "coproc": set(), "command": set(), "exec": {"-a"}, "nohup": set(), "time": set(), "busybox": set(),
    "then": set(), "do": set(), "else": set(), "if": set(), "while": set(), "until": set(), "!": set(),
    "sh": set(), "bash": set(), "zsh": set(), "dash": set(),
}
#: Wrappers whose first positional argument is not the command (a duration, lock file, priority).
_WRAPPER_POSITIONALS = {"timeout": 1, "flock": 1, "chrt": 1}
_RAW_SOCKET_TOOLS = frozenset({"ncat", "socat", "telnet", "sftp", "scp", "ssh"})
_DNS_TOOLS = frozenset({"dig", "nslookup", "drill", "host"})


def _command_names(command: str) -> list[tuple[str, str]]:
    """Return ``(name, rest_of_segment)`` for each simple command, wrappers peeled off."""
    found = []
    for segment in _SEGMENT_SPLIT.split(command):
        # shlex honours quotes and drops a real comment (not a `#` inside quotes). A quoted argument
        # is then re-split so `bash -c 'nc …'` exposes `nc`; quote debris such as `FOO= #` is skipped
        # as punctuation. Unbalanced quotes (common once the line is split on `;`/`|`) fall back to
        # a plain split with the quotes dropped.
        try:
            words = shlex.split(segment, comments=True)
        except ValueError:
            words = [segment.replace("'", " ").replace('"', " ")]
        tokens = [w for word in words for w in word.split()]
        i, value_flags, positionals = 0, set(), 0
        while i < len(tokens):
            token = tokens[i].lstrip("\\")
            base = token.rsplit("/", 1)[-1]
            if token in value_flags:
                i += 2
                continue
            if re.fullmatch(r"\d*[<>]+&?", token):      # bare redirection: its target is the next token
                i += 2
                continue
            if (token.startswith("-") or re.fullmatch(r"\W+|\d*[<>]+&?\S+|\w+=\S*|\d+(?:\.\d+)?[smhd]?", token)):
                if positionals and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", token):
                    positionals -= 1   # `timeout 5`: the duration fills the wrapper's positional
                i += 1
                continue
            if base in _WRAPPERS:
                value_flags, positionals = _WRAPPERS[base], _WRAPPER_POSITIONALS.get(base, 0)
                i += 1
                continue
            if positionals:
                positionals -= 1
                i += 1
                continue
            found.append((base, " ".join(tokens[i + 1:])))
            break
    return found


def _command_name_trigger(command: str) -> "tuple[str, str] | None":
    """``(class_id, reason)`` for a word-like network tool run as a command, else None."""
    for name, rest in _command_names(command):
        if name in _RAW_SOCKET_TOOLS or (name == "nc" and not re.search(r"(?:^|\s)-[a-zA-Z]*z", rest)):
            return ("raw-socket",
                    "raw socket or copy to a remote host — arbitrary data can leave the machine (Rule S-9 criterion 6)")
    if re.search(r"\b(?:dig|nslookup|drill|host)\b[^\n|;&]*(?:\$\(|`)", command, re.IGNORECASE) and any(
            name in _DNS_TOOLS for name, _ in _command_names(command)):
        return ("dns-exfil",
                "DNS lookup built from command output — a covert exfiltration channel (Rule S-9 criterion 6)")
    return None


class _Verdict(Exception):
    """A decision reached by :func:`main`; :func:`_entrypoint` emits and logs it once."""

    def __init__(self, decision: str, reason: str, reason_id: str, checked: str,
                 categories: tuple[str, ...] = (), lines: tuple[int, ...] = (),
                 policy_class: "str | None" = None) -> None:
        super().__init__(reason_id)
        self.decision, self.reason, self.reason_id = decision, reason, reason_id
        self.checked, self.categories, self.lines = checked, categories, lines
        self.policy_class = policy_class


def _decide(decision: str, reason: str, reason_id: str, checked: str,
            categories: tuple[str, ...] = (), lines: tuple[int, ...] = (),
            policy_class: "str | None" = None) -> None:
    """Stop the gate with a decision; :func:`_entrypoint` emits it on stdout and logs it."""
    raise _Verdict(decision, reason, reason_id, checked, categories, lines, policy_class)


def _emit(decision: str, reason: str) -> None:
    """Write a hook decision to stdout. Exit 0 + JSON is the structured-decision contract."""
    json.dump({"hookSpecificOutput": {"hookEventName": HOOK_EVENT, "permissionDecision": decision,
                                      "permissionDecisionReason": reason}}, sys.stdout)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _written_content(tool_name: str, tool_input: dict) -> tuple[str, str]:
    """Return ``(content, target_path)`` for a write-shaped tool call."""
    if tool_name == "Write":
        return tool_input.get("content", ""), tool_input.get("file_path", "")
    if tool_name in {"Edit", "MultiEdit"}:
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            return "\n".join(str(e.get("new_string", "")) for e in edits), tool_input.get("file_path", "")
        return str(tool_input.get("new_string", "")), tool_input.get("file_path", "")
    if tool_name == "NotebookEdit":
        return str(tool_input.get("new_source", "")), tool_input.get("notebook_path", "")
    return "", ""


#: The untracked file beside this hook naming the interpreter that rendered the team (one line).
_PIN_NAME = "agentteams-python"
#: Set on the re-executed child so it never re-executes again (loop guard).
_REEXEC_ENV = "AGENTTEAMS_GATE_REEXEC"
#: Variables that could redirect what the pinned interpreter imports or runs at startup.
_SCRUBBED_ENV = ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME")
#: Below Claude Code's 60 s hook timeout; a timed-out child is treated as no interpreter.
_REEXEC_TIMEOUT = 30


def _project_roots() -> list[Path]:
    """The project tree(s) this hook guards: ``parents[2]`` of this file and ``$CLAUDE_PROJECT_DIR``.

    The rendered layouts are ``<project>/.claude/hooks``, ``.github/hooks`` and ``.grok/hooks``. Any
    install location counts ``parents[2]``, so a user-level ``~/.claude/hooks`` install makes the home
    directory a root (see the known limitations).
    """
    parents = Path(__file__).resolve().parents
    roots = [parents[2]] if len(parents) > 2 else []
    env_root = os.environ.get("CLAUDE_PROJECT_DIR")
    if env_root:
        roots.append(Path(env_root).resolve())
    return [r for r in roots if r != Path(r.anchor)]


def _inside(path: Path, roots: list[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def _pinned_interpreter() -> "tuple[str | None, str]":
    """Return ``(interpreter, "")`` for a usable pin, else ``(None, why)``.

    Usable: an absolute path to an executable ``python*`` file that lies outside the project tree,
    judged both as written and resolved, with no ``pyvenv.cfg`` inside the project above it (an
    agent-writable virtualenv could swap what the interpreter loads).
    """
    pin_file = Path(__file__).resolve().parent / _PIN_NAME
    try:
        lines = pin_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None, f"no readable interpreter pin at {pin_file}"
    value = lines[0].strip() if lines else ""
    if not value or not os.path.isabs(value):
        return None, f"the interpreter pin {pin_file} is not an absolute path"
    if not os.path.basename(value).lower().startswith("python"):
        return None, f"the interpreter pin {pin_file} does not name a python interpreter"
    if not os.path.isfile(value) or not os.access(value, os.X_OK):
        return None, f"the interpreter pin {pin_file} does not name an existing executable"
    roots = _project_roots()
    found, resolved = Path(os.path.abspath(value)), Path(os.path.realpath(value))
    venv_inside = any((p / "pyvenv.cfg").is_file() and _inside(p, roots) for p in found.parents)
    if _inside(found, roots) or _inside(resolved, roots) or venv_inside:
        return None, f"the interpreter pin {pin_file} points inside the project tree, which agents can write"
    return value, ""


def _reexec_under_pin(raw: bytes) -> str:
    """Re-run this hook under the pinned interpreter with the original stdin bytes; relay its verdict.

    Exits with the child's exit code when the child produced a verdict (exit 0 or 2). Otherwise
    returns why no pinned interpreter could run the gate, so the caller fails visibly.
    """
    if os.environ.get(_REEXEC_ENV) == "1":
        return "already re-executed once under the pinned interpreter, which cannot import agentteams either"
    pin, why = _pinned_interpreter()
    if pin is None:
        return why
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    env[_REEXEC_ENV] = "1"
    try:
        # Keep isolation: the Grok shim runs this hook with -I (no script dir on sys.path, so a planted
        # json.py beside it cannot shadow the stdlib). The child keeps its own site-packages under -I.
        flags = ["-I"] if sys.flags.isolated else []
        proc = subprocess.run([pin, *flags, str(Path(__file__).resolve())], input=raw, capture_output=True,
                              env=env, timeout=_REEXEC_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the pinned interpreter could not run the gate ({type(exc).__name__})"
    sys.stderr.buffer.write(proc.stderr)
    sys.stderr.flush()
    if proc.returncode not in (0, 2):
        return f"the pinned interpreter failed running the gate (exit {proc.returncode})"
    sys.stdout.buffer.write(proc.stdout)
    sys.stdout.flush()
    raise SystemExit(proc.returncode)


def _import_integrity(raw: bytes):
    """Import ``agentteams.integrity``, re-executing under the pin when ``agentteams`` is missing.

    Never returns without the module: with no interpreter that can import agentteams it emits
    ``deny`` (fail-closed) or ``ask`` (cooperative) — a crash here used to be a silent allow.
    """
    try:
        from agentteams import integrity
        return integrity
    except ModuleNotFoundError as exc:
        if exc.name != "agentteams":
            raise
    why = _reexec_under_pin(raw)
    # No import from the project tree. An earlier fallback put this file's repository root
    # (parents[2]) on sys.path, so in a project whose python3 lacks agentteams, an agent that
    # planted an `agentteams/` package there (or broke the pin to reach the fallback) chose the
    # gate's verdict, and --verify-integrity could not see it (1.0 must-fix, @security 2026-10-16).
    # agentteams' own checkout gets its interpreter from the pin like any other project.
    message = (
        f"the constitutional gate found no Python interpreter that can import agentteams ({why}), so "
        "this write's content was NOT checked. Fix: run `agentteams --check-wiring` in this project, or "
        "re-render the team from an environment where agentteams is installed so "
        f"{Path(__file__).resolve().parent / _PIN_NAME} names that interpreter."
    )
    print(f"agentteams constitutional gate: {message}", file=sys.stderr)
    if _fail_closed_for("Write"):  # only content-bearing writes reach here
        _decide("deny", message, "no-interpreter", "none", policy_class="no-interpreter")
    _policy_ask(message, "no-interpreter", "none", ["no-interpreter"])
    raise SystemExit(2)  # unreachable: _decide raises the verdict


def main(payload: object, raw: bytes = b"") -> str:
    """Evaluate one tool-call payload.

    Args:
        payload: The parsed PreToolUse JSON payload.
        raw: The payload's original bytes, forwarded unchanged if the gate re-runs under the pin.

    Returns:
        What was checked when no decision was reached (``bash-triggers``, ``scan`` or ``none``).

    Raises:
        _Verdict: When the gate reaches a decision.
    """
    if not isinstance(payload, dict):
        return "none"

    tool_name = payload.get("tool_name", "")
    policy, policy_failure = _active_policy()
    if policy_failure and tool_name not in READ_ONLY_TOOLS:
        _decide("deny", f"the project gate policy cannot be verified: {policy_failure}. Every tool that "
                        "is not read-only is denied until the operator restores the recorded policy or "
                        "re-renders the team (`agentteams --update`) to record the intended one.",
                "policy-unverified", "policy")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        if policy is not None and tool_name in _WRITE_TOOLS | {"Bash"}:
            _decide("deny", "malformed tool_input under a project gate policy", "policy-unverified", "policy")
        return "none"

    if tool_name == "Bash":
        # A backslash-newline is a line continuation to the shell; join it so no pattern is split by one.
        sent = str(tool_input.get("command", ""))
        command = re.sub(r"\\\r?\n", " ", sent)
        plain = bool(_PLAIN_COMMAND.fullmatch(sent))  # judged on the text as sent, not the joined one
        if policy is not None and re.search(_POLICY_FILES_RE, command, re.I) and re.search(_WRITE_VERBS_RE, command):
            _decide("deny", "this command names the project gate policy, the gate or its interpreter pin together "
                            "with a write; a recorded policy protects them. Changing them is an operator decision.",
                    "policy-protected", "policy")
        if policy is not None and policy.deny:
            found = _bash_matches(command, extra=policy.deny & POLICY_ONLY_CLASSES, plain=plain)
        else:
            found = _bash_matches(command, first_only=True, plain=plain)
        if found:
            ask_found = [f for f in found if f[0] not in POLICY_ONLY_CLASSES]
            why = (ask_found or found)[0][1]
            _policy_ask(
                f"Mandatory Review Trigger: {why}. C-5 requires a recorded clearance BEFORE "
                f"execution, not after. Approve only if this is the operation you intended.",
                "bash-trigger", "bash-triggers", [c for c, _ in found],
            )
        return "bash-triggers"

    if tool_name in _WRITE_TOOLS:
        content, target = _written_content(tool_name, tool_input)
        if policy is not None and _protected_by_policy(str(target)):
            _decide("deny", f"this write targets the project gate policy ({GATE_POLICY_REL}), the gate "
                            "itself or its interpreter pin, which a recorded policy protects. Changing the "
                            "policy is an operator decision, made outside the agent session.",
                    "policy-protected", "policy")
        # Writing a git config file can add or repoint a remote with no `git remote` command for the
        # Bash gate to see; a later plain `git push` then sends to it (Rule S-9 criterion 6). Asked
        # only AFTER the content scan, so a credential in it still gets the deterministic deny.
        git_config = bool(_GIT_CONFIG_PATH.search(str(target)))
        if not content:
            if git_config:
                _ask_git_config("git-config")
            return "none"

        # Verify the scanner before trusting its verdict. Without this the hook faithfully asks
        # a possibly-tampered module whether the write is safe, which is the E4 failure wearing
        # a hook. `ask` rather than `deny`: a stale manifest after a legitimate edit to scan.py
        # is the common case and must not brick the session — and `allow` would be the failure
        # this exists to catch.
        #
        # This does NOT escape E4. An attacker who can edit scan.py can edit the manifest and
        # this file. It raises the cost from one edit to three and makes each visible in git.
        # Without agentteams these imports crash, and a crash is a silent allow (any exit other
        # than 0/2 is a non-blocking error), so _import_integrity re-runs under the pinned
        # interpreter or fails visibly (the checkout-root fallback was removed; see _import_integrity).
        integrity = _import_integrity(raw)
        integrity_findings = _verify_scanner_roots(integrity)
        tampered = [f for f in integrity_findings
                    if f.rel_path.endswith(_SCANNER_MODULES) or f.reason == "manifest-unreadable"]
        # PR-D (row 31): a MISSING manifest where one is expected (this repo ships it, or the
        # scanner runs from inside the project) leaves the scanner unverifiable. Under the
        # confined fail-closed policy that is `ask` (not `deny`: a deleted manifest is also what
        # a botched regen looks like); the cooperative hook keeps its historical behaviour.
        if _FAIL_CLOSED_ON_ERROR:
            tampered += [f for f in integrity_findings if f.reason == "manifest-missing"]
        if tampered:
            _policy_ask(
                "the content scanner does not match the integrity manifest ("
                + "; ".join(f.describe() for f in tampered)
                + "). Its verdict on this write cannot be trusted. Regenerate the manifest if "
                "you changed the scanner deliberately, or investigate.",
                "scanner-unverified", "none", ["scanner-unverified"],
            )

        from agentteams.scan import scan_content, verdict_for_findings
        findings = scan_content(content, filename=target or "<hook>")
        high = [f for f in findings if f.severity == "high"]
        if high:
            detail = "; ".join(f"L{f.line} [{f.category}] {f.message}" for f in high[:3])
            _decide(
                "deny",
                f"agentteams.scan returned HALT ({verdict_for_findings(findings)}) for this "
                f"write: {detail}. Rule S-1/S-5/S-8 apply to any committed file. Remove the "
                f"flagged content rather than re-issuing the write.",
                "scan-high", "scan",
                tuple(str(f.category) for f in high[:3]), tuple(int(f.line) for f in high[:3]),
            )
        if git_config:
            _ask_git_config("scan")
        return "scan"
    return "none"


#: Path endings of every module whose code runs when ``agentteams.scan`` is imported: any of them can change the
#: scanner's verdict, so a stale, missing or unmanifested one leaves it untrusted. The bare ``scan.py`` ending is
#: the original test, kept so that nothing that asked before stops asking. A test in
#: ``tests/test_constitutional_gate_hook.py`` loads the scanner and fails when it loads a module not listed here.
_SCANNER_MODULES = ("scan.py", "agentteams/_scan_public_hashes.py", "agentteams/scan_operational.py",
                    "agentteams/__init__.py")


def _verify_scanner_roots(integrity) -> list:
    """Integrity findings for every tree whose scanner this write could be trusting.

    The trees are the hook's project roots, the working directory and the tree ``agentteams`` is
    imported from (under an editable install, the code that actually runs), each verified once. A
    manifest that cannot be decoded or parsed (not UTF-8, invalid or too deeply nested JSON, an I/O
    error), or holds a non-string digest, becomes a ``manifest-unreadable``
    finding instead of an exception: an exception escaping the gate lets the write through in the
    cooperative profile. ``describe()`` runs here because an ill-typed digest raises only there.

    Args:
        integrity: The imported ``agentteams.integrity`` module.

    Returns:
        The findings of every root, in root order.
    """
    roots = (*_project_roots(), Path.cwd(), Path(integrity.__file__).parents[1])
    findings = []
    for root in dict.fromkeys(p.resolve() for p in roots):
        try:
            findings += [f for f in integrity.verify(root) if f.describe()]
        # RuntimeError includes RecursionError; ValueError includes UnicodeDecodeError.
        except (RuntimeError, AttributeError, TypeError, ValueError, OSError) as exc:
            manifest = str(root / integrity.MANIFEST_REL_PATH)
            findings.append(integrity.IntegrityFinding(manifest, "", type(exc).__name__, "manifest-unreadable"))
    return findings


def _ask_git_config(checked: str) -> None:
    """Route a write to a git config file to the operator (Rule S-9 criterion 6)."""
    _policy_ask("Mandatory Review Trigger: a write to a git config file can add or repoint a remote "
                "(Rule S-9 criterion 6). Approve only if this is the change you intended.",
                "git-config", checked, ["git-config-write"])


#: Bounds on what the decision log copies from the payload (ids are harness-generated, but bounded anyway).
_LOG_ID_MAX = 200
#: How far back from the end of the log to look for the previous line when chaining.
_LOG_TAIL_BYTES = 65536


def _log_target(raw: str) -> Path:
    """Validate the ``AGENTTEAMS_GATE_LOG`` path; raise ValueError when it must not be used."""
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("path is not absolute")
    parent = path.parent.resolve()
    if _inside(parent, [*_project_roots(), Path.cwd().resolve()]):
        raise ValueError("path is inside the project")
    for directory in (parent, *parent.parents):
        if (directory / ".git").exists():
            raise ValueError("path is inside a git work tree")
    return parent / path.name


def _input_hmac(tool_input: object) -> "str | None":
    """Keyed digest of the canonical ``tool_input``, or None when no key is configured."""
    key = os.environ.get("AGENTTEAMS_GATE_LOG_KEY", "")
    if not key:
        return None
    canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hmac.new(key.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def _bounded_id(value: object) -> "str | None":
    return value[:_LOG_ID_MAX] if isinstance(value, str) else None


def _append_chained(target: Path, record: dict) -> None:
    """Append one record as a single line, chained to the previous line under an exclusive lock."""
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(target), flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("log path is not a regular file")
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            size = os.lseek(fd, 0, os.SEEK_END)
            start = max(0, size - _LOG_TAIL_BYTES)
            os.lseek(fd, start, os.SEEK_SET)
            tail = os.read(fd, size - start).rstrip(b"\n")
            last = tail.rsplit(b"\n", 1)[-1] if tail else b""
            record["prev_sha"] = hashlib.sha256(last).hexdigest() if last else None
            record["chain"] = "ok"
        else:
            record["prev_sha"], record["chain"] = None, "unavailable"
        line = json.dumps(record, sort_keys=True, ensure_ascii=True, default=str) + "\n"
        os.write(fd, line.encode("ascii"))
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def _log_decision(payload: object, decision: str, reason_id: "str | None", checked: str,
                  categories: tuple[str, ...] = (), lines: tuple[int, ...] = (),
                  policy_class: "str | None" = None) -> None:
    """Append this invocation's record when ``AGENTTEAMS_GATE_LOG`` is set; never raises OSError/ValueError."""
    raw = os.environ.get("AGENTTEAMS_GATE_LOG", "")
    if not raw:
        return
    fields = payload if isinstance(payload, dict) else {}
    try:
        target = _log_target(raw)
        record = {
            "v": 1,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "session_id": _bounded_id(fields.get("session_id")),
            "tool_use_id": _bounded_id(fields.get("tool_use_id")),
            "tool_name": _bounded_id(fields.get("tool_name")),
            "hook_event": HOOK_EVENT,
            "decision": decision,
            "reason_id": reason_id,
            "checked": checked,
            "categories": list(categories),
            "lines": list(lines),
            "fail_closed": _FAIL_CLOSED_ON_ERROR,
            "policy_class": policy_class,
            "policy_sha256": _GATE_POLICY_SHA256 or None,
            "reexec": os.environ.get(_REEXEC_ENV) == "1",
            "gate_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "input_hmac": _input_hmac(fields.get("tool_input")),
        }
        _append_chained(target, record)
    except (OSError, ValueError, RuntimeError) as exc:  # RuntimeError: resolve() on a symlink loop, py<3.13
        sys.stderr.write(f"constitutional-gate: decision log not written ({type(exc).__name__}: {exc})\n")


#: CC-2: agentteams flips this to True at emit time for a confined/exclusive
#: privilege_profile (unless --allow-fallback-fail-open was passed at generation). When
#: True, an UNEXPECTED crash in the gate blocks the tool call instead of letting the harness
#: fail open (a crash = silent allow, which disables the gate exactly where it matters). The
#: entry-point handler below is a process-BOUNDARY reporting handler — it acts (emits a
#: deny) and reports; it is not a swallow (CH-24), and it is the only broad catch here.
_FAIL_CLOSED_ON_ERROR = False

#: #456: agentteams writes the SHA-256 of the project's validated `.agentteams/gate-policy.json` here at
#: render. Empty: no policy is recorded, and a policy file beside an empty digest is ignored.
_GATE_POLICY_SHA256 = ""


def _entrypoint() -> int:
    """Run the gate, applying the fail-open/fail-closed policy on an unexpected crash.

    Default (``_FAIL_CLOSED_ON_ERROR`` False): an unexpected error propagates and the
    harness treats the non-zero exit as an allow — the historical fail-open behavior a
    PreToolUse hook is designed around, so a buggy gate never bricks a session.

    Confined/exclusive (``_FAIL_CLOSED_ON_ERROR`` True): an unexpected error instead emits a
    ``deny`` decision, so a gate crash cannot become a silent allow in a workspace that
    explicitly opted into a boundary.

    Every path records exactly one decision-log line per process, after stdout is written (see the
    module docstring; the log is opt-in and never changes the decision). A re-run under the pinned
    interpreter logs from the child (``reexec: true``) and the parent writes nothing, except when the
    child crashes under fail-open: the child's ``crash-open`` record (never emitted) is then followed
    by the parent's own record of the decision it did emit.

    Returns:
        0 when no decision was reached. A decision (and a fail-closed crash) is written to stdout
        and ends the process with ``SystemExit(0)``.
    """
    payload: object = None
    try:
        # Bytes, so a re-run under the pinned interpreter forwards the payload exactly.
        stream = getattr(sys.stdin, "buffer", None)
        raw = stream.read() if stream is not None else sys.stdin.read().encode("utf-8")
        payload = json.loads(raw)
        checked = main(payload, raw)
    except _Verdict as verdict:
        _emit(verdict.decision, verdict.reason)
        _log_decision(payload, verdict.decision, verdict.reason_id, verdict.checked,
                      verdict.categories, verdict.lines, verdict.policy_class)
        raise SystemExit(0)
    except Exception as exc:  # process-boundary handler: acts (deny) + reports, never swallows
        tool = payload.get("tool_name") if isinstance(payload, dict) else None
        if not _fail_closed_for(tool):
            _log_decision(payload, "crash-open", "crash", "none")
            raise
        _emit(
            "deny",
            f"the constitutional gate crashed ({type(exc).__name__}: {exc}); failing closed "
            + ("because the project gate policy sets fail_closed_tools — a gate "
               if not _FAIL_CLOSED_ON_ERROR else
               "because this workspace uses a confined/exclusive privilege_profile — a gate ")
            + "crash must not become a silent allow. Fix the gate, or regenerate with "
            "--allow-fallback-fail-open to restore the harness fail-open default.",
        )
        _log_decision(payload, "crash-deny", "crash", "none")
        raise SystemExit(0)  # exit 0 + the deny JSON is the structured-decision contract
    _log_decision(payload, "pass", None, checked)
    return 0


if __name__ == "__main__":
    raise SystemExit(_entrypoint())
