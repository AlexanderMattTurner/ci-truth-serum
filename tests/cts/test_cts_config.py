"""Tests for ci_truth_serum/_cts_config.py — the reader of `.ci-truth-serum.toml`,
which gives each aggregated check its flags and the paths it reports on.

Each refusal case is a file that would otherwise configure nothing while the run
looks configured: a misspelled check, an unknown key, or a value of the wrong type.
"""

import pytest

from tests._helpers import load_hook

mod = load_hook("_cts_config.py", "_cts_config")

MODULES = {"check_retry_loop", "check_curl_retry"}


def _config(tmp_path, text: str):
    (tmp_path / mod.CONFIG_FILE).write_text(text, encoding="utf-8")
    return mod.check_configs(MODULES, tmp_path)


def test_no_file_gives_no_settings(tmp_path) -> None:
    assert mod.check_configs(MODULES, tmp_path) == {}


def test_a_table_names_its_check_by_hook_id_or_module(tmp_path) -> None:
    configs = _config(
        tmp_path,
        '[checks.check-retry-loop]\nargs = ["--wrapper=retry_cmd", "--x"]\n'
        '[checks.check_curl_retry]\nexclude = ["vendor/"]\nfiles = ["src/**"]\n',
    )
    assert configs == {
        "check_retry_loop": mod.CheckConfig(args=("--wrapper=retry_cmd", "--x")),
        "check_curl_retry": mod.CheckConfig(files=("src/**",), exclude=("vendor/",)),
    }


@pytest.mark.parametrize(
    ("files", "exclude", "path", "reported"),
    [
        ((), (), "any/where.sh", True),
        ((), ("vendor/",), "vendor/lib/a.sh", False),
        ((), ("vendor/",), "src/vendor.sh", True),
        ((), ("*.gen.ts",), "deep/dir/x.gen.ts", False),
        (("src/**",), (), "src/a/b.sh", True),
        (("src/**",), (), "lib/a.sh", False),
        (("src/**",), ("src/legacy/",), "src/legacy/a.sh", False),
        ((), ("/top.sh",), "top.sh", False),
        ((), ("/top.sh",), "sub/top.sh", True),
    ],
)
def test_scope_uses_gitignore_patterns(files, exclude, path, reported) -> None:
    config = mod.CheckConfig(files=files, exclude=exclude)
    assert config.in_scope(path) is reported
    assert config.scoped is bool(files or exclude)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('[checks.check-retry-lop]\nargs = ["--x"]\n', "names no check"),
        ('[checks.check-retry-loop]\nflags = ["--x"]\n', "takes one or more of"),
        ('[checks.check-retry-loop]\nargs = "--x"\n', "must be a non-empty list"),
        ("[checks.check-retry-loop]\nargs = [1]\n", "must be a non-empty list"),
        ("[checks.check-retry-loop]\nargs = []\n", "must be a non-empty list"),
        ("[checks.check-retry-loop]\nexclude = []\n", "`exclude` must be a non-empty"),
        ('[checks.check-retry-loop]\nfiles = "src"\n', "`files` must be a non-empty"),
        ('[checks.check-retry-loop]\nexclude = ["!"]\n', "holds a bad pattern"),
        ('[checks.check-retry-loop]\nfiles = ["[z-a]"]\n', "holds a bad pattern"),
        ("[checks.check-retry-loop]\n", "takes one or more of"),
        ("checks.check-retry-loop = 1\n", "takes one or more of"),
        (
            '[check.check-retry-loop]\nargs = ["--x"]\n',
            "unknown top-level key(s): check",
        ),
        ('checks = ["check-retry-loop"]\n', "must be a table of check tables"),
        (
            '[checks.check-retry-loop]\nargs = ["--x"]\n[checks.check_retry_loop]\nargs = ["--y"]\n',
            "a second time",
        ),
        ("[checks\n", "Expected ']' at the end of a table declaration"),
    ],
)
def test_a_file_that_would_configure_nothing_is_refused(tmp_path, text, said) -> None:
    with pytest.raises(mod.ConfigFileError) as refused:
        _config(tmp_path, text)
    assert said in str(refused.value)
