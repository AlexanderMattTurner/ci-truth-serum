"""Read the events that start a workflow's jobs and the concurrency groups that those jobs use."""

import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cts_workflow import _EXPR_SPAN, unwrap_expression, workflow_triggers  # noqa: E402,I001  # pylint: disable=wrong-import-position


# A concurrency group keyed by any of these is per-ref / per-PR / per-run, so a
# run is only ever superseded by a *newer run of the same ref* — whose own
# reporter then posts the check. Without one of these the group is static and a
# sibling ref's run can cancel this one with no replacement report. Shared by
# the concurrency lints (check_static_concurrency, which flags a static group on
# the decide+always() shape, and check_cancellable_required_check, which flags a
# static *cancellable* group on any required-check-marked workflow) so the
# per-ref definition is one SSOT, not two copies that could drift.
PER_REF_CONCURRENCY_KEYS = (
    "github.ref",
    "github.ref_name",
    "github.head_ref",
    "github.run_id",
    "github.run_number",
    "pull_request.number",
    "github.event.number",
)

# A single-quoted string literal inside an expression; GitHub escapes a quote
# inside one by doubling it. `${{ 'github.ref' }}` is the fixed TEXT
# "github.ref", not a reference to the ref, so a key name found here names
# nothing and the group is static.
_LITERAL_SPAN = re.compile(r"'(?:[^']|'')*'")

# The events that dispatch a run against the ref the run is FOR, so `github.ref`
# and `github.ref_name` name that ref and tell one run from another.
REF_VARYING_EVENTS = frozenset(
    {
        "push",
        "pull_request",  # refs/pull/<n>/merge — one per PR
        "create",
        "workflow_dispatch",  # the ref the caller chose
        "merge_group",
        "release",  # the release tag
    }
)

# The events that pin `github.ref` to ONE string for every run. Most of them get
# the default branch, because the event names no ref of its own.
# `pull_request_target` is the trap in this set: it runs in the BASE repo, so
# `github.ref` is the base branch. Every open PR onto `main` shares
# `refs/heads/main` there, exactly as two scheduled runs do — `github.head_ref`
# and the PR number are the only per-PR keys that event offers.
REF_CONSTANT_EVENTS = frozenset(
    {
        "pull_request_target",
        "issues",
        "issue_comment",
        "schedule",
        "workflow_run",
        "repository_dispatch",
        "check_run",
        "check_suite",
        "status",
        "label",
        "milestone",
        "discussion",
        "discussion_comment",
        "fork",
        "watch",
        "gollum",
        "public",
        "registry_package",
        "page_build",
        "branch_protection_rule",
        "member",
    }
)

# `github.head_ref` is set on a pull-request event and is EMPTY on every other
# event.
HEAD_REF_EVENTS = frozenset({"pull_request", "pull_request_target"})

# The events whose payload carries the pull request, so `…pull_request.number`
# is set. `github.event.number` is the top-level PR number, which only the two
# pull-request events themselves carry.
PR_PAYLOAD_EVENTS = HEAD_REF_EVENTS | {
    "pull_request_review",
    "pull_request_review_comment",
}

# The events this table models at all. An event outside it — a new GitHub event,
# or a `workflow_call` whose context belongs to the CALLER — leaves every key
# UNKNOWN, so the group stays unflagged. An event INSIDE it can still leave one
# key unknown: `deployment` and `deployment_status` are absent because their
# `github.ref` is whatever the deployment named (a branch, a tag, or nothing for
# a raw SHA), and the review events are here for their PR number while their
# `github.ref` falls through to UNKNOWN.
_KNOWN_EVENTS = REF_VARYING_EVENTS | REF_CONSTANT_EVENTS | PR_PAYLOAD_EVENTS

# Contexts that hold one value for the whole workflow. A group made only of
# these is static, whatever the event. The list is short on purpose: an
# unlisted context reads as UNKNOWN below, which keeps the group unflagged.
_CONSTANT_CONTEXTS = frozenset(
    {
        "github.workflow",
        "github.workflow_ref",
        "github.repository",
        "github.repository_owner",
        "github.repository_id",
        "github.event_name",
        "github.job",
        "github.actor",
        "github.action",
    }
)

# How a context behaves on one event: VARYING gives each ref its own group,
# CONSTANT gives every run of that event the same group, EMPTY drops out of an
# `||` chain, and UNKNOWN means this code cannot tell.
_VARYING, _CONSTANT, _EMPTY, _UNKNOWN = "varying", "constant", "empty", "unknown"

# One operand of an `||` chain: a dotted context path, or a single-quoted
# literal (GitHub escapes a quote inside a literal by doubling it).
_CONTEXT_ATOM = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_LITERAL_ATOM = re.compile(r"^'(?:[^']|'')*'$")


def declared_events(doc: object) -> frozenset[str]:
    """The event names a workflow's `on:` declares, for every `on:` spelling: a
    scalar (`on: push`), a list (`on: [push, schedule]`), and a mapping. An
    empty set means the triggers could not be read."""
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        return frozenset({triggers})
    if isinstance(triggers, (list, dict)):
        return frozenset(str(name) for name in triggers)
    return frozenset()


def _atom_state(atom: str, event: str) -> str:
    """How one `||` operand behaves on EVENT."""
    if _LITERAL_ATOM.match(atom):
        return _EMPTY if atom == "''" else _CONSTANT
    if not _CONTEXT_ATOM.match(atom):
        return _UNKNOWN
    if atom in _CONSTANT_CONTEXTS:
        return _CONSTANT
    if atom in ("github.run_id", "github.run_number"):
        return _VARYING  # a fresh value per run, on every event
    if event not in _KNOWN_EVENTS:
        return _UNKNOWN  # an event this table does not model — judge nothing
    if atom in ("github.ref", "github.ref_name"):
        if event in REF_VARYING_EVENTS:
            return _VARYING
        # A known event can still leave the ref unknown: the review events are
        # modelled for their PR number alone. Decline rather than guess.
        return _CONSTANT if event in REF_CONSTANT_EVENTS else _UNKNOWN
    if atom == "github.head_ref":
        return _VARYING if event in HEAD_REF_EVENTS else _EMPTY
    if atom == "github.event.number":
        return _VARYING if event in HEAD_REF_EVENTS else _EMPTY
    if atom.endswith("pull_request.number"):
        return _VARYING if event in PR_PAYLOAD_EVENTS else _EMPTY
    return _UNKNOWN


def _or_atoms(expr: str) -> list[str] | None:
    """The operands of EXPR when it is a plain `||` chain, else None.

    Only the chain shape is recognized. Any other expression — a comparison, a
    function call, `&&`, a parenthesis — returns None, which the caller reads as
    UNKNOWN and leaves alone. This is a recognizer, not a parser of GitHub's
    expression grammar: it either sees the one shape it knows or it declines.
    """
    atoms: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "'":
            quoted = not quoted
        if not quoted and expr.startswith("||", index):
            atoms.append("".join(current))
            current = []
            index += 2
            continue
        current.append(char)
        index += 1
    if quoted:
        return None  # an unterminated literal — the shape is not what it seems
    atoms.append("".join(current))
    stripped = [atom.strip() for atom in atoms]
    if any(not atom for atom in stripped):
        return None
    return stripped


def _span_state(expr: str, event: str) -> str:
    """How one `${{ … }}` span behaves on EVENT. An `||` chain takes the value of
    its FIRST operand that is not empty, so the walk stops on the first operand
    that is set."""
    atoms = _or_atoms(expr)
    if atoms is None:
        return _UNKNOWN
    for atom in atoms:
        state = _atom_state(atom, event)
        if state != _EMPTY:
            return state
    return _CONSTANT  # every operand is empty — the span contributes nothing


def _group_varies_on(group: str, event: str) -> bool:
    """True if GROUP still gives each ref its own value on EVENT."""
    return any(
        _span_state(span.group("expr"), event) in (_VARYING, _UNKNOWN)
        for span in _EXPR_SPAN.finditer(group)
    )


def group_has_per_ref_key(group: str) -> bool:
    """True if GROUP names a per-ref/per-PR/per-run key INSIDE a `${{ … }}`
    expression span. Outside a span the key is a literal: a group named
    `"github.ref-shared"` is one static string for every ref, so a bare
    substring match would fail open exactly on the workflows this guard exists
    to flag."""
    return any(
        key in _LITERAL_SPAN.sub(" ", span.group("expr"))
        for span in _EXPR_SPAN.finditer(group)
        for key in PER_REF_CONCURRENCY_KEYS
    )


def group_collapse_event(group: str, events: Iterable[str]) -> str | None:
    """The first declared event under which GROUP stops naming the ref, else None.

    A key inside the group is not the same as a key that HOLDS a value. GitHub
    leaves `github.head_ref` empty off a pull-request event. GitHub sets
    `github.ref` to the default branch on an event that carries no ref of its
    own, such as `workflow_run`, `issue_comment`, or `schedule`.

    Take the house group `${{ github.workflow }}-${{ github.head_ref ||
    github.ref }}` on a workflow that fires on `pull_request` and on
    `workflow_run`. A pull-request run puts the PR branch in the group. A
    `workflow_run` run puts `refs/heads/main` there, and so does every other
    `workflow_run` run of that workflow. Those runs all share one slot, which is
    the static-group hazard the caller reports.

    Three cases count as varying, so a group is only reported when its collapse
    is certain: an operand this code cannot classify, an expression that is not
    a plain `||` chain, and an event outside the table above.
    """
    return next(iter(group_collapse_events(group, events)), None)


def group_collapse_events(group: str, events: Iterable[str]) -> list[str]:
    """Every declared event under which GROUP stops naming the ref, sorted.

    `group_collapse_event` answers the same question for the first such event.
    A lint that must intersect the collapse set with the events a job can still
    RUN on needs all of them: a group keyed on `${{ github.ref }}` collapses on
    `pull_request_target` and on `schedule` alike, and a job whose `if:` admits
    only the second is still exposed.
    """
    return [event for event in sorted(events) if not _group_varies_on(group, event)]


# The events whose payload carries no `action` field, out of the set the table
# above models. A condition reading `github.event.action` is therefore false on
# each of them, so the condition restricts the job to the complement.
# `merge_group` is NOT one of them: its payload carries `checks_requested`, and
# reading it as actionless would let a per-PR group pass unreported on the merge
# queue, which is the one place a merge-queue run has no PR number at all.
_ACTIONLESS_EVENTS = frozenset(
    {
        "push",
        "create",
        "schedule",
        "workflow_dispatch",
        "fork",
        "gollum",
        "page_build",
        "public",
        "status",
    }
)

# The event of a reusable workflow that another workflow calls. Its `github`
# context is the caller's, so a read of the event name or payload says nothing
# about which event ran it.
CALLED_EVENT = "workflow_call"

# A payload path, and the events whose payload carries its first segment. A
# condition that demands a value from one of these paths is false on every other
# event, which is how a job's `if:` excludes an event without naming it.
_PAYLOAD_EVENTS = (
    ("github.event.pull_request.", PR_PAYLOAD_EVENTS),
    ("github.event.workflow_run.", frozenset({"workflow_run"})),
    ("github.event.action", _KNOWN_EVENTS - _ACTIONLESS_EVENTS),
)

# `github.event_name` compared against a single-quoted literal, either order.
# Case-insensitive on both halves: GitHub compares two strings without regard to
# case, and it reads a context path the same way, so `GITHUB.EVENT_NAME ==
# 'SCHEDULE'` is true on a cron run.
_EVENT_NAME_CMP = re.compile(
    r"^(?:github\.event_name\s*(?P<op1>==|!=)\s*'(?P<lit1>[^']*)'"
    r"|'(?P<lit2>[^']*)'\s*(?P<op2>==|!=)\s*github\.event_name)$",
    re.IGNORECASE,
)

# `contains(fromJSON('["a", "b"]'), <term>)` — the list membership form.
_CONTAINS_FROMJSON = re.compile(
    r"^contains\s*\(\s*fromJSON\s*\(\s*'(?P<json>[^']*)'\s*\)\s*,"
    r"\s*(?P<term>[^,()]+?)\s*\)$",
    re.IGNORECASE,
)

# A payload path demanded to hold a value: `<path> == '<non-empty>'` or
# `<path> == true`. The polarity matters. GitHub reads an absent path as null,
# and `null == false` and `null != 'Bot'` are both TRUE, so only the positive
# form proves the payload is present.
# `github.event.action` compared against a single-quoted literal, either order.
_ACTION_CMP = re.compile(
    r"^(?:github\.event\.action\s*(?P<op1>==|!=)\s*'(?P<lit1>[^']*)'"
    r"|'(?P<lit2>[^']*)'\s*(?P<op2>==|!=)\s*github\.event\.action)$",
    re.IGNORECASE,
)

_PAYLOAD_DEMAND = re.compile(
    r"^(?P<path>github\.event\.[A-Za-z0-9_.-]+)\s*==\s*"
    r"(?:'(?P<lit>[^']+)'|(?P<true>true))$",
    re.IGNORECASE,
)


def _split_top_level(expr: str, operator: str) -> list[str]:
    """EXPR split on OPERATOR, ignoring occurrences inside quotes or parentheses."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    depth = 0
    index = 0
    while index < len(expr):
        char = expr[index]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        if not quoted and depth == 0 and expr.startswith(operator, index):
            parts.append("".join(current))
            current = []
            index += len(operator)
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    return [part.strip() for part in parts]


def _strip_parens(term: str) -> str:
    """TERM with a wrapping pair of parentheses removed, repeatedly.

    `(a) && (b)` opens and closes with a parenthesis but is not wrapped by one
    pair, so the walk below refuses it: the leading `(` must close on the LAST
    character for the pair to wrap the whole term."""
    while term.startswith("(") and term.endswith(")"):
        quoted = False
        depth = 0
        for index, char in enumerate(term):
            if char == "'":
                quoted = not quoted
            elif not quoted and char == "(":
                depth += 1
            elif not quoted and char == ")":
                depth -= 1
                if depth == 0 and index != len(term) - 1:
                    return term  # the opening parenthesis closes early
        if depth != 0:
            return term  # unbalanced — not a shape to strip
        term = term[1:-1].strip()
    return term


def _named_match(literals: Iterable[str], value: str | None) -> bool | None:
    """Whether VALUE is one of LITERALS, matched the way GitHub matches: without
    regard to case. None when VALUE is unknown on this trigger."""
    if value is None:
        return None
    return value.casefold() in {literal.casefold() for literal in literals}


def _term_truth(term: str, trigger: "Trigger") -> bool | None:
    """Whether TERM is true on TRIGGER, or None when this reader cannot tell.

    Three shapes are read: a `github.event_name` or `github.event.action`
    comparison, `contains(fromJSON('[…]'), …)` membership over either, and a
    demand that a payload path hold a value. The payload demand can only prove
    FALSE — an event whose payload has no such path cannot satisfy it — because
    whether the value MATCHES is a runtime fact no static read holds.
    """
    match = _EVENT_NAME_CMP.match(term)
    if match:
        if trigger.event == CALLED_EVENT:
            return None  # a called workflow reads its CALLER's event name
        literal = match.group("lit1") or match.group("lit2") or ""
        equal = _named_match([literal], trigger.event)
        return (
            equal if (match.group("op1") or match.group("op2")) == "==" else not equal
        )

    match = _ACTION_CMP.match(term)
    if match:
        literal = match.group("lit1") or match.group("lit2") or ""
        if trigger.event.casefold() in _ACTIONLESS_EVENTS:
            return (match.group("op1") or match.group("op2")) != "=="
        equal = _named_match([literal], trigger.action)
        if equal is None:
            return None
        return (
            equal if (match.group("op1") or match.group("op2")) == "==" else not equal
        )

    match = _CONTAINS_FROMJSON.match(term)
    if match:
        try:
            members = json.loads(match.group("json"))
        except ValueError:
            return None
        if not isinstance(members, list) or not all(
            isinstance(item, str) and item for item in members
        ):
            return None
        inner = match.group("term").strip().casefold()
        if inner == "github.event_name":
            if trigger.event == CALLED_EVENT:
                return None
            return _named_match(members, trigger.event)
        if inner == "github.event.action":
            if trigger.event.casefold() in _ACTIONLESS_EVENTS:
                return False
            return _named_match(members, trigger.action)
        return _payload_truth(inner, trigger)

    match = _PAYLOAD_DEMAND.match(term)
    if match:
        return _payload_truth(match.group("path").casefold(), trigger)
    return None


def _payload_truth(path: str, trigger: "Trigger") -> bool | None:
    """False when TRIGGER's payload cannot hold PATH at all, else None.

    Never True: the path being present says nothing about the value a demand
    compares it against, so this reader proves absence and nothing else.
    """
    if trigger.event == CALLED_EVENT:
        return None  # a called workflow reads its CALLER's payload
    for prefix, events in _PAYLOAD_EVENTS:
        if path == prefix or path.startswith(prefix):
            return None if trigger.event in events else False
    return None


def _expression_truth(expr: str, trigger: "Trigger") -> bool | None:
    """Whether EXPR is true on TRIGGER, in three-valued logic.

    `&&` is false as soon as one arm is false, whatever the others say; `||` is
    true as soon as one arm is true. Only when no arm settles it does an
    unreadable arm make the whole answer unknown. That asymmetry is the whole
    point: a caller asking "does this job SKIP here" must accept only a definite
    false, and gets one from a single readable arm.
    """
    expr = _strip_parens(expr.strip())
    for operator, decisive in (("||", True), ("&&", False)):
        arms = _split_top_level(expr, operator)
        if len(arms) > 1:
            values = [_expression_truth(arm, trigger) for arm in arms]
            if decisive in values:
                return decisive
            return None if None in values else not decisive
    return _term_truth(expr, trigger)


class Trigger(NamedTuple):
    """One way a workflow can start: an event, and the activity type when the
    workflow declares them. `action` is None when the event carries none, or
    when the workflow names no `types:` filter and GitHub's defaults apply."""

    event: str
    action: str | None = None


# The activity types GitHub sends for a pull-request event when the workflow
# names no `types:` filter of its own.
DEFAULT_PR_ACTIONS = ("opened", "synchronize", "reopened")


def declared_triggers(doc: object) -> list[Trigger]:
    """Every (event, activity type) pair a workflow's `on:` block admits.

    A pull-request event expands to one trigger per activity type, because the
    types are what a job's `if:` most often gates on and what tells a run that
    carries new code from a run that only re-labels the same commit. Every other
    event stays one trigger.
    """
    triggers = workflow_triggers(doc)
    if isinstance(triggers, str):
        names: dict[str, object] = {triggers: None}
    elif isinstance(triggers, list):
        names = {str(name): None for name in triggers}
    elif isinstance(triggers, dict):
        names = {str(name): value for name, value in triggers.items()}
    else:
        return []

    out: list[Trigger] = []
    for event, config in names.items():
        if event not in HEAD_REF_EVENTS:
            out.append(Trigger(event))
            continue
        types = config.get("types") if isinstance(config, dict) else None
        if isinstance(types, str):
            types = [types]  # GitHub normalizes a scalar filter to a one-item list
        if not isinstance(types, list) or not types:
            types = list(DEFAULT_PR_ACTIONS)
        out.extend(Trigger(event, str(action)) for action in types)
    return out


def job_skipped_triggers(
    if_value: object, triggers: Iterable[Trigger]
) -> list[Trigger]:
    """The TRIGGERS on which a job's `if:` is DEFINITELY false, so GitHub skips
    the job.

    Definite is the contract. A condition this reader cannot classify yields no
    entry, so the answer is an under-estimate and a caller that reports on a
    non-empty answer reports only what it can show.
    """
    expression = unwrap_expression(str(if_value or "")).strip()
    if not expression:
        return []  # no condition — the job runs on every trigger
    return [
        trigger
        for trigger in triggers
        if _expression_truth(expression, trigger) is False
    ]


def job_admitted_events(if_value: object, declared: Iterable[str]) -> frozenset[str]:
    """The DECLARED events on which a job's `if:` can still let the job run.

    An event survives when at least one of its triggers is not a definite skip,
    so the answer is an OVER-estimate: a job gated through a
    `needs.<gate>.outputs` value reads as admitting every event.
    """
    events = frozenset(str(name) for name in declared)
    triggers = [
        trigger
        for trigger in declared_triggers({"on": {event: None for event in events}})
        if trigger.event in events
    ]
    skipped = set(job_skipped_triggers(if_value, triggers))
    return frozenset(
        event
        for event in events
        if any(t.event == event and t not in skipped for t in triggers)
    )


def group_separates_triggers(group: str, first: Trigger, second: Trigger) -> bool:
    """True when GROUP is certain to hold different values on the two triggers.

    A span separates them when it reads something the two triggers disagree
    about: the run id (never shared), the event name across two events, the
    activity type across two types, or a key whose STATE differs — empty on one
    event and naming the ref on the other.

    False is the answer that matters and it means "can share": two runs of the
    same pull request, one on `synchronize` and one on `labeled`, put the same
    branch in a `${{ github.head_ref }}` group, so the second run's job takes the
    slot the first one's job is queued in.
    """
    for span in _EXPR_SPAN.finditer(group):
        expr = _LITERAL_SPAN.sub(" ", span.group("expr")).casefold()
        if any(key in expr for key in ("github.run_id", "github.run_number")):
            return True
        if "github.event_name" in expr and first.event != second.event:
            return True
        if "github.event.action" in expr and first.action != second.action:
            return True
        states = (
            _span_state(span.group("expr"), first.event),
            _span_state(span.group("expr"), second.event),
        )
        if _UNKNOWN not in states and states[0] != states[1]:
            return True
    return False


# Contexts that hold one value for every run of one event in one workflow. A
# group read only from these, and from literals, is one slot per event.
# `github.actor` and `github.action` are the whole delta from
# `_CONSTANT_CONTEXTS`: the actor differs between two deliveries of one event,
# and the action id belongs to a step.
_EVENT_CONSTANT_CONTEXTS = _CONSTANT_CONTEXTS - {"github.actor", "github.action"}

# A read of the delivery itself that varies between two runs of EVERY trigger:
# a payload path, the user that caused the run, or the commit it ran on.
# `github.event.action` is left out, because `Trigger` already splits a
# pull-request event by action. So are `repository` and `organization`: they
# hold one value for every run.
_DELIVERY_READ = re.compile(
    r"\bgithub\.(?:event\.(?!action\b|repository\b|organization\b)[A-Za-z_]"
    r"|(?:actor|triggering_actor|sha)\b)",
    re.IGNORECASE,
)

# Reads whose value belongs to the EVENT. Each one varies only on the triggers
# `_event_reads_vary` names: `github.ref` holds one string on every run of
# `REF_CONSTANT_EVENTS`, `github.head_ref` is empty off a pull-request event, and
# `inputs.*` is empty on an event that declares none.
_REF_READ = re.compile(
    r"\bgithub\.(?:ref|ref_name|ref_type|ref_protected)\b", re.IGNORECASE
)
_PR_REF_READ = re.compile(r"\bgithub\.(?:head_ref|base_ref)\b", re.IGNORECASE)
_INPUT_READ = re.compile(r"(?<![\w.])inputs(?:\.|\[)", re.IGNORECASE)

# The events whose runs can carry an input.
_INPUT_EVENTS = frozenset({"workflow_dispatch", CALLED_EVENT})

# A whole term that only asks whether one top-level payload object exists, as in
# `github.event.pull_request` or `github.event.pull_request != null`. The
# trigger fixes which objects the payload carries, so two runs agree on it.
_PRESENCE_TERM = re.compile(
    r"^!?\s*github\.event\.[A-Za-z_]\w*(?:\s*[!=]=\s*null)?$", re.IGNORECASE
)

_RUN_ID_READ = re.compile(r"\bgithub\.run_(?:id|number)\b", re.IGNORECASE)
_RUN_ID_ATOM = re.compile(r"^github\.run_(?:id|number)$", re.IGNORECASE)


def group_is_event_constant(group: str, called: bool = False) -> bool:
    """True when GROUP holds one value for every run of one event.

    Each `${{ … }}` span must be an `||` chain of literals and of the contexts in
    `_EVENT_CONSTANT_CONTEXTS`. Any other span reads as varying, so the answer
    under-reports. CALLED says the event is a called workflow's, whose event
    name is its caller's and so differs between two callers.
    """
    constants = (
        _EVENT_CONSTANT_CONTEXTS - {"github.event_name"}
        if called
        else _EVENT_CONSTANT_CONTEXTS
    )
    for span in _EXPR_SPAN.finditer(group):
        atoms = _or_atoms(span.group("expr"))
        if atoms is None:
            return False
        if not all(
            _LITERAL_ATOM.match(atom) or atom.casefold() in constants for atom in atoms
        ):
            return False
    return True


# What a called workflow reads from its CALLER's context. The event name and
# the action differ between two callers, though `Trigger` cannot split them.
_CALLER_READ = re.compile(r"\bgithub\.event(?:_name\b|\.action\b)", re.IGNORECASE)


def _event_reads_vary(expr: str, event: str) -> bool:
    """Whether EXPR reads a ref or an input that can differ between two runs of
    EVENT. A called workflow reads its caller's ref, so it counts as varying."""
    called = event == CALLED_EVENT
    return (
        (bool(_REF_READ.search(expr)) and (called or event in REF_VARYING_EVENTS))
        or (bool(_PR_REF_READ.search(expr)) and (called or event in HEAD_REF_EVENTS))
        or (bool(_INPUT_READ.search(expr)) and event in _INPUT_EVENTS)
    )


def _reads_varying_delivery(expr: str, event: str) -> bool:
    """Whether EXPR reads delivery data that can differ between two runs of one
    trigger of EVENT. A term that only tests the presence of a payload object
    does not. A called workflow also reads its caller's event name and action."""
    expr = _strip_parens(expr.strip())
    for operator in ("||", "&&"):
        arms = _split_top_level(expr, operator)
        if len(arms) > 1:
            return any(_reads_varying_delivery(arm, event) for arm in arms)
    if _PRESENCE_TERM.match(expr):
        return False
    return (
        bool(_DELIVERY_READ.search(expr))
        or _event_reads_vary(expr, event)
        or (event == CALLED_EVENT and bool(_CALLER_READ.search(expr)))
    )


def job_delivery_split_triggers(
    if_value: object, triggers: Iterable[Trigger]
) -> list[Trigger]:
    """The TRIGGERS on which a job's `if:` reads the delivery and stays undecided.

    On such a trigger one run can serve the job and the next run can skip it.
    Take `if: github.event.label.name == 'go'` on `pull_request` / `labeled`.
    A run for the label `go` serves the job, and a run for the label `wip`
    skips it. A `push` can read `github.ref`, and a `workflow_dispatch` run can
    read `inputs.deploy`. A called workflow can read its caller's event name.
    """
    expression = unwrap_expression(str(if_value or "")).strip()
    text = _LITERAL_SPAN.sub(" ", expression)
    return [
        trigger
        for trigger in triggers
        if _reads_varying_delivery(text, trigger.event)
        and _expression_truth(expression, trigger) is None
    ]


def _operand_truth(operand: str) -> bool | None:
    """Whether an `&&` operand is truthy, or None when this reader cannot tell.

    GitHub reads the empty string as false. A `format()` call whose template
    holds text outside its `{N}` slots always returns a non-empty string.
    """
    operand = _strip_parens(operand.strip())
    if _LITERAL_ATOM.match(operand):
        return operand != "''"
    if _RUN_ID_ATOM.match(operand):
        return True
    template = re.match(
        r"^format\s*\(\s*'(?P<template>(?:[^']|'')*)'", operand, re.IGNORECASE
    )
    if template and re.sub(r"\{\d+\}", "", template.group("template")):
        return True
    return None


class RunIdEscape(NamedTuple):
    """`condition && first || second`, split at its top-level operators."""

    condition: str
    first: str
    second: str


def _run_id_escape(expr: str) -> RunIdEscape | None:
    """The (condition, first, second) parts of `cond && first || second`, when
    exactly one of FIRST and SECOND reads the run id. Any other shape is None."""
    arms = _split_top_level(_strip_parens(expr.strip()), "||")
    if len(arms) != 2:
        return None
    parts = _split_top_level(_strip_parens(arms[0]), "&&")
    if len(parts) < 2:
        return None
    first, second = parts[-1], arms[1]
    reads = [
        bool(_RUN_ID_READ.search(_LITERAL_SPAN.sub(" ", operand)))
        for operand in (first, second)
    ]
    if reads[0] == reads[1]:
        return None
    return RunIdEscape(" && ".join(parts[:-1]), first, second)


def group_has_run_id_escape(group: str) -> bool:
    """True when a span of GROUP chooses between the run id and a shared value.

    The shape is `cond && 'shared' || format('inert-{0}', github.run_id)`.
    """
    return any(
        _run_id_escape(span.group("expr")) for span in _EXPR_SPAN.finditer(group)
    )


def _format_arguments(operand: str) -> list[str] | None:
    """The template and arguments of a `format(...)` OPERAND, else None."""
    match = re.match(r"^format\s*\((?P<args>.*)\)$", operand, re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    return _split_top_level(match.group("args"), ",")


def _operand_is_per_run(operand: str) -> bool:
    """Whether OPERAND evaluates to a value that is new on every run.

    Reading the run id is not enough: `github.run_id && 'constant'` reads it and
    returns the constant. The operand must BE the run id, or a `format()` that
    puts it in a slot, or an `&&` / `||` chain whose selected arm is one. A shape
    this reader cannot settle answers False, so the check under-reports.
    """
    operand = _strip_parens(operand.strip())
    if _RUN_ID_ATOM.match(operand):
        return True
    for operator in ("||", "&&"):
        arms = _split_top_level(operand, operator)
        if len(arms) > 1:
            for arm in arms[:-1]:
                truth = _operand_truth(arm)
                if truth is None:
                    return False
                if truth == (operator == "||"):
                    return _operand_is_per_run(arm)
            return _operand_is_per_run(arms[-1])
    pieces = _format_arguments(operand)
    if not pieces:
        return False
    template = re.match(r"^'(?P<text>(?:[^']|'')*)'$", pieces[0])
    if template is None:
        return False
    slots = {
        int(slot.group("index"))
        for slot in re.finditer(r"\{(?P<index>\d+)\}", template.group("text"))
    }
    return any(
        _operand_is_per_run(pieces[index + 1])
        for index in slots
        if index + 1 < len(pieces)
    )


def group_is_per_run_on(group: str, trigger: Trigger) -> bool:
    """True when a run-id escape in GROUP certainly picks its run-id operand on
    TRIGGER, so every run of that trigger gets a group of its own.

    `cond && '' || <run id>` picks the run id even when `cond` holds, because
    GitHub reads the empty string as false.
    """
    for span in _EXPR_SPAN.finditer(group):
        escape = _run_id_escape(span.group("expr"))
        if escape is None:
            continue
        truth = _expression_truth(escape.condition, trigger)
        if truth is None:
            continue
        chosen = escape.second
        if truth:
            first_truth = _operand_truth(escape.first)
            if first_truth is None:
                continue
            chosen = escape.first if first_truth else escape.second
        if _operand_is_per_run(chosen):
            return True
    return False


def group_is_per_ref(group: str, events: Iterable[str] = ()) -> bool:
    """True if a concurrency `group:` expression names the ref on every event
    EVENTS lists — meaning a superseding run is always the same ref's newer run,
    which re-reports, so the group cannot strand a required check.

    Pass the workflow's declared events (see `declared_events`) to get the
    second half of the question answered: a key that is EMPTY or fixed on one of
    those events collapses the group to a static string for every run of that
    event. With no events the key's presence is all that is judged.
    """
    if not group_has_per_ref_key(group):
        return False
    return group_collapse_event(group, events) is None


def static_group_reason(group: str, events: Iterable[str]) -> str:
    """The opening sentence a concurrency lint reports for a static GROUP.

    One SSOT: both lints describe the same group with the same words, and a
    group that goes static only on one of its events names that event.
    """
    collapsed = (
        group_collapse_event(group, events) if group_has_per_ref_key(group) else None
    )
    if collapsed is None:
        return (
            "workflow-level concurrency.group is static (no github.ref / "
            "github.head_ref key)."
        )
    return (
        "workflow-level concurrency.group collapses to one static string on a "
        f"'{collapsed}' run. Its per-ref key is empty or fixed on that event, so "
        f"every '{collapsed}' run of this workflow shares one slot."
    )


def group_of(conc: object) -> object:
    """The group expression of a `concurrency:` value: the mapping's `group`
    key, or the scalar shorthand itself. GitHub treats `concurrency: <expr>` as
    `concurrency: {group: <expr>, cancel-in-progress: false}`."""
    if isinstance(conc, dict):
        return conc.get("group")
    return conc


def concurrency_line(text: str) -> int:
    """Return the 1-based line number of the top-level `concurrency:` key, plain
    or quoted, or 1 when the text has none (the fallback anchor). Shared by the concurrency
    lints so their `::error line=` annotations agree byte-for-byte."""
    for num, line in enumerate(text.splitlines(), 1):
        if re.match(r"""^(?P<q>["']?)concurrency(?P=q)\s*:""", line):
            return num
    return 1


def job_concurrency_line(block: tuple[int, str] | None, fallback: int) -> int:
    """The 1-based line of a job's `concurrency:` key within its source BLOCK
    (from `_job_blocks`), else FALLBACK. Scoping the scan to the job's own block
    anchors the annotation on the offending job, not a sibling's block."""
    if block is None:
        return fallback
    start, body = block
    for offset, line in enumerate(body.splitlines()):
        if re.match(r"^\s+concurrency\s*:", line):
            return start + offset
    return fallback
