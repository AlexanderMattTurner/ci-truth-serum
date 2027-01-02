"""Tests for ci_truth_serum/check_pinned_downloads.py, the lint that demands a
checksum or signature check on every downloaded artifact."""

import subprocess
import sys

import pytest

from tests._helpers import HOOKS_DIR, REPO_ROOT, load_hook

_SRC = HOOKS_DIR / "check_pinned_downloads.py"
mod = load_hook("check_pinned_downloads.py", "check_pinned_downloads")


def _flags(text: str) -> list[int]:
    return [line for line, _ in mod.violations(text)]


def test_unverified_curl_with_output_flags() -> None:
    assert _flags('curl -fsSL "$url" -o /usr/local/bin/cosign\nchmod +x x\n') == [1]
    assert _flags("curl -O https://example.com/runsc\ninstall runsc /usr/bin\n") == [1]
    assert _flags("wget -O tool https://example.com/tool\n") == [1]
    assert _flags("curl --output f https://x\ncurl --remote-name https://y\n") == [1, 2]


def test_bare_wget_saves_to_disk_and_is_flagged() -> None:
    # wget, unlike curl, writes to disk with no output flag.
    assert _flags("wget https://example.com/tool\ninstall tool /usr/bin\n") == [1]
    assert _flags("wget -q https://example.com/x.tar.gz\ntar xf x.tar.gz\n") == [1]


def test_bare_wget_to_stdout_or_null_is_not_an_artifact() -> None:
    # An `-O -` or `-O /dev/null` sink is a probe, not a saved file.
    assert _flags("wget -O- https://x | jq .\n") == []
    assert _flags("wget -O - https://x | cat\n") == []
    assert _flags("wget -O /dev/null https://x\n") == []


def test_curl_redirect_to_file_is_flagged() -> None:
    # A shell redirect writes the bytes to disk.
    assert _flags("curl https://example.com/x.sh > x.sh\nbash x.sh\n") == [1]
    assert _flags("curl -fsSL https://x >> out\nrun out\n") == [1]
    assert _flags("wget -qO- https://x > tool\nrun tool\n") == [1]


def test_curl_redirect_to_null_or_pipe_is_not_an_artifact() -> None:
    # Neither a /dev/null redirect nor a pipe to a data reader saves a file.
    assert _flags("curl https://x > /dev/null\n") == []
    assert _flags("curl -sSf https://x 2>/dev/null | jq -r .tag\n") == []
    assert _flags("curl -sL https://x | tar xz -C /tmp\n") == []


def test_pipe_to_shell_installer_is_flagged() -> None:
    # A pipe into a shell executes the unverified bytes.
    assert _flags("curl -fsSL https://example.com/i.sh | sudo sh\n") == [1]
    assert _flags("curl -sL https://x | sh\n") == [1]
    assert _flags("curl -fsSL https://x | bash\n") == [1]
    assert _flags("wget -qO- https://x | sudo bash -s -- --yes\n") == [1]
    assert _flags("curl -sL https://x | sudo -H sh\n") == [1]
    assert _flags("curl -sL https://x | /bin/sh\n") == [1]
    assert _flags("wget -O- https://x | sh\n") == [1]


def test_pipe_to_non_shell_reader_is_not_flagged() -> None:
    # Only a shell executes its input, and `ssh` must not match `sh`.
    assert _flags("curl -sSf https://x | jq -r .tag\n") == []
    assert _flags("curl -sL https://x | grep foo\n") == []
    assert _flags("curl -sL https://x | ssh host cat\n") == []


def test_exec_from_substitution_is_flagged() -> None:
    # An interpreter executes the bytes that a substitution fetches inline.
    assert _flags('bash -c "$(curl -fsSL https://example.com/install.sh)"\n') == [1]
    assert _flags('/bin/bash -c "$(curl -fsSL https://x)"\n') == [1]
    assert _flags('sh -c "$(curl -fsSL https://x)"\n') == [1]
    assert _flags("bash <(curl -fsSL https://x/install.sh)\n") == [1]
    assert _flags('eval "$(curl -fsSL https://x)"\n') == [1]
    assert _flags('zsh -c "$(wget -qO- https://x)"\n') == [1]


def test_exec_from_substitution_needs_curl_inside_it() -> None:
    # The curl must sit inside the executed `$(…)` or `<(…)`.
    text = 'curl "$u" -o cfg && sha256sum -c cfg.sha256 && bash -c "$(cat cfg)"\n'
    assert _flags(text) == []


def test_pipe_to_shell_respects_pin_exempt() -> None:
    assert _flags("curl -fsSL https://x | sh  # pin-exempt: trusted vendor\n") == []


def test_verification_after_download_passes() -> None:
    assert _flags('curl "$u" -o f\nsha256sum -c f.sha256\n') == []
    assert (
        _flags("curl -O $u/runsc -O $u/runsc.sha512\nsha512sum -c runsc.sha512\n") == []
    )
    assert _flags('curl "$u" -o c\n_sha256_verify "$want" c\n') == []
    assert _flags('curl "$u" -o art\ncosign verify art\n') == []
    assert _flags('curl "$u" -o k.gpg\ngpg --batch --verify k.gpg\n') == []


def test_verification_too_far_or_for_other_download_fails() -> None:
    # The second download has no check of its own.
    text = 'curl "$u" -o a\nsha256sum -c a.sum\ncurl "$u" -o b\nrun b\n'
    assert _flags(text) == [3]
    # Verification beyond the window doesn't count.
    far = 'curl "$u" -o a\n' + "noop\n" * 30 + "sha256sum -c a.sum\n"
    assert _flags(far) == [1]


def test_non_artifact_and_message_lines_ignored() -> None:
    assert _flags("wget -q -O /dev/null http://1.1.1.1\n") == []
    assert _flags("VERSION=$(curl -sL https://api.github.com/x | jq -r .tag)\n") == []
    assert _flags('curl -sSf -I -H "auth" https://api.github.com/x\n') == []
    assert _flags('warn "run: curl -fsSL $u/runsc -o /usr/local/bin/runsc"\n') == []
    assert _flags("# curl -o f https://x\n") == []
    assert _flags('echo "curl -o f https://x"\n') == []


def test_equals_joined_and_attached_stdout_sinks_are_excused() -> None:
    # The target is still null across the `=`-joined and attached spellings.
    assert _flags("curl --output=/dev/null https://x\n") == []
    assert _flags("curl -o=/dev/stdout https://x\n") == []
    assert _flags("wget -O- https://x | jq .\n") == []
    assert _flags("wget -O-\n") == []


def test_equals_joined_real_target_is_still_flagged() -> None:
    # A real file behind the `=` spelling is still an artifact.
    assert _flags("curl --output=runsc https://x\ninstall runsc /usr/bin\n") == [1]
    assert _flags("curl -o=tool https://x\nrun tool\n") == [1]


def test_pin_exempt_escape_hatch() -> None:
    assert (
        _flags('curl "$u" -o f https://x  # pin-exempt: upstream has no digest\n') == []
    )
    assert _flags('# pin-exempt: see issue 1\ncurl "$u" -o f https://x\n') == []


def test_pin_exempt_only_excuses_the_immediately_preceding_line() -> None:
    # A `pin-exempt` two lines up does NOT excuse the download. The download sits at
    # index 5 so that a wrong index calculation reads another line.
    far = (
        "# pin-exempt: stale, two lines up\n"
        "noop\n"
        "noop\n"
        "noop\n"
        "noop\n"
        'curl "$u" -o f https://x\n'  # line 6
    )
    assert _flags(far) == [6]
    # One line above does excuse it.
    near = "noop\n" * 4 + "# pin-exempt: ok\n" + 'curl "$u" -o f https://x\n'
    assert _flags(near) == []


def test_pin_exempt_on_first_line_download_ignores_wraparound() -> None:
    # A first-line download must not read lines[-1], the trailing exemption.
    text = 'curl "$u" -o f https://x\nnoop\n# pin-exempt: trailing, unrelated\n'
    assert _flags(text) == [1]


# Hardcoded ON PURPOSE: a test parametrized on `mod._WINDOW` would move with a wrong
# constant and never see the change.
_WINDOW_LITERAL = 25


@pytest.mark.parametrize(
    ("gap", "expected"),
    [
        (_WINDOW_LITERAL, []),  # verify on the last in-window line -> verified
        (_WINDOW_LITERAL + 1, [1]),  # one line past the window -> unverified
    ],
)
def test_verification_window_boundary_is_exact(gap: int, expected: list[int]) -> None:
    text = 'curl "$u" -o f https://x\n' + "noop\n" * (gap - 1) + "sha256sum -c f\n"
    assert _flags(text) == expected


def test_window_literal_matches_source() -> None:
    # The boundary tests above need this literal to match the source.
    assert mod._WINDOW == _WINDOW_LITERAL


def test_same_line_download_and_verify_passes() -> None:
    # The scan starts on the download's own line and must not read that line as the
    # next download.
    assert _flags('curl "$u" -o f https://x && sha256sum -c f\n') == []


def test_intervening_download_aborts_scan_before_a_later_verify() -> None:
    # The scan must STOP at the next download, so the checksum on line 3 covers `b`
    # and never `a`.
    text = 'curl "$u" -o a\ncurl "$u" -o b\nsha256sum -c a.sum\n'
    assert _flags(text) == [1]


def test_non_download_line_does_not_halt_the_scan() -> None:
    # A line that is no download must be skipped, not end the loop.
    text = "noop\ncurl -o f https://x\nrun f\n"
    assert _flags(text) == [2]


def test_comment_line_does_not_halt_the_scan() -> None:
    # A comment line must be skipped, not end the loop.
    text = "# just a note\ncurl -o f https://x\nrun f\n"
    assert _flags(text) == [2]


def test_add_from_url_unverified_flags() -> None:
    # A Dockerfile `ADD <url> <dest>` writes remote bytes into the image.
    assert _flags("ADD https://example.com/tool.tar /opt/tool.tar\n") == [1]
    assert _flags("ADD --chmod=755 https://example.com/x /usr/local/bin/x\n") == [1]


def test_add_with_checksum_is_pinned() -> None:
    # Docker's own `--checksum=sha256:<digest>` IS the verification.
    digest = "sha256:" + "a" * 64
    assert _flags(f"ADD --checksum={digest} https://example.com/x /opt/x\n") == []


def test_add_followed_by_sha256sum_passes() -> None:
    text = "ADD https://example.com/x.tar /tmp/x.tar\nRUN sha256sum -c x.tar.sha256\n"
    assert _flags(text) == []


def test_add_local_source_is_not_a_download() -> None:
    # Only an http(s) source is a download.
    assert _flags("ADD app.tar /opt/\nADD ./src /src\n") == []


def test_add_respects_pin_exempt() -> None:
    assert (
        _flags("ADD https://example.com/x /opt/x  # pin-exempt: vendored mirror\n")
        == []
    )


def test_add_and_curl_each_need_their_own_check() -> None:
    # A checksum for the curl does not cover the ADD.
    text = 'curl "$u" -o a\nsha256sum -c a.sum\nADD https://x/y /y\n'
    assert _flags(text) == [3]


def test_verification_token_in_comment_does_not_count() -> None:
    # A verification token that sits only in a comment must NOT satisfy the lint.
    assert _flags("curl -o tool.tar.gz https://x/tool.tar.gz\n# TODO: sha256sum\n") == [
        1
    ]
    assert _flags("curl -o t https://x  # verify: sha256sum -c later\nrun t\n") == [1]
    assert _flags("ADD https://x/y /y\nRUN echo done  # sha256sum was here\n") == [1]


def test_real_verification_still_passes_after_comment_stripping() -> None:
    # A real sha256sum still verifies beside a trailing comment.
    assert _flags("curl -o f https://x  # fetch it\nsha256sum -c f.sha256\n") == []
    assert _flags('curl "$u" -o f https://x && sha256sum -c f  # inline check\n') == []


def test_hash_inside_quotes_is_code_not_a_comment() -> None:
    # A `#` inside a quoted output target starts no comment.
    assert _flags('curl -o "a#b.tar" https://x\nrun a#b.tar\n') == [1]


def test_pin_exempt_bare_substring_does_not_exempt() -> None:
    # `pin-exempt` in a URL path or a quoted string must NOT opt out.
    assert _flags("curl -o x https://cdn/pin-exempt/x | sh\n") == [1]
    assert _flags('curl -o "pin-exempt" https://x\nrun x\n') == [1]
    # A marker with no reason states nothing.
    assert _flags("curl -o f https://x  # pin-exempt\nrun f\n") == [1]
    assert _flags("curl -o f https://x  # pin-exempt:\nrun f\n") == [1]


# ── an unverified pin-exempt'd download whose next use executes it ─────────
#
# `curl -f` can succeed with an empty file, and `bash empty_file` then exits 0 having
# run nothing. This arm fires only on a `pin-exempt` download, and only when the
# FIRST later reference to the saved file executes it.


def _empty_download_msg(target: str, line: int) -> str:
    return mod._empty_download_message(target, line)


@pytest.mark.parametrize(
    "exec_line",
    ["bash t", "sh t", "source t", ". t", "chmod +x t"],
)
def test_pin_exempt_download_run_with_no_content_check_is_flagged(
    exec_line: str,
) -> None:
    text = f'curl "$u" -o t https://x  # pin-exempt: no digest upstream\n{exec_line}\n'
    assert mod.violations(text) == [(1, _empty_download_msg("t", 2))]


@pytest.mark.parametrize(
    "guard",
    ["[[ -s t ]] || exit 1\n", "test -s t\n", "[ -s t ]\n"],
)
def test_a_size_guard_before_the_run_closes_the_check(guard: str) -> None:
    text = (
        f'curl "$u" -o t https://x  # pin-exempt: no digest upstream\n{guard}bash t\n'
    )
    assert _flags(text) == []


def test_the_same_run_with_no_pin_exempt_gets_the_base_message_only() -> None:
    # A download with no exemption gets only the base message.
    text = 'curl "$u" -o t https://x\nbash t\n'
    assert mod.violations(text) == [(1, mod.MESSAGE)]


def test_a_verified_pin_exempt_download_that_runs_is_clean() -> None:
    text = 'curl "$u" -o t https://x  # pin-exempt: no digest upstream\nsha256sum -c t.sha256\nbash t\n'
    assert _flags(text) == []


def test_curl_o_derives_no_target_so_the_new_arm_never_fires() -> None:
    # `curl -O` names the file from the URL, so there is no target to track.
    text = 'curl -O "$u/runsc"  # pin-exempt: no digest upstream\nbash runsc\n'
    assert _flags(text) == []


def test_bare_wget_derives_no_target_so_the_new_arm_never_fires() -> None:
    # A bare `wget url` also names the file from the URL.
    text = 'wget "$u/tool"  # pin-exempt: no digest upstream\nbash tool\n'
    assert _flags(text) == []


def test_empty_download_ok_suppresses_the_new_arm() -> None:
    text = (
        'curl "$u" -o t https://x  # pin-exempt: no digest upstream\n'
        "# empty-download-ok: vendor has no checksum, size-checked at install\n"
        "bash t\n"
    )
    assert _flags(text) == []


def test_empty_download_ok_bare_marker_does_not_suppress() -> None:
    text = 'curl "$u" -o t https://x  # pin-exempt: r  # empty-download-ok\nbash t\n'
    assert mod.violations(text) == [(1, _empty_download_msg("t", 2))]


def test_a_non_executor_reference_before_the_run_closes_the_check() -> None:
    # `cp` is the FIRST reference to `t` and executes nothing, so the arm closes.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\ncp t /tmp/t\nbash t\n'
    assert _flags(text) == []


def test_two_downloads_on_one_line_keep_the_first_ones_target() -> None:
    # Downloads that start on one line collapse into one finding, which must keep the
    # FIRST one's target. Only the second file is run here.
    text = 'curl -o a "$u1"; curl -o b "$u2"  # pin-exempt: r\nbash b\n'
    assert _flags(text) == []


def test_a_file_named_like_a_shell_cannot_execute_itself() -> None:
    # The file is named `bash`. Only a token BEFORE the target can be its interpreter.
    text = 'curl "$u" -o bash https://x  # pin-exempt: r\nls bash\n'
    assert _flags(text) == []


def test_a_shell_after_a_wrapper_still_executes_the_target() -> None:
    # The shell need not be the command's first word.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\nsudo bash t\n'
    assert mod.violations(text) == [(1, _empty_download_msg("t", 2))]


def test_a_shell_named_destination_after_the_target_is_not_an_executor() -> None:
    # `bash` sits AFTER `t`, so it is a destination, not an interpreter.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\ncp t /usr/local/bin/bash\n'
    assert _flags(text) == []


def test_chmod_numeric_mode_is_out_of_scope() -> None:
    # The text cannot show whether a numeric mode adds `x`, so it stays unflagged.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\nchmod 755 t\n'
    assert _flags(text) == []


def test_download_run_reference_inside_a_message_string_is_text() -> None:
    text = (
        'curl "$u" -o t https://x  # pin-exempt: r\ngb_warn "run bash t to install"\n'
    )
    assert _flags(text) == []


def test_download_run_reference_inside_a_heredoc_body_is_data() -> None:
    # The heredoc body is only written to a file.
    text = (
        'curl "$u" -o t https://x  # pin-exempt: r\n'
        "cat <<'EOF' > doc.txt\nbash t\nEOF\n"
    )
    assert _flags(text) == []


def test_run_reference_inside_a_bash_c_string_is_still_found() -> None:
    # The search must parse the quoted script to find the run.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\nbash -c "bash t"\n'
    assert mod.violations(text) == [(1, _empty_download_msg("t", 2))]


def test_run_reference_inside_an_executed_heredoc_is_still_found() -> None:
    # The run sits two lines below the heredoc that carries it.
    text = "curl \"$u\" -o t https://x  # pin-exempt: r\nbash <<'EOF2'\nbash t\nEOF2\n"
    assert mod.violations(text) == [(1, _empty_download_msg("t", 3))]


def test_guard_inside_a_bash_c_string_still_closes_the_check() -> None:
    # The first reference to `t` is the guard, although it is nested.
    text = 'curl "$u" -o t https://x  # pin-exempt: r\nbash -c "[[ -s t ]] && bash t"\n'
    assert _flags(text) == []


def test_main_wires_empty_download_message(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.sh"
    bad.write_text(
        'curl "$u" -o t https://x  # pin-exempt: r\nbash t\n', encoding="utf-8"
    )
    assert mod.main([str(bad)]) == 1
    assert "empty file runs as a silent success" in capsys.readouterr().err


def test_main_wires_violations_and_message(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() emits THIS message; test_cts_linecheck.py covers the shared loop."""
    bad = tmp_path / "bad.sh"
    bad.write_text("curl -o f https://x\nrun f\n", encoding="utf-8")
    assert mod.main([str(bad)]) == 1
    assert "not checksum/signature" in capsys.readouterr().err


def _run_script(*paths: str) -> subprocess.CompletedProcess[str]:
    """Invoke the real script as pre-commit does (paths on argv)."""
    return subprocess.run(
        [sys.executable, str(_SRC), *paths],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "script",
    [
        'curl -fsSL "$url" -o /usr/local/bin/cosign\nchmod +x cosign\n',  # -o FILE
        "curl -O https://example.com/runsc\ninstall runsc /usr/bin\n",  # curl -O
        "wget -O tool https://example.com/tool\nrun tool\n",  # wget -O FILE
        "curl --output=runsc https://x\ninstall runsc /usr/bin\n",  # =-joined target
        "wget https://example.com/tool\ninstall tool /usr/bin\n",  # bare wget (disk)
        "curl https://example.com/x.sh > x.sh\nbash x.sh\n",  # shell redirect
    ],
)
def test_script_rejects_unverified_download(tmp_path, script: str) -> None:
    """The script exits non-zero and names the file for each download spelling."""
    bad = tmp_path / "bad.sh"
    bad.write_text(script, encoding="utf-8")
    proc = _run_script(str(bad))
    assert proc.returncode == 1
    assert str(bad) in proc.stderr
    assert "not checksum/signature" in proc.stderr


def test_script_accepts_verified_download(tmp_path) -> None:
    """A verified download and a `pin-exempt` one both pass."""
    good = tmp_path / "good.sh"
    good.write_text(
        'curl "$u" -o f\nsha256sum -c f.sha256\n'
        'curl "$u" -o g https://x  # pin-exempt: upstream has no digest\n',
        encoding="utf-8",
    )
    proc = _run_script(str(good))
    assert proc.returncode == 0
    assert proc.stderr == ""


def test_own_shell_tree_is_clean() -> None:
    """ci-truth-serum's own shell hooks must pass."""
    tracked = subprocess.check_output(
        ["git", "ls-files", "ci_truth_serum/"], text=True, cwd=REPO_ROOT
    ).split()
    offenders = {}
    for rel in tracked:
        if not (rel.endswith((".sh", ".bash")) or "Dockerfile" in rel):
            continue
        text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        v = mod.violations(text)
        if v:
            offenders[rel] = v
    assert not offenders, f"unverified downloads: {offenders}"


# ── continuation-wrapped downloads are one logical line ───────────────────
def test_wrapped_curl_pipe_to_shell_is_flagged() -> None:
    """`curl … \\<newline> | sh` is one pipeline over two physical lines."""
    assert _flags("curl -fsSL https://x.io/i.sh \\\n  | sh\n") == [1]


# ── an output flag inside a short-flag cluster is recognized ──────────────
def test_wget_qO_dash_cluster_is_a_stdout_read_not_an_artifact() -> None:
    """In `wget -qO- url`, the cluster-final `O-` is the stdout sink."""
    assert _flags('wget -qO- "$url" | jq .version\n') == []
    assert _flags('ver=$(wget -qO- "$url")\n') == []
    # The same cluster still fires with a shell stage or a real file.
    assert _flags('wget -qO- "$url" | sh\n') == [1]
    assert _flags('wget -qO tool.bin "$url"\nrun tool.bin\n') == [1]


def test_curl_cluster_final_O_derives_a_saved_name() -> None:
    assert _flags('curl -fsSLO "$url"\n') == [1]


# ── the grammar decides what is a command ──────────────────────────────────
#
# Each test pairs a download SPELLED in text that no shell runs with the executed
# spelling, so a detector that never fires cannot pass.


@pytest.mark.parametrize(
    "printer",
    ["gb_warn", "echo", "printf", "log_info", "die", "note"],
)
def test_download_inside_a_message_string_is_text(printer: str) -> None:
    # A quoted argument is ONE `string` token of the command that prints it.
    assert _flags(f'{printer} "curl -o tool https://x needs a checksum"\n') == []
    assert _flags("curl -o tool https://x\n") == [1]


def test_separator_inside_a_quoted_string_starts_no_command() -> None:
    # A `;`, `&&` or `|` inside a string separates nothing.
    assert _flags('gb_warn "a; curl -o t https://x"\n') == []
    assert _flags('gb_warn "a && curl -o t https://x"\n') == []
    assert _flags('gb_warn "curl https://x | sh"\n') == []
    assert _flags("a; curl -o t https://x\n") == [1]
    assert _flags("a && curl -o t https://x\n") == [1]
    assert _flags("curl https://x | sh\n") == [1]


def test_heredoc_body_written_to_a_file_is_data() -> None:
    # `cat` only writes the body, and the `> doc.txt` redirect belongs to `cat`.
    doc = "cat <<'EOF' > doc.txt\ncurl -o tool https://x needs a checksum\nEOF\n"
    assert _flags(doc) == []


def test_heredoc_body_fed_to_an_interpreter_is_a_script() -> None:
    # A shell executes the body, so the download reports at its own physical line.
    assert _flags("bash <<'EOF'\ncurl -o t https://x\nEOF\n") == [2]
    assert _flags("bash <<'EOF'\ncurl -o t https://x\nsha256sum -c t.sha\nEOF\n") == []


def test_redirection_token_is_never_read_as_an_output_target() -> None:
    # Neither `>&2` nor `2>…` writes the fetched bytes to a file.
    assert _flags("curl -sSf https://x >&2\n") == []
    assert _flags("curl -sSf https://x 2>err.log | jq .\n") == []
    assert _flags("curl -sSf https://x > tool\nrun tool\n") == [1]


def test_group_redirect_covers_the_commands_inside_it() -> None:
    # A group redirect also takes the stdout of the fetch inside it.
    assert _flags("{ curl https://x; } > tool\nrun tool\n") == [1]
    assert _flags("( curl https://x ) > tool\nrun tool\n") == [1]
    # Here the fetch writes to `jq`, not to the file.
    assert _flags("{ curl -sL https://x | jq .; } > tags\n") == []
    assert _flags("{ curl https://x; } > /dev/null\n") == []


def test_download_inside_an_executed_string_is_a_command() -> None:
    # A shell's `-c` script and `ssh`'s remote command both execute.
    assert _flags('bash -c "curl -o tool https://x"\n') == [1]
    assert _flags('ssh host "curl -o tool https://x"\n') == [1]
    assert _flags("curl -sL https://x | ssh host cat\n") == []


def test_a_url_path_segment_is_not_a_command_name() -> None:
    # A `scheme://` token is a value, so its last path segment names no command.
    assert _flags("run https://cdn/curl > tool\n") == []
    assert _flags("curl -o t https://x\nrun https://cdn/sha256sum\n") == [1]
    # A real path to the same binary IS the command.
    assert _flags("/usr/bin/curl -o tool https://x\n") == [1]


def test_a_shell_named_inside_a_later_stages_argument_is_not_the_sink() -> None:
    # The sink is the downstream STAGE's command, not any shell name after the `|`.
    assert _flags('curl -sL https://x | tee "$(bash -c name)"\n') == []
    assert _flags("curl -sL https://x | tee f | sh\n") == [1]


def test_verification_inside_a_message_string_does_not_verify() -> None:
    # A `sha256sum` that a message prints checks nothing.
    assert _flags('curl -o t https://x\necho "sha256sum -c t"\n') == [1]
    assert _flags("curl -o t https://x\nsha256sum -c t\n") == []


def test_pin_exempt_on_a_continued_downloads_second_line_excuses_it() -> None:
    # The annotation counts on any physical line that the command occupies.
    text = 'curl -fsSL "$url" \\\n  -o tool  # pin-exempt: upstream has no digest\n'
    assert _flags(text) == []
    assert _flags('curl -fsSL "$url" \\\n  -o tool\n') == [1]


def test_pathological_input_fails_loudly(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `_cts_bash_ast.parse` refuses long pipelines, because tree-sitter-bash allocates
    # quadratically on them. main() must FAIL on such a file, never skip it.
    hostile = tmp_path / "hostile.sh"
    hostile.write_text("cmd |" * 3000 + " cmd\n", encoding="utf-8")
    assert mod.main([str(hostile)]) == 1
    assert "pipe bytes" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        # A later branch's redirect belongs to that branch alone, so the package
        # name `curl` is no download.
        ("apt-get install -y ca-certificates curl && echo hi > /s\n", []),
        # Here the redirect IS on the download.
        ("true && curl -fsSL https://x/k > /k\n", [1]),
        ("true && curl -fsSL https://x/k > /k && sha256sum -c /s\n", []),
        # A group redirects every command inside it.
        ("{ curl -fsSL https://x/k; } > /k\n", [1]),
        ("( curl -fsSL https://x/k ) > /k\n", [1]),
    ],
)
def test_a_list_redirect_belongs_to_its_last_branch_only(
    script: str, expected: list[int]
) -> None:
    assert _flags(script) == expected


def test_an_install_list_naming_curl_is_not_a_download() -> None:
    """One `RUN` installs a package called `curl`, fetches a key and checksums it.
    All the branches sit under one redirected `list`."""
    script = (
        "RUN apt-get install -y --no-install-recommends ca-certificates curl && \\\n"
        "    curl -fsSL https://cli.github.com/packages/keyring.gpg \\\n"
        "      -o /etc/apt/keyrings/keyring.gpg && \\\n"
        '    echo "abc  /etc/apt/keyrings/keyring.gpg" \\\n'
        "      > /tmp/k.sha256 && \\\n"
        "    sha256sum -c /tmp/k.sha256\n"
    )
    assert _flags(script) == []
