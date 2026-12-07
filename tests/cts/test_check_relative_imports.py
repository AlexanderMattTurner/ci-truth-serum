"""Tests for ci_truth_serum/check_relative_imports.py — the lint that requires every
static relative import/export specifier to resolve to an existing FILE, matching
Node's ESM resolver (no extension guessing, no directory-index fallback), in the
files that the nearest tsconfig.json and package.json put under that resolver.

Drives ``relative_specifiers()`` for the extraction rules, ``violations()`` for
resolution against the real filesystem, and ``main()`` for the argv/exit-code
contract.
"""

import json
import re
import runpy
import subprocess
import sys
from unittest.mock import Mock

import pytest

from tests._helpers import REPO_ROOT, load_hook

mod = load_hook("check_relative_imports.py", "check_relative_imports")


def _specifiers(src: str) -> list[str]:
    return [specifier for _, specifier in mod.relative_specifiers(src, "f.mjs")]


# ── extraction: every syntax form, and nothing that merely looks like one ──
def test_every_static_import_export_form_is_extracted() -> None:
    src = "\n".join(
        [
            'import a from "./a.mjs";',
            'import { b } from "./sub/b.mjs";',
            'import "./side-effect.mjs";',
            'import * as c from "../c.mjs";',
            'export { d } from "./d.mjs";',
            'export * from "./e.mjs";',
            'const f = await import("./f.mjs");',
        ]
    )
    assert _specifiers(src) == [
        "./a.mjs",
        "./sub/b.mjs",
        "./side-effect.mjs",
        "../c.mjs",
        "./d.mjs",
        "./e.mjs",
        "./f.mjs",
    ]


def test_bare_and_subpath_specifiers_are_not_relative() -> None:
    src = "\n".join(
        [
            'import { readFileSync } from "node:fs";',
            'import ts from "typescript";',
            'import y from "#internal";',
            'import z from "./real.mjs";',
        ]
    )
    assert _specifiers(src) == ["./real.mjs"]


# ── runtime_specifiers: what a runtime actually resolves ──────────────────
_TYPE_ONLY_SOURCE = "\n".join(
    [
        'import type { A } from "type-a";',
        'import { type B } from "type-b";',
        'export type { C } from "type-c";',
        'import { type D, e } from "value-e";',
        'import f from "value-f";',
        'const g = require("value-g");',
    ]
)


def test_runtime_specifiers_drop_the_type_only_statements() -> None:
    found = [spec for _, spec in mod.runtime_specifiers(_TYPE_ONLY_SOURCE, "f.ts")]
    assert found == ["value-e", "value-f"]


def test_specifiers_keep_every_statement_the_source_declares() -> None:
    found = [spec for _, spec in mod.specifiers(_TYPE_ONLY_SOURCE, "f.ts")]
    assert found == ["type-a", "type-b", "type-c", "value-e", "value-f"]


def test_require_specifiers_read_the_commonjs_calls() -> None:
    src = "\n".join(
        [
            'const a = require("pkg-a");',
            'const { b } = require("./b.cjs");',
            "const c = require(name);",
            'const d = notRequire("pkg-d");',
            'const e = loader.require("pkg-e");',
        ]
    )
    assert mod.require_specifiers(src, "f.cjs") == [(1, "pkg-a"), (2, "./b.cjs")]


def test_a_relative_looking_path_in_a_string_or_comment_is_not_an_import() -> None:
    src = "\n".join(
        [
            '// import x from "./commented-out.mjs";',
            '/* import y from "./block-comment.mjs"; */',
            'const path = "./data.mjs";',
            "const tpl = `./template.mjs`;",
            'import real from "./real.mjs";',
        ]
    )
    assert _specifiers(src) == ["./real.mjs"]


def test_a_no_substitution_template_specifier_counts() -> None:
    # TypeScript's own resolver reads a plain template literal as a specifier.
    src = "const g = await import(`./g.mjs`);"
    assert _specifiers(src) == ["./g.mjs"]


def test_a_computed_dynamic_import_is_skipped() -> None:
    src = "\n".join(
        [
            "const mod = await import(`./gen/${name}.mjs`);",
            "const other = await import(chosenPath);",
            'const literal = await import("./known.mjs");',
        ]
    )
    assert _specifiers(src) == ["./known.mjs"]


def test_an_escaped_specifier_is_skipped_rather_than_decoded() -> None:
    src = 'import a from "./a\\u002e.mjs";'
    assert _specifiers(src) == []


def test_the_reported_line_is_the_specifiers_own_line() -> None:
    src = '\n\n\nimport a from "./a.mjs";\n\n\nimport b from "./b.mjs";'
    assert mod.relative_specifiers(src, "f.mjs") == [
        (4, "./a.mjs"),
        (7, "./b.mjs"),
    ]


# ── resolution against the real filesystem ─────────────────────────────────
def _write(tmp_path, rel: str, contents: str = "export const x = 1;\n"):
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def test_a_specifier_naming_an_existing_file_resolves_clean(tmp_path) -> None:
    _write(tmp_path, "pkg/inner.mjs")
    _write(tmp_path, "sibling.mjs")
    entry = _write(
        tmp_path,
        "pkg/entry.mjs",
        'import { y } from "./inner.mjs";\nimport { x } from "../sibling.mjs";\n',
    )
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == []


def test_a_specifier_naming_no_file_is_reported(tmp_path) -> None:
    entry = _write(tmp_path, "pkg/entry.mjs", 'import { z } from "./missing.mjs";\n')
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == [1]


def test_an_extensionless_specifier_is_reported() -> None:
    # Node ESM guesses no extension — the exact shape a require-era habit leaves.
    entry = "pkg/entry.mjs"
    src = 'import { y } from "./inner";\n'
    assert mod.violations(src, entry) == [1]


def test_a_specifier_naming_a_directory_is_reported(tmp_path) -> None:
    # Node has no directory-index fallback: ERR_UNSUPPORTED_DIR_IMPORT.
    (tmp_path / "pkg" / "nested").mkdir(parents=True)
    entry = _write(tmp_path, "pkg/entry.mjs", 'import x from "./nested";\n')
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == [1]


def test_a_cache_busting_query_or_fragment_is_stripped_before_resolution(
    tmp_path,
) -> None:
    _write(tmp_path, "pkg/inner.mjs")
    entry = _write(
        tmp_path,
        "pkg/entry.mjs",
        'import { y } from "./inner.mjs?v=2";\nimport { z } from "./inner.mjs#frag";\n',
    )
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == []
    # …and stripping must not make a genuinely missing file look present.
    bad = _write(tmp_path, "pkg/other.mjs", 'import z from "./gone.mjs?v=2";\n')
    assert mod.violations(bad.read_text(encoding="utf-8"), str(bad)) == [1]


def test_the_wrong_depth_dotdot_is_caught(tmp_path) -> None:
    # A file moved one directory deeper kept a `../` that is now one level short.
    _write(tmp_path, "sibling.mjs")
    entry = _write(
        tmp_path,
        "a/b/entry.mjs",
        'import x from "../sibling.mjs";\n',
    )
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == [1]


def test_a_non_js_path_has_no_specifiers_to_check(tmp_path) -> None:
    entry = _write(tmp_path, "notes.txt", 'import x from "./missing.mjs";\n')
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == []


# ── opt-out ─────────────────────────────────────────────────────────────────
def test_opt_out_on_the_import_line() -> None:
    src = 'import z from "./missing.mjs"; // allow-dangling-import: built later\n'
    assert mod.violations(src, "pkg/entry.mjs") == []


def test_opt_out_on_the_line_above() -> None:
    src = '// allow-dangling-import: built later\nimport z from "./missing.mjs";\n'
    assert mod.violations(src, "pkg/entry.mjs") == []


def test_an_opt_out_without_a_reason_does_not_exempt() -> None:
    src = 'import z from "./missing.mjs"; // allow-dangling-import:\n'
    assert mod.violations(src, "pkg/entry.mjs") == [1]


# ── non-vacuity ──────────────────────────────────────────────────────────────
def test_two_missing_specifiers_are_both_flagged() -> None:
    src = 'import a from "./one.mjs";\nimport b from "./two.mjs";\n'
    assert mod.violations(src, "pkg/entry.mjs") == [1, 2]


# ── main: argv/exit-code contract ───────────────────────────────────────────
def test_main_reports_and_exits_nonzero(tmp_path, capsys) -> None:
    entry = _write(tmp_path, "pkg/entry.mjs", 'import z from "./missing.mjs";\n')
    assert mod.main([str(entry)]) == 1
    assert f"{entry}:1:" in capsys.readouterr().err


def test_main_clean_file_exits_zero(tmp_path) -> None:
    _write(tmp_path, "pkg/inner.mjs")
    entry = _write(tmp_path, "pkg/entry.mjs", 'import x from "./inner.mjs";\n')
    assert mod.main([str(entry)]) == 0


def test_empty_argv_exits_2_via_run_file_cli() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "ci_truth_serum.check_relative_imports"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "no files to scan" in proc.stderr


def test_the_script_entrypoint_exits_with_the_main_status(
    tmp_path, monkeypatch
) -> None:
    entry = _write(tmp_path, "pkg/entry.mjs", 'import z from "./missing.mjs";\n')
    monkeypatch.setattr(sys, "argv", ["check_relative_imports", str(entry)])
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(mod.__file__, run_name="__main__")
    assert raised.value.code == 1


# ── which resolver governs a file: tsconfig.json, then package.json ─────────
ESM = '{"type": "module"}'
IMPORT = 'import { y } from "./inner";\n'


def _ts(**options: object) -> str:
    # JSONC on purpose: a comment and a trailing comma, as real configs have.
    return f'// project config\n{{"compilerOptions": {json.dumps(options)},}}\n'


def _extends(*bases: object) -> str:
    return json.dumps({"extends": bases[0] if len(bases) == 1 else bases})


NODENEXT = _ts(module="nodenext")
BUNDLER = _ts(moduleResolution="bundler")
NM = "node_modules"


def _findings(root, monkeypatch, files: dict[str, str | None], entry="src/entry.ts"):
    """Findings for ENTRY in a repo at ROOT/repo that holds FILES. By default
    ENTRY holds IMPORT, `src/inner.ts` exists and package.json is ESM. A `../`
    key is outside the repo, None writes no file, and `{root}` is ROOT."""
    repo = root / "repo"
    default = {"src/inner.ts": "", entry: IMPORT, "package.json": ESM}
    for rel, text in (default | files).items():
        if text is not None:
            _write(repo, rel, text.replace("{root}", str(root)))
    monkeypatch.chdir(repo)
    path = repo / entry
    return mod.violations(path.read_text(encoding="utf-8"), str(path))


# Only node16/nodenext resolution, set or implied by `module`, applies the rule.
ON = [{"moduleResolution": v} for v in ("node16", "NodeNext")]
ON += [{"module": v} for v in ("node16", "node18", "node20", "NodeNext")]
OFF = [{"moduleResolution": v} for v in ("bundler", "node", "node10", "classic")]
OFF += [{"module": v} for v in ("ESNext", "commonjs", "preserve")] + [{}]
OFF += [{"module": "nodenext", "moduleResolution": "bundler"}]


@pytest.mark.parametrize(
    ("options", "expected"), [(o, [1]) for o in ON] + [(o, []) for o in OFF]
)
def test_the_tsconfig_resolution_mode_decides(
    tmp_path, monkeypatch, options, expected
) -> None:
    files = {"tsconfig.json": _ts(**options)}
    assert _findings(tmp_path, monkeypatch, files) == expected


@pytest.mark.parametrize(
    ("configs", "expected"),
    [
        # A relative or absolute path, with `.json` optional.
        (
            {
                "tsconfig.json": _extends("./config/base"),
                "config/base.json": _extends("{root}/deeper.json"),
                "../deeper.json": NODENEXT,
            },
            [1],
        ),
        # The file that extends overrides its base; a later base, an earlier one.
        (
            {
                "tsconfig.json": '{"extends": "./b.json",'
                ' "compilerOptions": {"moduleResolution": "bundler"}}',
                "b.json": NODENEXT,
            },
            [],
        ),
        (
            {
                "tsconfig.json": _extends("./a.json", "./b.json"),
                "a.json": BUNDLER,
                "b.json": _ts(moduleResolution="node16"),
            },
            [1],
        ),
        # A package file, a package, and the `tsconfig` field of a package.
        ({"tsconfig.json": _extends("n/x.json"), f"{NM}/n/x.json": NODENEXT}, [1]),
        ({"tsconfig.json": _extends("n"), f"{NM}/n/tsconfig.json": NODENEXT}, [1]),
        (
            {
                "src/tsconfig.json": _extends("shared"),
                f"{NM}/shared/package.json": '{"tsconfig": "cfg/ts.json"}',
                f"{NM}/shared/cfg/ts.json": NODENEXT,
            },
            [1],
        ),
        # The nearest tsconfig wins; the search stops at the current directory.
        ({"tsconfig.json": NODENEXT, "src/tsconfig.json": BUNDLER}, []),
        ({"../tsconfig.json": BUNDLER}, [1]),
    ],
)
def test_the_tsconfig_chain_decides(tmp_path, monkeypatch, configs, expected) -> None:
    assert _findings(tmp_path, monkeypatch, configs) == expected


REQUIRE_ONLY = 'const a = require("./inner");\nimport("./inner");\n'


@pytest.mark.parametrize(
    ("entry", "files", "expected"),
    [
        # Under nodenext, only an ES module gets the rule.
        ("src/entry.ts", {"tsconfig.json": NODENEXT, "package.json": "{}"}, []),
        ("src/entry.mts", {"tsconfig.json": NODENEXT, "package.json": "{}"}, [1]),
        ("src/entry.cts", {"tsconfig.json": NODENEXT}, []),
        # With no governing tsconfig, Node decides. allowJs makes one govern.
        ("src/entry.js", {}, [1]),
        ("src/entry.cjs", {}, []),
        ("src/entry.mjs", {"package.json": "{}", "tsconfig.json": BUNDLER}, [1]),
        ("src/entry.mjs", {"tsconfig.json": _ts(allowJs=True, module="esnext")}, []),
        # With no "type", Node 22 runs a .js or .ts file with ESM syntax as ESM.
        ("src/entry.js", {"package.json": "{}", "tsconfig.json": BUNDLER}, [1]),
        ("src/entry.ts", {"package.json": None}, [1]),
        ("src/entry.js", {"package.json": "{}", "src/entry.js": REQUIRE_ONLY}, []),
        ("src/entry.js", {"package.json": '{"type": "commonjs"}'}, []),
        ("src/entry.jsx", {"package.json": "{}"}, []),
    ],
)
def test_the_file_format_decides(tmp_path, monkeypatch, entry, files, expected) -> None:
    assert _findings(tmp_path, monkeypatch, files, entry) == expected


@pytest.mark.parametrize(
    ("specifier", "governed", "expected"),
    [
        ("./b.js", True, []),
        # With no tsconfig, Node runs the .ts file, and `./b.js` names no file.
        ("./b.js", False, [1]),
        ("./c.mjs", True, []),
        ("./d.js", True, []),
        ("./e.cjs", True, []),
        ("./b.ts", True, []),
        ("./missing.js", True, [1]),
        ("./b", True, [1]),
    ],
)
def test_typescript_extension_substitution_applies_under_a_governing_tsconfig(
    tmp_path, monkeypatch, specifier, governed, expected
) -> None:
    files = {"src/entry.ts": f'import x from "{specifier}";\n'}
    files |= {"tsconfig.json": NODENEXT if governed else None}
    files |= dict.fromkeys(["src/b.ts", "src/c.mts", "src/d.d.ts", "src/e.cts"], "")
    assert _findings(tmp_path, monkeypatch, files) == expected


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"tsconfig.json": "{ not json"}, "not valid JSON/JSONC"),
        ({"tsconfig.json": "[]"}, "top level is not a JSON object"),
        ({"tsconfig.json": _extends(3)}, "`extends` is not a string"),
        ({"tsconfig.json": _extends("./ok.json", 4), "ok.json": "{}"}, "not a string"),
        ({"tsconfig.json": '{"compilerOptions": []}'}, "is not an object"),
        ({"tsconfig.json": _ts(module=5)}, "`module` is not a string: 5"),
        ({"tsconfig.json": _ts(moduleResolution="x")}, "unknown `moduleResolution`"),
        ({"tsconfig.json": _extends("./missing.json")}, "cannot find the file"),
        ({"tsconfig.json": _extends("@nope/pkg")}, "cannot find the file"),
        # A relative path names a file; only a package can name a directory.
        ({"tsconfig.json": _extends("./c"), "c/tsconfig.json": "{}"}, "cannot find"),
        (
            {
                "tsconfig.json": _extends("./a.json"),
                "a.json": _extends("./b.json"),
                "b.json": _extends("./a.json"),
            },
            "`extends` makes a cycle",
        ),
        ({"tsconfig.json": NODENEXT, "package.json": "{,"}, "not valid JSON/JSONC"),
    ],
)
def test_a_config_that_cannot_be_read_fails_loudly(
    tmp_path, monkeypatch, files, message
) -> None:
    with pytest.raises(mod.ResolverConfigError, match=re.escape(message)) as raised:
        _findings(tmp_path, monkeypatch, files)
    # The message names the config file, so the user knows which one to fix.
    assert str(raised.value).startswith(str(tmp_path))


def test_each_config_is_parsed_once_per_run(tmp_path, monkeypatch) -> None:
    others = ["src/b.ts", "src/deep/c.ts", "d.ts"]
    files = {"tsconfig.json": _extends("./base.json"), "base.json": NODENEXT}
    loads = Mock(wraps=mod.json5.loads)
    monkeypatch.setattr(mod.json5, "loads", loads)
    files |= dict.fromkeys(others, IMPORT)
    assert _findings(tmp_path, monkeypatch, files) == [1]
    assert mod.main([str(tmp_path / "repo" / rel) for rel in others]) == 1
    # tsconfig.json, base.json and package.json: one parse each, for 4 files.
    assert loads.call_count == 3
