#!/usr/bin/env bash
# kcov-exclude: a behavioral suite runs it as `bash <script>`, so no run is traced.
# Sync template files into this repo and write the outputs that
# .github/workflows/template-sync.yaml reads.
#
# Inputs (env):
#   SYNC_PATHS        Space-separated paths to sync from the template (no spaces in a path name)
#   EXCLUDE_PATHS     Space-separated paths to exclude. A directory entry covers
#                     every file under it.
#   OPT_IN_PATHS      Space-separated paths the template only UPDATES, never INTRODUCES:
#                     absent here they are skipped, present they sync normally.
#   GITHUB_OUTPUT     Path to GitHub Actions output file
#
# Needs a sibling `_template/` checkout of the template repo at the target ref. Reads and
# overwrites `.template-version`, the last synced SHA. Writes files in this repo, report files
# under WORK_DIR, and key=value lines to $GITHUB_OUTPUT.
#
# SELF-MODIFICATION SAFETY: a run rewrites this file while bash executes it, and bash re-reads a
# script between top-level commands. So every statement lives inside main(), which bash parses in
# full before the call, and main() exits the shell FROM WITHIN.

set -euo pipefail

# INVARIANT: a directory entry covers every file under it. The sync tests one file path at a
# time, so an equality-only test would sync every file the entry was written to keep out.
is_excluded() {
  local candidate="$1" exclude
  for exclude in "${EXCLUDE_PATHS[@]}"; do
    [[ "$candidate" = "$exclude" || "$candidate" = "$exclude"/* ]] && return 0
  done
  return 1
}

# An opt-in feature, such as the release workflow, fits only a repo with no equivalent of its own.
is_opt_in() {
  local candidate="$1" opt_in
  for opt_in in "${OPT_IN_PATHS[@]}"; do
    [[ "$candidate" = "$opt_in" || "$candidate" = "$opt_in"/* ]] && return 0
  done
  return 1
}

# Refuse a template file that this repo deleted, so the deletion holds. The evidence is this
# repo's deletion commit: the template tree at PREV_SHA also holds files this repo never adopted.
# A shallow checkout finds no deletion, so the sync uses `fetch-depth: 0`.
was_deleted_here() {
  [[ "$(git log --diff-filter=D --format=%H -1 -- "$1")" != "" ]]
}

# Emit `changed_files`, and a `changelog` that maps each rewritten file to the template commit
# that explains it.
emit_attributed_changelog() {
  local changed body="" attributed unexplained kept=0 skipped=0
  local -a range
  changed="$WORK_DIR/changed_here.txt"
  attributed="$WORK_DIR/attributed.txt"
  # `sed`, not `grep -v`: grep exits 1 on an all-filtered list, and `set -e` kills the run.
  # No template commit explains `.template-version` (main() writes it) or `_template` (this
  # script's untracked checkout), so both would be "unexplained" on every sync.
  {
    git diff --name-only
    git ls-files --others --exclude-standard
  } | sed -e '/^\.template-version$/d' -e '\#^_template/\?$#d' | sort -u >"$changed"
  [[ -s "$changed" ]] || return 0
  local changed_list
  changed_list="$(tr '\n' ' ' <"$changed")"
  # changed_count is UNCAPPED: the body leads with "Syncs N file(s)", and a count of the capped
  # list would report the cap's size.
  echo "changed_count=$(wc -l <"$changed" | tr -d ' ')" >>"$GITHUB_OUTPUT"
  local capped_changed
  capped_changed="$(cap_body_field "$changed_list" \
    "${CONFLICT_FILES_MAX_BYTES:-8000}" \
    "… list truncated; the sync log names every changed file.")"
  emit_multiline_output "changed_files" "$capped_changed"

  [[ -n "$PREV_SHA" && "$PREV_SHA" != "$TEMPLATE_SHA" ]] || return 0
  if git -C _template cat-file -e "$PREV_SHA" 2>/dev/null; then
    range=("${PREV_SHA}..${TEMPLATE_SHA}")
  else
    echo "::warning::Previous template SHA $PREV_SHA is not in template history (force-push or rebase); attributing over the last 20 commits instead"
    range=(-20 "$TEMPLATE_SHA")
    body+="\`$PREV_SHA\` is no longer in the template's history, so this reads the last 20 commits rather than a range."$'\n\n'
  fi

  : >"$attributed"
  local sha subject touched f
  while IFS=$'\t' read -r sha subject; do
    [[ -n "$sha" ]] || continue
    # Files this commit touched that this sync rewrote; an empty result skips the commit.
    touched=$(comm -12 \
      <(git -C _template show --pretty=format: --name-only "$sha" | sed '/^$/d' | sort -u) \
      "$changed")
    if [[ -z "$touched" ]]; then
      skipped=$((skipped + 1))
      continue
    fi
    kept=$((kept + 1))
    body+="- \`${sha}\` ${subject}"$'\n'
    while IFS= read -r f; do
      [[ -n "$f" ]] || continue
      body+="  - \`${f}\`"$'\n'
      echo "$f" >>"$attributed"
    done <<<"$touched"
    # --no-merges: `git show --name-only` prints nothing for a merge, which would then count as
    # "touched nothing". Its branch commits are in range.
  done < <(git -C _template log --no-merges --format='%h%x09%s' "${range[@]}")

  unexplained=$(comm -23 "$changed" <(sort -u "$attributed"))
  if [[ -n "$unexplained" ]]; then
    body+=$'\n'"Changed here with no commit in that range — a path synced for the first time, or one whose template history moved:"$'\n'
    while IFS= read -r f; do
      [[ -n "$f" ]] || continue
      body+="- \`${f}\`"$'\n'
    done <<<"$unexplained"
  fi
  [[ "$skipped" -eq 0 ]] || body+=$'\n'"${skipped} other template commit(s) in that range touched nothing this repo syncs."$'\n'
  body=$(cap_body_field "$body" "${CHANGELOG_MAX_BYTES:-20000}" \
    "…changelog truncated; read the template's own log for the rest.")
  [[ "$kept" -eq 0 && -z "$unexplained" ]] || emit_multiline_output "changelog" "$body"
}

# Warn on an entry that matches nothing, so a misspelled or stale entry is visible. Run this
# before main() deletes the template tree.
report_inert_entries() {
  local entry
  for entry in "${EXCLUDE_PATHS[@]}" "${OPT_IN_PATHS[@]}"; do
    [[ -e "_template/$entry" ]] && continue
    echo "::warning::list entry names nothing in the template: $entry"
    echo "$entry" >>"$INERT_ENTRIES"
  done
}

# A "clean" 3-way merge can drop adopter content when PREV_SHA is stale for a file first synced
# at another template SHA. Count the non-blank lines the result lost against the pre-sync local,
# sorted, so a moved line does not count. `grep -c` exits 1 with "0" on no match.
count_dropped_lines() {
  local local_f="$1" result_f="$2" n
  n=$(comm -23 <(sort "$local_f") <(sort "$result_f") |
    grep -cv '^[[:space:]]*$') || n=0
  printf '%s' "${n:-0}"
}

# Markers in a file that CI loads off the branch break CI. A workflow file with markers runs with
# ZERO jobs and a `failure` that names no cause. So a conflict in these paths keeps the LOCAL file.
is_ci_loaded() {
  case "$1" in
  .github/workflows/* | .github/actions/* | .github/scripts/*) return 0 ;;
  *) return 1 ;;
  esac
}

# One conflict-report entry: the path, EXPLANATION, and the local→template diff. Take the diff
# before a caller overwrites the local file. Each caller decides which file list the path joins.
record_diff_conflict() {
  local rel_path="$1" template_file="$2" explanation="$3" report="${4:-$CONFLICT_REPORT}" diff_rc=0
  {
    echo "### \`$rel_path\`"
    echo ""
    echo "$explanation"
    echo ""
    echo "<details>"
    echo "<summary>Diff (local → template)</summary>"
    echo ""
    echo '```diff'
    # `awk`, not `head -500`: head stops early, so the diff takes SIGPIPE and pipefail reports
    # 141. diff exits 1 on every call here; a higher code is a real fault, not an empty diff.
    diff -u "$rel_path" "$template_file" | awk 'NR <= 500' || diff_rc=$?
    if ((diff_rc > 1)); then
      echo "::error::template-sync: the diff of $rel_path failed (exit $diff_rc)." >&2
      exit 1
    fi
    echo '```'
    echo "</details>"
    echo ""
  } >>"$report"
}

# A conflict in a file that CI loads writes no markers, so the report is its ONLY record.
# INVARIANT: a markerless path never joins CONFLICT_FILES, the resolver's input. mergiraf returns
# a marker-free file unchanged, and the resolver would score it DETERMINISTIC and arm auto-merge.
# Its OWN report file goes FIRST, ahead of the report's byte cap.
record_markerless_conflict() {
  local rel_path="$1" template_file="$2" explanation="$3"
  echo "$rel_path" >>"$MARKERLESS_FILES"
  record_diff_conflict "$rel_path" "$template_file" "$explanation" "$MARKERLESS_REPORT"
}

record_ci_loaded_conflict() {
  local rel_path="$1" template_file="$2"
  echo "CONFLICT (local kept, CI loads this file): $rel_path"
  record_markerless_conflict "$rel_path" "$template_file" \
    "**The template change is NOT applied.** CI loads this file off the branch.
A conflict marker in it makes the workflow unloadable, or the step a bash syntax error.
GitHub then reports a failure that names no cause. The sync keeps the local file unchanged.
Port the template's change by hand."
}

random_token() {
  if [[ -r /proc/sys/kernel/random/uuid ]]; then
    cat /proc/sys/kernel/random/uuid
  elif command -v uuidgen >/dev/null 2>&1; then
    uuidgen
  else
    printf '%s_%s_%s' "$$" "$RANDOM" "$RANDOM"
  fi
}

# Cap every PR body field under Linux's 128 KiB MAX_ARG_STRLEN: create-pull-request gets `body:`
# as one env string, and execve fails with E2BIG over the limit. The cut lands on an entry
# boundary, never inside a UTF-8 sequence, a fence or a path. It appends a pointer to the branch.
cap_body_field() {
  local content="$1" max="$2" note="$3" bytes cut
  bytes=$(printf '%s' "$content" | wc -c)
  if ((bytes <= max)); then
    printf '%s' "$content"
    return
  fi
  cut=$(head -c "$max" <<<"$content")
  # Trim to the last newline, else the last space. A path list is ONE space-joined line, so a
  # newline trim leaves a fragment that reads like a path. With no separator, only the note.
  if [[ "$cut" == *$'\n'* ]]; then
    cut="${cut%$'\n'*}"
  elif [[ "$cut" == *' '* ]]; then
    cut="${cut% *}"
  else
    cut=""
  fi
  printf '%s\n\n%s' "$cut" "$note"
}

# A random sentinel stops user content from ending the GITHUB_OUTPUT block early.
emit_multiline_output() {
  local key="$1" content="$2" sentinel
  sentinel="EOF_$(random_token)"
  {
    echo "${key}<<${sentinel}"
    printf '%s\n' "$content"
    echo "$sentinel"
  } >>"$GITHUB_OUTPUT"
}

# merge_file_clean RESULT BASE OTHER: 3-way merge RESULT in place; true on a clean merge.
# git merge-file exits with the conflict count, or 255 on a real failure, which kills the sync.
# --diff3 writes the `||||||| base` section that mergiraf needs. Without it, every conflict goes
# to the paid model tier and no sync auto-merges.
merge_file_clean() {
  local rc=0
  git merge-file --diff3 -L "local" -L "base" -L "template" "$1" "$2" "$3" >/dev/null 2>&1 || rc=$?
  if ((rc == 255)); then
    echo "::error::template-sync: git merge-file failed on $1 — refusing to guess at the merge." >&2
    exit 1
  fi
  ((rc == 0))
}

# Resolve one file with a 3-way merge of base (PREV_SHA), local, and template HEAD. A clean merge
# writes the result; a conflict, or no merge base, writes markers.
process_file() {
  local rel_path="$1"
  local template_file="_template/$rel_path"

  local parent_dir
  parent_dir=$(dirname "$rel_path")

  # Never write a path that is a symlink or sits under one (a dotfiles repo can link
  # `.claude/settings.json` on purpose). `cp` errors through a dangling link or escapes through a
  # live one, and `mkdir -p` fails on a symlinked directory. Check before the mkdir below.
  if [[ -L "$rel_path" ]]; then
    echo "Skipping symlink: $rel_path (local structure preserved)"
    return
  fi
  local ancestor="$parent_dir"
  while [[ "$ancestor" != "." && "$ancestor" != "/" && -n "$ancestor" ]]; do
    if [[ -L "$ancestor" ]]; then
      echo "Skipping under symlinked dir: $rel_path ($ancestor is a symlink)"
      return
    fi
    ancestor=$(dirname "$ancestor")
  done

  if [[ "$parent_dir" != "." ]]; then
    mkdir -p "$parent_dir"
    [[ -d "$parent_dir" ]] || {
      echo "Error: could not create ${parent_dir}." >&2
      exit 1
    }
  fi

  # Case 1: absent locally — a new template file, unless this repo removed it.
  if [[ ! -f "$rel_path" ]]; then
    if is_opt_in "$rel_path"; then
      echo "Opt-in only, not present locally: $rel_path (copy it from the template to adopt it)"
      return
    fi
    if was_deleted_here "$rel_path"; then
      echo "Declined: $rel_path (deleted here since the last sync; not re-added)"
      echo "$rel_path" >>"$DECLINED_FILES"
      return
    fi
    cp "$template_file" "$rel_path"
    echo "Added: $rel_path"
    return
  fi

  # Case 2: already identical.
  if diff -q "$rel_path" "$template_file" >/dev/null 2>&1; then
    return
  fi

  # Case 3: no merge base — first sync or history unavailable.
  if [[ "$PREV_SHA" = "" ]]; then
    record_no_base_conflict "$rel_path" "$template_file"
    return
  fi

  local safe_name
  safe_name=$(echo "$rel_path" | tr '/' '_')
  local base_file="$WORK_DIR/merge_base_${safe_name}"

  if ! git -C _template show "${PREV_SHA}:${rel_path}" >"$base_file" 2>/dev/null; then
    rm -f "$base_file"
    record_no_base_conflict "$rel_path" "$template_file"
    return
  fi

  # Case 4: template unchanged since base — local diverged alone; keep local.
  if diff -q "$base_file" "$template_file" >/dev/null 2>&1; then
    echo "Unchanged in template: $rel_path (keeping local version)"
    rm -f "$base_file"
    return
  fi

  # Case 5: local unchanged since base — template advanced alone; adopt it.
  if diff -q "$base_file" "$rel_path" >/dev/null 2>&1; then
    cp "$template_file" "$rel_path"
    echo "Updated: $rel_path (local was unmodified)"
    rm -f "$base_file"
    return
  fi

  # Case 6: both sides changed — attempt a 3-way merge.
  local merge_result="$WORK_DIR/merge_result_${safe_name}"
  cp "$rel_path" "$merge_result"

  if merge_file_clean "$merge_result" "$base_file" "$template_file"; then
    # Measured against the pre-sync local, which $rel_path still holds.
    local dropped
    dropped=$(count_dropped_lines "$rel_path" "$merge_result")
    cp "$merge_result" "$rel_path"
    echo "Auto-merged: $rel_path (clean 3-way merge)"
    echo "$rel_path" >>"$AUTO_MERGED_FILES"
    if [[ "${dropped:-0}" -gt 0 ]]; then
      echo "$rel_path" >>"$DOWNGRADE_FILES"
      # The %s are printf specifiers, not shell expansions.
      # shellcheck disable=SC2016
      printf -- '- `%s` — auto-merge dropped %s line(s) present in the local copy\n' \
        "$rel_path" "$dropped" >>"$DOWNGRADE_REPORT"
    fi
    rm -f "$base_file" "$merge_result"
    return
  fi

  # Case 6b: conflict — keep markers so both sides reach the reviewer.
  if is_ci_loaded "$rel_path"; then
    record_ci_loaded_conflict "$rel_path" "$template_file"
    rm -f "$base_file" "$merge_result"
    return
  fi
  cp "$merge_result" "$rel_path"
  echo "CONFLICT (merge markers): $rel_path"
  echo "$rel_path" >>"$CONFLICT_FILES"
  {
    echo "### \`$rel_path\`"
    echo ""
    echo "3-way merge produced **conflict markers** (\`<<<<<<<\`/\`=======\`/\`>>>>>>>\`)."
    echo "Resolve them: keep local customizations, adopt template improvements."
    echo ""
    echo "<details>"
    echo "<summary>View file with conflict markers</summary>"
    echo ""
    echo "\`\`\`"
    head -500 "$rel_path"
    echo "\`\`\`"
    echo "</details>"
    echo ""
  } >>"$CONFLICT_REPORT"
  rm -f "$base_file" "$merge_result"
}

# With no common ancestor, merge against an EMPTY base, so a template file never silently replaces
# the local one. A file made here and later ported upstream has no ancestor at PREV_SHA. A copy
# would delete every local change, with nothing in the diff to show it.
record_no_base_conflict() {
  local rel_path="$1" template_file="$2"
  if is_ci_loaded "$rel_path"; then
    record_ci_loaded_conflict "$rel_path" "$template_file"
    return
  fi
  local empty_base="$WORK_DIR/empty_base" merge_result="$WORK_DIR/no_base_result"
  : >"$empty_base"
  cp "$rel_path" "$merge_result"
  if merge_file_clean "$merge_result" "$empty_base" "$template_file"; then
    # One side is empty, so the merge is clean and writes no markers. Taking the result would
    # replace the local file unseen.
    rm -f "$empty_base" "$merge_result"
    echo "CONFLICT (no base, local kept, no markers possible): $rel_path"
    record_markerless_conflict "$rel_path" "$template_file" \
      "**The template change is NOT applied.** One side of this first-sync collision is empty, so a
merge against an empty base is clean and writes no conflict markers. Taking it would replace the
local file with nothing to show a merge was skipped. Port the template's change by hand."
    return
  fi
  echo "CONFLICT (no base): $rel_path"
  record_diff_conflict "$rel_path" "$template_file" \
    "No merge base available (first sync, or the template added this path after the last sync).
Both versions are kept as **conflict markers** (\`<<<<<<<\`/\`=======\`/\`>>>>>>>\`).
Resolve them: keep local customizations, adopt template improvements."
  cp "$merge_result" "$rel_path"
  echo "$rel_path" >>"$CONFLICT_FILES"
  rm -f "$empty_base" "$merge_result"
}

# All file-mutating logic lives in main(); see SELF-MODIFICATION SAFETY in the header. A return
# from main() is NOT safe, because bash reads the next line off disk. shfmt splits
# `main "$@"; exit` onto two lines, so main() exits by itself.
main() {
  read -ra SYNC_PATHS <<<"${SYNC_PATHS:-}"
  read -ra EXCLUDE_PATHS <<<"${EXCLUDE_PATHS:-}"
  read -ra OPT_IN_PATHS <<<"${OPT_IN_PATHS:-}"
  : "${GITHUB_OUTPUT:?GITHUB_OUTPUT must be set}"

  # Tests set another work dir.
  WORK_DIR="${TEMPLATE_SYNC_WORK_DIR:-/tmp}"
  CONFLICT_FILES="$WORK_DIR/conflict_files.txt"
  CONFLICT_REPORT="$WORK_DIR/conflict_report.md"
  MARKERLESS_REPORT="$WORK_DIR/markerless_report.md"
  MARKERLESS_FILES="$WORK_DIR/markerless_files.txt"
  DELETED_FILES="$WORK_DIR/deleted_files.txt"
  AUTO_MERGED_FILES="$WORK_DIR/auto_merged_files.txt"
  DECLINED_FILES="$WORK_DIR/declined_files.txt"
  INERT_ENTRIES="$WORK_DIR/inert_entries.txt"
  DOWNGRADE_FILES="$WORK_DIR/downgrade_files.txt"
  DOWNGRADE_REPORT="$WORK_DIR/downgrade_report.md"
  PREV_TEMPLATE_FILES="$WORK_DIR/prev_template_files.txt"

  : >"$CONFLICT_FILES"
  : >"$CONFLICT_REPORT"
  : >"$MARKERLESS_REPORT"
  : >"$MARKERLESS_FILES"
  : >"$DELETED_FILES"
  : >"$AUTO_MERGED_FILES"
  : >"$DECLINED_FILES"
  : >"$INERT_ENTRIES"
  : >"$DOWNGRADE_FILES"
  : >"$DOWNGRADE_REPORT"
  # WORK_DIR persists between runs, so clear the list the deleted-in-template scan reads.
  : >"$PREV_TEMPLATE_FILES"

  TEMPLATE_SHA=$(git -C _template rev-parse HEAD)
  TEMPLATE_SHA_SHORT="${TEMPLATE_SHA:0:7}"
  {
    echo "template_sha=$TEMPLATE_SHA"
    echo "template_sha_short=$TEMPLATE_SHA_SHORT"
  } >>"$GITHUB_OUTPUT"

  PREV_SHA=""
  if [[ -f .template-version ]]; then
    PREV_SHA=$(cat .template-version)
    echo "Previous template version: $PREV_SHA"
  else
    echo "No previous template version found (first sync)"
  fi
  echo "Current template version: $TEMPLATE_SHA"

  echo "$TEMPLATE_SHA" >.template-version

  # Deleted means present at PREV_SHA and absent at template HEAD, so the scan skips a file that
  # was never in the template.
  if [[ "$PREV_SHA" != "" ]]; then
    if ! git -C _template ls-tree -r --name-only "$PREV_SHA" 2>/dev/null >"$PREV_TEMPLATE_FILES"; then
      : >"$PREV_TEMPLATE_FILES" # PREV_SHA not in template history; treat as no prior files
    fi
  fi

  for path in "${SYNC_PATHS[@]}"; do
    is_excluded "$path" && continue

    if [[ "$PREV_SHA" != "" ]]; then
      while IFS= read -r prev_file; do
        case "$prev_file" in "$path" | "$path/"*) ;; *) continue ;; esac
        is_excluded "$prev_file" && continue
        if [[ ! -f "_template/$prev_file" ]]; then
          echo "DELETED in template: $prev_file"
          echo "$prev_file" >>"$DELETED_FILES"
        fi
      done <"$PREV_TEMPLATE_FILES"
    fi

    if [[ ! -e "_template/$path" ]]; then
      echo "Warning: $path not found in template, skipping"
      continue
    fi

    if [[ -d "_template/$path" ]]; then
      while IFS= read -r template_file; do
        rel_path="${template_file#_template/}"
        is_excluded "$rel_path" && continue
        process_file "$rel_path"
      done < <(find "_template/$path" -type f)
    else
      process_file "$path"
    fi
  done

  report_inert_entries
  emit_attributed_changelog
  rm -rf _template

  # Capped per the cap_body_field invariant: the whole PR body is ONE env string.
  if [[ -s "$AUTO_MERGED_FILES" ]]; then
    auto_merged=$(tr '\n' ' ' <"$AUTO_MERGED_FILES")
    capped_auto_merged="$(cap_body_field "$auto_merged" \
      "${CONFLICT_FILES_MAX_BYTES:-8000}" \
      "… list truncated; the sync log names every auto-merged file.")"
    emit_multiline_output "auto_merged_files" "$capped_auto_merged"
  fi

  # Capped per the cap_body_field invariant; grows with the rejected template files.
  if [[ -s "$INERT_ENTRIES" ]]; then
    inert=$(tr '\n' ' ' <"$INERT_ENTRIES")
    capped_inert="$(cap_body_field "$inert" \
      "${CONFLICT_FILES_MAX_BYTES:-8000}" \
      "… list truncated; the sync log names every inert entry.")"
    emit_multiline_output "inert_entries" "$capped_inert"
  fi

  # The PR body names these files, so a reviewer reads them instead of trusting "auto-merged".
  # Capped per the cap_body_field invariant; has_downgrades stays a single-line flag.
  if [[ -s "$DOWNGRADE_FILES" ]]; then
    downgrade=$(tr '\n' ' ' <"$DOWNGRADE_FILES")
    capped_downgrade="$(cap_body_field "$downgrade" \
      "${CONFLICT_FILES_MAX_BYTES:-8000}" \
      "… list truncated; the sync log names every downgraded file.")"
    echo "has_downgrades=true" >>"$GITHUB_OUTPUT"
    emit_multiline_output "downgrade_files" "$capped_downgrade"
    downgrade_report="$(cat "$DOWNGRADE_REPORT")"
    capped_downgrade_report="$(cap_body_field "$downgrade_report" \
      "${CONFLICT_REPORT_MAX_BYTES:-40000}" \
      "_Downgrade report truncated; the sync log names every downgraded file._")"
    emit_multiline_output "downgrade_report" "$capped_downgrade_report"
  else
    echo "has_downgrades=false" >>"$GITHUB_OUTPUT"
  fi

  if [[ -s "$DECLINED_FILES" ]]; then
    declined=$(tr '\n' ' ' <"$DECLINED_FILES")
    capped_declined="$(cap_body_field "$declined" \
      "${CONFLICT_FILES_MAX_BYTES:-8000}" \
      "… list truncated; the sync log names every declined file.")"
    emit_multiline_output "declined_files" "$capped_declined"
  fi

  if [[ -s "$CONFLICT_FILES" || -s "$MARKERLESS_FILES" ]]; then
    echo "has_conflicts=true" >>"$GITHUB_OUTPUT"
    # UNCAPPED: conflict_files is the resolver's input, not PR body text. The cap drops paths and
    # appends an English note, whose words the resolve and push scripts would read as paths.
    if [[ -s "$CONFLICT_FILES" ]]; then
      conflicts=$(tr '\n' ' ' <"$CONFLICT_FILES")
      emit_multiline_output "conflict_files" "$conflicts"
    fi
    if [[ -s "$MARKERLESS_FILES" ]]; then
      markerless=$(tr '\n' ' ' <"$MARKERLESS_FILES")
      capped_markerless="$(cap_body_field "$markerless" \
        "${CONFLICT_FILES_MAX_BYTES:-8000}" \
        "… list truncated; see the report below.")"
      emit_multiline_output "markerless_files" "$capped_markerless"
    fi
    # Kept-local entries take the cap first, so a cut never drops one while a marker-bearing
    # entry survives.
    report_cap="${CONFLICT_REPORT_MAX_BYTES:-40000}"
    kept_local_report="$(cat "$MARKERLESS_REPORT")"
    marked_report="$(cat "$CONFLICT_REPORT")"
    capped_kept_local="$(cap_body_field "$kept_local_report" "$report_cap" \
      "_Kept-local entries truncated (they alone exceeded the PR-body size limit). Every path in the kept-local list keeps its local copy, so diff each one against the template at \`${TEMPLATE_SHA}\` and port the change by hand._")"
    kept_local_bytes=$(printf '%s' "$capped_kept_local" | wc -c)
    capped_marked="$(cap_body_field "$marked_report" \
      "$((report_cap > kept_local_bytes ? report_cap - kept_local_bytes : 0))" \
      "_Conflict report truncated (the full report exceeded the PR-body size limit). Every entry cut from the end is a file carrying \`<<<<<<<\`/\`=======\`/\`>>>>>>>\` markers on the \`template-sync\` branch — resolve those from the markers._")"
    if [[ -n "$capped_kept_local" && -n "$capped_marked" ]]; then
      # A blank line ends the kept-local report's closing </details> HTML block.
      capped_conflict_report="${capped_kept_local}"$'\n\n'"${capped_marked}"
    else
      capped_conflict_report="${capped_kept_local}${capped_marked}"
    fi
    emit_multiline_output "conflict_report" "$capped_conflict_report"
  else
    echo "has_conflicts=false" >>"$GITHUB_OUTPUT"
  fi
  # Nothing writes .template-sync-conflicts; remove a copy that an adopter can still hold.
  rm -f .template-sync-conflicts

  # Capped per the cap_body_field invariant; has_deletions stays a single-line flag.
  if [[ -s "$DELETED_FILES" ]]; then
    deleted=$(tr '\n' ' ' <"$DELETED_FILES")
    capped_deleted="$(cap_body_field "$deleted" \
      "${CONFLICT_FILES_MAX_BYTES:-8000}" \
      "… list truncated; the sync log names every deleted file.")"
    echo "has_deletions=true" >>"$GITHUB_OUTPUT"
    emit_multiline_output "deleted_files" "$capped_deleted"
  else
    echo "has_deletions=false" >>"$GITHUB_OUTPUT"
  fi

  if git diff --quiet && [[ "$(git ls-files --others --exclude-standard)" = "" ]]; then
    echo "has_changes=false" >>"$GITHUB_OUTPUT"
  else
    changed_paths=$({
      git diff --name-only
      git ls-files --others --exclude-standard
    } | tr '\n' ' ')
    {
      echo "has_changes=true"
      echo "changed_paths=$changed_paths"
    } >>"$GITHUB_OUTPUT"
  fi

  # Per the header SELF-MODIFICATION SAFETY invariant: exit from inside main.
  exit 0
}

main "$@"
