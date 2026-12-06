"""Tests for ci_truth_serum/check_relative_imports.py — the lint that requires every
static relative import/export specifier to resolve to an existing FILE, matching
Node's ESM resolver (no extension guessing, no directory-index fallback), in the
files that the nearest tsconfig.json and package.json put under that resolver.

Drives ``relative_specifiers()`` for the extraction rules, ``violations()`` for
resolution against the real filesystem, and ``main()`` for the argv/exit-code
contract.
"""

import re
import runpy
import subprocess
import sys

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
_MODULE_ESM = '{"type": "module"}\n'


def _tree(root, files: dict[str, str]) -> None:
    for rel, contents in files.items():
        _write(root, rel, contents)


def _tsconfig(compiler_options: dict[str, str]) -> str:
    # JSONC on purpose: a comment and trailing commas, as real configs have.
    body = "".join(f'"{key}": "{value}",' for key, value in compiler_options.items())
    return f'// project config\n{{"compilerOptions": {{{body}}},}}\n'


def _extensionless_import_findings(root, entry: str = "src/entry.ts") -> list[int]:
    """Findings for ENTRY, which imports `./inner` (an existing `inner.ts`)."""
    _write(root, "src/inner.ts", "export const y = 1;\n")
    path = _write(root, entry, 'import { y } from "./inner";\n')
    return mod.violations(path.read_text(encoding="utf-8"), str(path))


@pytest.mark.parametrize(
    ("compiler_options", "expected"),
    [
        ({"moduleResolution": "bundler"}, []),
        ({"moduleResolution": "node"}, []),
        ({"moduleResolution": "node10"}, []),
        ({"moduleResolution": "classic"}, []),
        ({"moduleResolution": "node16"}, [1]),
        ({"moduleResolution": "NodeNext"}, [1]),
        # Unset moduleResolution: `module` implies it.
        ({"module": "node16"}, [1]),
        ({"module": "node18"}, [1]),
        ({"module": "node20"}, [1]),
        ({"module": "NodeNext"}, [1]),
        ({"module": "ESNext"}, []),
        ({"module": "commonjs"}, []),
        ({"module": "preserve"}, []),
        ({}, []),
        # An explicit moduleResolution wins over the one `module` implies.
        ({"module": "nodenext", "moduleResolution": "bundler"}, []),
    ],
)
def test_the_tsconfig_resolution_mode_decides_whether_the_rule_applies(
    tmp_path, monkeypatch, compiler_options, expected
) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(
        tmp_path,
        {"tsconfig.json": _tsconfig(compiler_options), "package.json": _MODULE_ESM},
    )
    assert _extensionless_import_findings(tmp_path) == expected


@pytest.mark.parametrize(
    ("entry", "package", "expected"),
    [
        ("src/entry.ts", _MODULE_ESM, [1]),
        # A .ts file in a package with no "type" compiles to CommonJS, and
        # `require` adds the extension.
        ("src/entry.ts", "{}\n", []),
        ("src/entry.mts", "{}\n", [1]),
        ("src/entry.cts", _MODULE_ESM, []),
    ],
)
def test_under_nodenext_only_an_es_module_is_checked(
    tmp_path, monkeypatch, entry, package, expected
) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(
        tmp_path,
        {"tsconfig.json": _tsconfig({"module": "nodenext"}), "package.json": package},
    )
    assert _extensionless_import_findings(tmp_path, entry) == expected


@pytest.mark.parametrize(
    ("configs", "expected"),
    [
        # A relative chain; `.json` is optional on a relative path.
        (
            {
                "tsconfig.json": '{"extends": "./config/base"}',
                "config/base.json": '{"extends": "./deeper.json"}',
                "config/deeper.json": _tsconfig({"moduleResolution": "node16"}),
            },
            [1],
        ),
        # The file that extends overrides its base.
        (
            {
                "tsconfig.json": '{"extends": "./base.json",'
                ' "compilerOptions": {"moduleResolution": "bundler"}}',
                "base.json": _tsconfig({"moduleResolution": "nodenext"}),
            },
            [],
        ),
        # In an array, a later base overrides an earlier one.
        (
            {
                "tsconfig.json": '{"extends": ["./a.json", "./b.json"]}',
                "a.json": _tsconfig({"moduleResolution": "bundler"}),
                "b.json": _tsconfig({"moduleResolution": "node16"}),
            },
            [1],
        ),
        # The Quartz layout: the root config only extends a nested bundler one.
        (
            {
                "tsconfig.json": '{"extends": "./config/typescript/tsconfig.json"}',
                "config/typescript/tsconfig.json": _tsconfig(
                    {"module": "ESNext", "moduleResolution": "bundler"}
                ),
            },
            [],
        ),
        # A package file, a whole package, and a package's `tsconfig` field.
        (
            {
                "tsconfig.json": '{"extends": "@tsconfig/node16/tsconfig.json"}',
                "node_modules/@tsconfig/node16/tsconfig.json": _tsconfig(
                    {"module": "node16"}
                ),
            },
            [1],
        ),
        (
            {
                "tsconfig.json": '{"extends": "@tsconfig/node16"}',
                "node_modules/@tsconfig/node16/package.json": "{}",
                "node_modules/@tsconfig/node16/tsconfig.json": _tsconfig(
                    {"module": "node16"}
                ),
            },
            [1],
        ),
        (
            {
                "tsconfig.json": '{"extends": "shared"}',
                "node_modules/shared/package.json": '{"tsconfig": "cfg/ts.json"}',
                "node_modules/shared/cfg/ts.json": _tsconfig({"module": "nodenext"}),
            },
            [1],
        ),
        # A nested config finds a package in an ancestor's node_modules.
        (
            {
                "src/tsconfig.json": '{"extends": "base-config"}',
                "node_modules/base-config.json": _tsconfig({"module": "node16"}),
            },
            [1],
        ),
    ],
)
def test_the_extends_chain_is_followed(
    tmp_path, monkeypatch, configs, expected
) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(tmp_path, {**configs, "package.json": _MODULE_ESM})
    assert _extensionless_import_findings(tmp_path) == expected


def test_an_absolute_extends_path_is_followed(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    base = _write(tmp_path, "elsewhere/base.json", _tsconfig({"module": "node16"}))
    _tree(
        tmp_path,
        {"tsconfig.json": f'{{"extends": "{base}"}}', "package.json": _MODULE_ESM},
    )
    assert _extensionless_import_findings(tmp_path) == [1]


def test_the_nearest_tsconfig_wins(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(
        tmp_path,
        {
            "tsconfig.json": _tsconfig({"module": "nodenext"}),
            "src/tsconfig.json": _tsconfig({"moduleResolution": "bundler"}),
            "package.json": _MODULE_ESM,
        },
    )
    assert _extensionless_import_findings(tmp_path) == []


def test_a_tsconfig_above_the_current_directory_is_not_read(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    _tree(
        tmp_path,
        {
            "tsconfig.json": _tsconfig({"moduleResolution": "bundler"}),
            "repo/package.json": _MODULE_ESM,
        },
    )
    assert _extensionless_import_findings(repo) == [1]


@pytest.mark.parametrize(
    ("entry", "files", "expected"),
    [
        # No tsconfig: Node runs the file, and package.json gives its format.
        ("src/entry.js", {"package.json": _MODULE_ESM}, [1]),
        ("src/entry.js", {"package.json": "{}"}, []),
        ("src/entry.js", {}, []),
        ("src/entry.mjs", {}, [1]),
        ("src/entry.cjs", {"package.json": _MODULE_ESM}, []),
        # A tsconfig with no allowJs does not govern JavaScript, so Node's rule
        # applies to an .mjs script even under a bundler config...
        (
            "src/entry.mjs",
            {"tsconfig.json": _tsconfig({"moduleResolution": "bundler"})},
            [1],
        ),
        # ...and with allowJs the bundler config governs it.
        (
            "src/entry.mjs",
            {
                "tsconfig.json": '{"compilerOptions": {"allowJs": true,'
                ' "moduleResolution": "bundler"}}'
            },
            [],
        ),
    ],
)
def test_without_a_governing_tsconfig_node_decides(
    tmp_path, monkeypatch, entry, files, expected
) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(tmp_path, files)
    assert _extensionless_import_findings(tmp_path, entry) == expected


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
    monkeypatch.chdir(tmp_path)
    files = {
        "package.json": _MODULE_ESM,
        "src/b.ts": "",
        "src/c.mts": "",
        "src/d.d.ts": "",
        "src/e.cts": "",
    }
    if governed:
        files["tsconfig.json"] = _tsconfig({"module": "nodenext"})
    _tree(tmp_path, files)
    entry = _write(tmp_path, "src/a.ts", f'import x from "{specifier}";\n')
    assert mod.violations(entry.read_text(encoding="utf-8"), str(entry)) == expected


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"tsconfig.json": "{ not json"}, "not valid JSON/JSONC"),
        ({"tsconfig.json": "[]"}, "top level is not a JSON object"),
        ({"tsconfig.json": '{"extends": 3}'}, "`extends` is not a string"),
        (
            {"tsconfig.json": '{"extends": ["./ok.json", 4]}', "ok.json": "{}"},
            "`extends` is not a string",
        ),
        ({"tsconfig.json": '{"compilerOptions": []}'}, "is not an object"),
        ({"tsconfig.json": '{"compilerOptions": {"module": 5}}'}, "not a string: 5"),
        (
            {"tsconfig.json": _tsconfig({"moduleResolution": "node18"})},
            "unknown `moduleResolution`: 'node18'",
        ),
        ({"tsconfig.json": '{"extends": "./missing.json"}'}, "cannot find the file"),
        ({"tsconfig.json": '{"extends": "@nope/pkg"}'}, "cannot find the file"),
        # A relative path names a file; only a package can name a directory.
        (
            {"tsconfig.json": '{"extends": "./cfg"}', "cfg/tsconfig.json": "{}"},
            "cannot find the file",
        ),
        (
            {
                "tsconfig.json": '{"extends": "./a.json"}',
                "a.json": '{"extends": "./b.json"}',
                "b.json": '{"extends": "./a.json"}',
            },
            "`extends` makes a cycle",
        ),
        (
            {"tsconfig.json": _tsconfig({"module": "nodenext"}), "package.json": "{,"},
            "not valid JSON/JSONC",
        ),
    ],
)
def test_a_config_that_cannot_be_read_fails_loudly(
    tmp_path, monkeypatch, files, message
) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(tmp_path, files)
    entry = _write(tmp_path, "src/entry.ts", 'import { y } from "./inner";\n')
    with pytest.raises(mod.ResolverConfigError, match=re.escape(message)) as raised:
        mod.main([str(entry)])
    # The message names the config file, so the user knows which one to fix.
    assert str(raised.value).startswith(str(tmp_path))


def test_each_config_is_parsed_once_per_run(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    _tree(
        tmp_path,
        {
            "tsconfig.json": '{"extends": "./base.json"}',
            "base.json": _tsconfig({"module": "nodenext"}),
            "package.json": _MODULE_ESM,
        },
    )
    entries = [
        _write(tmp_path, rel, 'import { y } from "./gone";\n')
        for rel in ("src/a.ts", "src/b.ts", "src/deep/c.ts", "d.ts")
    ]
    parsed: list[str] = []
    real_loads = mod.json5.loads

    def counting_loads(text: str):
        parsed.append(text)
        return real_loads(text)

    monkeypatch.setattr(mod.json5, "loads", counting_loads)
    assert mod.main([str(entry) for entry in entries]) == 1
    # tsconfig.json, base.json and package.json: one parse each, for 4 files.
    assert len(parsed) == 3
