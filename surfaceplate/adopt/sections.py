"""Turning answers into profile fragments. Pure functions: no prompting, no I/O, no defaults.

Every function here takes a flat dict of answers - keyed by the `FieldSpec.id`s that `plan.py`
declared for that section - and returns the piece of `governance/application-profile.yaml` it
fills. `wizard.py` assembles the fragments; `render.py` writes them out.

**Why this module stopped asking questions (`DR-36`).** Until Phase 2 these were `ask_*` functions
that called a `Prompt` one question at a time. That coupled three separable things: which questions
exist (now `plan.py`), how they get asked (now `tui/` and `interview.py`), and what shape the answers
take (here). Splitting them is what makes the binding rule provable rather than merely asserted:
because these functions are pure and total, `tests/test_provenance.py` can feed every free-text
field a unique sentinel, assemble a whole profile, and assert that **every string in the result is
either sentinel-derived or on an explicit allow-list of things the tool contributes**.

That allow-list is the honest statement of what this wizard writes on its own behalf, and adding to
it is a code-review event. It is a strictly stronger guarantee than the old `ScriptedPrompt` gave:
this repository's own test file records that the old one "only objects to a call it wasn't given an
answer for, never to a value written without any call" - which is exactly how `F32`/`ACT-022`
(rationale text invented for seven controls and gates) escaped every scripted test it had.
"""

from __future__ import annotations

import datetime as _dt

from surfaceplate.adopt import catalogue, plan

# Values this module supplies on nobody's behalf but the framework's. Every one of these appears in
# `tests/test_provenance.py`'s allow-list, and that test fails if this module writes a string that
# is neither one of these nor traceable to an answer.
SCHEMA_VERSION = "1.0"
# `F108`: this once carried `SCANNER_NOTES = "Blocking."`, written under every adopter's scanner
# unasked. Whether the step can fail the build is `SP047`'s to establish; the tool no longer says so.
DECISION_REQUIRED = "required"

# `ACT-032`. The two enforcement mechanisms that need no tooling an adopter may not have: the
# history audit is the checker's own, and review is a human reading a diff. This was already the
# field's default and already what `defaults.py` computed, so deriving it removes a prompt rather
# than a choice. A repository with CI may well want `ci` here, and edits the written profile to say
# so - which is what the run's closing message tells them.
DERIVED_ENFORCEMENT = ["history_audit", "review"]

# `F156` / `DR-83`, extended by `F157` / `DR-84`. A repository whose hook is installed - its own
# delegating to the gate (`chained`), or this standard's directly (`installed`) - has a local hook
# that genuinely gates its staged changes, and the profile may honestly say so. Claiming
# `local_hook` is what makes `SP038` engage at all: every hook check is gated on a gate claiming
# it, so a profile that never claims it is never checked.
#
# **Never for `declined`.** `--no-hooks` has no local hook and must not claim one -
# `check_conformance` says why in its own words: *"claiming an inactive control is worse than not
# claiming it"*.
#
# Safe to claim only because `DR-84` fixed `SP038` first: before that, claiming this failed every
# adopter's CI 30 days after install, because a fresh clone has no hook by construction and the
# check reported that absence as a negative rather than as something it could not establish.
LOCAL_HOOK_ENFORCEMENT = ["history_audit", "local_hook", "review"]
HOOKS_WITH_A_LOCAL_GATE = ("installed", "chained")

# The path this standard installs its gate at. Held here rather than imported from the checker so
# `adopt` keeps working where the checker is not importable; `tests/check_code_registers.py`
# compares the two so they cannot drift (`DR-48`'s discipline).
HOOK_TARGET = ".githooks/pre-commit"


def build_mode(answers: dict) -> dict:
    """Session state, not profile content - the chosen register is never written to disk."""
    return {"mode": answers["mode"]}


def build_identity(answers: dict) -> dict:
    return {
        "application_id": answers["application_id"],
        "display_name": answers["display_name"],
        "owner": answers["owner"],
    }


def build_stack(answers: dict) -> dict:
    return {
        "stack": {"language": answers["language"]},
        "builds_user_interface": bool(answers["builds_user_interface"]),
    }


def build_risk(answers: dict) -> dict:
    """`DR-50` (2): the two reliance answers are written under `risk`, so the reason a level was
    chosen is recorded rather than asked and discarded (the review's code item 18)."""
    out = {
        "risk_profile": answers["risk_profile"],
        "materiality_definition": answers["materiality_definition"],
        "data_classification": answers["data_classification"],
    }
    if "relied_on_outside_team" in answers or "material_quantitative_output" in answers:
        out["risk"] = {
            "relied_on_outside_team": bool(answers.get("relied_on_outside_team")),
            "material_quantitative_output": bool(answers.get("material_quantitative_output")),
        }
    return out


def _rules():
    try:
        from surfaceplate import rules
    except ImportError:  # imported flat, with the payload directory itself on the path
        import rules  # type: ignore[no-redef]
    return rules


def build_level(answers: dict) -> dict:
    return {"conformance_level": answers["conformance_level"]}


def build_controls(answers: dict, *, level: str) -> dict:
    """Baseline controls, the scanner, and every control this profile declares.

    A control at the level's floor is written because the level requires it - it is never offered
    as a tick box, exactly as a level-mandatory gate's status is never offered as a choice. Above
    the floor it is written only when a human ticked it in `above_floor`. Either way its *rationale*
    is always answered, never supplied here.

    `ACT-032` replaced eight separate `<control>.declared` booleans with that one list. The older
    per-control key is still honoured, because a saved draft or a script written against the
    previous shape supplies it and silently dropping a declared control would lose an answer a human
    gave.
    """
    baseline_controls: dict = {}
    for control_id in plan.BASELINE_CONTROL_IDS:
        baseline_controls[control_id] = {
            "decision": DECISION_REQUIRED,
            "rationale": answers[f"{control_id}.rationale"],
        }

    baseline_controls["secret_hygiene"]["scanner"] = {
        "name": answers["scanner.name"],
        "wired_in": [answers["scanner.wired_in"]],
    }

    floor = catalogue.CONFORMANCE_LEVELS[level]
    control_decisions: dict = {}
    for control_id in sorted(catalogue.CONFORMANCE_LEVELS["full"]):
        ticked = answers.get("above_floor") or ()
        if isinstance(ticked, str):
            ticked = [c.strip() for c in ticked.split(",") if c.strip()]
        declared = (
            control_id in floor
            or control_id in ticked
            or bool(answers.get(f"{control_id}.declared"))
        )
        if not declared:
            continue
        # `F132` / `DR-73`. This function is PURE - the same answers always produce the same
        # profile, which is what makes `--answers` replay deterministic and the matrix's report
        # comparable. So the waiver cannot be a fresh scan of the repository here; it arrives as
        # the absence of the answer `plan.controls_plan` did not ask for.
        #
        # Gated on `rules.WAIVABLE_CONTROLS` rather than applied to every control, deliberately.
        # A missing rationale for anything else is a bug in the plan and must go on raising
        # `KeyError` loudly, because a control that vanishes quietly is the worst outcome
        # available here - the profile would simply not mention a control the level requires.
        if control_id not in answers and f"{control_id}.rationale" not in answers:
            if control_id in _rules().WAIVABLE_CONTROLS:
                continue
        entry: dict = {
            "decision": DECISION_REQUIRED,
            "rationale": answers[f"{control_id}.rationale"],
        }
        reference = answers.get(f"{control_id}.implementation_reference")
        if reference:
            entry["implementation_reference"] = reference
        control_decisions[control_id] = entry

    return {"baseline_controls": baseline_controls, "control_decisions": control_decisions}


def _enforcement_list(value: object) -> list[str]:
    """`enforcement` is a fixed schema enum, and since `DR-38` it is answered by ticking boxes, so
    it arrives as a list. A string is still accepted and split: it is what every profile written
    before that change contains, and what a hand-written script may still supply."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return [str(item) for item in value]


def build_gate(spec: plan.GateSpec, answers: dict, *, hooks: str = "") -> dict:
    """One gate's entry, from the answers given for it.

    `answers` is keyed without the gate-id prefix - `{"status": ..., "artefact": ...}` - so this
    function is testable against a single gate in isolation.

    `hooks` is the install record's own value (`F156`), not an answer, and defaults to the
    pre-`DR-83` behaviour so an unscanned caller is unchanged.
    """
    if spec.mandatory:
        status = "required"
    elif spec.auto_status:
        status = spec.auto_status
    else:
        status = answers["status"]

    if status == "required":
        paths = answers["paths"]
        return {
            "id": spec.id,
            "status": "required",
            # `ACT-032`: derived, not asked. Each of these four was a consequence of an answer
            # already given, and asking for it made the adopter restate something the framework or
            # their own earlier answer had already settled. An answer is still honoured when one is
            # supplied - a saved draft written before this change carries all four.
            # `F51`: **no fallback.** This read `answers.get(...) or date.today()`, which meant a
            # missing answer and an answer of today produced the same profile - so the tool setting
            # the date on the human's behalf was not observable in the output. The field is asked
            # again; if it is absent the profile carries what was given, and `_verify` and the
            # schema report the absence rather than this line papering over it.
            "effective_from": answers.get("effective_from", ""),
            "precondition": {
                "artefacts": [answers["artefact"]],
                # The framework's own sentence for this gate, which the gate screen already prints
                # directly above the box that used to ask the adopter to paraphrase it.
                "description": (
                    answers.get("precondition_description")
                    or catalogue.GATE_CATALOGUE[spec.id]
                ),
            },
            "gated_activity": {
                "paths": [paths],
                "description": (
                    answers.get("gated_description") or f"Changes under {paths}."
                ),
            },
            "enforcement": _enforcement_list(
                answers.get("enforcement")
                or (LOCAL_HOOK_ENFORCEMENT if hooks in HOOKS_WITH_A_LOCAL_GATE else DERIVED_ENFORCEMENT)
            ),
        }

    if status == "deferred":
        return {
            "id": spec.id,
            "status": "deferred",
            "owner": answers["owner"],
            "revisit_by": answers["revisit_by"],
            "rationale": answers["rationale"],
        }

    return {"id": spec.id, "status": "not_applicable", "rationale": answers["rationale"]}


def build_gates(answers: dict, *, level: str, builds_ui: bool, mode: str, hooks: str = "") -> list[dict]:
    """Every gate this run asked about, in catalogue order.

    Walks the same `plan.gate_plan` the screens walked, so a gate the plan did not include cannot
    appear here and a gate it did include cannot be silently dropped.
    """
    gates = []
    for spec in plan.gate_plan(level=level, builds_ui=builds_ui, mode=mode):
        prefix = f"{spec.id}."
        gate_answers = {
            key[len(prefix):]: value for key, value in answers.items() if key.startswith(prefix)
        }
        gates.append(build_gate(spec, gate_answers, hooks=hooks))
    return gates


def build_adoption(
    answers: dict,
    *,
    framework_version: str,
    framework_digest: str,
    adoption_date: str | None = None,
) -> dict:
    """`adoption_date` is today's date (or the run's pinned date when supplied), and
    `framework_version`/`framework_digest` come from the install record - the three values in this
    profile the tool legitimately supplies, each named in the provenance allow-list rather than
    left to be noticed."""
    result: dict = {
        "framework_version": framework_version,
        "framework_digest": framework_digest,
        "adoption_date": adoption_date or _dt.date.today().isoformat(),
        "review_by": answers["review_by"],
        "framework_maintainer": answers["framework_maintainer"],
        "repository_classification": answers["repository_classification"],
        "decision_record_id": answers["decision_record_id"],
        "adoption_status": answers["adoption_status"],
        "independent_validator": (
            answers["independent_validator"] if answers.get("needs_validator") else None
        ),
        # v1: `control_decisions` offers `required` only, so there is nothing to defer. Disclosed
        # in `DR-32` and untouched by Phase 2.
        "deferrals": [],
    }
    # The KEY is absent when there is no rationale, not present-with-null: the schema does not
    # require this field outside blocked/deferred, so an absent key is the correct representation -
    # unlike `independent_validator`, which the schema types as [string, "null"].
    if answers.get("status_rationale"):
        result["status_rationale"] = answers["status_rationale"]
    # `F156` / `DR-83`: a `--chain` install declares the delegation, so the checker can verify it.
    # `delegates_to` is DERIVED - it is the path this standard installs its gate at, not a choice -
    # and only the rationale is the adopter's. Without the declaration `SP038` has nothing to
    # check, and the arrangement they deliberately chose is invisible to their own profile.
    if answers.get("hook_chain_rationale"):
        result["hook_chain"] = {
            "delegates_to": HOOK_TARGET,
            "rationale": answers["hook_chain_rationale"],
        }
    return result


def build_wrap(answers: dict) -> dict:
    # `None` is no roles, not the word "None" (the review's code item 16).
    raw = answers.get("human_roles")
    roles = [line.strip() for line in str(raw if raw is not None else "").splitlines() if line.strip()]
    return {
        "human_roles": roles,
        "release_route": answers["release_route"],
        "exclusions": [],
    }


def build_profile(
    state: dict,
    *,
    framework_version: str,
    framework_digest: str,
    hooks: str = "",
    adoption_date: str | None = None,
) -> dict:
    """The whole profile, from every section's answers. Pure - the same state always produces the
    same dict, apart from `adoption_date`, which defaults to today's when omitted."""
    level = state["level"]["conformance_level"]
    builds_ui = bool(state["stack"]["builds_user_interface"])
    mode = state["mode"]["mode"]

    identity = build_identity(state["identity"])
    stack = build_stack(state["stack"])
    risk = build_risk(state["risk"])
    controls = build_controls(state["controls"], level=level)
    # `F157` / `DR-84`: supplied by the caller from ONE scan, exactly as `framework_version` and
    # `framework_digest` are. `build_profile` stays pure - same inputs, same output - which is what
    # `DR-73` protects for `build_controls`: it forbids a fresh scan INSIDE the builder, not a fact
    # handed to it. A chained install is still recognisable from its rationale, so a replayed
    # record with no `hooks` supplied behaves as it did under `DR-83`.
    if not hooks and (state.get("adoption") or {}).get("hook_chain_rationale"):
        hooks = "chained"
    gates = build_gates(state["gates"], level=level, builds_ui=builds_ui, mode=mode, hooks=hooks)
    adoption = build_adoption(
        state["adoption"],
        framework_version=framework_version,
        framework_digest=framework_digest,
        adoption_date=adoption_date,
    )
    wrap = build_wrap(state["wrap"])

    return {
        "schema_version": SCHEMA_VERSION,
        **identity,
        **stack,
        **risk,
        "conformance_level": level,
        "adoption": adoption,
        **controls,
        "prerequisites": gates,
        **wrap,
    }
