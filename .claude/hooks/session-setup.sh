#!/bin/bash
# Claude Code session setup: install tools and dependencies, and configure git hooks.
# A failed step warns and the script goes on, so that the session still starts.

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"

SETUP_WARNINGS=0
warn() {
  echo "WARNING: $1" >&2
  SETUP_WARNINGS=$((SETUP_WARNINGS + 1))
}
is_root() { [[ "$(id -u)" = "0" ]]; }

# Append `export NAME=VALUE` to CLAUDE_ENV_FILE. @Q quotes VALUE, so a `"` or `$` in it
# does not become code when a later step sources the file.
emit_export() {
  local name="$1" value="$2"
  [[ -n "${CLAUDE_ENV_FILE:-}" ]] || return 0
  echo "export $name=${value@Q}" >>"$CLAUDE_ENV_FILE"
}

# $PATH stays unexpanded, so it resolves when the file is sourced.
emit_path_prepend() {
  local dir="$1"
  [[ -n "${CLAUDE_ENV_FILE:-}" ]] || return 0
  echo "export PATH=${dir@Q}:\$PATH" >>"$CLAUDE_ENV_FILE"
}

uv_install_if_missing() {
  local cmd="$1" pkg="${2:-$1}"
  if ! command -v "$cmd" &>/dev/null; then
    uv tool install --quiet "$pkg" || warn "Failed to install $pkg"
  fi
}

# $1 = command name, $2 = optional webi package specifier (e.g. tool@version).
webi_install_if_missing() {
  local cmd="$1" pkg="${2:-$1}"
  if ! command -v "$cmd" &>/dev/null; then
    local installer
    installer=$(mktemp "${TMPDIR:-/tmp}/webi-${cmd}-XXXXXX.sh")
    # The hardening is HTTPS only, the shebang check below, and a version-pinned $pkg.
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

<<<<<<< local
# A hook with a syntax error exits non-zero, and Claude Code reads that as a block.
# Report broken hooks here, before the first tool call fails with no reason.
||||||| base
#######################################
# Hook syntax validation
#######################################

# A hook script with a syntax error (e.g. unresolved merge conflict markers)
# exits non-zero before any logic runs, which Claude Code treats as a block.
# Surface broken hooks at session start so they can be fixed before the first
# tool call dies with no explanation.
=======
#######################################
# Hook syntax validation
#######################################

# A hook script with a syntax error (e.g. unresolved merge conflict markers)
# fails before any logic runs: a bash one exits 2, which Claude Code treats as a
# block, and a python one exits 1, which lets the tool call through unchecked.
# Surface broken hooks at session start so they are fixed before either happens.
>>>>>>> template
_check_hook_syntax() {
  local dir file out
  for dir in "$PROJECT_DIR/.claude/hooks" "$PROJECT_DIR/.hooks"; do
    [[ -d "$dir" ]] || continue
    while IFS= read -r -d '' file; do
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

export PATH="$HOME/.local/bin:$PATH"
emit_path_prepend "$HOME/.local/bin"

# The versions are pinned for supply-chain safety.
webi_install_if_missing shfmt shfmt@3
webi_install_if_missing gh gh@2
webi_install_if_missing jq jq@1.7
if ! command -v shellcheck &>/dev/null && is_root; then
  # pin-exempt: an apt version pin names a distro-specific build (2.5.0-1build1).
  # The archive drops that build at the next point release, so the pin then fails.
  { apt-get update -qq && apt-get install -y -qq shellcheck; } || warn "Failed to install shellcheck"
fi

# The git hooks call ruff, which is not a project dependency. Keep these pins equal to
# .pre-commit-config.yaml (the ruff-pre-commit rev and the zizmor dependency).
if { [[ -f "$PROJECT_DIR/pyproject.toml" ]] || [[ -f "$PROJECT_DIR/uv.lock" ]]; } && command -v uv &>/dev/null; then
  uv_install_if_missing ruff "ruff==0.14.5"
  uv_install_if_missing zizmor "zizmor==1.25.2"
fi

cd "$PROJECT_DIR" || exit 1
git config core.hooksPath .hooks

# Fetch the base branch, so that diffs against $CLAUDE_CODE_BASE_REF work at once.
if [[ -n "${CLAUDE_CODE_BASE_REF:-}" ]]; then
  timeout --kill-after=15 60 git fetch origin "$CLAUDE_CODE_BASE_REF" --quiet 2>/dev/null ||
    warn "Failed to fetch base branch $CLAUDE_CODE_BASE_REF"
fi

# The `merge=mergiraf` attributes in .gitattributes do nothing until the binary is on PATH
# and merge.mergiraf.driver is set. Until then, git uses the line merge with no message.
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

  # The timeout bounds the whole install, because --connect-timeout does not cap a stalled
  # transfer.
  local rc=0
  (cd "$PROJECT_DIR" && timeout --kill-after=10 300 bash "$installer" "$bindir") >/dev/null || rc=$?
  # --local, because the installer writes only that scope. A global driver hides both warns.
  local bound
  bound="$(git -C "$PROJECT_DIR" config --local --get merge.mergiraf.driver)" || bound=""

  if [[ "$rc" -eq 0 ]]; then
    # The installer exits 0 when git refuses the checkout (dubious ownership).
    [[ -n "$bound" ]] ||
      warn "mergiraf installed but merge.mergiraf.driver is unset — merges use git's line merge"
  elif [[ -n "$bound" ]]; then
    # A failure aborts BEFORE the binary changes, so an earlier, unverified driver merges.
    warn "Failed to install mergiraf — merges keep using the already-bound driver, not git's line merge"
  else
    warn "Failed to install mergiraf — merges in this checkout use git's line merge"
  fi
}

install_mergiraf

if ! command -v gh &>/dev/null; then
  warn "gh CLI not found"
elif [[ -z "${GH_TOKEN:-}" ]]; then
  warn "GH_TOKEN is not set — GitHub CLI requires authentication"
fi

# In web sessions, the git remote is a local proxy URL that gh cannot read, like:
#   http://local_proxy@127.0.0.1:18393/git/owner/repo
if [[ -z "${GH_REPO:-}" ]]; then
  remote_url=$(git -C "$PROJECT_DIR" remote get-url origin 2>/dev/null)
  # Match the proxy host, so that a hostile origin such as
  # https://attacker.example/git/evil/repo cannot point gh at its repo.
  if [[ "$remote_url" =~ ^https?://[^/@]*@127\.0\.0\.1(:[0-9]+)?/git/([^/]+/[^/]+)$ ]]; then
    GH_REPO="${BASH_REMATCH[2]}"
    GH_REPO="${GH_REPO%.git}"
    export GH_REPO
    emit_export GH_REPO "$GH_REPO"
  fi
fi

# In web sessions, let Claude Code edit its own .claude/ folder without a prompt.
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

if [[ -f "$PROJECT_DIR/package.json" ]]; then
  # The package.json postinstall configures the git hooks.
  if command -v pnpm &>/dev/null; then
    pnpm install --silent || warn "Failed to install Node dependencies"
  elif command -v npm &>/dev/null; then
    npm install --silent || warn "Failed to install Node dependencies"
  fi
fi

if [[ -f "$PROJECT_DIR/uv.lock" ]] && command -v uv &>/dev/null; then
  uv sync --quiet || warn "Failed to sync Python dependencies"
  if [[ -d "$PROJECT_DIR/.venv/bin" ]]; then
    export PATH="$PROJECT_DIR/.venv/bin:$PATH"
    emit_path_prepend "$PROJECT_DIR/.venv/bin"
  fi
fi

if [[ "$SETUP_WARNINGS" -gt 0 ]]; then
  echo "Setup done with $SETUP_WARNINGS warning(s) — see above" >&2
fi
