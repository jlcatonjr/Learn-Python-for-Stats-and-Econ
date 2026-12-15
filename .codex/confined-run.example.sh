#!/usr/bin/env bash
# .codex/confined-run.example.sh - EXAMPLE: run Codex inside agentteams' launcher (Linux + macOS).
# INERT / operator-run: agentteams never runs this or edits your Codex config. Adapt and run it:
#   .codex/confined-run.example.sh                 # interactive Codex
#   .codex/confined-run.example.sh exec "..."      # any codex arguments pass through
#
# WHY CODEX'S OWN SANDBOX IS OFF: Codex's sandbox cannot nest inside sandbox/confine-run.sh (its
# sandbox setup fails inside bwrap/Seatbelt). So Codex runs with --sandbox danger-full-access
# INSIDE the launcher, and the launcher is the boundary: writes reach only the project's write roots
# and CODEX_HOME, the agentteams control plane, .agentteams and prompt roots are read-only, and
# credential dirs (including ~/.config/agentteams/keys) are masked. Run Codex this way or not at
# all: outside the launcher, danger-full-access confines nothing.
#
# HONEST LABEL: per-role limits are INSTRUCTION-LEVEL on Codex. Codex ignores a custom agent's
# sandbox_mode (spawned agents inherit the session's sandbox), and every agent command shares the
# same write access. A checking command's generated outputs are writable for every agent.
# agentteams cannot verify that Codex is actually launched through this script.
#
# CODEX_HOME: Codex must write its home (sessions, logs, auth), so it is writable for every agent
# command. Default: $HOME/.config/agentteams/codex-home/<project>-<hash>; override with
# AGENTTEAMS_CODEX_HOME. It must be strictly under ~/.config/agentteams/codex-home/ or outside
# ~/.config/agentteams entirely, and never $HOME, an ancestor of it, inside this project, or an
# ancestor of it. Authenticate it once, OUTSIDE the launcher:  CODEX_HOME=<that dir> codex login
# Before launch, config.toml, hooks.json, AGENTS.md and AGENTS.override.md (and the rules/ prompts/
# skills/ plugins/ dirs) are created empty if absent and then made read-only, so a confined agent
# cannot plant config, hooks, instructions or plugin code that Codex would honour on its next run,
# inside or outside the launcher.
# Its auth is readable by every agent command.
#
# EGRESS: host by default, because Codex must reach its API. Host egress lets a confined process
# reach any host, so whatever it can read (the Codex auth included) could leave the box. For a
# pinned loopback proxy instead, set CODEX_CONFINE_EGRESS=proxy and add --proxy ADDR:PORT to the
# exec line below (confine-run.sh --egress proxy; see the agentteams sandboxing guide).
#
# RUN AS THE WORKSPACE-OWNING USER, not root (on Linux, bwrap --unshare-user as root loses DAC
# over your files).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"; ROOT="$(cd "$HERE/.." && pwd -P)"; REPO_ROOT="$ROOT"
LAUNCHER="$ROOT/sandbox/confine-run.sh"
[ -x "$LAUNCHER" ] || { echo "neutral launcher missing at $LAUNCHER (is confinement emitted for this team?)" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || echo "WARNING: running as root; run as the workspace user." >&2
command -v codex >/dev/null 2>&1 || { echo "codex not found on PATH" >&2; exit 1; }
refuse(){ echo "REFUSING CODEX_HOME=$1: $2" >&2; exit 2; }
check_home(){   # path home cfg root -> refuse unless an allowed CODEX_HOME placement
  case "$1" in /*) ;; *) refuse "$1" "it must be an absolute path" ;; esac
  case "$1" in /|*//*) refuse "$1" "it must not be / or contain //" ;; esac
  case "/$1/" in */../*|*/./*) refuse "$1" "it must not contain . or .. segments" ;; esac
  case "$1/" in
    "$3/codex-home/"?*) ;;
    "$3"/*) refuse "$1" "inside ~/.config/agentteams it must be under codex-home/ (the keys and operator files stay out of reach)" ;;
  esac
  case "$2/" in "$1"/*) refuse "$1" "it is \$HOME or one of its parents" ;; esac
  case "$4/" in "$1"/*) refuse "$1" "it is this project or one of its parents" ;; esac
  case "$1/" in "$4"/*) refuse "$1" "it is inside this project; keep it outside the repo" ;; esac
}
HASH="$(printf %s "$ROOT" | { sha256sum 2>/dev/null || shasum -a 256; } | cut -c1-12)"
CODEX_HOME="${AGENTTEAMS_CODEX_HOME:-$HOME/.config/agentteams/codex-home/$(basename "$ROOT")-$HASH}"
check_home "${CODEX_HOME%/}" "$HOME" "$HOME/.config/agentteams" "$ROOT"   # BEFORE anything is created
mkdir -p "$CODEX_HOME"; CODEX_HOME="$(cd "$CODEX_HOME" && pwd -P)"
HOME_P="$(cd "$HOME" && pwd -P)"; CFG_P="$HOME_P/.config/agentteams"
[ -d "$CFG_P" ] && CFG_P="$(cd "$CFG_P" && pwd -P)"
check_home "$CODEX_HOME" "$HOME_P" "$CFG_P" "$ROOT"   # again with symlinks resolved
# Config Codex trusts on its next run: create empty if absent, then protect, so it cannot be planted.
for d in rules prompts skills plugins; do mkdir -p "$CODEX_HOME/$d"; done
[ -e "$CODEX_HOME/config.toml" ] || : > "$CODEX_HOME/config.toml"
for f in AGENTS.md AGENTS.override.md; do [ -e "$CODEX_HOME/$f" ] || : > "$CODEX_HOME/$f"; done
[ -e "$CODEX_HOME/hooks.json" ] || printf '{}\n' > "$CODEX_HOME/hooks.json"
if awk -v gate=0 'gate && $0 == "[mcp_servers.agentteams_readfs]" { next }
    /^[[:space:]]*(approval_policy|sandbox_mode|notify)[[:space:]]*=/ || /^[[:space:]]*\[(mcp_servers|sandbox_workspace_write|hooks|plugins)/ || /^[[:space:]]*plugins\./ { f = 1 }
    END { exit !f }' "$CODEX_HOME/config.toml"; then
  echo "WARNING: $CODEX_HOME/config.toml sets security-relevant keys; review it (it is read-only in the sandbox, but Codex honours it)." >&2
fi
SCRATCH="${CODEX_CONFINE_SCRATCH:-$(mktemp -d "${TMPDIR:-/tmp}/codex-confined.XXXXXX")}"
PROTECT=()
if [ -e "$ROOT/.agentteams" ]; then PROTECT+=( --protect "$ROOT/.agentteams" ); fi
if [ -e "$ROOT/.agentteams-status" ]; then PROTECT+=( --protect "$ROOT/.agentteams-status" ); fi
for f in config.toml hooks.json AGENTS.md AGENTS.override.md rules prompts skills plugins; do
  PROTECT+=( --protect "$CODEX_HOME/$f" ); done
EGRESS="${CODEX_CONFINE_EGRESS:-host}"
# Self-probe facts are read OUTSIDE the launcher (inside, a denied path can look absent).
PK=0; [ -n "$(ls -A "$HOME/.config/agentteams/keys" 2>/dev/null)" ] && PK=1
PA=0; [ -e "$ROOT/.agentteams" ] && PA=1
PC=0; [ -d "$ROOT/.codex" ] && PC=1
PEM=""; for p in "$HOME"/.config/agentteams/*.pem; do [ -f "$p" ] && { PEM="$p"; break; }; done
SELF_PROBE='set -u
fail(){ echo "SELF-PROBE FAILED: $1. This launch is NOT confined as expected; refusing to start Codex." >&2; exit 3; }
unwritable(){ if ( : >> "$1" ) 2>/dev/null; then fail "$1 is writable"; fi; }
if [ "$AGENTTEAMS_PROBE_KEYS" = 1 ] && [ -n "$(ls -A "$HOME/.config/agentteams/keys" 2>/dev/null)" ]; then
  fail "the signing-key dir is readable"; fi
if [ -n "$AGENTTEAMS_PROBE_PEM" ] && head -c 1 "$AGENTTEAMS_PROBE_PEM" >/dev/null 2>&1; then
  fail "a legacy signing-key file is readable"; fi
if [ "$AGENTTEAMS_PROBE_AT" = 1 ]; then
  d="$AGENTTEAMS_ROOT/.agentteams/.self-probe.$$"
  if mkdir "$d" 2>/dev/null; then rmdir "$d"; fail "$AGENTTEAMS_ROOT/.agentteams is writable"; fi; fi
if [ "$AGENTTEAMS_PROBE_CODEX" = 1 ]; then
  d="$AGENTTEAMS_ROOT/.codex/.self-probe.$$"
  if mkdir "$d" 2>/dev/null; then rmdir "$d"; fail "$AGENTTEAMS_ROOT/.codex is writable"; fi; fi
unwritable "$CODEX_HOME/config.toml"; unwritable "$CODEX_HOME/hooks.json"
if [ "$AGENTTEAMS_PROBE_GATE" = 1 ]; then
  unwritable "$AGENTTEAMS_ROOT/.codex/hooks.json"; unwritable "$AGENTTEAMS_ROOT/.agentteams/bin/codex-role-gate.py"; fi
exec "$AGENTTEAMS_CODEX_BIN" "$@"'
exec "$LAUNCHER" --scratch "$SCRATCH" --writable "$REPO_ROOT" --writable "$CODEX_HOME" \
  ${PROTECT[@]+"${PROTECT[@]}"} --protect-prompt-roots --egress "$EGRESS" \
  --setenv CODEX_HOME="$CODEX_HOME" --setenv AGENTTEAMS_ROOT="$ROOT" --setenv AGENTTEAMS_CODEX_CONFINED=1 \
  --setenv AGENTTEAMS_PROBE_KEYS="$PK" --setenv AGENTTEAMS_PROBE_AT="$PA" --setenv AGENTTEAMS_PROBE_GATE=0 \
  --setenv AGENTTEAMS_PROBE_PEM="$PEM" --setenv AGENTTEAMS_PROBE_CODEX="$PC" --setenv AGENTTEAMS_CODEX_BIN=codex --env-allow PATH --env-allow HOME \
  -- bash -c "$SELF_PROBE" codex-confined --sandbox danger-full-access "$@"
