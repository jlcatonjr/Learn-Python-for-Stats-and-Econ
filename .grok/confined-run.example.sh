#!/usr/bin/env bash
# agentteams-managed: .grok/confined-run.example.sh - EXAMPLE: run Grok Build confined (Linux + macOS).
# INERT / operator-run: agentteams never runs this or edits your Grok config.
#   .grok/confined-run.example.sh [grok args]            # launcher mode (default): the real boundary
#   GROK_CONFINE_MODE=profile .grok/confined-run.example.sh [grok args]   # Grok's own sandbox only
#
# LAUNCHER MODE runs Grok INSIDE sandbox/confine-run.sh, which is the boundary: writes reach only the
# project's write roots and GROK_HOME; .grok and .claude (whole), the agentteams control plane,
# .agentteams and the prompt roots are read-only; credential dirs (~/.config/agentteams/keys included)
# are masked. Grok's own sandbox is OFF there (--sandbox off): it cannot nest inside bwrap/Seatbelt.
# PROFILE MODE runs `grok --sandbox agentteams` with no launcher: only secret-shaped workspace files are
# denied (.grok/sandbox.toml explains what it cannot protect).
#
# GROK_HOME: Grok writes sessions there, so it is writable for every agent command. Default
# $HOME/.config/agentteams/grok-home/<project>-<hash>; override with AGENTTEAMS_GROK_HOME. Its user-level
# config (config.toml, sandbox.toml, requirements.toml, trusted_folders.toml, agents/ rules/ skills/
# hooks/ plugins/) is created empty if absent and made read-only, so a confined agent cannot plant
# config, hooks or folder trust. Grant trust once OUTSIDE the launcher:  GROK_HOME=<dir> grok --trust
# (or pass --trust per run: inside, it applies to that session only). Auth: XAI_API_KEY from your
# environment is passed through; every agent command can read it.
# Your ~/.claude config is kept out (GROK_CLAUDE_*_ENABLED=false).
# EGRESS: host by default (Grok must reach its API); GROK_CONFINE_EGRESS=proxy + --proxy for a pinned
# loopback proxy (see the agentteams sandboxing guide). Run as the workspace user, not root.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"; ROOT="$(cd "$HERE/.." && pwd -P)"
command -v grok >/dev/null 2>&1 || { echo "grok not found on PATH" >&2; exit 1; }
export GROK_CLAUDE_HOOKS_ENABLED=false GROK_CLAUDE_SKILLS_ENABLED=false GROK_CLAUDE_MCPS_ENABLED=false
export GROK_CLAUDE_RULES_ENABLED=false GROK_CLAUDE_AGENTS_ENABLED=false
if [ "${GROK_CONFINE_MODE:-launcher}" = "profile" ]; then
  # A user profile with the same name overrides the project one (18-sandbox:95); a requirements.toml
  # pin overrides the selection. Refuse both rather than run under a profile we did not write.
  python3 -I - "${GROK_HOME:-$HOME/.grok}" <<'PY' || exit 2
import sys, tomllib
from pathlib import Path
home = Path(sys.argv[1])
def load(p):
    try:
        return tomllib.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError) as exc:
        sys.exit(f"REFUSING: cannot read {p}: {exc}")
if "agentteams" in (load(home / "sandbox.toml").get("profiles") or {}):
    sys.exit(f"REFUSING: {home}/sandbox.toml defines [profiles.agentteams], which would override the project profile")
for req in (home / "requirements.toml", Path("/etc/grok/requirements.toml")):
    if "sandbox" in load(req):
        sys.exit(f"REFUSING: {req} pins [sandbox] settings that override the selected profile")
PY
  exec grok --sandbox agentteams "$@"
fi
LAUNCHER="$ROOT/sandbox/confine-run.sh"
[ -x "$LAUNCHER" ] || { echo "neutral launcher missing at $LAUNCHER (is confinement emitted for this team?)" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || echo "WARNING: running as root; run as the workspace user." >&2
refuse(){ echo "REFUSING GROK_HOME=$1: $2" >&2; exit 2; }
check_home(){   # path home cfg root -> refuse unless an allowed GROK_HOME placement
  case "$1" in /*) ;; *) refuse "$1" "it must be an absolute path" ;; esac
  case "$1" in /|*//*) refuse "$1" "it must not be / or contain //" ;; esac
  case "/$1/" in */../*|*/./*) refuse "$1" "it must not contain . or .. segments" ;; esac
  case "$1/" in
    "$3/grok-home/"?*) ;;
    "$3"/*) refuse "$1" "inside ~/.config/agentteams it must be under grok-home/ (the keys and operator files stay out of reach)" ;;
  esac
  case "$2/" in "$1"/*) refuse "$1" "it is \$HOME or one of its parents" ;; esac
  case "$4/" in "$1"/*) refuse "$1" "it is this project or one of its parents" ;; esac
  case "$1/" in "$4"/*) refuse "$1" "it is inside this project; keep it outside the repo" ;; esac
}
HASH="$(printf %s "$ROOT" | { sha256sum 2>/dev/null || shasum -a 256; } | cut -c1-12)"
GROK_HOME="${AGENTTEAMS_GROK_HOME:-$HOME/.config/agentteams/grok-home/$(basename "$ROOT")-$HASH}"
check_home "${GROK_HOME%/}" "$HOME" "$HOME/.config/agentteams" "$ROOT"   # BEFORE anything is created
mkdir -p "$GROK_HOME"; GROK_HOME="$(cd "$GROK_HOME" && pwd -P)"
HOME_P="$(cd "$HOME" && pwd -P)"; CFG_P="$HOME_P/.config/agentteams"
[ -d "$CFG_P" ] && CFG_P="$(cd "$CFG_P" && pwd -P)"
check_home "$GROK_HOME" "$HOME_P" "$CFG_P" "$ROOT"   # again with symlinks resolved
# User-level config Grok trusts on its next run: create empty if absent, then protect.
for d in agents rules skills hooks plugins personas; do mkdir -p "$GROK_HOME/$d"; done
for f in config.toml sandbox.toml requirements.toml managed_config.toml trusted_folders.toml; do
  [ -e "$GROK_HOME/$f" ] || : > "$GROK_HOME/$f"; done
SCRATCH="${GROK_CONFINE_SCRATCH:-$(mktemp -d "${TMPDIR:-/tmp}/grok-confined.XXXXXX")}"
PROTECT=()
for p in .agentteams .agentteams-status; do [ -e "$ROOT/$p" ] && PROTECT+=( --protect "$ROOT/$p" ); done
for f in config.toml sandbox.toml requirements.toml managed_config.toml trusted_folders.toml agents rules skills hooks plugins personas; do
  PROTECT+=( --protect "$GROK_HOME/$f" ); done
EGRESS="${GROK_CONFINE_EGRESS:-host}"
# Self-probe: inside the launcher, .grok must be unwritable and the key dir unreadable, or Grok never starts.
PK=0; [ -n "$(ls -A "$HOME/.config/agentteams/keys" 2>/dev/null)" ] && PK=1
SELF_PROBE='set -u
if [ -d "$AGENTTEAMS_ROOT/.grok" ] && ( : >> "$AGENTTEAMS_ROOT/.grok/.agentteams-probe" ) 2>/dev/null; then
  rm -f "$AGENTTEAMS_ROOT/.grok/.agentteams-probe"; echo "confined-run: .grok is writable inside the sandbox; refusing to start Grok" >&2; exit 3; fi
if [ "$AGENTTEAMS_PROBE_KEYS" = 1 ] && [ -n "$(ls -A "$HOME/.config/agentteams/keys" 2>/dev/null)" ]; then
  echo "confined-run: the operator key directory is readable inside the sandbox; refusing to start Grok" >&2; exit 3; fi
exec grok "$@"'
exec "$LAUNCHER" --scratch "$SCRATCH" --writable "$REPO_ROOT" --writable "$GROK_HOME" \
  ${PROTECT[@]+"${PROTECT[@]}"} --protect-prompt-roots --egress "$EGRESS" \
  --setenv GROK_HOME="$GROK_HOME" --setenv AGENTTEAMS_ROOT="$ROOT" --setenv AGENTTEAMS_PROBE_KEYS="$PK" \
  --setenv GROK_CLAUDE_HOOKS_ENABLED=false --setenv GROK_CLAUDE_SKILLS_ENABLED=false \
  --setenv GROK_CLAUDE_MCPS_ENABLED=false --setenv GROK_CLAUDE_RULES_ENABLED=false \
  --setenv GROK_CLAUDE_AGENTS_ENABLED=false --setenv GROK_DISABLE_AUTOUPDATER=1 \
  --env-allow PATH --env-allow HOME --env-allow XAI_API_KEY \
  -- bash -c "$SELF_PROBE" grok-confined --sandbox off "$@"
