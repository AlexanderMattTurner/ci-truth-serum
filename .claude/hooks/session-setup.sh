#!/bin/bash
# Session setup script for Claude Code
# Installs dependencies and configures environment for git hooks

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"

#######################################
# Helpers
#######################################

SETUP_WARNINGS=0
warn() {
  echo "WARNING: $1" >&2
  SETUP_WARNINGS=$((SETUP_WARNINGS + 1))
}
is_root() { [[ "$(id -u)" = "0" ]]; }

# Append `export NAME=VALUE` to CLAUDE_ENV_FILE, with VALUE shell-quoted by bash's @Q.
# A value put raw into a double-quoted string is not escaped. A `"` or `$` in it becomes
# code in whatever later sources this file.
emit_export() {
  local name="$1" value="$2"
  [[ -n "${CLAUDE_ENV_FILE:-}" ]] || return 0
  echo "export $name=${value@Q}" >>"$CLAUDE_ENV_FILE"
}

# Append `export PATH=<quoted dir>:$PATH`, like emit_export. $PATH stays unexpanded, so it
# resolves against the PATH that is active when the file is sourced.
emit_path_prepend() {
  local dir="$1"
  [[ -n "${CLAUDE_ENV_FILE:-}" ]] || return 0
  echo "export PATH=${dir@Q}:\$PATH" >>"$CLAUDE_ENV_FILE"
}

# Install a command via uv if missing
uv_install_if_missing() {
  local cmd="$1" pkg="${2:-$1}"
  if ! command -v "$cmd" &>/dev/null; then
    uv tool install --quiet "$pkg" || warn "Failed to install $pkg"
  fi
}

# Install a command via webi if missing
# $1 = command name, $2 = optional webi package specifier (e.g. tool@version)
# Hardened: HTTPS-only, shebang validation, version pinning via $2
webi_install_if_missing() {
  local cmd="$1" pkg="${2:-$1}"
  if ! command -v "$cmd" &>/dev/null; then
    local installer
    installer=$(mktemp "${TMPDIR:-/tmp}/webi-${cmd}-XXXXXX.sh")
    # webi.sh generates each bootstrap per request, so it has no stable digest. The hardening
    # is HTTPS-only (--proto =https), the shebang check below, and a version-pinned $pkg.
    # pin-exempt: webi.sh bootstrap is generated per-request, no stable digest
    if curl --proto '=https' -fsSL --retry 3 --retry-all-errors --retry-delay 2 "https://webi.sh/$pkg" -o "$installer" 2>/dev/null; then
      first_line="$(head -n 1 "$installer")"
      if grep -q '^#!' <<<"$first_line"; then
        sh "$installer" >/dev/null 2>&1 || warn "Failed to install $cmd"
      else
        warn "Installer for $cmd is not a shell script (missing shebang) — skipping"
      fi
    else
      warn "Failed to download installer for $cmd"
    fi
    rm -f "$installer"
  fi
}

#######################################
# Hook syntax validation
#######################################

# A hook script with a syntax error (e.g. unresolved merge conflict markers)
# exits non-zero before any logic runs, which Claude Code treats as a block.
# Surface broken hooks at session start so they can be fixed before the first
# tool call dies with no explanation.
_check_hook_syntax() {
  local dir file out
  for dir in "$PROJECT_DIR/.claude/hooks" "$PROJECT_DIR/.hooks"; do
    [[ -d "$dir" ]] || continue
    while IFS= read -r -d '' file; do
      # Filter — only extensions this function knows how to syntax-check are
      # handled; any other file is correctly skipped.
      # case-default-ok: no-match is the intended no-op, not a missed case.
      case "$file" in
      *.sh | *.bash)
        if ! out=$(bash -n "$file" 2>&1); then
          warn "hook has bash syntax error: ${file#"$PROJECT_DIR/"}"
          [[ -n "$out" ]] && echo "$out" >&2
        fi
        ;;
      *.py)
        if command -v python3 &>/dev/null && ! out=$(python3 -m py_compile "$file" 2>&1); then
          warn "hook has python syntax error: ${file#"$PROJECT_DIR/"}"
          [[ -n "$out" ]] && echo "$out" >&2
        fi
        ;;
      esac
    done < <(find "$dir" -maxdepth 1 -type f -print0)
  done
}

_check_hook_syntax

#######################################
# PATH setup
#######################################

export PATH="$HOME/.local/bin:$PATH"
emit_path_prepend "$HOME/.local/bin"

#######################################
# Tool installation (optional - warn on failure)
#######################################

# Install tools quietly — only warn on failure (versions pinned for supply-chain safety)
webi_install_if_missing shfmt shfmt@3
webi_install_if_missing gh gh@2
webi_install_if_missing jq jq@1.7
if ! command -v shellcheck &>/dev/null && is_root; then
  # pin-exempt: an apt version pin names a distro-specific build (2.5.0-1build1).
  # The archive drops that build at the next point release, and the install then fails.
  # The three webi installs above pin, because their upstream keeps every version.
  { apt-get update -qq && apt-get install -y -qq shellcheck; } || warn "Failed to install shellcheck"
fi

# Python projects: the git hooks call ruff, which is not a project dependency. Skip for
# non-Python repos. VERSION PINS: keep in sync with .pre-commit-config.yaml (ruff-pre-commit
# rev: and zizmor additional_dependencies:). tests/test_version_sync.py enforces this.
if { [[ -f "$PROJECT_DIR/pyproject.toml" ]] || [[ -f "$PROJECT_DIR/uv.lock" ]]; } && command -v uv &>/dev/null; then
  uv_install_if_missing ruff "ruff==0.14.5"
  uv_install_if_missing zizmor "zizmor==1.25.2"
fi

#######################################
# Git setup
#######################################

cd "$PROJECT_DIR" || exit 1
git config core.hooksPath .hooks

# Pre-fetch the base branch so diffs against $CLAUDE_CODE_BASE_REF work
# immediately (e.g. when creating PRs). Failure is non-fatal.
if [[ -n "${CLAUDE_CODE_BASE_REF:-}" ]]; then
  timeout --kill-after=15 60 git fetch origin "$CLAUDE_CODE_BASE_REF" --quiet 2>/dev/null ||
    warn "Failed to fetch base branch $CLAUDE_CODE_BASE_REF"
fi

#######################################
# Syntax-aware merges (mergiraf)
#######################################

# .gitattributes marks file types `merge=mergiraf`. Each attribute is INERT until this
# checkout has the binary on PATH and merge.mergiraf.driver in its git config. Git then
# falls back to the line merge with no message. install-mergiraf.sh owns the download,
# the digest, the contract probe and the `git config` pair. This function calls it.
install_mergiraf() {
  local installer="$PROJECT_DIR/.github/scripts/install-mergiraf.sh"
  [[ -f "$installer" ]] || return 0

  # The installer downloads a linux_amd64 asset, which cannot run on another host.
  if [[ "$(uname -s) $(uname -m)" != "Linux x86_64" ]]; then
    echo "mergiraf: no pinned asset for $(uname -s)/$(uname -m) — this checkout keeps git's line merge" >&2
    return 0
  fi

  local bindir="$HOME/.local/bin"
  mkdir -p "$bindir" # bare-mkdir-ok: the post-condition is checked on the next line
  [[ -d "$bindir" ]] || {
    warn "mergiraf: $bindir is not a directory — merges use git's line merge"
    return 0
  }

  # A warn, not an exit: a session with no mergiraf must still start. The timeout bounds
  # the whole install, because --connect-timeout does not cap a stalled transfer.
  local rc=0
  (cd "$PROJECT_DIR" && timeout --kill-after=10 300 bash "$installer" "$bindir") >/dev/null || rc=$?
  # --local, because install-mergiraf.sh writes only that scope. A global driver would
  # answer here and silence both warns.
  local bound
  bound="$(git -C "$PROJECT_DIR" config --local --get merge.mergiraf.driver)" || bound=""

  if [[ "$rc" -eq 0 ]]; then
    # Check the post-condition. install-mergiraf.sh exits 0 when git refuses the checkout
    # (dubious ownership), and the attributes then stay inert.
    [[ -n "$bound" ]] ||
      warn "mergiraf installed but merge.mergiraf.driver is unset — merges use git's line merge"
  elif [[ -n "$bound" ]]; then
    # A refusal aborts BEFORE the binary is replaced. So an earlier run's driver still
    # merges, through a version that this run did not verify.
    warn "Failed to install mergiraf — merges keep using the already-bound driver, not git's line merge"
  else
    warn "Failed to install mergiraf — merges in this checkout use git's line merge"
  fi
}

install_mergiraf

#######################################
# GitHub CLI auth
#######################################

if ! command -v gh &>/dev/null; then
  warn "gh CLI not found"
elif [[ -z "${GH_TOKEN:-}" ]]; then
  warn "GH_TOKEN is not set — GitHub CLI requires authentication"
fi

#######################################
# GitHub repo detection for proxy environments
#######################################

# In Claude Code web sessions, git remotes use a local proxy URL like:
#   http://local_proxy@127.0.0.1:18393/git/owner/repo
# The gh CLI cannot find the GitHub repo from it. So extract owner/repo, and export GH_REPO.

if [[ -z "${GH_REPO:-}" ]]; then
  remote_url=$(git -C "$PROJECT_DIR" remote get-url origin 2>/dev/null)
  # Anchor to the real local-proxy host authority — the same predicate the
  # web-session permission grant below uses. A bare /git/owner/repo suffix on a
  # hostile origin (e.g. https://attacker.example/git/evil/repo) must not be
  # allowed to redirect every subsequent gh command at an attacker's repo.
  # BASH_REMATCH[1] is the optional port group; owner/repo is [2].
  if [[ "$remote_url" =~ ^https?://[^/@]*@127\.0\.0\.1(:[0-9]+)?/git/([^/]+/[^/]+)$ ]]; then
    GH_REPO="${BASH_REMATCH[2]}"
    GH_REPO="${GH_REPO%.git}"
    export GH_REPO
    emit_export GH_REPO "$GH_REPO"
  fi
fi

#######################################
# Web-session permissions
#######################################

# In web sessions (detected by proxy remote URL), grant Claude Code
# permission to modify its own .claude/ folder without prompting.
remote_url="${remote_url:-$(git -C "$PROJECT_DIR" remote get-url origin 2>/dev/null)}"
if [[ "$remote_url" =~ ^https?://[^/@]*@127\.0\.0\.1(:[0-9]+)?/git/ ]]; then
  local_settings="$PROJECT_DIR/.claude/settings.local.json"
  if [[ ! -f "$local_settings" ]]; then
    cat >"$local_settings" <<'SETTINGS'
{
  "permissions": {
    "allow": [
      "Edit(.claude/**)",
      "Write(.claude/**)",
      "Read(.claude/**)",
      "Bash(pnpm build)",
      "Bash(pnpm check:*)",
      "Bash(pnpm format)",
      "Bash(pnpm install)",
      "Bash(pnpm lint:*)",
      "Bash(pnpm test:*)",
      "Bash(pre-commit run:*)",
      "Bash(uv run pytest:*)"
    ]
  }
}
SETTINGS
  fi
fi

#######################################
# Project dependencies
#######################################

if [[ -f "$PROJECT_DIR/package.json" ]]; then
  # Always run install (git hooks are configured in package.json postinstall)
  if command -v pnpm &>/dev/null; then
    pnpm install --silent || warn "Failed to install Node dependencies"
  elif command -v npm &>/dev/null; then
    npm install --silent || warn "Failed to install Node dependencies"
  fi
fi

if [[ -f "$PROJECT_DIR/uv.lock" ]] && command -v uv &>/dev/null; then
  uv sync --quiet || warn "Failed to sync Python dependencies"
  # Add .venv/bin to PATH so Python tools are available to hooks
  if [[ -d "$PROJECT_DIR/.venv/bin" ]]; then
    export PATH="$PROJECT_DIR/.venv/bin:$PATH"
    emit_path_prepend "$PROJECT_DIR/.venv/bin"
  fi
fi

if [[ "$SETUP_WARNINGS" -gt 0 ]]; then
  echo "Setup done with $SETUP_WARNINGS warning(s) — see above" >&2
fi
