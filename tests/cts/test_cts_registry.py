"""Tests for ci_truth_serum/_cts_registry.py, the metadata SSOT for the checks this pack
ships: their tiers and their topic tags.

The contract tests pin the registry to `.pre-commit-hooks.yaml` and to the README.
"""

import yaml

from tests._helpers import REPO_ROOT, load_hook

reg = load_hook("_cts_registry.py", "_cts_registry")

MANIFEST = yaml.safe_load(
    (REPO_ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
)
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

# The tag that matches each `name:` prefix. `opinionated` and `extra` name a tier, not
# a topic, so they are absent.
PREFIX_TAG = {
    "honesty": "honesty",
    "identity": "supply-chain",
    "security": "security",
}


def test_every_check_carries_at_least_one_tag():
    untagged = [c.module for c in reg.CHECKS if not c.tags]
    assert untagged == []


def test_every_tag_is_in_the_closed_vocabulary():
    unknown = {t for c in reg.CHECKS for t in c.tags} - reg.TAGS
    assert unknown == set()


def test_every_vocabulary_tag_has_a_member():
    """A tag with no check is a selector that resolves to an empty run."""
    unused = reg.TAGS - {t for c in reg.CHECKS for t in c.tags}
    assert unused == set()


def test_modules_are_unique():
    modules = [c.module for c in reg.CHECKS]
    assert len(modules) == len(set(modules))


def test_hook_id_is_the_module_in_kebab_case():
    check = next(c for c in reg.CHECKS if c.module == "check_pinned_base_images")
    assert check.hook_id == "check-pinned-base-images"


def test_every_registered_check_has_a_hook_in_the_manifest():
    ids = {h["id"] for h in MANIFEST}
    missing = [c.hook_id for c in reg.CHECKS if c.hook_id not in ids]
    assert missing == []


def test_the_name_prefix_and_the_tag_agree():
    """The manifest's `name:` prefix and the registry's tag state the same category."""
    by_id = {c.hook_id: c for c in reg.CHECKS}
    checked = 0
    for hook in MANIFEST:
        check = by_id.get(hook["id"])
        prefix = hook["name"].split(":", 1)[0]
        if check is None or prefix not in PREFIX_TAG:
            continue
        assert PREFIX_TAG[prefix] in check.tags, hook["id"]
        checked += 1
    # Non-vacuity: those three prefixes are exactly the Tier 1 hooks.
    assert checked == len(reg.TIERS["1"])


def test_tiers_partition_the_registry():
    assert sum(len(v) for v in reg.TIERS.values()) == len(reg.CHECKS)
    assert set(reg.TIERS) == {"1", "2", "extras"}


def test_tier_members_keep_their_registry_kind():
    kinds = {(c.module, c.kind) for c in reg.CHECKS}
    assert {m for members in reg.TIERS.values() for m in members} == kinds


def test_by_tag_returns_the_carriers_only():
    security = {c.module for c in reg.by_tag("security")}
    assert "check_trusted_base" in security
    assert "check_doc_line_refs" not in security


def test_a_check_can_carry_several_tags():
    """Tags are multi-label, so check_token_fallback is both secrets and security."""
    token = next(c for c in reg.CHECKS if c.module == "check_token_fallback")
    assert {"secrets", "security"} <= token.tags


def test_the_readme_documents_every_tag():
    undocumented = [t for t in sorted(reg.TAGS) if f"`{t}`" not in README]
    assert undocumented == []
