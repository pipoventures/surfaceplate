#!/usr/bin/env python3
"""Surfaceplate - conformance checker.

Stack-neutral. Runs on any repository that has installed the standard, in CI or
locally, with nothing but Python. Schema validation additionally requires
``PyYAML`` and ``jsonschema``; the shipped workflow installs both.

This file is vendored into an adopting repository at ``.standards/check_conformance.py``
by ``install_standard.py`` and is itself covered by the integrity check, so a
repository cannot quietly weaken its own gate without that being visible.

Exit codes:
    0  conformance satisfied, or only graced findings within an unexpired window
    1  conformance failed
    2  the checker could not run (misuse, unreadable repository)
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# `DR-48`: the date rules, the identifier pattern, the placeholder pattern and "a named path is
# tracked by git" live once, in `rules.py` beside this file, and the wizard's validators import
# the same module. Imported as a sibling in every context this checker runs in: as
# `surfaceplate.check_conformance`, flat with this directory on `sys.path`, and vendored under
# `.standards/` where it is run as a script.
try:
    from . import rules
except ImportError:  # no parent package: run as a script, or imported flat
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import rules

# --- Fixed contract with adopting repositories -------------------------------
# These paths are part of the published standard. Changing one is a breaking
# change for every adopting repository, not a refactor.

VENDOR_DIR = ".standards"
INSTALL_RECORD = f"{VENDOR_DIR}/INSTALL.json"
PROFILE_PATH = "governance/application-profile.yaml"
COPILOT_INSTRUCTIONS = ".github/copilot-instructions.md"
# The neutral canonical instruction file (DR-30). Checked on the same terms as the Copilot one:
# the block must be present and must match what was installed. The file itself belongs to the
# adopter - only what sits between the markers is the standard's.
AGENTS_FILE = "AGENTS.md"
WORKFLOW_PATH = ".github/workflows/standards-conformance.yml"
SCHEMA_PATH = f"{VENDOR_DIR}/schemas/application-profile.schema.yaml"
EXCEPTION_SCHEMA_PATH = f"{VENDOR_DIR}/schemas/gate-exception.schema.yaml"
# The hook the standard ships. Named here so SP038 can ask whether the hook Git will
# actually run is THIS one, rather than merely whether some hook exists (F28).
HOOK_TARGET = ".githooks/pre-commit"

# DR-66. A repository whose hooks already run from somewhere else may declare a delegation
# (`adoption.hook_chain`) and keep it. Comparing the active hook's digest against the shipped
# gate cannot verify that: a correct delegating hook is a DIFFERENT file by construction, so
# the digest test fails every honest chain and passes none.
#
# So the chain is verified BY EFFECT instead. The checker runs the hook Git will actually run
# with PROBE_ENV set; the shipped gate, seeing it, execs the checker with `--probe`, which
# prints PROBE_TOKEN and exits without checking anything. The token coming back establishes
# that the path Git takes ARRIVES at this standard's gate - which is the property `local_hook`
# claims, and the one a textual reference to the gate's path would not establish.
#
# Its ceiling, stated rather than implied: this detects a chain that does not REACH the gate.
# It does not detect an adopter who deliberately echoes the token, and is not meant to - the
# token is a constant in a public repository. That is the same ceiling the rest of this
# framework declares: detection, not prevention. An adopter willing to forge the probe could
# equally just not claim the gate.
PROBE_ENV = "SURFACEPLATE_HOOK_PROBE"
PROBE_TOKEN = "surfaceplate-hook-probe-ok"
# A hook that hangs must not hang the conformance check. Generous enough for an interpreter
# start on a cold cache, short enough that a wedged hook is a finding rather than a stall.
PROBE_TIMEOUT_SECONDS = 30

BLOCK_BEGIN = "<!-- BEGIN SURFACEPLATE -->"
BLOCK_END = "<!-- END SURFACEPLATE -->"

# The grace window may never exceed this many days from the recorded install
# date, regardless of what the install record claims. Editing `grace_expires`
# by hand therefore does not buy an indefinite exemption.
MAX_GRACE_DAYS = 30

# A profile describes a repository at a point in time. Repositories move; profiles
# do not move themselves. `adoption.review_by` is the date by which a human must
# re-read the profile and confirm it still describes reality.
#
# The horizon is capped for the same reason the grace window is: without a cap, an
# adopter could set `review_by` to 2099 and the control would be decorative.
MAX_REVIEW_HORIZON_DAYS = rules.MAX_REVIEW_HORIZON_DAYS
# `DR-67`: the agent channels, from the module both sides import rather than restated here.
AGENT_CHANNELS = rules.AGENT_CHANNELS
REVIEW_WARN_DAYS = 30
DEFAULT_REVIEW_INTERVAL_DAYS = 180

# What makes an artefact "still a template". Token-based, and deliberately NOT
# pattern-based on angle brackets.
#
# An earlier version also matched `<[a-z0-9_\- ]{1,30}>`, on the theory that an unfilled
# slot looks like `<your-org>`. Measured against this repository it produced seven matches
# across six files and not one of them was a placeholder: two numbering conventions, a
# command template inside `core/PREREQUISITE_GATES.md` itself, a CLI usage line, and a
# historical URN form. Three of the six files were normative documents this framework
# publishes, so the same spurious failure reached any adopter whose governed artefact
# happened to contain a usage line — on a gate that is a floor at `standard`.
#
# It was removed rather than narrowed because the distinction it needed to draw is not
# available at this level: an unfilled slot `<your-org>` and a metavariable
# `<schema-file-name>` are lexically identical. Recorded as F14, decided in DR-17.
#
# Nothing detectable was lost. Every template this framework ships that carried an
# angle-bracket slot also carries `replace-me`, so file-level detection is unchanged. The
# audit that produced this change also found two templates carrying neither — a false
# negative — and they now carry `replace-me` for the same reason.
#
# tests/test_install_and_check.py pins both directions: a genuinely unfilled artefact is
# still caught, and notation is not. Do not re-add a shape-based branch here without a
# seen-to-fail case showing it separates the two.
PLACEHOLDER_PATTERN = rules.PLACEHOLDER_PATTERN

# Controls this checker actually verifies against the repository, as opposed to verifying
# that they were declared. DR-25 records the architecture by which the rest join them; each
# later packet moves one control into this set and the reporting shrinks accordingly.
#
# `documentation_authority` qualifies indirectly: the `authority_map` gate checks the artefact
# it depends on, so a repository cannot declare it and produce nothing.
VERIFIED_CONTROLS: set[str] = {
    "documentation_authority",  # pattern D - the authority_map gate, plus SP052
    "dependency_lock",          # pattern A - SP051
    "assurance_findings",       # pattern A - SP051
    "deterministic_tests",      # pattern B - SP053
    "contract_tests",           # pattern B - SP053
    "overrides",                # pattern C - SP055/SP056
    "method_registry",          # pattern C - SP055/SP056
    "run_lineage",              # pattern C - SP055/SP056
    "provenance",               # pattern C - SP055/SP056
    # `F53`: this set omitted `secret_hygiene`, which `check_secret_hygiene` genuinely verifies -
    # `SP046` reports a control declared with no scanner named, `SP047` a scanner wired where it
    # cannot fail the build. By this set's own definition above ("verifies AGAINST THE REPOSITORY,
    # as opposed to verifying that they were declared") it qualified all along, so the checker was
    # under-reporting what it checks. Found while building the profile's verified/declared labels
    # from this set - a label derived from it would have called a checked control trusted.
    "secret_hygiene",           # SP046/SP047 - a scanner is named and non-bypassably wired
}

# The controls each level requires, mirroring core/CONFORMANCE_LEVELS.md. A level is a
# floor, not a ceiling: an application may require more, never fewer.
CONFORMANCE_LEVELS: dict[str, set[str]] = {
    "essential": {"dependency_lock"},
    "standard": {
        "dependency_lock",
        "deterministic_tests",
        "contract_tests",
        "documentation_authority",
    },
    "full": {
        "dependency_lock",
        "deterministic_tests",
        "contract_tests",
        "documentation_authority",
        "provenance",
        "run_lineage",
        "method_registry",
        "overrides",
        "assurance_findings",
    },
}


# --- Prerequisite gates ------------------------------------------------------
#
# A gate is a rule of the shape "artefact X must exist before activity Y may begin".
# See core/PREREQUISITE_GATES.md for the catalogue in full.
#
# Enforcement has two local layers. The installed pre-commit hook checks the index before
# a commit is created. `git commit --no-verify` can bypass it, so the history audit remains
# the durable backstop: no repository state containing a violation can pass this check
# afterwards, whenever it runs.

GATE_CATALOGUE: dict[str, str] = {
    # design and user interface
    "component_library": "A component library must contain a component before a screen uses it.",
    "design_authority": "A design policy and screen templates must exist before UI code is written.",
    "options_before_build": "Alternatives must be documented and one selected before a designed surface is built.",
    "prerequisite_state_ui": "A screen must not present its main workflow until its data prerequisite is satisfied.",
    # work and decisions
    "work_registration": "No work begins until it is registered as an identified activity.",
    "work_contract": "A written work contract must exist before AI-assisted implementation starts.",
    "risk_classification": "A change must be classified for risk before implementation, not after.",
    "decision_before_implementation": "A decision record must exist before implementation of a material change begins.",
    "register_currency": "The work register and its generated views must be current before handover.",
    # documentation authority
    "authority_map": "A machine-readable map of which document governs which path must exist.",
    "authority_same_change": "A change to a governed path must update its controlling document in the same change.",
    # tests and evidence
    "test_convention": "New tests must follow the repository's declared naming and location standard.",
    "regression_before_merge": "Named regression suites must pass before a change to critical logic merges.",
    "equivalence_evidence": "A performance or refactoring change on a critical path must ship evidence results are unchanged.",
    # data
    "data_source_lifecycle": "A data source must pass its validation and approval lifecycle before it is selectable.",
    "output_validation_before_external_use": "Generated outputs must be validated and reviewed before use outside the delivery team.",
    # dependencies and release
    "dependency_output_delta": "A dependency change able to move outputs requires delta evidence and review before merge.",
    "records_before_release": "The change and decision records required by the risk class must exist before release preparation.",
    "change_record_before_completion": "A change record must exist before a change is treated as complete.",
}

# Gates each level requires to be decided 'required'. As with control_decisions, a level
# is a floor: an application may require more, never fewer.
LEVEL_REQUIRED_GATES: dict[str, set[str]] = {
    "essential": {"work_registration"},
    "standard": {
        "work_registration",
        "authority_map",
        "decision_before_implementation",
        "change_record_before_completion",
    },
    "full": {
        "work_registration",
        "authority_map",
        "decision_before_implementation",
        "change_record_before_completion",
        "authority_same_change",
        "regression_before_merge",
        "equivalence_evidence",
        "data_source_lifecycle",
        "output_validation_before_external_use",
        "dependency_output_delta",
        "records_before_release",
    },
}

# Levels at which every catalogue gate must at least be DECLARED - required, deferred or
# not_applicable, each with a reason. Silence is not a decision: a repository with no user
# interface should say so, not omit the question.
LEVELS_REQUIRING_FULL_DECLARATION = {"standard", "full"}

GATE_STATUSES = {"required", "deferred", "not_applicable"}

# The interface gates. These are a floor at `standard` and `full` for any repository that
# declares it builds a user interface. They cannot be `deferred`: a repository that builds
# screens either has decided its component library, design policy and page templates, or is
# building screens without having decided them. There is no third state worth recording.
#
# The floor is conditional rather than absolute because the checker cannot tell whether a
# repository has a user interface, and an unconditional requirement would leave a headless
# service able to conform only by declaring paths it does not have. So the repository
# declares the fact, in one field, and the declaration is a claim a human can falsify in
# seconds - which is a better control than a rationale nobody reads.
DESIGN_GATES = {
    "component_library",
    "design_authority",
    "options_before_build",
    "prerequisite_state_ui",
}

EXCEPTIONS_DIR = "governance/exceptions"
MAX_HISTORY_COMMITS = 2000

STANDARD_HOOKS_PATH = ".githooks"


class Finding:
    """A single conformance finding."""

    def __init__(self, code: str, title: str, detail: str, remedy: str, graceable: bool) -> None:
        self.code = code
        self.title = title
        self.detail = detail
        self.remedy = remedy
        self.graceable = graceable
        # `DR-69` surface 5, `DR-77`. Looked up from the registry rather than passed, so none of
        # the 100-odd `Finding(...)` constructions in this file changes and none can be built
        # with a topic that disagrees with the registry. `None` is impossible in practice -
        # `check_code_registers.py` fails when an emitted code has no entry - and is still handled
        # rather than asserted, because a checker that raises inside its own reporting is worse
        # than one that reports a finding without a subject.
        self.topic = rules.SP_TOPICS.get(code)
        self.topic_name = rules.TOPIC_NAMES.get(self.topic) if self.topic else None

    def render(self) -> str:
        return (
            f"  [{self.code}] {self.title}\n"
            f"        what: {self.detail}\n"
            f"        fix : {self.remedy}"
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalise(text: str) -> str:
    """Line-ending agnostic. A Windows checkout must not fail an integrity check."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


class DuplicateKeyError(ValueError):
    """A YAML mapping names the same key twice (`DR-89`, `F179`).

    YAML forbids it; PyYAML's `safe_load` accepts it and keeps the LAST value without a word,
    so the document the checker evaluates is not the one its author wrote, and the discarded
    declaration is invisible to every tool that reads it. `F179` is this repository's own
    profile carrying two `adoption.hook_chain` blocks for five days, the stale one winning.
    """


_UNIQUE_KEY_LOADER: Any = None


def unique_key_loader() -> Any:
    """`yaml.SafeLoader`, refusing a repeated key in any mapping. Requires PyYAML."""
    global _UNIQUE_KEY_LOADER
    if _UNIQUE_KEY_LOADER is None:
        import yaml

        class UniqueKeyLoader(yaml.SafeLoader):
            def construct_mapping(self, node: Any, deep: bool = False) -> Any:
                # Only the keys written in THIS mapping. A merge key (`<<`) supplies defaults
                # that an explicit key may override - that is YAML's intended use of it, not
                # a duplicate - so the merge is left to SafeLoader, which flattens it after.
                if isinstance(node, yaml.MappingNode):
                    seen: dict[Any, int] = {}
                    for key_node, _ in node.value:
                        if key_node.tag == "tag:yaml.org,2002:merge":
                            continue
                        key = self.construct_object(key_node, deep=deep)
                        try:
                            first = seen.get(key)
                        except TypeError:
                            continue  # unhashable; SafeLoader raises its own error for it
                        line = key_node.start_mark.line + 1
                        if first is not None:
                            raise DuplicateKeyError(
                                f"key {key!r} appears twice in one mapping, at line {first} and "
                                f"line {line}; only the value at line {line} would be read"
                            )
                        seen[key] = line
                return super().construct_mapping(node, deep=deep)

        _UNIQUE_KEY_LOADER = UniqueKeyLoader
    return _UNIQUE_KEY_LOADER


def parse_yaml(stream: Any) -> Any:
    """Every YAML file an adopter authors is read through here, so none is read last-wins."""
    import yaml

    return rules.dates_as_strings(yaml.load(stream, Loader=unique_key_loader()))  # noqa: S506 - SafeLoader subclass


def is_duplicate_key(error: str | None) -> bool:
    return bool(error) and f"{DuplicateKeyError.__name__}: " in error


def duplicate_key_finding(rel: str, error: str) -> Finding:
    """`SP061`: raised in place of a site's own unreadable-file code when that is the cause."""
    return Finding(
        "SP061",
        f"'{rel}' repeats a key, so part of it would be silently discarded",
        error[error.index(f"{DuplicateKeyError.__name__}: "):],
        "Keep one of the two and delete the other. YAML forbids a repeated key; a lenient "
        "parser keeps the last and drops the first without a word, so whichever you meant, "
        "nothing that reads this file can tell.",
        graceable=False,
    )


def add_once(findings: list[Finding], finding: Finding) -> None:
    """Append unless an identical finding is already reported - one file read by two checks."""
    if not any((f.code, f.title, f.detail) == (finding.code, finding.title, finding.detail)
               for f in findings):
        findings.append(finding)


def load_yaml(path: Path) -> tuple[Any, str | None]:
    try:
        import yaml  # noqa: F401 - imported to report its absence distinctly
    except ImportError:
        return None, "PyYAML is not installed"
    try:
        with path.open("r", encoding="utf-8") as handle:
            return parse_yaml(handle), None
    except Exception as exc:  # noqa: BLE001 - report any parse failure verbatim
        return None, f"{type(exc).__name__}: {exc}"


# --- Individual checks -------------------------------------------------------


def check_install_record(repo: Path, findings: list[Finding]) -> dict | None:
    record_path = repo / INSTALL_RECORD
    if not record_path.is_file():
        findings.append(
            Finding(
                "SP001",
                "Surfaceplate is not installed",
                f"{INSTALL_RECORD} is missing.",
                # `F154`: this said "Run install_standard.py from the surfaceplate repository",
                # which names an internal script a pip adopter does not have and sends them to a
                # clone they may have no reason to make. The command is the one the tool installs.
                "Run: surfaceplate install --target <this repository>",
                graceable=False,
            )
        )
        return None
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        findings.append(
            Finding(
                "SP002",
                "The install record is unreadable",
                f"{INSTALL_RECORD}: {type(exc).__name__}: {exc}",
                "Re-run the installer to regenerate the install record.",
                graceable=False,
            )
        )
        return None

    for field in ("standard_version", "installed_at", "files"):
        if field not in record:
            findings.append(
                Finding(
                    "SP003",
                    "The install record is incomplete",
                    f"{INSTALL_RECORD} has no '{field}' field.",
                    "Re-run the installer to regenerate the install record.",
                    graceable=False,
                )
            )
            return None
    return record


def check_integrity(repo: Path, record: dict, findings: list[Finding]) -> None:
    """Every standard-owned file must be present and byte-identical to what was installed.

    F9: the remediation text below names a VERSION. It used to say "re-run the installer" with
    nothing scoping which installer. That advice is correct only if the operator's checkout is a
    fixed artefact they have not moved - `install_standard.repo_root()` resolves the source to
    wherever the running script sits, `build_payload` re-hashes from that source every run, and
    the run REWRITES the record rather than restoring toward the previous one. Under any ambient
    or upgradeable installer the same sentence restores different bytes and calls it a repair.
    """
    version_hint = record.get("standard_version") or "the version in .standards/INSTALL.json"
    missing: list[str] = []
    modified: list[str] = []
    for rel, expected in sorted(record.get("files", {}).items()):
        path = repo / rel
        if not path.is_file():
            missing.append(rel)
            continue
        try:
            actual = sha256_text(normalise(path.read_text(encoding="utf-8")))
        except UnicodeDecodeError:
            actual = sha256_file(path)
        if actual != expected:
            modified.append(rel)

    if missing:
        findings.append(
            Finding(
                "SP004",
                "Standard-owned files have been deleted",
                "; ".join(missing),
                f"Re-run the installer FROM VERSION {version_hint} to restore them, or record "
                "an approved override. The version matters: the installer rewrites this record "
                "from whatever source it is run from, so a different version restores different "
                "bytes and calls it a repair.",
                graceable=False,
            )
        )
    if modified:
        findings.append(
            Finding(
                "SP005",
                "Standard-owned files have been modified locally",
                "; ".join(modified),
                (
                    f"Revert the local edits and re-run the installer FROM VERSION "
                    f"{version_hint} - the version recorded in this repository's install "
                    "record. Running a different version does not restore these files; it "
                    "installs that version's files and rewrites the record to match, which "
                    "reads as a repair and is an upgrade. If the change is genuinely needed, "
                    "raise it against the standard so every repository gets it."
                ),
                graceable=False,
            )
        )
    if os.name != "nt":
        non_executable = [
            rel
            for rel in record.get("executable_files", [])
            if (repo / rel).is_file() and not os.access(repo / rel, os.X_OK)
        ]
        if non_executable:
            findings.append(
                Finding(
                    "SP005",
                    "Standard-owned hook files are not executable",
                    "; ".join(non_executable),
                    "Re-run the installer, then preserve the executable bit in Git with "
                    "'git update-index --chmod=+x <path>'.",
                    graceable=False,
                )
            )


def check_conformance_block(repo: Path, record: dict, findings: list[Finding]) -> None:
    """The managed block, in every file the installer maintains one in (DR-30).

    Was Copilot-only, because the block was. F29: a block delivered solely to
    .github/copilot-instructions.md reaches an agent that reads it and nobody else, and the file
    the checker was policing was one the agent doing the work never loads.
    """
    # DR-67. A repository that declined a channel does not have that channel's file, and
    # demanding it would turn a recorded choice into a finding. AGENTS.md is agent-neutral and
    # is always required; absent an `agents` key the record predates the choice and means all.
    chosen = record.get("agents")
    targets = [AGENTS_FILE]
    if not isinstance(chosen, list) or "copilot" in chosen:
        targets.insert(0, COPILOT_INSTRUCTIONS)
    for rel in targets:
        path = repo / rel
        if not path.is_file():
            findings.append(
                Finding(
                    "SP006",
                    f"No agent instruction file at {rel}",
                    f"{rel} is missing.",
                    "Re-run the installer; it creates the file and inserts the conformance block.",
                    graceable=False,
                )
            )
            continue

        text = normalise(path.read_text(encoding="utf-8"))
        if BLOCK_BEGIN not in text or BLOCK_END not in text:
            findings.append(
                Finding(
                    "SP007",
                    f"The conformance block is absent from {rel}",
                    f"{rel} has no {BLOCK_BEGIN} / {BLOCK_END} markers.",
                    "Re-run the installer. It inserts the block without touching your own "
                    "content.",
                    graceable=False,
                )
            )
            continue

        body = text.split(BLOCK_BEGIN, 1)[1].split(BLOCK_END, 1)[0]
        expected = record.get("conformance_block_digest")
        if expected and sha256_text(body.strip()) != expected:
            findings.append(
                Finding(
                    "SP008",
                    f"The conformance block in {rel} has been altered",
                    f"The content between the markers in {rel} does not match the installed "
                    "standard.",
                    "Restore it by re-running the installer. Your own content outside the "
                    "markers is left untouched.",
                    graceable=False,
                )
            )


def check_workflow(repo: Path, findings: list[Finding]) -> None:
    if not (repo / WORKFLOW_PATH).is_file():
        findings.append(
            Finding(
                "SP009",
                "The conformance workflow is not present",
                f"{WORKFLOW_PATH} is missing.",
                "Re-run the installer.",
                graceable=False,
            )
        )


def check_profile(repo: Path, findings: list[Finding]) -> dict | None:
    path = repo / PROFILE_PATH
    if not path.is_file():
        findings.append(
            Finding(
                "SP010",
                "No application profile",
                f"{PROFILE_PATH} is missing.",
                f"Copy {VENDOR_DIR}/templates/application-profile.yaml to {PROFILE_PATH} and "
                "complete it.",
                graceable=True,
            )
        )
        return None

    data, error = load_yaml(path)
    if error:
        findings.append(
            duplicate_key_finding(PROFILE_PATH, error) if is_duplicate_key(error) else
            Finding(
                "SP011",
                "The application profile could not be read",
                f"{PROFILE_PATH}: {error}",
                "Fix the YAML, or install PyYAML if that is what is missing.",
                graceable=False,
            )
        )
        return None
    if not isinstance(data, dict):
        findings.append(
            Finding(
                "SP012",
                "The application profile is not a mapping",
                f"{PROFILE_PATH} parsed as {type(data).__name__}.",
                "The profile must be a YAML mapping. See the template.",
                graceable=False,
            )
        )
        return None
    return data


def check_profile_schema(repo: Path, profile: dict, findings: list[Finding]) -> None:
    schema_file = repo / SCHEMA_PATH
    if not schema_file.is_file():
        findings.append(
            Finding(
                "SP013",
                "The application profile schema is not vendored",
                f"{SCHEMA_PATH} is missing.",
                "Re-run the installer.",
                graceable=False,
            )
        )
        return

    schema, error = load_yaml(schema_file)
    if error:
        findings.append(
            Finding(
                "SP014",
                "The schema could not be read",
                f"{SCHEMA_PATH}: {error}",
                "Install PyYAML, or re-run the installer if the file is corrupt.",
                graceable=False,
            )
        )
        return

    try:
        import jsonschema
    except ImportError:
        findings.append(
            Finding(
                "SP015",
                "Schema validation could not be performed",
                "The 'jsonschema' package is not installed, so the application profile was not "
                "validated. This is an absence of evidence, not evidence of conformance.",
                "pip install jsonschema pyyaml",
                graceable=False,
            )
        )
        return

    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(profile), key=lambda e: list(e.path))
    for err in errors[:20]:
        location = "/".join(str(p) for p in err.path) or "(root)"
        findings.append(
            Finding(
                "SP016",
                "The application profile does not satisfy the control contract",
                f"at {location}: {err.message}",
                "Correct the profile. See the worked examples in examples/.",
                graceable=True,
            )
        )
    if len(errors) > 20:
        findings.append(
            Finding(
                "SP016",
                "Further schema errors were suppressed",
                f"{len(errors) - 20} additional errors not shown.",
                "Fix the reported errors and re-run.",
                graceable=True,
            )
        )


def check_profile_semantics(
    profile: dict,
    findings: list[Finding],
    today: _dt.date,
    notes: list[str],
    waived: frozenset[str] = frozenset(),
) -> None:
    """Cross-field rules that JSON Schema cannot express.

    `waived` names controls whose LEVEL FLOOR does not apply to this repository, derived from the
    repository itself rather than declared in the profile (`DR-73`). It lifts `SP021`/`SP022` only.
    A control the adopter decides `required` anyway is still checked exactly as before - the
    waiver removes an obligation, never a check.
    """
    level = profile.get("conformance_level")
    if level not in CONFORMANCE_LEVELS:
        findings.append(
            Finding(
                "SP017",
                "The declared conformance level is not recognised",
                f"conformance_level = {level!r}.",
                f"Set it to one of: {', '.join(CONFORMANCE_LEVELS)}. "
                "See core/CONFORMANCE_LEVELS.md.",
                graceable=True,
            )
        )
    else:
        # The declared level's controls must all be present and decided `required`.
        # Without this, a repository could claim `full` while deciding nothing - the
        # level would be a label rather than a commitment.
        decisions = profile.get("control_decisions")
        decisions = decisions if isinstance(decisions, dict) else {}
        for control_id in sorted(CONFORMANCE_LEVELS[level]):
            entry = decisions.get(control_id)
            # `DR-73`: the floor does not apply where the repository cannot satisfy it for a
            # reason this checker established for itself. Reported, never silent - a control
            # that stops applying without saying so is indistinguishable from one nobody noticed.
            if control_id in waived and entry is None:
                continue
            if entry is None:
                findings.append(
                    Finding(
                        "SP021",
                        f"Conformance level '{level}' is overclaimed",
                        f"it requires control '{control_id}', which is absent from "
                        "control_decisions.",
                        (
                            f"Decide '{control_id}' as required and name what implements it."
                            if level == "essential"
                            else f"Either decide '{control_id}' as required, or declare a lower "
                            "level."
                        )
                        + " See core/CONFORMANCE_LEVELS.md."
                        + (
                            " This repository tracks a dependency manifest, so the "
                            "DR-73 waiver does not apply to it."
                            if control_id == "dependency_lock"
                            else ""
                        ),
                        graceable=True,
                    )
                )
            elif not isinstance(entry, dict) or entry.get("decision") != "required":
                found = entry.get("decision") if isinstance(entry, dict) else entry
                findings.append(
                    Finding(
                        "SP022",
                        f"Conformance level '{level}' is overclaimed",
                        f"it requires control '{control_id}' to be 'required', found {found!r}.",
                        f"Either decide '{control_id}' as required, or declare a lower level.",
                        graceable=True,
                    )
                )

        # Every control decided `deferred` must be owned and dated, not merely dropped.
        deferred = {
            cid
            for cid, entry in decisions.items()
            if isinstance(entry, dict) and entry.get("decision") == "deferred"
        }
        adoption_block = profile.get("adoption")
        recorded = {
            d.get("control_id")
            for d in (adoption_block.get("deferrals") or [])
            if isinstance(d, dict)
        } if isinstance(adoption_block, dict) else set()
        unowned = sorted(deferred - recorded)
        if unowned:
            findings.append(
                Finding(
                    "SP023",
                    "Controls were deferred without an owner or a revisit date",
                    f"deferred but absent from adoption.deferrals: {', '.join(unowned)}.",
                    "Add each to adoption.deferrals with a rationale, an owner, and a revisit_by "
                    "date. A deferral nobody owns is an exclusion.",
                    graceable=True,
                )
            )

    adoption = profile.get("adoption")
    if not isinstance(adoption, dict):
        findings.append(
            Finding(
                "SP018",
                "The profile records no adoption metadata",
                "The 'adoption' block is missing.",
                "Complete the adoption block: version, digest, date, maintainer, classification.",
                graceable=True,
            )
        )
    else:
        status = adoption.get("adoption_status")
        if status in ("blocked", "deferred") and not adoption.get("status_rationale"):
            findings.append(
                Finding(
                    "SP019",
                    "An incomplete adoption carries no rationale",
                    f"adoption_status is '{status}' with no status_rationale.",
                    "State why adoption is blocked or deferred, and what would unblock it.",
                    graceable=False,
                )
            )
        check_profile_review(adoption, findings, today, notes)

    # Unfilled template placeholders mean the profile was installed, not adopted.
    #
    # ONE FIELD IS EXCLUDED, and F25 is why. A placeholder-scan exemption (DR-22) must state why an
    # artefact legitimately contains one of these tokens - which means quoting it. Scanning that
    # rationale made declaring an exemption fail the profile, so the remedy for the defect could
    # not be used without causing it. Found in Plyego, not here: this repository's own exemptions
    # describe the tokens without reproducing them, so the trap was invisible from inside.
    #
    # The exclusion is deliberately one field rather than one record: the `artefact` path beside it
    # is still scanned, as is every other rationale in the profile - a gate's, a deferral's, a
    # control decision's. Those have no reason to quote a placeholder and every reason to be caught
    # carrying one.
    #
    # What it costs: a rationale reading only "TODO" now passes. That is DR-22's already-recorded
    # limitation - nothing checks that a rationale is a real one - and is not new here.
    EXEMPT_FROM_PROFILE_SCAN = re.compile(r"^placeholder_scan_exemptions\[\d+\]\.rationale$")
    placeholders: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]")
        elif isinstance(node, str) and PLACEHOLDER_PATTERN.search(node):
            if EXEMPT_FROM_PROFILE_SCAN.match(path):
                return
            placeholders.append(f"{path} = {node!r}")

    walk(profile, "")
    if placeholders:
        findings.append(
            Finding(
                "SP020",
                "The application profile still contains template placeholders",
                "; ".join(placeholders[:10])
                + (f" (and {len(placeholders) - 10} more)" if len(placeholders) > 10 else ""),
                "Replace every placeholder with a real value. A profile of placeholders records "
                "nothing.",
                graceable=True,
            )
        )


# --- Grace window ------------------------------------------------------------


def check_profile_review(
    adoption: dict,
    findings: list[Finding],
    today: _dt.date,
    notes: list[str],
) -> None:
    """The profile must carry a live review date.

    A profile is a snapshot of a judgement. Nothing in an integrity check can tell
    that a repository has outgrown the level it declared: the files are intact, the
    schema is satisfied, and the claim is simply no longer true. A dated review is
    the only thing that forces a human back to the question.
    """
    raw = adoption.get("review_by")
    if raw is None:
        findings.append(
            Finding(
                "SP024",
                "The profile records no review date",
                "adoption.review_by is absent.",
                "Add 'review_by: YYYY-MM-DD' to the adoption block - the date by which someone "
                f"must confirm this profile still describes the repository. "
                f"{DEFAULT_REVIEW_INTERVAL_DAYS} days is the suggested interval.",
                graceable=True,
            )
        )
        return

    state, review_by = rules.review_by_state(raw, today)
    if state == "unreadable" or review_by is None:
        findings.append(
            Finding(
                "SP024",
                "The profile review date is unreadable",
                f"adoption.review_by is {raw!r}, which is not an ISO date.",
                "Use the YYYY-MM-DD form, for example '2027-02-15'.",
                graceable=True,
            )
        )
        return

    if state == "beyond_horizon":
        findings.append(
            Finding(
                "SP026",
                "The profile review date is beyond the permitted horizon",
                f"adoption.review_by is {review_by.isoformat()}, more than "
                f"{MAX_REVIEW_HORIZON_DAYS} days away.",
                f"Set a review date within {MAX_REVIEW_HORIZON_DAYS} days. A review deferred "
                "indefinitely is not a review.",
                graceable=False,
            )
        )
        return

    if state == "overdue":
        overdue = (today - review_by).days
        findings.append(
            Finding(
                "SP025",
                "The application profile is overdue for review",
                f"adoption.review_by was {review_by.isoformat()}, {overdue} day(s) ago.",
                "Re-read the profile. Confirm the conformance level, the materiality definition "
                "and the control decisions still describe this repository, record the outcome in "
                "the decision record, then set the next review_by date.",
                graceable=True,
            )
        )
        return

    remaining = (review_by - today).days
    if remaining <= REVIEW_WARN_DAYS:
        notes.append(
            f"The application profile is due for review on {review_by.isoformat()} "
            f"({remaining} day(s) away). This check will fail once that date passes."
        )


# Ways a step's exit code stops reaching the job. Narrow on purpose: each of these
# discards a non-zero status outright. `|| echo` is here because it is not hypothetical -
# see the run cited in DR-18.
NEUTRALISING_SUFFIXES = (
    "|| true", "|| :", "|| exit 0", "|| echo",
    # `F160`: a scanner told to report success is disarmed as surely as one whose status is
    # swallowed by the shell. `--exit-code 0` is how gitleaks does it, and the step that carried
    # it in a real adopter's workflow was named `Run gitleaks (report-only - exit-code 0)` - the
    # intent was never hidden; nothing was looking for it.
    "--exit-code 0", "--exit-code=0",
)


def shell_commands(run: str) -> list[str]:
    """The commands in a `run:` block, with backslash continuations JOINED (`F160`).

    `SP047` scanned `run.splitlines()`, and a long shell command is conventionally written across
    several of them:

        ./gitleaks detect \\
          --source . \\
          --exit-code 0 \\
          --verbose

    The line naming the scanner carries no neutralising token and the line carrying one does not
    name the scanner, so a disarmed scan written the normal way was invisible to the check that
    exists to find it. Verified on a real adopter's workflow: `--exit-code 0` present, `SP047`
    silent.
    """
    joined: list[str] = []
    buffer = ""
    for raw in run.splitlines():
        line = raw.strip()
        if line.endswith("\\"):
            buffer += line[:-1].rstrip() + " "
            continue
        joined.append((buffer + line).strip())
        buffer = ""
    if buffer.strip():
        joined.append(buffer.strip())
    return [line for line in joined if line]

# `F160`. Shell separators, so a line can be split into the commands it actually runs.
_COMMAND_BREAK = re.compile(r"\|\||&&|;|\||\$\(|\)|`")
# `VAR=value cmd` - an assignment prefix is not the command.
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def line_invokes(line: str, scanner: str) -> bool:
    """Does this line RUN the scanner, as opposed to merely naming it? (`F160`)

    `SP047` asked whether the scanner's name appeared anywhere on a line that also carried a
    neutralising suffix. On a real adopter's workflow that flagged this:

        count="$(python3 -c "... json.load(open('gitleaks-report.json')) ..." 2>/dev/null || echo 0)"

    which runs **python3**, reads a report, and defaults the count to zero when the report is
    absent. The scanner's name is in a *filename*; the `|| echo` guards a missing file. The step
    was reported as a scan command that discards its exit code, and it is not a scan command.

    That is `DR-74`'s rule - a check may not report a negative it was not in a position to
    establish - and the position it lacked was knowing which command the line runs.

    So the line is split into its commands and the scanner must BE one of them. A name inside a
    filename, a quoted message or a comment is not an invocation.
    """
    for segment in _COMMAND_BREAK.split(line):
        for token in segment.split():
            if _ASSIGNMENT.match(token) or token.startswith(("-", "<", ">", "2>")):
                continue
            # The first real token of a command segment is the command. `./gitleaks` and
            # `/usr/local/bin/gitleaks` are both the scanner; `gitleaks-report.json` is not.
            command = token.strip("\"'").rsplit("/", 1)[-1].lower()
            if command in (scanner.lower(), f"{scanner.lower()}.exe"):
                return True
            break  # this segment runs something else; try the next one
    return False


def step_mentions(step: dict, scanner: str) -> bool:
    """Whether a workflow step invokes the named scanner."""
    haystack = " ".join(
        str(step.get(key, "")) for key in ("uses", "run", "name", "id")
    ).lower()
    return scanner.lower() in haystack


def report_declined_hook(record: dict, notes: list[str]) -> None:
    """Say, on every run, when the pre-commit hook was declined at install (F27, DR-29).

    Declining is PERMITTED, not a defect: the hook is one enforcement route of three, and SP038
    fires only when a gate actually claims `local_hook`. A repository with its own hook system
    may keep it and rely on history_audit and review.

    But it must not be silent. Without this line nothing anywhere distinguishes "staged changes
    are gated before they are committed" from "nothing gates them" - the two summarise
    identically, in the profile and in a passing check alike. That is the shape the machine-wide
    delegation hook on the maintainer's own machine was written to prevent, in its own words:
    "the gate reads as present because the file is still on disk, while git never calls it."

    Absent means installed, so a record written before 0.17.0 reads correctly and says nothing.
    """
    if not isinstance(record, dict) or record.get("hooks") != "declined":
        return
    notes.append(
        "the pre-commit hook was declined at install: nothing checks staged changes before they "
        "are committed, and this repository relies on history_audit and review. A gate that "
        "claims local_hook enforcement anyway is still a finding (SP038)."
    )


def report_narrowed_agents(record: dict, notes: list[str]) -> None:
    """Say, on every run, which agent channels an install declined (DR-67, F122).

    Narrowing is PERMITTED, not a defect: a repository using one agent has no use for another's
    instruction and skill files, and carrying them is a cost paid in someone else's repository.

    But it must not be silent, for the same reason declining the hook must not be. A narrowed
    install and a full one otherwise leave identical records, and "this repository's agent reads
    the standard's rules" is exactly the claim that would go unexamined - which is F29, the
    finding that produced the per-agent emitters in the first place: 501 lines of governance
    instruction delivered where nothing loaded them, for an entire development.

    Absent means every channel, so a record written before 0.17.0 reads correctly and says
    nothing.
    """
    chosen = (record or {}).get("agents")
    if not isinstance(chosen, list) or not chosen:
        return
    declined = sorted(set(AGENT_CHANNELS) - set(chosen))
    if not declined:
        return
    notes.append(
        f"agent channels declined at install: {', '.join(declined)}. Only "
        f"{', '.join(sorted(chosen))} received the instructions and skills; nothing checks that "
        "an agent on a declined channel reads them, because it was not given them."
    )


def report_waived_controls(repo: Path, notes: list[str]) -> frozenset[str]:
    """Controls whose level floor this repository cannot be held to, derived and reported.

    `F132` / `DR-73` / `H22`. `dependency_lock` is the only control in the `essential` floor and
    `SP051` requires it to name a real tracked file. A repository with no dependency manifest of
    any kind has nothing to name, so it could not conform at ANY level - not a corner case but a
    whole class: documentation repositories, policy repositories, monorepo subtrees whose
    dependencies resolve a level up.

    `H22` chose to DERIVE this rather than let it be declared, and the reason is worth keeping
    beside the code. A declared exemption is a sentence an adopter writes; this is a fact about
    their tree that the checker re-establishes on every run. Nothing can be misdeclared, and the
    moment a `package.json` appears the floor returns without anyone having to remember.

    THREE STATES, NOT TWO. `found` and `none` are answers; `unknown` - git could not answer, or
    the repository tracks nothing yet - is not, and does NOT waive. Waiving a control because a
    subprocess failed would be the false green this framework exists to find.
    """
    manifest, state = rules.dependency_manifest(repo)
    if state == "none":
        notes.append(
            "dependency_lock: the level floor does not apply here - this repository tracks no "
            "dependency manifest of any kind (DR-73). It is re-derived on every run, so adding "
            "one restores the floor and the check will then require a lock file. Deciding the "
            "control `required` anyway is still honoured and still checked."
        )
        return frozenset({"dependency_lock"})
    if state == "unknown":
        notes.append(
            "dependency_lock: applicability could not be established - git named no tracked "
            "files here. The floor is NOT lifted: an unanswered question is not a passing one."
        )
    return frozenset()


def report_currency(record: dict, profile: dict, notes: list[str]) -> None:
    """Is the installed standard the published one? (`F124`, `DR-72`) - ADVISORY, NEVER A FINDING.

    `DR-72` turned this on by default in the installed workflow, so it runs in every adopting
    repository's CI unless that repository declares otherwise. Three properties make that
    defensible, and each is a deliberate constraint rather than an implementation detail:

    1. **It never becomes a failure.** Not a `Finding`, not even a graceable one - a graceable
       finding fails once the grace window ends, and a check that eventually failed on this
       would be telling adopters that pinning a version deliberately is a defect. It reports;
       the human decides. A note is quieter than a finding, and that is the point.
    2. **It runs only when asked.** `--currency` is off by default, so a local run and the
       pre-commit hook open no socket, exactly as before. The installed workflow passes the
       flag; nothing else does. The one command an adopter runs by hand stays offline.
    3. **An adopter can decline it, on the record.** `adoption.currency_check.enabled: false`
       with a rationale, and this makes no request. The installed workflow is integrity-checked
       and so cannot be edited by the adopter - which is why the opt-out had to live in the
       profile, the one file here that is theirs. `H20` is the decision; the alternative
       considered and rejected was leaving the mechanism with nothing to trigger it.

    Unreachable is reported as unreachable, never as current. An unanswered question is not a
    passing one.
    """
    declared = profile.get("adoption", {}).get("currency_check")
    if isinstance(declared, dict) and declared.get("enabled") is False:
        notes.append(
            "currency: not checked - this repository declares "
            f"adoption.currency_check.enabled: false ({declared.get('rationale', 'no rationale given')}). "
            "No request was made. Integrity is still checked; currency is not."
        )
        return

    installed = record.get("standard_version")
    if not isinstance(installed, str) or not installed:
        notes.append("currency: not checked - the install record names no version")
        return

    latest, error = rules.published_version()
    if error is not None:
        notes.append(
            f"currency: UNKNOWN - {error}. Installed {installed}. An unreachable index is not "
            "a passing check; nothing here failed because of it."
        )
        return

    state = rules.currency_state(installed, latest)
    if state == "current":
        notes.append(f"currency: installed {installed} is the published version")
    elif state == "ahead":
        notes.append(
            f"currency: installed {installed} is AHEAD of the published {latest} - a "
            "pre-release, or this is the repository that publishes the standard"
        )
    else:
        notes.append(
            f"currency: installed {installed}, PUBLISHED {latest}. Integrity is checked and "
            "currency is not, so this gap can persist indefinitely without anything failing. "
            "Upgrade, or pin deliberately and declare adoption.currency_check.enabled: false "
            "with the reason. This is an advisory, not a defect."
        )


def check_adopter_canon(repo: Path, profile: dict, findings: list[Finding], notes: list[str]) -> None:
    """`WI-2` / `DR-71`: what an adopter declares governs their repository, checked for existence.

    Optional. Absent, Topic 1's default applies and nothing is reported - a repository that has
    declared nothing has not made a claim, and reporting on a claim nobody made is noise.

    Declared, the artefact must exist and be tracked. An untracked file is one a reviewer cannot
    see in a diff and a fresh clone does not have, so declaring one would name a governing document
    that is not, in any shared sense, present.

    What this CANNOT establish, stated because the temptation to over-read it is the whole risk:
    whether the artefact says anything about precedence, and whether anyone honours it. A pass here
    means a tracked file exists at a declared path. It is the same ceiling `SP046`/`SP047` state
    about a wired secret scanner, and it is reported as an advisory on every run so that a
    narrowed precedence is never silent.
    """
    declared = profile.get("adopter_canon") or []
    if not isinstance(declared, list):
        return
    for entry in declared:
        if not isinstance(entry, dict):
            continue
        artefact = entry.get("artefact")
        if not isinstance(artefact, str) or not artefact:
            continue
        if not (repo / artefact).is_file() or not rules.is_tracked(repo, artefact):
            findings.append(
                Finding(
                    "SP060",
                    "A declared canon artefact is missing or untracked",
                    f"adopter_canon names {artefact}, which is not a tracked file in this "
                    f"repository.",
                    "Commit the artefact, correct the path, or remove the declaration. A "
                    "governing document nobody else can read governs nothing.",
                    graceable=True,
                )
            )
            continue
        notes.append(
            f"adopter_canon: {artefact} is declared to govern this repository where it and this "
            f"standard disagree. Checked to exist and be tracked, and for nothing else - not "
            f"that it says anything about precedence, nor that it is honoured."
        )


def check_pinned_identity(
    profile: dict, record: dict | None, findings: list[Finding], repo: Path | None = None
) -> None:
    """Check the profile's declared pin against the standard actually installed.

    F7's remedy. Until this existed, `adoption.framework_digest` was shape-checked against
    `^[A-Fa-f0-9]{64}$` and nothing else, while its name, its description and its 64-hex
    constraint together made it read as a verified pin. A reader of a conformant profile could
    not tell the difference from the artefact alone, which is the actual finding - not that a
    check was missing, but that its absence was invisible.

    The anchor is `sha256(MANIFEST.sha256)`, per DR-14, recorded by the installer. NOT the
    release archive's digest: `build_release.py` writes zip entries with their mtimes, so the
    archive is not reproducible and an adopter could never recompute what they had recorded.
    The manifest is a pure function of tree content, so a third party holding the published tree
    can recompute the anchor on a machine that is not the adopter's.

    WHAT THIS DOES NOT DO. It compares two values that both live inside the repository being
    checked, so it establishes that the profile agrees with the install record - not that either
    is true. A party with write access edits both. That is F6, which is structural and stays
    open; DR-14 says as much and this function does not claim more. What it does close is
    narrower and real: a profile that claims a version it was not installed from now fails,
    where before it passed in silence.

    Both codes are graceable. DR-14 CHANGES what framework_digest means, so every profile
    written under the previous definition carries an archive digest and would fail the day this
    ships. An obligation that arrives without grace is one nobody can adopt.
    """
    adoption = profile.get("adoption")
    if not isinstance(adoption, dict) or not isinstance(record, dict):
        return

    declared_version = adoption.get("framework_version")
    installed_version = record.get("standard_version")
    if declared_version and installed_version and declared_version != installed_version:
        findings.append(
            Finding(
                "SP048",
                "The profile declares a different version from the one installed",
                f"adoption.framework_version is {declared_version}, but "
                f"{INSTALL_RECORD} records {installed_version} as installed.",
                "Correct the profile, or re-run the installer. A conformance claim names the "
                "version it was assessed against; naming one that is not present makes the "
                "claim unverifiable rather than merely wrong.",
                graceable=True,
            )
        )

    declared_digest = adoption.get("framework_digest")
    if not declared_digest:
        return

    installed_digest = record.get("framework_digest")
    if not installed_digest:
        findings.append(
            Finding(
                "SP049",
                "The profile declares a framework digest that cannot be verified",
                f"{INSTALL_RECORD} carries no framework_digest, so the declared value is "
                f"compared against nothing. The standard was installed either from a tree with "
                f"no MANIFEST.sha256, or by an installer predating DR-14.",
                "Re-run the installer from a complete source tree. An unverifiable pin is "
                "reported rather than passed over: 'nothing to compare' and 'the values match' "
                "must not summarise the same way.",
                graceable=True,
            )
        )
        return

    # `ACT-036`. The digest is RECOMPUTED from a file the adopter holds, where the installer left
    # one. Until `DR-45` shipped `MANIFEST.sha256` into the payload, both values in the comparison
    # below were written by the same installer run: agreement between them established that nothing
    # had been edited afterwards, and nothing else. Recomputing `sha256(MANIFEST.sha256)` locally
    # adds a third value derived from real bytes rather than copied from a record.
    #
    # **This does not close `F6`, and the wording must not read as though it does.** The manifest is
    # still a file inside the repository being checked, so a party with write access edits it and
    # the record together and all three agree. What it buys is that the anchor is now recomputable
    # at all: an adopter can compare their `MANIFEST.sha256` against the published one and reach a
    # value that came from outside. `F6` closes when somebody who is not the maintainer does that
    # and attests to it.
    manifest = (repo / ".standards" / "MANIFEST.sha256") if repo is not None else None
    if manifest is not None and manifest.is_file():
        recomputed = sha256_text(normalise(manifest.read_text(encoding="utf-8")))
        if recomputed.lower() != installed_digest.lower():
            findings.append(
                Finding(
                    "SP049",
                    "The installed manifest does not hash to the digest recorded for it",
                    f"{INSTALL_RECORD} anchors to {installed_digest}, but "
                    f".standards/MANIFEST.sha256 present in this repository hashes to "
                    f"{recomputed}.",
                    "The manifest or the install record has been modified since installation. "
                    "Re-run the installer. Note what this does and does not establish: both files "
                    "live inside the repository being checked, so agreement is evidence against "
                    "drift and accident, not against a party with write access (F6).",
                    graceable=True,
                )
            )

    if declared_digest.lower() != installed_digest.lower():
        findings.append(
            Finding(
                "SP049",
                "The profile's framework digest does not match what is installed",
                f"adoption.framework_digest is {declared_digest}, but the installed standard "
                f"anchors to {installed_digest}.",
                "Set adoption.framework_digest to the value in "
                f"{INSTALL_RECORD}, or re-run the installer. Note that DR-14 changed this "
                "field's meaning: it is now sha256(MANIFEST.sha256), not the release archive's "
                "digest, because the archive is not reproducible and so could never be "
                "recomputed by anyone checking the claim.",
                graceable=True,
            )
        )


# Controls verified by pattern A: the profile names an artefact, and the checker confirms it is
# really there. DR-25's cheapest pattern, reusing SP032's artefact logic rather than restating it.
PATTERN_A_CONTROLS: set[str] = {"dependency_lock", "assurance_findings"}

# Controls verified by pattern B: the profile names a CI step, and the checker confirms it exists
# and can fail. DR-25's second pattern, reusing check_secret_hygiene's mechanism.
PATTERN_B_CONTROLS: set[str] = {"deterministic_tests", "contract_tests"}

# Controls verified by pattern C: the profile names a DIRECTORY of records, and the checker confirms
# every record in it validates against the schema this framework ships for that type (DR-26).
#
# `provenance` and `run_lineage` share a record type deliberately. method-run-lineage already
# requires input_references and input_hash, so traceability to inputs is a property of the same
# record that carries reproducibility - DR-25 established that no separate provenance schema is
# needed. They are two properties of one record, not two records. What separates the two CONTROLS
# is which optional fields each obliges, and that is C2's work rather than this one's.
PATTERN_C_CONTROLS: dict[str, str] = {
    "overrides": "override-record.schema.yaml",
    "method_registry": "method-registry-entry.schema.yaml",
    "run_lineage": "method-run-lineage.schema.yaml",
    "provenance": "method-run-lineage.schema.yaml",
}


def workflow_paths(repo: Path) -> list[Path]:
    """The workflow files `find_workflow_step` searches, in the order it searches them."""
    paths: list[Path] = []
    for directory in (repo / ".github" / "workflows", repo / ".gitlab-ci.d"):
        if directory.is_dir():
            paths.extend(sorted(directory.glob("*.y*ml")))
    return paths


def workflows_with_duplicate_keys(repo: Path) -> list[tuple[str, str]]:
    """(path, error) for each searched workflow refused for a repeated key (`DR-89`)."""
    refused = []
    for path in workflow_paths(repo):
        _, error = load_yaml(path)
        if is_duplicate_key(error):
            refused.append((path.relative_to(repo).as_posix(), error))
    return refused


def find_workflow_step(repo: Path, step_name: str) -> tuple[str | None, dict | None]:
    """Locate a named step across the repository's workflow files.

    Returns (workflow path, step) or (None, None). Searches rather than requiring the adopter to
    name a file too: a step name is what a human recognises, and which file holds it is an
    implementation detail that moves.
    """
    for path in workflow_paths(repo):
        document, _ = load_yaml(path)
        if not isinstance(document, dict):
            continue
        jobs = document.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and step.get("name") == step_name:
                    return path.relative_to(repo).as_posix(), step
    return None, None


_SHIPPED_SEEDS: dict[str, str] | None = None


def shipped_seeds() -> dict[str, str]:
    """The seeds `surfaceplate adopt` creates, by normalised text, keyed to the seed's file name.

    `F102` (`DR-43`'s stated risk, raised again by the second cross-provider review): a seed is
    complete and true on the day it is written and satisfies `SP032`, so nothing distinguished a
    register someone keeps from one nobody has touched. The checker ships the seeds - beside it
    under `seeds/` in the source tree and in the vendored copy - so it can say when an artefact is
    still exactly one of them. Read once; an absent directory means an older install and no note.
    """
    global _SHIPPED_SEEDS
    if _SHIPPED_SEEDS is None:
        found: dict[str, str] = {}
        seeds_dir = Path(__file__).resolve().parent / "seeds"
        if seeds_dir.is_dir():
            for seed in sorted(seeds_dir.iterdir()):
                if seed.is_file():
                    try:
                        found[seed.read_text(encoding="utf-8").replace("\r\n", "\n").strip()] = seed.name
                    except OSError:
                        continue
        _SHIPPED_SEEDS = found
    return _SHIPPED_SEEDS


def seed_note(what: str, path: str, text: str, notes: list[str]) -> None:
    """An advisory, never a finding, when `path`'s content is byte-identical to a shipped seed:
    the artefact exists and passes, and holds no entry of this repository's own yet. It goes
    the day the file changes."""
    seed = shipped_seeds().get(text.replace("\r\n", "\n").strip())
    if seed:
        notes.append(
            f"{what}: {path} is seeded - byte-identical to the seed `surfaceplate adopt` creates "
            f"({seed}); it holds no entries of this repository's own yet"
        )


def framework_owned(path: str, install_record: dict | None) -> bool:
    """Whether `path` is a file this framework installed, read from the install record: its file
    list, plus the profile the installer created. `F61`: a gate whose precondition is one of these
    is satisfied by installing the framework, and a control whose CI step is the installed
    workflow's is verified against the checker rather than the adopter's tests."""
    if not install_record:
        return False
    files = install_record.get("files")
    if isinstance(files, dict) and path in files:
        return True
    return path == install_record.get("profile_path")


def check_pattern_b_controls(
    repo: Path,
    profile: dict,
    findings: list[Finding],
    notes: list[str],
    install_record: dict | None = None,
) -> None:
    """Verify that controls claiming pattern B name a CI step that exists and can fail (DR-25).

    WHAT THIS PROVES, and the limit is the whole of it: a named step exists, runs something, and
    its failure is binding. NOT that the tests are deterministic, NOT that they are contract
    tests, NOT that they assert anything. A step running `true` would pass this check.

    That is the same boundary as SP046/SP047, which verify a scanner is wired and never that
    secrets are absent - and it is why the bypass half matters. A workflow can run a suite,
    report success and stay green while the suite failed, if the exit code is discarded. That is
    an observed failure in this project's own history, not a hypothesis.

    DR-25 predicted this reference would be a status-check name. It is a STEP name, amended in
    that record: a status check is a job, one job here runs every suite, and both controls would
    have pointed at the same name with an identical check - losing the distinction between them.
    """
    decisions = profile.get("control_decisions")
    decisions = decisions if isinstance(decisions, dict) else {}
    refused: list[tuple[str, str]] | None = None  # read once, and only if a step is looked up

    for control_id in sorted(PATTERN_B_CONTROLS):
        entry = decisions.get(control_id)
        if not isinstance(entry, dict) or entry.get("decision") != "required":
            continue

        reference = entry.get("implementation_reference")
        if not isinstance(reference, str) or not reference.strip():
            findings.append(
                Finding(
                    "SP053",
                    f"Control '{control_id}' is required but names no CI step",
                    f"control_decisions.{control_id} has no implementation_reference, so nothing "
                    f"connects the declaration to anything that runs.",
                    "Add implementation_reference naming the CI step that runs these tests. A "
                    "control nobody can locate is a statement of intent.",
                    graceable=True,
                )
            )
            continue

        reference = reference.strip()
        if refused is None:
            refused = workflows_with_duplicate_keys(repo)
            for rel, error in refused:
                add_once(findings, duplicate_key_finding(rel, error))
        workflow, step = find_workflow_step(repo, reference)
        if step is None:
            if refused:
                # The step may be in a workflow that could not be read, so its absence is not
                # established - and SP061, which is not graceable, already fails the run.
                continue
            findings.append(
                Finding(
                    "SP053",
                    f"Control '{control_id}' names a CI step that does not exist",
                    f"No workflow contains a step named {reference!r}.",
                    "Correct the name or add the step. A reference resolving to nothing reads as "
                    "evidence and is not.",
                    graceable=True,
                )
            )
            continue

        if workflow is not None and framework_owned(workflow, install_record):
            findings.append(
                Finding(
                    "SP059",
                    f"Control '{control_id}' names a step of the workflow this framework installed",
                    f"{reference!r} is a step in {workflow}, which Surfaceplate installed. That "
                    f"step runs the conformance checker, not this repository's own tests.",
                    "Name a step in one of this repository's own workflows - the one that runs "
                    "these tests. A control verified against the framework's own workflow "
                    "verifies nothing about this repository.",
                    graceable=True,
                )
            )
            continue

        if not (step.get("run") or step.get("uses")):
            findings.append(
                Finding(
                    "SP053",
                    f"Control '{control_id}' names a CI step that runs nothing",
                    f"{reference!r} in {workflow} has neither `run` nor `uses`.",
                    "A named step that executes nothing satisfies a search and no one else.",
                    graceable=True,
                )
            )
            continue

        if step.get("continue-on-error") is True:
            findings.append(
                Finding(
                    "SP053",
                    f"Control '{control_id}' names a step that cannot fail the build",
                    f"{reference!r} in {workflow} sets continue-on-error: true, so a failing "
                    f"test run is recorded as tolerated and the job stays green.",
                    "Remove continue-on-error. A test whose failure is not binding reports, it "
                    "does not control.",
                    graceable=True,
                )
            )
            continue

        run = str(step.get("run") or "")
        swallowed = [
            line.strip() for line in run.splitlines()
            if any(token in line for token in NEUTRALISING_SUFFIXES)
        ]
        if swallowed:
            findings.append(
                Finding(
                    "SP053",
                    f"Control '{control_id}' names a step that discards its exit code",
                    f"{reference!r} in {workflow} swallows a non-zero status, so a failed run is "
                    f"indistinguishable from a passing one.",
                    "Let the exit code reach the job. If a non-blocking report is wanted, run it "
                    "as a separate reporting step rather than disarming this one.",
                    graceable=True,
                )
            )
            continue

        # `F145`: the step exists - that is all `SP053` establishes, and `DR-25` fixes that
        # boundary on purpose. What can be said cheaply is whether its NAME suggests it runs
        # tests, because the one real adopter of this standard had two controls credited to
        # `Check out mnemosyne (shared generator lives there)` and passed every run.
        caution = (
            ""
            if not rules.step_name_is_clearly_not_a_test(reference)
            else (
                " - but that step's NAME describes fetching, preparing or shipping rather "
                "than testing. The check confirms the step exists and cannot confirm what it "
                "does (DR-25); if it really is not a test step, this control is passing while "
                "not holding and the reference should be corrected"
            )
        )
        notes.append(f"{control_id}: verified against step {reference!r} in {workflow}{caution}")



def check_control_implementations(
    repo: Path, profile: dict, findings: list[Finding], notes: list[str],
    exempt_from_placeholder: set[str] | None = None,
) -> None:
    """Verify that controls claiming pattern A point at an artefact that exists (DR-25).

    F20 recorded that a control was checked against itself: SP021/SP022 confirmed it was listed
    and read `required`, and nothing asked whether the thing existed. This closes that for the
    two controls whose evidence is simply a file.

    `implementation_reference` is where the adopter says which file. The field has been in the
    schema since the beginning and was read by nothing.

    WHAT THIS PROVES, and the limit is the point: that a named file exists, is not empty, is not
    still a template, and is tracked by git. NOT that its contents are honest. A lockfile listing
    versions nobody installs would pass. DR-25 records that boundary as permanent rather than as
    a gap to close later.
    """
    # The same declared exemptions the gates honour (F16, DR-22). Applying the placeholder scan
    # here but ignoring the exemption would mean one mechanism behaving two ways depending on
    # which check reached the file - and org/FINDINGS.md is the case that proves it, since it
    # documents the very tokens the scan looks for.
    exempt_from_placeholder = exempt_from_placeholder or set()

    decisions = profile.get("control_decisions")
    decisions = decisions if isinstance(decisions, dict) else {}

    for control_id in sorted(PATTERN_A_CONTROLS):
        entry = decisions.get(control_id)
        if not isinstance(entry, dict) or entry.get("decision") != "required":
            continue  # not required here; SP021/SP022 own whether it should have been

        reference = entry.get("implementation_reference")
        if not isinstance(reference, str) or not reference.strip():
            findings.append(
                Finding(
                    "SP051",
                    f"Control '{control_id}' is required but names nothing to check",
                    f"control_decisions.{control_id} has no implementation_reference, so the "
                    f"declaration is compared against nothing.",
                    "Add implementation_reference naming the file that implements this control "
                    "- a lock file, a findings register. A control checked only against its own "
                    "declaration is a statement of intent, not a control.",
                    graceable=True,
                )
            )
            continue

        reference = reference.strip()
        target = repo / reference
        if not target.is_file():
            findings.append(
                Finding(
                    "SP051",
                    f"Control '{control_id}' names a file that does not exist",
                    f"implementation_reference is {reference}, which is not present.",
                    "Correct the path or create the file. A reference that resolves to nothing "
                    "is worse than none: it reads as evidence.",
                    graceable=True,
                )
            )
            continue

        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""

        if not text.strip():
            findings.append(
                Finding(
                    "SP051",
                    f"Control '{control_id}' names an empty file",
                    f"{reference} exists but is empty.",
                    "An empty file satisfies a path check and no one else.",
                    graceable=True,
                )
            )
            continue

        if reference not in exempt_from_placeholder and PLACEHOLDER_PATTERN.search(text):
            findings.append(
                Finding(
                    "SP051",
                    f"Control '{control_id}' names an unfinished file",
                    f"{reference} still contains template placeholders.",
                    "Complete it. A template is not an implemented control.",
                    graceable=True,
                )
            )
            continue

        # Tracked by git, because an untracked file is not part of the repository an auditor
        # would receive - it exists on one machine and nowhere else.
        if git_available(repo):
            if not rules.is_tracked(repo, reference):
                findings.append(
                    Finding(
                        "SP051",
                        f"Control '{control_id}' names an untracked file",
                        f"{reference} exists locally but is not tracked by git.",
                        "Commit it. A file present on one machine is not evidence available to "
                        "anyone else.",
                        graceable=True,
                    )
                )
                continue

        notes.append(f"{control_id}: verified against {reference}")
        if target.is_file():
            try:
                seed_note(control_id, reference, target.read_text(encoding="utf-8", errors="replace"), notes)
            except OSError:
                pass

    # Pattern D. `documentation_authority` is verified by the `authority_map` gate checking the
    # artefact it names - but only when that gate is required. A level is a floor, not a ceiling,
    # so an adopter may require the control at `essential`, where the gate is not part of the
    # floor, and be back to a control checked against itself. This closes that seam.
    entry = decisions.get("documentation_authority")
    if isinstance(entry, dict) and entry.get("decision") == "required":
        gates = profile.get("prerequisites")
        gates = gates if isinstance(gates, list) else []
        declared = {
            g.get("id"): g for g in gates if isinstance(g, dict) and g.get("id")
        }
        gate = declared.get("authority_map")
        if not isinstance(gate, dict) or gate.get("status") != "required":
            findings.append(
                Finding(
                    "SP052",
                    "documentation_authority is required without the gate that verifies it",
                    "The control is decided 'required', but the 'authority_map' gate is not - "
                    f"found {(gate or {}).get('status', 'no declaration')!r}.",
                    "Declare the 'authority_map' gate as required. Without it nothing checks "
                    "that an authority map exists, and the control is verified by nothing - "
                    "which is what it looks like from the profile either way.",
                    graceable=True,
                )
            )
        else:
            notes.append(
                "documentation_authority: verified via the authority_map gate"
            )


def check_pattern_c_controls(
    repo: Path, profile: dict, findings: list[Finding], notes: list[str]
) -> tuple[dict[str, list[tuple[str, dict]]], set[str]]:
    """Verify that controls claiming pattern C name a register whose records validate (DR-26).

    This closes the half of F20 that has been open since the architecture was written. A
    repository could claim `full`, declare `provenance`, `run_lineage`, `method_registry` and
    `overrides`, contain no records whatsoever, and draw no finding about any of them.

    AN EMPTY REGISTER PASSES, AND THAT IS THE DESIGN RATHER THAN A HOLE IN IT. A validator that
    demanded records would be a validator that rewarded inventing them, which is the one failure
    this whole sequence is arranged to avoid: records are cheap and git-native, judgements are
    where fabrication lives. So what a pass establishes here is "NO UNVALIDATED RECORD EXISTS IN
    THIS REGISTER", never "records exist". core/CONFORMANCE_LEVELS.md says so in those words,
    because a reader will otherwise infer the stronger claim from the same green line.

    Nor does validity mean truth. A run-lineage record can name an input hash that was never
    computed over anything, and it will validate. DR-25 records that boundary as permanent.

    Returns the records that VALIDATED, keyed by control, plus the set of controls whose register
    held something that did NOT validate. Both halves are needed and the second was learned the
    hard way: excluding a malformed record from the index is what makes a reference INTO that
    register look unresolved, so suppressing the cascade requires knowing the register is
    incomplete, not merely omitting the bad row. A negative result has to establish that the look
    succeeded, and a look into a register you could not fully read did not.
    """
    registers: dict[str, list[tuple[str, dict]]] = {}
    incomplete: set[str] = set()
    decisions = profile.get("control_decisions")
    decisions = decisions if isinstance(decisions, dict) else {}

    # One validator per SCHEMA rather than per control, because provenance and run_lineage share
    # a record type and would otherwise parse and compile the same schema twice.
    validators: dict[str, tuple[Any | None, str | None]] = {}

    for control_id, schema_name in sorted(PATTERN_C_CONTROLS.items()):
        entry = decisions.get(control_id)
        if not isinstance(entry, dict) or entry.get("decision") != "required":
            continue  # not required here; SP021/SP022 own whether it should have been

        reference = entry.get("implementation_reference")
        if not isinstance(reference, str) or not reference.strip():
            findings.append(
                Finding(
                    "SP055",
                    f"Control '{control_id}' is required but names no register",
                    f"control_decisions.{control_id} has no implementation_reference, so there "
                    f"is nowhere to look for the records it obliges.",
                    "Add implementation_reference naming the directory that holds these records. "
                    "An empty directory is acceptable and is the honest starting point; a "
                    "directory that is not named at all is a control checked against nothing.",
                    graceable=True,
                )
            )
            continue

        reference = reference.strip()
        target = repo / reference

        if target.is_file():
            findings.append(
                Finding(
                    "SP055",
                    f"Control '{control_id}' names a file where a register belongs",
                    f"implementation_reference is {reference}, which is a file.",
                    "Name the directory that holds the records. This control is satisfied by a "
                    "register that grows, not by a single document.",
                    graceable=True,
                )
            )
            continue

        if not target.is_dir():
            findings.append(
                Finding(
                    "SP055",
                    f"Control '{control_id}' names a register that does not exist",
                    f"implementation_reference is {reference}, which is not present.",
                    "Create the directory or correct the path. A reference that resolves to "
                    "nothing is worse than none: it reads as evidence.",
                    graceable=True,
                )
            )
            continue

        # Non-YAML files are ignored on purpose, so a register can carry a README explaining what
        # it holds without the README being read as a malformed record.
        records = sorted(target.glob("*.y*ml"))

        # Tracked by git, asked PER RECORD rather than of the directory, and both halves of that
        # matter. Git does not track empty directories, so demanding the directory be tracked
        # would make an empty register impossible - forcing exactly the fabrication this control
        # refuses to incentivise. And `ls-files --others --exclude-standard` was the first
        # implementation here: it reports nothing for a register that is gitignored outright,
        # which is the one case where every record is guaranteed to reach nobody. Asking
        # --error-unmatch of each record answers the question actually being put.
        if git_available(repo):
            untracked = [
                path.relative_to(repo).as_posix()
                for path in records
                if git(repo, "ls-files", "--error-unmatch", path.relative_to(repo).as_posix())[0]
                != 0
            ]
            if untracked:
                shown = ", ".join(untracked[:3])
                more = f" (+{len(untracked) - 3} more)" if len(untracked) > 3 else ""
                findings.append(
                    Finding(
                        "SP055",
                        f"Control '{control_id}' names a register holding untracked records",
                        f"{reference} contains untracked records: {shown}{more}.",
                        "Commit them. A record present on one machine is not available to the "
                        "reviewer, the auditor, or the next person.",
                        graceable=True,
                    )
                )
                continue

        if validators.get(schema_name) is None:
            validators[schema_name] = record_validator(
                repo, f"{VENDOR_DIR}/schemas/{schema_name}"
            )
        validator, validator_error = validators[schema_name]

        if validator is None:
            # A negative result must establish that the observation succeeded. Falling silent here
            # would report "no invalid records" from a look that could not have found one - and
            # this is the exact handling SP043 already applies to gate exceptions.
            findings.append(
                Finding(
                    "SP056",
                    f"Control '{control_id}' could not be checked",
                    validator_error or f"the validator for {schema_name} is unavailable",
                    f"Restore {VENDOR_DIR}/schemas/{schema_name} and install jsonschema. Until "
                    "then this control is unverified, which is not the same as satisfied.",
                    graceable=True,
                )
            )
            continue

        invalid = False
        valid: list[tuple[str, dict]] = []
        registers[control_id] = valid
        for path in records:
            rel = path.relative_to(repo).as_posix()
            data, error = load_yaml(path)
            if error:
                findings.append(
                    duplicate_key_finding(rel, error) if is_duplicate_key(error) else
                    Finding(
                        "SP056",
                        f"Record '{rel}' is unreadable",
                        error,
                        "Correct or remove it. A record nobody can parse records nothing.",
                        graceable=True,
                    )
                )
                invalid = True
                continue
            errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
            if errors:
                detail = "; ".join(
                    f"{'/'.join(str(part) for part in e.path) or '(root)'}: {e.message}"
                    for e in errors[:5]
                )
                findings.append(
                    Finding(
                        "SP056",
                        f"Record '{rel}' is invalid for control '{control_id}'",
                        detail,
                        f"Correct it against {VENDOR_DIR}/schemas/{schema_name}, or move it to "
                        "the register for the type it actually is.",
                        graceable=True,
                    )
                )
                invalid = True
                continue
            valid.append((rel, data))

        if invalid:
            incomplete.add(control_id)
            continue

        # The count is reported, and zero is reported as zero rather than as silence, so that
        # "the register is clean" is distinguishable from "the register is empty" - the F3 defect
        # in its natural habitat.
        if records:
            notes.append(
                f"{control_id}: verified against {reference} "
                f"({len(records)} record(s), all valid)"
            )
        else:
            notes.append(
                f"{control_id}: verified against {reference} (register is empty - this control "
                f"establishes that nothing invalid is filed, not that anything is)"
            )

    return registers, incomplete


# Which control's records must resolve into which other control's register (DR-27). This is what
# separates `provenance` from `run_lineage`, and the separation is by DIRECTION rather than by
# fields: the schema already requires every hash and revision on a completed run, so a split by
# field content would have obliged nothing from either.
#
#   run_lineage -> method_registry   the recorded execution links to the thing executed
#   provenance  -> overrides         a manual adjustment is an input the result traces back to
#   overrides   -> run_lineage       an override adjusted a run that actually happened
#
# Each edge is inert unless the TARGET control is also declared. Obliging otherwise would make
# declaring one control silently require another, which is the tool deciding an adopter's scope.
# At `full` all four are required, so in practice every edge is live.


def record_identity(control_id: str, data: dict) -> tuple | None:
    """The identity two records in one register may not share (SP058)."""
    if control_id == "overrides":
        value = data.get("override_id")
        return ("override_id", value) if isinstance(value, str) else None
    if control_id == "method_registry":
        mid, version = data.get("method_id"), data.get("method_version")
        return ("method", mid, version) if isinstance(mid, str) and isinstance(version, str) else None
    value = data.get("run_id")  # run_lineage and provenance share a record type
    return ("run_id", value) if isinstance(value, str) else None


def check_record_references(
    profile: dict,
    registers: dict[str, list[tuple[str, dict]]],
    incomplete: set[str],
    findings: list[Finding],
    notes: list[str],
) -> None:
    """Records must reference what they describe, and must not collide or belong elsewhere.

    DR-25 put "reference what they describe" in pattern C's definition; C1 built the validation
    and split this out. Without it a run may name a method that was never registered and an
    override may name a run that never happened - both validate perfectly against their schemas,
    because a schema can only see one record at a time.

    WHAT THIS ESTABLISHES, and the limit is the point: that a named record EXISTS. Never that it
    is the RIGHT one, that it is honest, or that the register is complete. An adopter who files
    nothing still passes; that is C1's decision and this packet does not revisit it.
    """
    application_id = profile.get("application_id")

    # Index by identity. Built from the records that VALIDATED, so a malformed record produces
    # one SP056 rather than that plus a cascade of SP057s about references nothing could resolve.
    index: dict[str, set[tuple]] = {}
    for control_id, records in registers.items():
        bucket: set[tuple] = set()
        seen: dict[tuple, str] = {}
        for rel, data in records:
            identity = record_identity(control_id, data)
            if identity is None:
                continue
            if identity in seen:
                findings.append(
                    Finding(
                        "SP058",
                        f"Two records in the '{control_id}' register claim one identity",
                        f"{rel} and {seen[identity]} both claim "
                        f"{' '.join(str(part) for part in identity[1:])}.",
                        "Give them distinct identifiers. Two records under one identity means "
                        "every reference to it resolves to whichever was read last.",
                        graceable=True,
                    )
                )
            else:
                seen[identity] = rel
            bucket.add(identity)

            # A record carrying another application's id was copied here, and whatever it
            # documents is not documented for THIS repository.
            if isinstance(application_id, str) and data.get("application_id") not in (
                None, application_id
            ):
                findings.append(
                    Finding(
                        "SP058",
                        f"Record '{rel}' belongs to a different application",
                        f"application_id is {data.get('application_id')!r}; this repository is "
                        f"{application_id!r}.",
                        "Correct it, or file the record with the application it describes. A "
                        "register holding another application's records overstates this one.",
                        graceable=True,
                    )
                )
        index[control_id] = bucket

    def declared(control_id: str) -> bool:
        return control_id in registers

    def readable(control_id: str) -> bool:
        """Declared, and every record in it validated.

        A reference into a register holding something unreadable cannot be judged: the index is
        missing exactly the rows that could not be parsed, so an unresolved reference and a
        reference to the broken record are indistinguishable. Reporting the first would be an
        instrument whose negative result does not establish what it appears to - and this was a
        real defect in the first implementation, caught by the probe written to prevent it.
        """
        return control_id in registers and control_id not in incomplete

    def unresolved(rel: str, target: str, subject: str, hint: str) -> None:
        findings.append(
            Finding(
                "SP057",
                f"Record '{rel}' references something that does not exist",
                f"{subject} is not in the '{target}' register.",
                hint,
                graceable=True,
            )
        )

    resolved = 0

    # run_lineage -> method_registry. The VERSION is part of the reference: a run against version
    # 2.3.0 of a method registered only at 2.4.0 is not reproducible from the registry, and
    # matching on the id alone would report that it is.
    if declared("run_lineage") and readable("method_registry"):
        methods = index.get("method_registry", set())
        for rel, data in registers.get("run_lineage", []):
            mid, version = data.get("method_id"), data.get("method_version")
            if not isinstance(mid, str) or not isinstance(version, str):
                continue
            if ("method", mid, version) in methods:
                resolved += 1
                continue
            same_id = sorted(str(e[2]) for e in methods if e[0] == "method" and e[1] == mid)
            detail = (
                f"registered version(s): {', '.join(same_id)}" if same_id
                else "the method is not registered at any version"
            )
            unresolved(
                rel, "method_registry", f"method {mid} at version {version}",
                f"Register the method at this version, or correct the run - {detail}. A run "
                "against an unregistered method has no recorded lifecycle, validation or "
                "approval state behind it.",
            )

    # provenance -> overrides. An override is an input in the sense that matters here: a result
    # cannot be traced to its inputs while an adjustment applied to it is unrecorded.
    if declared("provenance") and readable("overrides"):
        known = index.get("overrides", set())
        for rel, data in registers.get("provenance", []):
            for override_id in data.get("overrides") or []:
                if not isinstance(override_id, str):
                    continue
                if ("override_id", override_id) in known:
                    resolved += 1
                    continue
                unresolved(
                    rel, "overrides", f"override {override_id}",
                    "File the override record, or correct the run. A run naming an override "
                    "nobody recorded is a result adjusted by something undocumented.",
                )

    # overrides -> the run records. Either register will do: run_lineage and provenance hold one
    # record type, and an adopter normally points both at the same directory.
    if readable("run_lineage") or readable("provenance"):
        runs = index.get("run_lineage", set()) | index.get("provenance", set())
        for rel, data in registers.get("overrides", []):
            run_id = data.get("method_run_id")
            if not isinstance(run_id, str):
                continue
            if ("run_id", run_id) in runs:
                resolved += 1
                continue
            unresolved(
                rel, "run_lineage", f"run {run_id}",
                "File the run's lineage record, or correct the override. An override against a "
                "run with no lineage record cannot be placed in any execution.",
            )

    if resolved:
        notes.append(f"record cross-references: {resolved} resolved")

    # Said explicitly, because silence here is indistinguishable from "everything resolved". A
    # register with no counterpart declared is not a failure - it is the adopter's scope - but a
    # reader should not take the green line as evidence the references were checked.
    for source, target in (
        ("run_lineage", "method_registry"),
        ("provenance", "overrides"),
        ("overrides", "run_lineage"),
    ):
        if target == "run_lineage" and readable("provenance"):
            continue
        if declared(source) and not readable(target):
            reason = (
                "it holds a record that did not validate" if target in incomplete
                else "that control is not declared here"
            )
            notes.append(
                f"{source}: references into '{target}' were not checked - {reason}"
            )


def check_deferral_expiry(
    profile: dict, findings: list[Finding], today: _dt.date, notes: list[str]
) -> None:
    """A deferral expires on the date its author gave it (F22, DR-25's `H`).

    SP031 requires a deferred control or gate to carry `revisit_by`, and until now nothing ever
    read it again. A deferral dated 2020 passed in 2026. This framework's own phrase for that
    state is "an omission wearing a decision's clothes" - which SP031 uses while failing to
    prevent the thing it describes.

    WHY THIS IS RECORDING AND NOT JUDGING. The date was declared by the adopter. Comparing a
    declared date against today establishes whether a stated commitment has come due; it does
    not decide anything on the adopter's behalf.

    GATE EXCEPTIONS ARE DELIBERATELY OUT OF SCOPE. `schemas/gate-exception.schema.yaml` carries
    only `raised_on`, and it is optional - there is no declared expiry, so a lifetime would have
    to be invented. That would be the tool deciding rather than recording. The absence is a real
    gap and is recorded in F22 rather than papered over here; giving exceptions an expiry is a
    contract change and deserves its own decision.
    """
    def assess(label: str, raw: object, remedy: str) -> None:
        state, due = rules.revisit_by_state(raw, today)
        if state in ("absent", "unreadable") or due is None:
            findings.append(
                Finding(
                    "SP054",
                    f"{label} has an unreadable revisit date",
                    f"revisit_by is {raw!r}, which is not an ISO date.",
                    "Use the YYYY-MM-DD form. A malformed date is not a deadline - nothing can "
                    "come due, so the deferral is permanent by accident.",
                    graceable=True,
                )
            )
            return

        overdue = (today - due).days
        if state == "overdue":
            findings.append(
                Finding(
                    "SP054",
                    f"{label} passed its revisit date",
                    f"revisit_by was {due.isoformat()}, {overdue} day(s) ago.",
                    remedy,
                    graceable=True,
                )
            )
        elif -overdue <= REVIEW_WARN_DAYS:
            notes.append(
                f"{label} is due for revisit on {due.isoformat()} "
                f"({-overdue} day(s) away)."
            )

    adoption = profile.get("adoption")
    if isinstance(adoption, dict):
        for deferral in adoption.get("deferrals") or []:
            if not isinstance(deferral, dict):
                continue
            control = deferral.get("control_id") or "a deferral"
            if deferral.get("revisit_by") is not None:
                assess(
                    f"Deferral '{control}'",
                    deferral["revisit_by"],
                    "Revisit it: adopt the control, or set a new date with a reason that "
                    "survives someone who did not write the first one. A deferral nobody "
                    "revisits is an exclusion.",
                )

    for gate in profile.get("prerequisites") or []:
        if not isinstance(gate, dict) or gate.get("status") != "deferred":
            continue
        if gate.get("revisit_by") is not None:
            assess(
                f"Deferred gate '{gate.get('id', 'unnamed')}'",
                gate["revisit_by"],
                "Require the gate, or set a new date and say why. SP031 made you give this a "
                "date; this is the date arriving.",
            )


def check_secret_hygiene(repo: Path, profile: dict, findings: list[Finding]) -> None:
    """Verify that a secret scanner is declared and non-bypassably wired.

    WHAT THIS DOES NOT DO, stated first because the temptation to read it the other way is
    the whole risk: it does not scan for secrets, and a pass here says NOTHING about whether
    secrets are present. It checks that the repository has named a scanner and wired it
    somewhere that can fail. Topic 8 (`standard/topics/08-confidentiality-and-data-boundaries.md`)
    puts the scanner itself on the adopting repository - "run the receiving repository's approved
    secret scanner" - and this
    framework has no business reimplementing one behind two YAML dependencies.

    Why the bypass check exists at all, and why it is not paranoia: a workflow can run a
    scanner, report `no findings`, and be green while the scanner found several, if the
    step's exit code is discarded. That is an observed failure, not a hypothesis. Confirming
    a scan step *exists* would pass such a workflow, so it would be a control that measures
    the presence of a control rather than its effect - the exact defect
    `core/CONTROL_PRINCIPLES.md` principle 9 warns about.

    Both codes are graceable. A new control that hard-failed every existing adopter on the
    day it shipped would be a control nobody could adopt; grace is the mechanism this
    framework already provides for arriving obligations.
    """
    baseline = profile.get("baseline_controls") or {}
    hygiene = baseline.get("secret_hygiene") or {}
    scanner_decl = hygiene.get("scanner")

    if not isinstance(scanner_decl, dict) or not scanner_decl.get("name"):
        findings.append(
            Finding(
                "SP046",
                "secret_hygiene is declared but no scanner is named",
                "baseline_controls.secret_hygiene has no scanner block naming a tool and "
                "where it is wired.",
                "Name the scanner and the file(s) that run it under "
                "baseline_controls.secret_hygiene.scanner. This standard requires "
                "secret_hygiene at every level; until the scanner is named, the requirement "
                "is a declaration with nothing behind it.",
                graceable=True,
            )
        )
        return

    scanner = str(scanner_decl["name"])
    wired_in = [w for w in (scanner_decl.get("wired_in") or []) if isinstance(w, str) and w]

    if not wired_in:
        findings.append(
            Finding(
                "SP046",
                f"Scanner '{scanner}' is named but not wired anywhere",
                "scanner.wired_in is empty, so nothing states where the scanner runs.",
                "List the workflow, hook, or script that runs the scanner. A named tool "
                "that no file invokes is not a control.",
                graceable=True,
            )
        )
        return

    for rel in wired_in:
        target = repo / rel
        if not target.is_file():
            findings.append(
                Finding(
                    "SP046",
                    f"Scanner '{scanner}' is wired to a file that does not exist",
                    f"{rel} is named in scanner.wired_in but is not present.",
                    "Correct the path or add the file. A gate whose wiring is absent is "
                    "not a control.",
                    graceable=True,
                )
            )
            continue

        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""

        if scanner.lower() not in text.lower():
            findings.append(
                Finding(
                    "SP046",
                    f"{rel} does not mention '{scanner}'",
                    f"{rel} is named as where the scanner runs, but the file never "
                    f"references it.",
                    "Point wired_in at the file that actually invokes the scanner.",
                    graceable=True,
                )
            )
            continue

        # Structured inspection, only where the file really is a workflow. Anything else
        # gets existence-and-mention only, and this function does not pretend otherwise -
        # a shell hook is not parsed, and no bypass finding is raised for one.
        document, error = load_yaml(target)
        if is_duplicate_key(error) and target.suffix.lower() in (".yml", ".yaml"):
            # Otherwise the bypass inspection below is skipped in silence, and a scanner
            # whose exit code is discarded passes because its workflow could not be read.
            add_once(findings, duplicate_key_finding(rel, error))
            continue
        if not isinstance(document, dict) or "jobs" not in document:
            continue

        jobs = document.get("jobs")
        if not isinstance(jobs, dict):
            continue

        invoking = []
        for job in jobs.values():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps") or []:
                if isinstance(step, dict) and step_mentions(step, scanner):
                    invoking.append(step)

        if not invoking:
            findings.append(
                Finding(
                    "SP046",
                    f"{rel} names '{scanner}' but no step runs it",
                    f"{rel} is a workflow and mentions the scanner, but no step uses or "
                    f"runs it. A mention in a comment is not an invocation.",
                    "Wire the scanner into a step, or point wired_in at the file that does.",
                    graceable=True,
                )
            )
            continue

        for step in invoking:
            label = step.get("name") or step.get("uses") or step.get("id") or "the scan step"
            if step.get("continue-on-error") is True:
                findings.append(
                    Finding(
                        "SP047",
                        f"The scan step in {rel} cannot fail the job",
                        f"'{label}' sets continue-on-error: true, so a finding is recorded "
                        f"as tolerated and the job stays green.",
                        "Remove continue-on-error from the scan step. A scanner that cannot "
                        "fail the build reports, it does not gate.",
                        graceable=True,
                    )
                )
            # `F160`, both halves: continuations joined so a command split across lines is read
            # as one, and the command must RUN the scanner rather than merely contain its name -
            # a report filename and a message string both carry it and neither is an invocation.
            for stripped in shell_commands(str(step.get("run") or "")):
                if not line_invokes(stripped, scanner):
                    continue
                if any(token in stripped for token in NEUTRALISING_SUFFIXES):
                    findings.append(
                        Finding(
                            "SP047",
                            f"The scan command in {rel} discards its exit code",
                            f"'{label}' runs the scanner on a line that swallows a non-zero "
                            f"status, so a failed scan is indistinguishable from a clean one.",
                            "Let the scanner's exit code reach the job. If a non-blocking "
                            "report is genuinely wanted, run it as a separate reporting "
                            "workflow rather than disarming the gate.",
                            graceable=True,
                        )
                    )
                    break


def git(repo: Path, *args: str) -> tuple[int, str]:
    """Run git in the repository. Returns (exit code, stdout)."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return result.returncode, result.stdout.strip()


def git_bytes(repo: Path, *args: str) -> tuple[int, bytes]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, b""
    return result.returncode, result.stdout


def git_diagnostic(repo: Path, *args: str) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", f"{type(exc).__name__}: {exc}"
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def git_available(repo: Path) -> bool:
    code, _ = git(repo, "rev-parse", "--git-dir")
    return code == 0


def git_history_available(repo: Path) -> bool:
    code, _ = git(repo, "rev-parse", "--verify", "HEAD")
    return code == 0


def shallow_clone(repo: Path) -> bool:
    """Is this a truncated checkout? (F31)

    A shallow clone verifies HEAD perfectly, so git_history_available() says yes and the audit
    runs against whatever few commits were fetched - reporting no violations from a look that
    could not have found any. `actions/checkout` defaults to depth 1, so this was the state of
    this repository's own CI: a history audit examining one commit and calling it clean.

    An absence of evidence, not evidence of conformance - the same sentence the unavailable-history
    note already uses, for the same reason.
    """
    code, out = git(repo, "rev-parse", "--is-shallow-repository")
    return code == 0 and out.strip() == "true"


# `F157` / `DR-84`. Three states, not two. `local_hook` is a property of a DEVELOPER'S CHECKOUT,
# and `core.hooksPath` is local Git configuration that is never tracked - so a fresh clone has no
# hook by construction, always, and a CI runner is a fresh clone. Asking there whether the local
# hook is in place has no answer, and returning `False` answered it anyway.
#
# That is `DR-74`'s rule - *a check may not report a negative it was not in a position to
# establish* - which this repository wrote for `F133`, applied to `doctor`, and never swept across
# the checker. `SP038` was the case it missed.
HOOK_ACTIVE = "active"        # the hook Git will run reaches this standard's gate
HOOK_WRONG = "wrong"          # a hook IS there and does not reach the gate - a real negative
HOOK_UNESTABLISHED = "absent"  # nothing at the resolved path: a fresh checkout, or a deleted hook


def active_pre_commit_hook(
    repo: Path, record: dict | None = None, chain: dict | None = None
) -> tuple[str, str]:
    """Return `(one of the three states above, detail)` for the hook Git will actually run.

    F28. This asked only whether an executable `pre-commit` existed in the active hooks
    directory - ANY hook, from anyone. So a gate could claim `local_hook` enforcement and be
    satisfied by an unrelated hook that formats code, or prints a message, and never runs the
    conformance check at all. SP038's own words are "there is no hook", and what a passing
    result established was "some hook exists" - not "staged changes are checked before they are
    committed", which is the thing the enforcement claim asserts.

    It predates the hook opt-out and was exposed by it: declining hooks left `core.hooksPath`
    pointing at the adopter's own hook system, which satisfied the old test perfectly.

    The remedy needs no new data. The install record already carries the digest of
    `.githooks/pre-commit`, so the active hook can be compared against the hook this standard
    shipped. A record with no such entry - because hooks were declined - cannot support the
    claim, which is exactly right.

    `F157`: **no hook at all is `HOOK_UNESTABLISHED`, not `HOOK_WRONG`.** The two look identical
    from inside the checkout - a fresh clone and a deleted hook are the same state, because the
    configuration that would tell them apart is untracked - and one of them is the normal condition
    of every CI runner. A hook that IS there and does not reach the gate stays a finding: that is a
    negative this check is genuinely in a position to establish.
    """
    code, configured = git(repo, "config", "--local", "--get", "core.hooksPath")
    if code == 0 and configured:
        hooks_dir = Path(configured)
        if not hooks_dir.is_absolute():
            hooks_dir = repo / hooks_dir
        hook = hooks_dir / "pre-commit"
        present = hook.is_file() and (os.name == "nt" or os.access(hook, os.X_OK))
        if not present:
            return HOOK_UNESTABLISHED, f"core.hooksPath={configured!r} holds no executable hook ({hook})"
        ok, detail = standard_hook_installed(
            hook, record, f"core.hooksPath={configured!r}", repo=repo, chain=chain
        )
        return (HOOK_ACTIVE if ok else HOOK_WRONG), detail

    code, default_hook = git(repo, "rev-parse", "--git-path", "hooks/pre-commit")
    if code != 0 or not default_hook:
        return HOOK_UNESTABLISHED, "Git could not resolve its active hooks directory"
    hook = Path(default_hook)
    if not hook.is_absolute():
        hook = repo / hook
    present = hook.is_file() and (os.name == "nt" or os.access(hook, os.X_OK))
    if not present:
        return HOOK_UNESTABLISHED, f"no executable hook at the default hooks path ({hook})"
    ok, detail = standard_hook_installed(
        hook, record, "default hooks path", repo=repo, chain=chain
    )
    return (HOOK_ACTIVE if ok else HOOK_WRONG), detail


def probe_delegating_hook(repo: Path, hook: Path) -> tuple[bool, str]:
    """Does the hook Git will actually run reach this standard's gate? (DR-66)

    Verification by effect. The hook is executed with PROBE_ENV set, which the shipped gate
    answers by printing PROBE_TOKEN and exiting 0 without checking anything, writing anything,
    or reading the staged tree. A delegating chain that `exec`s or calls the gate passes the
    variable down and the token comes back. A chain that merely NAMES the gate in a comment, or
    reaches it only on a branch this invocation does not take, returns nothing - which is the
    correct answer, because such a chain does not carry the gate either.

    What this deliberately does not establish is stated in PROBE_TOKEN's own comment: it is not
    proof against a hook that forges the token.
    """
    env = dict(os.environ)
    env[PROBE_ENV] = "1"
    try:
        completed = subprocess.run(
            [str(hook)],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, (
            f"the declared delegation did not answer the probe within "
            f"{PROBE_TIMEOUT_SECONDS}s"
        )
    except OSError as exc:
        return False, f"the declared delegation could not be run: {exc}"
    if PROBE_TOKEN in (completed.stdout or ""):
        return True, "the declared delegation reaches this standard's gate"
    detail = (completed.stderr or completed.stdout or "").strip().splitlines()
    tail = f"; it said {detail[-1]!r}" if detail else ""
    return False, (
        f"the declared delegation ran (exit {completed.returncode}) but did not reach this "
        f"standard's gate{tail}"
    )


def standard_hook_installed(
    hook: Path,
    record: dict | None,
    where: str,
    repo: Path | None = None,
    chain: dict | None = None,
) -> tuple[bool, str]:
    """Is the executable hook Git will run the one this standard shipped? (F28)

    Or, where the profile declares a delegation (DR-66), does the hook Git will run REACH
    the shipped gate? The digest comparison is tried first and is the stronger answer; the
    probe is reached only when the active hook is a different file, which is what an honest
    chain looks like.
    """
    expected = (record or {}).get("files", {}).get(HOOK_TARGET)
    if not expected:
        declined = (record or {}).get("hooks") == "declined"
        reason = (
            "the pre-commit hook was declined at install"
            if declined
            else f"{INSTALL_RECORD} records no digest for {HOOK_TARGET}"
        )
        return False, f"{where}: {hook} is present, but {reason}"
    try:
        actual = sha256_text(normalise(hook.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        actual = sha256_file(hook)
    if actual != expected:
        # DR-66. A different file here is exactly what a correct delegation looks like, so
        # before reporting the mismatch, ask whether the profile declared one - and if it did,
        # whether it actually reaches the gate.
        if chain and repo is not None:
            target = str(chain.get("delegates_to") or "").strip()
            if target != HOOK_TARGET:
                return False, (
                    f"{where}: adoption.hook_chain.delegates_to is {target!r}, but the gate "
                    f"this standard installs is {HOOK_TARGET}"
                )
            gate = repo / HOOK_TARGET
            if not gate.is_file():
                return False, (
                    f"{where}: a delegation to {HOOK_TARGET} is declared, but that file is not "
                    f"present - re-run the installer"
                )
            gate_digest = sha256_text(normalise(gate.read_text(encoding="utf-8")))
            if gate_digest != expected:
                return False, (
                    f"{where}: a delegation to {HOOK_TARGET} is declared, but that file has "
                    f"been edited since install, so reaching it establishes nothing"
                )
            reached, why = probe_delegating_hook(repo, hook)
            return reached, f"{where}: {hook}: {why}"
        return False, (
            f"{where}: {hook} is executable but is not the hook this standard installed, so "
            f"nothing establishes that it runs the conformance check"
        )
    return True, f"{where}: {hook}"


def staged_paths(
    repo: Path, pathspecs: list[str] | None = None
) -> tuple[list[str], str | None]:
    args = ["diff", "--cached", "--name-only", "--diff-filter=ACMRTD"]
    if pathspecs:
        args.extend(["--", *pathspecs])
    code, out, error = git_diagnostic(repo, *args)
    if code != 0:
        return [], error or f"git exited with status {code}"
    return [line.replace("\\", "/") for line in out.splitlines() if line], None


def staged_artefact(repo: Path, path: str) -> tuple[bool, str | None]:
    """Return existence and file content from the index, not the working tree."""
    code, out = git(repo, "show", f":{path}")
    if code == 0:
        return True, out

    code, out = git(repo, "ls-files", "--cached", "--", path)
    if code == 0 and out:
        return True, None
    return False, None


def load_staged_profile(repo: Path) -> tuple[dict | None, str | None]:
    code, raw = git_bytes(repo, "show", f":{PROFILE_PATH}")
    if code != 0:
        return None, f"{PROFILE_PATH} is absent from the staged snapshot"
    try:
        data = parse_yaml(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - report the staged parse failure
        return None, f"{PROFILE_PATH} is unreadable in the staged snapshot: {type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, (
            f"{PROFILE_PATH} parsed as {type(data).__name__} in the staged snapshot, "
            "expected a mapping"
        )
    return data, None


def staged_file_mode(repo: Path, path: str) -> str | None:
    code, out = git(repo, "ls-files", "--stage", "--", path)
    if code != 0 or not out:
        return None
    return out.split(None, 1)[0]


def check_staged_integrity(repo: Path, findings: list[Finding]) -> None:
    """Validate the commit being created, not only the checked-out working tree."""
    code, staged_record_raw = git_bytes(repo, "show", f":{INSTALL_RECORD}")
    if code != 0:
        findings.append(
            Finding(
                "SP040",
                "The staged snapshot has no install record",
                f"{INSTALL_RECORD} is absent from Git's index.",
                "Stage the installer output before committing.",
                graceable=False,
            )
        )
        return

    try:
        staged_record = json.loads(staged_record_raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        findings.append(
            Finding(
                "SP040",
                "The staged install record is unreadable",
                f"{INSTALL_RECORD}: {type(exc).__name__}: {exc}",
                "Re-run the installer and stage the resulting install record.",
                graceable=False,
            )
        )
        return

    working_record = (repo / INSTALL_RECORD).read_bytes()
    if normalise(staged_record_raw.decode("utf-8")) != normalise(
        working_record.decode("utf-8")
    ):
        findings.append(
            Finding(
                "SP040",
                "The staged install record differs from the checked-out installer output",
                f"{INSTALL_RECORD} is partially staged or was altered directly.",
                "Re-run the installer, then stage its complete output. The install record is "
                "the digest authority and must not be edited independently.",
                graceable=False,
            )
        )
        return

    missing: list[str] = []
    modified: list[str] = []
    for rel, expected in sorted(staged_record.get("files", {}).items()):
        code, raw = git_bytes(repo, "show", f":{rel}")
        if code != 0:
            missing.append(rel)
            continue
        try:
            actual = sha256_text(normalise(raw.decode("utf-8")))
        except UnicodeDecodeError:
            actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            modified.append(rel)

    if missing or modified:
        detail = []
        if missing:
            detail.append("missing: " + ", ".join(missing))
        if modified:
            detail.append("modified: " + ", ".join(modified))
        findings.append(
            Finding(
                "SP040",
                "Standard-owned files are invalid in the staged snapshot",
                "; ".join(detail),
                "Stage the complete installer output. A valid working tree cannot make an "
                "invalid staged control safe to commit.",
                graceable=False,
            )
        )

    wrong_modes = [
        rel
        for rel in staged_record.get("executable_files", [])
        if staged_file_mode(repo, rel) != "100755"
    ]
    if wrong_modes:
        findings.append(
            Finding(
                "SP040",
                "Standard-owned hooks are not executable in the staged snapshot",
                "; ".join(wrong_modes),
                "Run 'git update-index --chmod=+x "
                + " ".join(wrong_modes)
                + "' before committing so Linux clones can execute the hook.",
                graceable=False,
            )
        )

    chosen = staged_record.get("agents")
    block_targets = [AGENTS_FILE]
    if not isinstance(chosen, list) or "copilot" in chosen:
        block_targets.insert(0, COPILOT_INSTRUCTIONS)
    expected_block = staged_record.get("conformance_block_digest")
    for rel in block_targets:
        code, instructions_raw = git_bytes(repo, "show", f":{rel}")
        if code != 0:
            findings.append(
                Finding(
                    "SP040",
                    f"The staged snapshot has no agent instruction file at {rel}",
                    f"{rel} is absent from Git's index.",
                    "Stage the complete installer output.",
                    graceable=False,
                )
            )
            continue
        instructions = normalise(instructions_raw.decode("utf-8", errors="replace"))
        if BLOCK_BEGIN not in instructions or BLOCK_END not in instructions:
            findings.append(
                Finding(
                    "SP040",
                    "The conformance block is absent from the staged snapshot",
                    f"{rel} has no managed block in Git's index.",
                    "Stage the complete installer output.",
                    graceable=False,
                )
            )
            continue
        body = instructions.split(BLOCK_BEGIN, 1)[1].split(BLOCK_END, 1)[0]
        if expected_block and sha256_text(body.strip()) != expected_block:
            findings.append(
                Finding(
                    "SP040",
                    "The conformance block is altered in the staged snapshot",
                    f"{rel} does not match the staged install record.",
                    "Re-run the installer and stage the complete managed block.",
                    graceable=False,
                )
            )


def check_staged_prerequisites(
    repo: Path,
    profile: dict,
    findings: list[Finding],
    exempt_from_placeholder: set[str] | None = None,
) -> None:
    """Block staged gate crossings whose preconditions are absent from the index.

    `exempt_from_placeholder` carries the artefacts the profile declares under
    `placeholder_scan_exemptions`, and it is NOT optional in practice -- the default
    exists so an omitted argument is a missing exemption rather than a crash, exactly
    as `check_prerequisites` defaults it.

    ⚠️ `F176`: this function had no such parameter until 2026-09-19, while its sibling
    `check_prerequisites` had honoured the same declaration since the mechanism was
    built. An adopting repository whose precondition artefact legitimately quotes a
    placeholder word -- an append-only decision log recording that some commit left
    `TODO` markers, say -- could therefore declare the exemption, see it acknowledged
    as an advisory on every run, and still be refused by this check on the one path
    that blocks a commit. plyego hit it: the first change under a gated path after the
    gate took effect could not be committed at all, and the words in question had been
    in that log since May.
    """
    exempt_from_placeholder = exempt_from_placeholder or set()
    for gate in profile.get("prerequisites") or []:
        if not isinstance(gate, dict) or gate.get("status") != "required":
            continue
        if "local_hook" not in (gate.get("enforcement") or []):
            continue

        gate_id = str(gate.get("id", "<unnamed>"))
        paths = [
            path
            for path in ((gate.get("gated_activity") or {}).get("paths") or [])
            if isinstance(path, str) and path
        ]
        touched, pathspec_error = staged_paths(repo, paths)
        if pathspec_error:
            findings.append(
                Finding(
                    "SP042",
                    f"Gate '{gate_id}' has an invalid Git pathspec",
                    f"gated_activity.paths={paths!r}: {pathspec_error}",
                    "Correct the gate paths. A pathspec error must not become a silent "
                    "'no staged changes' result.",
                    graceable=False,
                )
            )
            continue
        if not touched:
            continue

        artefacts = [
            path
            for path in ((gate.get("precondition") or {}).get("artefacts") or [])
            if isinstance(path, str) and path
        ]
        unusable: list[str] = []
        for artefact in artefacts:
            exists, content = staged_artefact(repo, artefact)
            if not exists:
                unusable.append(f"{artefact} (absent from the staged snapshot)")
            elif content is not None and not content.strip():
                unusable.append(f"{artefact} (empty in the staged snapshot)")
            elif (
                content is not None
                and artefact not in exempt_from_placeholder
                and PLACEHOLDER_PATTERN.search(content)
            ):
                unusable.append(f"{artefact} (unfinished in the staged snapshot)")

        if unusable:
            findings.append(
                Finding(
                    "SP039",
                    f"Staged change crosses gate '{gate_id}' without its precondition",
                    f"staged path(s) {', '.join(touched[:5])} are gated, while "
                    f"{'; '.join(unusable)}.",
                    "Stage a complete precondition artefact, unstage the gated change, or remove "
                    "'local_hook' from the enforcement claim if this gate cannot be checked "
                    "before commit. Bypassing with --no-verify remains visible to the history "
                    "audit.",
                    graceable=False,
                )
            )


def _first_audited_second(since: _dt.date | str) -> str:
    """`since`, advanced by one second: the first instant the audit covers (`F158`).

    Parsing failures fall back to the value as given. This runs inside the history audit, and a
    boundary that cannot be advanced should audit MORE rather than less - the safe direction when
    the alternative is silently narrowing a window nobody asked to narrow.
    """
    text = since if isinstance(since, str) else f"{since.isoformat()}T00:00:00"
    try:
        moment = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return (moment + _dt.timedelta(seconds=1)).isoformat()


def commits_touching(
    repo: Path, paths: list[str], since: _dt.date | str
) -> tuple[list[str], str | None]:
    """`since` may be a date or a full ISO instant. Git accepts both, and an instant is what makes
    an adoption-day gate bind from the moment it was adopted rather than from that midnight.

    `F158` / `H25`: **the window opens at the first second Git can distinguish from the
    declaration.** `git log --since` is inclusive at second granularity, and a Git commit timestamp
    is whole seconds - so a commit made in the same second as `effective_from`, whether just before
    or just after it, is indistinguishable from one made at it. Left inclusive, a commit made
    *moments before* adoption is reported as crossing a gate that did not yet exist.

    That false positive is the one an adopter **cannot clear**: they cannot rewrite history that
    predates their adoption, so their only remedy is to file a gate exception for a commit that did
    nothing wrong - which teaches them to record exceptions for non-events and devalues the
    mechanism. The cost of excluding the boundary is that a commit made in that same second *after*
    the gate took effect goes unaudited. One second, against a ceremony that erodes a real control.

    For a date-only `effective_from` this excludes only the midnight second and leaves the whole day
    audited, so `F48`'s fix - that a bare date means midnight, not "whenever you run the check" -
    is untouched.
    """
    code, out, error = git_diagnostic(
        repo,
        "log",
        f"-{MAX_HISTORY_COMMITS}",
        f"--since={_first_audited_second(since)}",
        "--format=%H",
        "--",
        *paths,
    )
    if code != 0:
        return [], error or f"git exited with status {code}"
    return [line for line in out.splitlines() if line], None


def effective_instant(raw: object) -> _dt.datetime:
    """`effective_from` as one comparable moment, for ordering only.

    `SP034` refuses to let a gate's effective point move forward, because doing so silently discards
    every violation in between. It compared DATES, which was complete while the field could only be
    a date. `DR-44` let it carry a time, and a date-only comparison would then have let
    `2026-09-01` become `2026-09-01T18:00` unnoticed - a real narrowing of the window, created by
    the same change that widened the field.

    A naive value is ordered as UTC. That is a choice about ORDERING within one repository's own
    history, not a claim about which instant it denotes, and it cannot reorder two values that
    already share a form.
    """
    _day, since = parse_effective_from(raw)
    moment = _dt.datetime.fromisoformat(since)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_dt.timezone.utc)
    return moment


def _effective_is_future(raw: object, day: _dt.date, today: _dt.date) -> bool:
    """Whether this `effective_from` is still to come - `rules.effective_is_future`, held once
    (`DR-48`) so the wizard refuses exactly what `SP033` refuses."""
    return rules.effective_is_future(raw, day, today)


def parse_effective_from(raw: object) -> tuple[_dt.date, str]:
    """`effective_from` as `(date, git --since argument)` - `rules.parse_effective_from`, held once
    (`DR-48`). `F47` (an instant may be given) and `F48` (a bare date means midnight, stated) are
    recorded on the rule itself."""
    return rules.parse_effective_from(raw)


def blob_exists(repo: Path, sha: str, path: str) -> bool:
    code, _ = git(repo, "cat-file", "-e", f"{sha}:{path}")
    return code == 0


def historical_paths(repo: Path, path: str) -> list[str]:
    """Every path this artefact has had, following renames. Newest first, current path always in.

    `F30`: the audit resolved a precondition at its CURRENT path and asked whether that path
    existed in each historical commit. Renaming a file - without changing a word of it -
    retroactively reported every earlier commit as having crossed the gate uncovered. It happened
    twice here, on renames this repository chose for its own good reasons (`DR-30`, `DR-31`), and
    each time the only available remedy was an exception record for work that violated nothing.

    **Git's rename detection is a heuristic, and a control may not silently trust one.** Two things
    keep that honest. This function only ever ADDS paths to look for, so it can clear a false
    violation and can never hide a commit where nothing existed under any name. And every rename it
    follows is reported on the run by `audit_gate_history`, so an adopter sees which chain was
    trusted rather than merely seeing a check go quiet.

    Falls back to `[path]` - the strict, pre-`F30` behaviour - whenever git cannot answer: a
    directory rather than a file, no history, or `--follow`'s single-path requirement unmet. A
    fallback that errs toward reporting is the right direction for a control.
    """
    # `--follow` is for a single FILE. Pointed at a directory it silently traces some file
    # inside it instead and reports that as the directory's own former name - harmless here, since
    # a file existing implies its directory did, but it is accidental behaviour rather than
    # designed, and relying on an accident inside a control is how a control stops meaning what it
    # says. A directory precondition keeps the strict check.
    if (repo / path).is_dir():
        return [path]

    code, out = git(
        repo, "log", "--follow", "--name-status", "--format=", "--", path
    )
    if code != 0:
        return [path]

    found: list[str] = [path]
    for line in out.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        # `F133`: a COPY is not a rename, and admitting its source was a control passing while not
        # holding. `--follow` emits `C100\tsource\tnew` when a file is created byte-identical to
        # one already tracked - which is exactly what `adopt` does when it scaffolds an artefact
        # from `.standards/seeds/`. The source fell through to the branch below, which takes
        # `parts[1]`, so the SEED became a former name of the register. The seed is installed
        # payload and is never deleted, so the audit then found the artefact "present" at every
        # commit, including ones that deleted it and changed a gated path.
        if parts[0].startswith("C"):
            continue
        # `R100\told\tnew` for a rename; `A`/`M`/`D` carry a single path.
        if parts[0].startswith("R") and len(parts) >= 3:
            candidates = [parts[1], parts[2]]
        elif len(parts) >= 2:
            candidates = [parts[1]]
        else:
            continue
        for candidate in candidates:
            if candidate and candidate not in found:
                found.append(candidate)

    # And the general property behind that specific fix, because rejecting `C` records corrects
    # git's classification and this states what a former name IS: **a rename leaves the old path
    # gone; a copy leaves both.** A candidate that still exists in the tree today is therefore not
    # a former name of anything, whatever `--follow` called it.
    #
    # This errs toward REPORTING, which the docstring above argues is the right direction for a
    # control: if a path was genuinely renamed away and something unrelated later took its old
    # name, that name stops being trusted and the strict, pre-`F30` behaviour returns for it. A
    # false violation can be cleared by a person; a violation never reported cannot.
    surviving = [name for name in found[1:] if not blob_exists(repo, "HEAD", name)]
    return [path, *surviving]


def commit_subject(repo: Path, sha: str) -> str:
    code, out = git(repo, "log", "-1", "--format=%h %ad %s", "--date=short", sha)
    return out if code == 0 else sha[:8]


def record_validator(repo: Path, schema_rel: str) -> tuple[Any | None, str | None]:
    """A schema validator for one installed record type.

    Generalised from `exception_validator` when pattern C arrived (DR-26). Gate exceptions and
    the four record-based controls are the same problem - a directory of YAML records validated
    against a schema this framework ships - and a second loader would have been a second place
    for the jsonschema-absent path to be got wrong.

    The schema is read from the INSTALLED copy, whose integrity SP004/SP005 anchor, rather than
    from wherever the checker happens to be running.
    """
    schema, error = load_yaml(repo / schema_rel)
    if error:
        return None, error
    try:
        import jsonschema
    except ImportError:
        return None, "jsonschema is not installed"
    return (
        jsonschema.Draft202012Validator(
            schema,
            format_checker=jsonschema.FormatChecker(),
        ),
        None,
    )


def exception_validator(repo: Path) -> tuple[Any | None, str | None]:
    return record_validator(repo, EXCEPTION_SCHEMA_PATH)


def validated_exception(
    repo: Path,
    rel: str,
    data: Any,
    validator: Any,
    findings: list[Finding],
) -> tuple[str, set[str]] | None:
    errors = sorted(validator.iter_errors(data), key=lambda error: list(error.path))
    if errors:
        detail = "; ".join(
            f"{'/'.join(str(part) for part in error.path) or '(root)'}: {error.message}"
            for error in errors[:5]
        )
        # A commit SHA is hex, and roughly 1 in 43 seven-character prefixes is entirely
        # digits (no a-f). Written unquoted in YAML, a value like `3516272` parses as an
        # integer, not a string - "is not of type 'string'" reports correctly, but gives no
        # hint why a genuinely correct-looking SHA fails. Found the hard way: this exact
        # shape made ACT-024's own test suite intermittently fail (ACT-024, DR-34) - the
        # test wrote an unquoted short SHA, and roughly one run in forty happened to draw
        # one that was all digits.
        digit_only_commit = any(
            list(error.path)[:1] == ["commits"]
            and isinstance(error.instance, int)
            and not isinstance(error.instance, bool)
            for error in errors
        )
        fix = f"Correct the record against {EXCEPTION_SCHEMA_PATH}. An invalid exception provides no coverage."
        if digit_only_commit:
            fix += (
                " A commit entry that is all digits (no a-f) parses as a YAML number unless "
                'quoted - write it as "1234567", not 1234567.'
            )
        findings.append(
            Finding(
                "SP043",
                f"Gate exception '{rel}' is invalid",
                detail,
                fix,
                graceable=False,
            )
        )
        return None

    gate_id = data["gate_id"]
    resolved: set[str] = set()
    for abbreviated in data["commits"]:
        code, full, error = git_diagnostic(
            repo,
            "rev-parse",
            "--verify",
            f"{abbreviated}^{{commit}}",
        )
        if code != 0 or not full:
            findings.append(
                Finding(
                    "SP043",
                    f"Gate exception '{rel}' names an unresolved commit",
                    f"{abbreviated!r}: {error or 'not a unique commit in this repository'}",
                    "Use a unique full or abbreviated commit SHA from this repository. An "
                    "unresolved exception provides no coverage.",
                    graceable=False,
                )
            )
            return None
        resolved.add(full.lower())
    return gate_id, resolved


def load_exceptions(repo: Path, findings: list[Finding]) -> dict[str, set[str]]:
    """Map gate_id -> set of commit SHAs an exception record covers.

    An exception is a legitimate escape hatch that leaves a permanent mark. A control
    with no legitimate exception route gets bypassed illegitimately instead.
    """
    covered: dict[str, set[str]] = {}
    directory = repo / EXCEPTIONS_DIR
    if not directory.is_dir():
        return covered
    validator, validator_error = exception_validator(repo)
    if validator is None:
        findings.append(
            Finding(
                "SP043",
                "Gate exceptions could not be validated",
                validator_error or "the exception schema validator is unavailable",
                f"Restore {EXCEPTION_SCHEMA_PATH} and install jsonschema.",
                graceable=False,
            )
        )
        return covered
    for path in sorted(directory.glob("*.y*ml")):
        data, error = load_yaml(path)
        if error:
            findings.append(
                duplicate_key_finding(path.relative_to(repo).as_posix(), error)
                if is_duplicate_key(error) else
                Finding(
                    "SP043",
                    f"Gate exception '{path.relative_to(repo).as_posix()}' is unreadable",
                    error,
                    "Correct or remove the invalid exception. It provides no coverage.",
                    graceable=False,
                )
            )
            continue
        validated = validated_exception(
            repo,
            path.relative_to(repo).as_posix(),
            data,
            validator,
            findings,
        )
        if validated is None:
            continue
        gate_id, commits = validated
        bucket = covered.setdefault(gate_id, set())
        bucket.update(commits)
    return covered


def load_staged_exceptions(repo: Path, findings: list[Finding]) -> dict[str, set[str]]:
    """Map gate exceptions from Git's index, ignoring untracked and unstaged records."""
    code, out = git(repo, "ls-files", "--cached", "--", EXCEPTIONS_DIR)
    if code != 0:
        return {}
    try:
        import yaml  # noqa: F401 - the guard: no PyYAML, no staged exceptions to read
    except ImportError:
        return {}

    validator, validator_error = exception_validator(repo)
    if validator is None:
        findings.append(
            Finding(
                "SP043",
                "Staged gate exceptions could not be validated",
                validator_error or "the exception schema validator is unavailable",
                f"Restore {EXCEPTION_SCHEMA_PATH} and install jsonschema.",
                graceable=False,
            )
        )
        return {}

    covered: dict[str, set[str]] = {}
    for rel in sorted(
        line for line in out.splitlines() if line.lower().endswith((".yaml", ".yml"))
    ):
        code, raw = git_bytes(repo, "show", f":{rel}")
        if code != 0:
            continue
        try:
            data = parse_yaml(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - report malformed staged records
            error = f"{type(exc).__name__}: {exc}"
            findings.append(
                duplicate_key_finding(rel, error) if is_duplicate_key(error) else
                Finding(
                    "SP043",
                    f"Staged gate exception '{rel}' is unreadable",
                    error,
                    "Correct or unstage the invalid exception. It provides no coverage.",
                    graceable=False,
                )
            )
            continue
        validated = validated_exception(repo, rel, data, validator, findings)
        if validated is None:
            continue
        gate_id, commits = validated
        bucket = covered.setdefault(gate_id, set())
        bucket.update(commits)
    return covered


def earliest_declared_effective_from(repo: Path, gate_id: str) -> str | None:
    """The earliest effective_from this gate has ever carried, read from git history.

    This is what makes effective_from immutable in the only direction that matters.
    Moving the date forward would silently erase every violation between the old date
    and the new one, which is the one way this control could be gamed from inside.
    """
    if not git_available(repo):
        return None
    code, out = git(repo, "log", "-200", "--format=%H", "--", PROFILE_PATH)
    if code != 0:
        return None
    earliest: _dt.date | None = None
    try:
        import yaml
    except ImportError:
        return None
    for sha in [line for line in out.splitlines() if line]:
        code, blob = git(repo, "show", f"{sha}:{PROFILE_PATH}")
        if code != 0 or not blob:
            continue
        # Deliberately NOT parse_yaml (`DR-89`): a committed profile cannot be corrected, and
        # refusing one would change what this function concludes about the past - this
        # repository's own history carries F179's duplicate from 2026-09-19 to 2026-09-24. A
        # duplicate is refused where it can still be fixed: the working and staged profile.
        try:
            data = rules.dates_as_strings(yaml.safe_load(blob))
        except Exception:  # noqa: BLE001 - a historical profile may be malformed
            continue
        if not isinstance(data, dict):
            continue
        for gate in data.get("prerequisites") or []:
            if not isinstance(gate, dict) or gate.get("id") != gate_id:
                continue
            raw = gate.get("effective_from")
            if raw is None:
                continue
            try:
                seen = effective_instant(raw)
            except ValueError:
                continue
            if earliest is None or seen < effective_instant(earliest):
                earliest = str(raw)
    return earliest


def audit_gate_history(
    repo: Path,
    gate: dict,
    effective_from: _dt.date,
    exceptions: dict[str, set[str]],
    findings: list[Finding],
    notes: list[str] | None = None,
    since: str | None = None,
) -> None:
    """Every commit touching a gated path must have had the preconditions in place."""
    gate_id = str(gate.get("id"))
    gated = gate.get("gated_activity") or {}
    precondition = gate.get("precondition") or {}
    paths = [p for p in (gated.get("paths") or []) if isinstance(p, str) and p]
    artefacts = [a for a in (precondition.get("artefacts") or []) if isinstance(a, str) and a]
    if not paths or not artefacts:
        return

    covered = exceptions.get(gate_id, set())
    violations: list[tuple[str, list[str]]] = []
    commits, pathspec_error = commits_touching(repo, paths, since or effective_from)
    if pathspec_error:
        findings.append(
            Finding(
                "SP042",
                f"Gate '{gate_id}' has an invalid Git pathspec",
                f"gated_activity.paths={paths!r}: {pathspec_error}",
                "Correct the gate paths. A failed history query must not be treated as an "
                "empty compliant history.",
                graceable=False,
            )
        )
        return

    # An artefact is looked for under every name it has ever had, not only its current one
    # (`F30`). Resolved once per gate rather than per commit: `--follow` is a log walk.
    known_paths = {a: historical_paths(repo, a) for a in artefacts}
    for artefact, names in known_paths.items():
        if len(names) > 1 and notes is not None:
            notes.append(
                f"{gate_id}: precondition {artefact} followed through "
                f"{len(names) - 1} rename(s): {' <- '.join(names)}"
            )

    for sha in commits:
        if sha.lower() in covered:
            continue
        missing = [
            a for a in artefacts if not any(blob_exists(repo, sha, p) for p in known_paths[a])
        ]
        if missing:
            violations.append((sha, missing))

    if not violations:
        return

    shown = "; ".join(
        f"{commit_subject(repo, sha)} (missing {', '.join(missing)})"
        for sha, missing in violations[:3]
    )
    if len(violations) > 3:
        shown += f"; and {len(violations) - 3} more"
    findings.append(
        Finding(
            "SP035",
            f"Gate '{gate_id}' was crossed without its precondition",
            f"{len(violations)} commit(s) since {since or effective_from.isoformat()} changed a gated "
            f"path while a required artefact was absent: {shown}",
            "Either the gate was not honoured, or it is declared over paths it should not "
            f"cover. Correct the gate, or record the exception in {EXCEPTIONS_DIR}/ with a "
            "gate_id, the commit SHAs, an owner and a rationale.",
            graceable=True,
        )
    )


def placeholder_exemptions(
    repo: Path, profile: dict, findings: list[Finding], notes: list[str]
) -> set[str]:
    """Artefacts the profile declares exempt from the placeholder scan (F16, DR-22).

    The exemption is narrow on purpose. It suppresses the placeholder branch of SP032 and
    nothing else: an exempt artefact must still exist and must still be non-empty, and both
    remain checked.

    It is DECLARED IN THE PROFILE rather than marked inside the artefact. A template able to
    exempt itself would be precisely the hole SP032 exists to close, so the declaration lives
    where a reviewer reads it and a diff shows it.

    Every exemption is reported as an advisory on every run. A control that has been narrowed
    must say it was narrowed - a silently narrowed control is the shape this register has
    recorded more than any other.
    """
    declared = profile.get("placeholder_scan_exemptions") or []
    exempt: set[str] = set()
    for entry in declared:
        if not isinstance(entry, dict):
            continue
        artefact = entry.get("artefact")
        if not isinstance(artefact, str) or not artefact:
            continue
        if not (repo / artefact).is_file():
            findings.append(
                Finding(
                    "SP050",
                    "A placeholder-scan exemption names an artefact that does not exist",
                    f"{artefact} is declared exempt but is not present.",
                    "Remove the exemption or correct the path. A stale exemption silently "
                    "widens what this check tolerates, and outlives the thing it was written "
                    "for.",
                    graceable=True,
                )
            )
            continue
        exempt.add(artefact)
        notes.append(
            f"{artefact} is exempt from the placeholder scan by declaration: "
            f"{str(entry.get('rationale', '')).strip()}"
        )
    return exempt


def check_prerequisites(
    repo: Path,
    profile: dict,
    findings: list[Finding],
    today: _dt.date,
    notes: list[str],
    staged_snapshot: bool = False,
    exempt_from_placeholder: set[str] | None = None,
    install_record: dict | None = None,
) -> None:
    """Prerequisite gates: artefact X must exist before activity Y may begin.

    The standard's other controls describe what a repository does. A gate describes
    what a repository may not do yet. That is a different and largely absent shape of
    control, and it is the shape both findings of the first profile review took.
    """
    # Defaulted here too: the parameter is optional, and `in None` would be a crash rather
    # than a missing exemption.
    exempt_from_placeholder = exempt_from_placeholder or set()
    level = str(profile.get("conformance_level", "")).strip()
    gates_raw = profile.get("prerequisites")

    if gates_raw is None:
        findings.append(
            Finding(
                "SP027",
                "The profile declares no prerequisite gates",
                "The 'prerequisites' block is absent.",
                "Add a 'prerequisites' block. It may be a short list, but it must exist: "
                "a repository that has decided it needs no gates should record that decision "
                "rather than leave the question unasked. See core/PREREQUISITE_GATES.md.",
                graceable=True,
            )
        )
        return

    if not isinstance(gates_raw, list):
        findings.append(
            Finding(
                "SP028",
                "The prerequisites block is malformed",
                f"'prerequisites' parsed as {type(gates_raw).__name__}, expected a list.",
                "See templates/application-profile.yaml for the shape.",
                graceable=True,
            )
        )
        return

    declared: dict[str, dict] = {}
    needs_hook_check = any(
        isinstance(gate, dict) and "local_hook" in (gate.get("enforcement") or [])
        for gate in gates_raw
    )
    declared_chain = (profile.get("adoption") or {}).get("hook_chain")
    hook_state, hook_detail = (
        active_pre_commit_hook(
            repo,
            install_record,
            chain=declared_chain if isinstance(declared_chain, dict) else None,
        )
        if needs_hook_check
        else (HOOK_ACTIVE, "no gate claims local hook enforcement")
    )
    # `F157` / `DR-84`. Reported on EVERY run where it applies, because a control that reports
    # findings but not liveness cannot be told apart, while silent, from one that is passing. An
    # adopter running the checker in CI is told what this run could and could not see, rather than
    # being handed a negative about a machine where a local hook was never going to exist.
    if needs_hook_check and hook_state == HOOK_UNESTABLISHED:
        notes.append(
            f"local_hook is claimed and this run cannot establish it: {hook_detail}. "
            "core.hooksPath is local Git configuration and is never tracked, so a fresh clone - "
            "which is what a CI runner checks out - has no hook by construction. Run the checker "
            "in a working checkout to verify the claim; a hook that IS present and does not reach "
            "the gate is still reported as SP038."
        )
    history_available = git_history_available(repo)
    exceptions = (
        load_staged_exceptions(repo, findings)
        if staged_snapshot
        else load_exceptions(repo, findings)
    ) if history_available else {}
    for index, gate in enumerate(gates_raw):
        if not isinstance(gate, dict):
            findings.append(
                Finding(
                    "SP028",
                    "A prerequisite gate is malformed",
                    f"prerequisites[{index}] parsed as {type(gate).__name__}, expected a mapping.",
                    "Each gate is a mapping with id, status, precondition and gated_activity.",
                    graceable=True,
                )
            )
            continue
        gate_id = gate.get("id")
        if not isinstance(gate_id, str) or not gate_id:
            findings.append(
                Finding(
                    "SP028",
                    "A prerequisite gate has no identifier",
                    f"prerequisites[{index}] has no 'id'.",
                    "Give the gate a catalogue id from core/PREREQUISITE_GATES.md, or a "
                    "repository-specific id with catalogue_id: custom.",
                    graceable=True,
                )
            )
            continue
        if gate_id in declared:
            findings.append(
                Finding(
                    "SP028",
                    f"Prerequisite gate '{gate_id}' is declared more than once",
                    "Duplicate gate identifiers make the effective decision ambiguous.",
                    "Declare each gate exactly once.",
                    graceable=True,
                )
            )
            continue
        declared[gate_id] = gate

        catalogue_id = gate.get("catalogue_id", gate_id)
        if catalogue_id != "custom" and gate_id not in GATE_CATALOGUE:
            findings.append(
                Finding(
                    "SP028",
                    f"Prerequisite gate '{gate_id}' is not in the catalogue",
                    f"'{gate_id}' is not a catalogue gate and catalogue_id is not 'custom'.",
                    "Use a catalogue id from core/PREREQUISITE_GATES.md, or set "
                    "catalogue_id: custom to declare a repository-specific gate.",
                    graceable=True,
                )
            )

        status = gate.get("status")
        if status not in GATE_STATUSES:
            findings.append(
                Finding(
                    "SP028",
                    f"Prerequisite gate '{gate_id}' has no usable status",
                    f"status is {status!r}.",
                    f"Set status to one of: {', '.join(sorted(GATE_STATUSES))}.",
                    graceable=True,
                )
            )
            continue

        rationale = gate.get("rationale")
        if status in {"deferred", "not_applicable"} and not (
            isinstance(rationale, str) and rationale.strip()
        ):
            findings.append(
                Finding(
                    "SP031",
                    f"Gate '{gate_id}' is {status} without a reason",
                    "A gate that does not apply, or does not apply yet, carries no rationale.",
                    "State why. 'not_applicable' is a legitimate answer and an unjustified one "
                    "is not.",
                    graceable=True,
                )
            )
        if status == "deferred":
            owner = gate.get("owner")
            revisit = gate.get("revisit_by")
            if not (isinstance(owner, str) and owner.strip()) or revisit is None:
                findings.append(
                    Finding(
                        "SP031",
                        f"Gate '{gate_id}' is deferred without an owner or a revisit date",
                        f"owner={owner!r}, revisit_by={revisit!r}.",
                        "A deferral with no owner and no date is an omission wearing a "
                        "decision's clothes. Give it both.",
                        graceable=True,
                    )
                )

        if status != "required":
            continue

        # An enforcement list that cannot be contradicted is decoration. The hook must be in
        # Git's active hooks directory, not merely present somewhere in the working tree.
        # `F157`: only where a hook IS present and does not reach the gate. Nothing at all is
        # reported above as not-established, never as a finding.
        if "local_hook" in (gate.get("enforcement") or []) and hook_state == HOOK_WRONG:
            findings.append(
                Finding(
                    "SP038",
                    # F28. This said "there is no hook", which was accurate only in one of the
                    # three ways the claim can fail: no hook at all, a hook that is not this
                    # standard's, or hooks declined at install. The last two leave an executable
                    # pre-commit in place, and the old wording read as plainly wrong against a
                    # repository that has one.
                    f"Gate '{gate_id}' claims hook enforcement that is not in place",
                    f"enforcement lists 'local_hook', but {hook_detail}.",
                    f"Re-run the installer so {STANDARD_HOOKS_PATH}/pre-commit is installed and "
                    f"core.hooksPath is set to {STANDARD_HOOKS_PATH}, or remove the claim and "
                    "rely on the history audit. If this repository keeps its own hook system, "
                    "two routes stay open (DR-66): install with --chain, have your own hook run "
                    f"{HOOK_TARGET}, and declare adoption.hook_chain - this check then verifies "
                    "by effect that your chain reaches the gate; or install with --no-hooks and "
                    "do not claim local_hook. Claiming an inactive control is worse than not "
                    "having it.",
                    graceable=True,
                )
            )

        # From here on the gate is live, so its content must actually hold up.
        precondition = gate.get("precondition") or {}
        artefacts = [
            a for a in (precondition.get("artefacts") or []) if isinstance(a, str) and a
        ]
        for artefact in artefacts:
            if framework_owned(artefact, install_record):
                findings.append(
                    Finding(
                        "SP059",
                        f"Gate '{gate_id}' names a file this framework installed as its precondition",
                        f"{artefact} is in the install record: it exists because Surfaceplate was "
                        f"installed, so this gate is satisfied by installing the framework and "
                        f"guards nothing of this repository's own.",
                        "Name an artefact of this repository's own - the register, the decision "
                        "log, the changelog this gate is about. If none exists yet, "
                        "`surfaceplate adopt` offers to create one.",
                        graceable=True,
                    )
                )
                continue
            target = repo / artefact
            staged_exists, staged_content = (
                staged_artefact(repo, artefact) if staged_snapshot else (False, None)
            )
            exists = staged_exists if staged_snapshot else target.exists()
            if not exists:
                findings.append(
                    Finding(
                        "SP032",
                        f"Gate '{gate_id}' requires an artefact that does not exist",
                        f"{artefact} is named as a precondition but is not present"
                        + (" in the staged snapshot." if staged_snapshot else "."),
                        "Create the artefact, correct the path, or change the gate's status. "
                        "A gate whose precondition cannot be satisfied is not a control.",
                        graceable=not (
                            staged_snapshot
                            and "local_hook" in (gate.get("enforcement") or [])
                        ),
                    )
                )
                continue
            if staged_snapshot and staged_content is not None:
                text = staged_content
            elif not staged_snapshot and target.is_file():
                try:
                    text = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
            else:
                text = None
            if text is not None:
                if not text.strip():
                    findings.append(
                        Finding(
                            "SP032",
                            f"Gate '{gate_id}' names an empty precondition artefact",
                            f"{artefact} exists but is empty.",
                            "An empty file satisfies a path check and no one else.",
                            graceable=not (
                                staged_snapshot
                                and "local_hook" in (gate.get("enforcement") or [])
                            ),
                        )
                    )
                elif artefact in exempt_from_placeholder:
                    pass  # declared exempt; existence and non-emptiness were still checked
                elif seed_note(f"gate '{gate_id}'", artefact, text, notes) is None and PLACEHOLDER_PATTERN.search(text):
                    findings.append(
                        Finding(
                            "SP032",
                            f"Gate '{gate_id}' names an unfinished precondition artefact",
                            f"{artefact} still contains template placeholders.",
                            # F26. This read "A template is not a design policy" for every one of
                            # the nineteen gates - wording written for design_authority and copied
                            # into the generic path, where it says nothing about a work register or
                            # a changelog. It also named no remedy, though one has existed since
                            # DR-22, so an adopter meeting a legitimate mention had nothing to go
                            # on. Plyego is the evidence: a closed work item whose title quotes a
                            # placeholder token because that literal string WAS the defect.
                            "Complete the artefact. A template is not a finished artefact. If it "
                            "legitimately quotes these tokens - a register recording a defect "
                            "about one, a changelog describing this control - declare it in "
                            "placeholder_scan_exemptions with a rationale; existence, "
                            "non-emptiness and tracking stay checked.",
                            graceable=not (
                                staged_snapshot
                                and "local_hook" in (gate.get("enforcement") or [])
                            ),
                        )
                    )

        raw_effective = gate.get("effective_from")
        if raw_effective is None:
            findings.append(
                Finding(
                    "SP033",
                    f"Gate '{gate_id}' records no effective date",
                    "effective_from is absent.",
                    "Add 'effective_from: YYYY-MM-DD' - the date from which this gate binds. "
                    "History before that date is out of scope, which is what makes adoption "
                    "possible without rewriting the past.",
                    graceable=True,
                )
            )
            continue
        try:
            effective_from, effective_since = parse_effective_from(raw_effective)
        except ValueError:
            findings.append(
                Finding(
                    "SP033",
                    f"Gate '{gate_id}' has an unreadable effective date",
                    f"effective_from is {raw_effective!r}, which is not an ISO date.",
                    "Use YYYY-MM-DD, or YYYY-MM-DDThh:mm:ss+hh:mm to bind from an instant.",
                    graceable=True,
                )
            )
            continue
        # Compared as an INSTANT where one is given: a date-only value means midnight, so
        # `date > today` was the right test for it and still is. An instant later today is
        # genuinely in the future and must still be refused - widening the field must not widen
        # what `SP033` tolerates.
        if _effective_is_future(raw_effective, effective_from, today):
            findings.append(
                Finding(
                    "SP033",
                    f"Gate '{gate_id}' is dated in the future",
                    f"effective_from is {effective_from.isoformat()}, which is after today.",
                    "A gate that binds later is a deferral. Set status: deferred with an owner "
                    "and a revisit_by date, and say so.",
                    graceable=True,
                )
            )
            continue

        earliest = earliest_declared_effective_from(repo, gate_id)
        # Compared as INSTANTS since `DR-44`: a date-only comparison would let
        # `2026-09-01` become `2026-09-01T18:00` unnoticed, narrowing the window this
        # control exists to keep from narrowing.
        if earliest is not None and effective_instant(raw_effective) > effective_instant(earliest):
            findings.append(
                Finding(
                    "SP034",
                    f"Gate '{gate_id}' has had its effective date moved forward",
                    # `F92`: each value as declared - an instant later on the same day rendered
                    # as the date read "2026-09-02 was previously 2026-09-02".
                    f"effective_from is {str(raw_effective).strip()}, but this gate previously "
                    f"declared {earliest} in the profile's own history.",
                    "Restore the earlier date. Moving it forward silently discards every "
                    "violation in between, which is the one way this control can be gamed from "
                    "inside the repository.",
                    graceable=False,
                )
            )
            continue

        if history_available:
            audit_gate_history(
                repo, gate, effective_from, exceptions, findings, notes, since=effective_since
            )

    required = LEVEL_REQUIRED_GATES.get(level, set())
    builds_ui = profile.get("builds_user_interface")

    if builds_ui is None:
        if level in LEVELS_REQUIRING_FULL_DECLARATION:
            findings.append(
                Finding(
                    "SP037",
                    "The profile does not say whether this repository builds a user interface",
                    "'builds_user_interface' is absent.",
                    "Add 'builds_user_interface: true' or 'false'. It decides whether the four "
                    "interface gates bind. The question is not optional at this level, because "
                    "the answer is the difference between a floor and no floor.",
                    graceable=True,
                )
            )
    elif not isinstance(builds_ui, bool):
        findings.append(
            Finding(
                "SP037",
                "'builds_user_interface' is not a yes or no",
                f"found {builds_ui!r}.",
                "Use true or false.",
                graceable=True,
            )
        )
    elif builds_ui:
        if level in LEVELS_REQUIRING_FULL_DECLARATION:
            required = required | DESIGN_GATES
        for gate_id in sorted(DESIGN_GATES):
            gate = declared.get(gate_id)
            if gate is not None and gate.get("status") == "not_applicable":
                findings.append(
                    Finding(
                        "SP037",
                        f"Gate '{gate_id}' is not_applicable in a repository that builds a UI",
                        "the profile declares builds_user_interface: true.",
                        "An interface gate cannot be inapplicable to a repository that builds "
                        "interfaces. Decide it required, or correct builds_user_interface.",
                        graceable=True,
                    )
                )
    else:
        for gate_id in sorted(DESIGN_GATES):
            gate = declared.get(gate_id)
            if gate is not None and gate.get("status") != "not_applicable":
                findings.append(
                    Finding(
                        "SP037",
                        f"Gate '{gate_id}' is {gate.get('status')} in a repository with no UI",
                        "the profile declares builds_user_interface: false.",
                        "If there is no interface these gates are not_applicable, and saying so "
                        "is a claim that can be checked. If there is one, correct "
                        "builds_user_interface rather than the gate.",
                        graceable=True,
                    )
                )

    for gate_id in sorted(required):
        gate = declared.get(gate_id)
        if gate is None:
            findings.append(
                Finding(
                    "SP029",
                    f"Conformance level '{level}' requires gate '{gate_id}'",
                    f"'{gate_id}' is absent from prerequisites. "
                    f"{GATE_CATALOGUE.get(gate_id, '')}",
                    f"Declare '{gate_id}' as required, or declare a lower conformance level.",
                    graceable=True,
                )
            )
            continue
        if gate.get("status") != "required":
            findings.append(
                Finding(
                    "SP030",
                    f"Conformance level '{level}' requires gate '{gate_id}' to be required",
                    f"found status {gate.get('status')!r}.",
                    f"Either decide '{gate_id}' as required, or declare a lower level.",
                    graceable=True,
                )
            )

    if level in LEVELS_REQUIRING_FULL_DECLARATION:
        undeclared = sorted(set(GATE_CATALOGUE) - set(declared))
        if undeclared:
            findings.append(
                Finding(
                    "SP029",
                    f"Conformance level '{level}' leaves catalogue gates undecided",
                    "not declared: " + ", ".join(undeclared[:8])
                    + (f" (and {len(undeclared) - 8} more)" if len(undeclared) > 8 else ""),
                    "Declare each one required, deferred or not_applicable with a reason. "
                    "A repository with no user interface should say so, not omit the question.",
                    graceable=True,
                )
            )

    auditable = [
        gate
        for gate in declared.values()
        if gate.get("status") == "required"
        and (gate.get("gated_activity") or {}).get("paths")
        and (gate.get("precondition") or {}).get("artefacts")
    ]
    if auditable and not history_available:
        notes.append(
            f"Git history was not available, so none of the {len(auditable)} auditable gate(s) "
            "were checked against the commits that crossed them. This is an absence of "
            "evidence, not evidence of conformance."
        )
    elif auditable and shallow_clone(repo):
        notes.append(
            f"This is a SHALLOW clone, so the {len(auditable)} auditable gate(s) were checked "
            "against only the commits it contains - which may be one. A history audit that "
            "found nothing here has established nothing. Fetch full history (for GitHub "
            "Actions, actions/checkout with fetch-depth: 0) if this run is meant to be evidence."
        )


def grace_state(record: dict, today: _dt.date) -> tuple[bool, str]:
    """Return (in_grace, human-readable explanation)."""
    installed_raw = str(record.get("first_installed_at") or record.get("installed_at", ""))[:10]
    try:
        installed = _dt.date.fromisoformat(installed_raw)
    except ValueError:
        return False, "the first-install date is unreadable, so no grace window applies"

    hard_cap = installed + _dt.timedelta(days=MAX_GRACE_DAYS)
    declared_raw = str(record.get("grace_expires", ""))[:10]
    try:
        declared = _dt.date.fromisoformat(declared_raw)
    except ValueError:
        return False, "no grace window is recorded"

    effective = min(declared, hard_cap)
    if today <= effective:
        remaining = (effective - today).days
        note = f"grace expires {effective.isoformat()} ({remaining} day(s) remaining)"
        if effective < declared:
            note += f"; capped at {MAX_GRACE_DAYS} days from install, ignoring the recorded "
            note += f"{declared.isoformat()}"
        return True, note
    return False, f"the grace window expired on {effective.isoformat()}"


# --- Entry point -------------------------------------------------------------


class Report:
    """One evaluation of a repository: what was found, and the verdict.

    `DR-49`: the verdict, the exit code and every finding are data, rendered as text, JSON or
    SARIF by the functions below. Exit codes are a public contract read by the installed hook and
    workflow: 0 pass (or graced findings, `WARN`), 1 findings that fail, 2 not installed, 3 usage
    error, 4 internal error.
    """

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.record: dict | None = None
        self.profile: dict | None = None
        self.findings: list[Finding] = []
        self.notes: list[str] = []
        self.declared_not_checked: tuple[str, list[str]] | None = None
        self.verdict = "PASS"
        self.explanation = ""
        self.exit_code = 0

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if not f.graceable]

    @property
    def graceable(self) -> list[Finding]:
        return [f for f in self.findings if f.graceable]


def evaluate(repo: Path, today: _dt.date, no_grace: bool, staged: bool, currency: bool = False) -> Report:
    report = Report(repo)
    findings = report.findings
    notes = report.notes

    # Bound before the branch below, because the level-reporting block after it runs whether
    # or not the standard is installed. Leaving it bound only inside the installed path made an
    # UNINSTALLED repository crash with UnboundLocalError before it could print SP001 - caught
    # by the two existing tests that check exactly that path.
    profile: dict | None = None

    record = check_install_record(repo, findings)
    report.record = record
    if record is not None:
        check_integrity(repo, record, findings)
        check_conformance_block(repo, record, findings)
        check_workflow(repo, findings)
        if staged:
            check_staged_integrity(repo, findings)
            staged_profile, staged_error = load_staged_profile(repo)
            if staged_error:
                profile = None
                findings.append(
                    duplicate_key_finding(f"{PROFILE_PATH} (staged)", staged_error)
                    if is_duplicate_key(staged_error) else
                    Finding(
                        "SP041",
                        "The staged application profile cannot be evaluated",
                        staged_error,
                        "Stage a readable application profile. The hook cannot enforce gates "
                        "against a fallback working-tree version.",
                        graceable=False,
                    )
                )
            else:
                profile = staged_profile
        else:
            profile = check_profile(repo, findings)
        if profile is not None:
            check_profile_schema(repo, profile, findings)
            check_profile_semantics(
                profile, findings, today, notes, waived=report_waived_controls(repo, notes)
            )
            check_secret_hygiene(repo, profile, findings)
            # Computed ONCE and shared. Calling it per consumer duplicated the advisory - two
            # exemptions produced four lines - which is noise that trains a reader to skim
            # exactly the output that says a control was narrowed.
            exempt = placeholder_exemptions(repo, profile, findings, notes)
            check_control_implementations(repo, profile, findings, notes, exempt)
            check_pattern_b_controls(repo, profile, findings, notes, install_record=record)
            registers, incomplete = check_pattern_c_controls(repo, profile, findings, notes)
            check_record_references(
                profile, registers, incomplete, findings, notes
            )
            check_deferral_expiry(profile, findings, today, notes)
            check_pinned_identity(profile, record, findings, repo)
            check_adopter_canon(repo, profile, findings, notes)
            report_declined_hook(record, notes)
            report_narrowed_agents(record, notes)
            if currency:
                report_currency(record, profile, notes)
            check_prerequisites(
                repo,
                profile,
                findings,
                today,
                notes,
                staged_snapshot=staged,
                exempt_from_placeholder=exempt,
                install_record=record,
            )
            if staged:
                check_staged_prerequisites(repo, profile, findings, exempt)
    report.profile = profile

    # F20 / DR-25. A reader who sees a level pass may reasonably infer that the controls that
    # level requires were checked. They were not: SP021/SP022 verify only that each is listed
    # and reads `required`. Saying so in the result itself is what stops a pass being read as
    # more than it is.
    if profile is not None:
        level = profile.get("conformance_level")
        if isinstance(level, str) and level in CONFORMANCE_LEVELS:
            declared = sorted(CONFORMANCE_LEVELS[level] - VERIFIED_CONTROLS)
            if declared:
                report.declared_not_checked = (level, declared)

    if record is None:
        # `DR-49` (2): not installed is its own exit code, so a wrapper can tell it from a
        # failing profile. SP001 says why.
        report.verdict, report.exit_code = "FAIL", 2
        report.explanation = "Surfaceplate is not installed in this repository."
        return report
    if not findings:
        report.verdict, report.exit_code = "PASS", 0
        return report
    if report.blocking:
        report.verdict, report.exit_code = "FAIL", 1
        report.explanation = "the conformance check found findings that cannot be graced."
        return report
    in_grace, note = (False, "grace disabled by --no-grace") if no_grace else grace_state(
        record or {}, today
    )
    if in_grace:
        report.verdict, report.exit_code = "WARN", 0
        report.explanation = f"adoption is incomplete, but {note}."
        return report
    report.verdict, report.exit_code = "FAIL", 1
    report.explanation = f"adoption is incomplete and {note}."
    return report


def render_text(report: Report) -> str:
    lines: list[str] = []
    out = lines.append
    out("Surfaceplate - conformance check")
    out(f"repository: {report.repo}")
    if report.record:
        out(f"standard  : {report.record.get('standard_version')} "
            f"installed {str(report.record.get('installed_at'))[:10]}")
    if report.declared_not_checked:
        level, declared = report.declared_not_checked
        out(f"level     : {level} - {len(declared)} of "
            f"{len(CONFORMANCE_LEVELS[level])} required controls are DECLARED, "
            f"not checked")
        out(f"            {', '.join(declared)}")
        out("            A pass does not establish these exist. See F20.")
    out("")
    if report.notes:
        out(f"Advisory ({len(report.notes)}) - not a failure:")
        for note in report.notes:
            out(f"  - {note}")
        out("")
    if not report.findings:
        out("PASS - all conformance checks satisfied.")
        return "\n".join(lines)
    if report.blocking:
        out(f"Blocking findings ({len(report.blocking)}) - never graced:")
        for finding in report.blocking:
            out(finding.render())
        out("")
    if report.graceable:
        out(f"Adoption completeness findings ({len(report.graceable)}):")
        for finding in report.graceable:
            out(finding.render())
        out("")
    if report.exit_code == 2:
        out(f"FAIL - {report.explanation}")
    elif report.blocking:
        out(f"FAIL - {report.explanation}")
        out("These findings indicate either an invalid staged change or an untrustworthy control.")
    elif report.verdict == "WARN":
        out(f"WARN - {report.explanation}")
        out("This check will fail once the grace window ends. Complete the profile before then.")
    else:
        out(f"FAIL - {report.explanation}")
    return "\n".join(lines)


def _checker_version() -> str:
    """The version of the standard this checker belongs to, read from the VERSION file beside it -
    `surfaceplate/VERSION` in source, `.standards/VERSION` when vendored."""
    try:
        return (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _finding_dict(finding: Finding) -> dict:
    return {
        "code": finding.code,
        "title": finding.title,
        "detail": finding.detail,
        "remedy": finding.remedy,
        "graceable": finding.graceable,
        # `DR-77`: the subject, so a report can be filtered and routed by topic rather than by
        # code number. The name travels with the number because a consumer should not need this
        # framework's topic table to read its output.
        "topic": finding.topic,
        "topic_name": finding.topic_name,
    }


def render_json(report: Report) -> str:
    data = {
        "surfaceplate": {"version": _checker_version(), "format": "1.0"},
        "repository": str(report.repo),
        "standard": (
            {"version": report.record.get("standard_version"), "installed_at": str(report.record.get("installed_at"))[:10]}
            if report.record else None
        ),
        "result": report.verdict,
        "exit_code": report.exit_code,
        "explanation": report.explanation,
        "declared_not_checked": (
            {"level": report.declared_not_checked[0], "controls": report.declared_not_checked[1]}
            if report.declared_not_checked else None
        ),
        "advisory": list(report.notes),
        "findings": [_finding_dict(f) for f in report.findings],
    }
    return json.dumps(data, indent=2, sort_keys=False)


# Where a finding points, for a SARIF location. Codes below SP010 are about the installation;
# the rest read the profile, so that is the file a code-scanning view opens.
_INSTALL_RECORD_CODES = {f"SP{n:03d}" for n in range(1, 10)}


def render_sarif(report: Report) -> str:
    """SARIF 2.1.0, the shape GitHub code scanning ingests: a rules list, one result per finding
    with `partialFingerprints`, and the invocation's exit code (`DR-49` (1))."""
    rules: dict[str, dict] = {}
    results: list[dict] = []
    for finding in report.findings:
        rules.setdefault(
            finding.code,
            {
                "id": finding.code,
                "name": finding.code,
                "shortDescription": {"text": finding.title},
                "helpUri": "https://github.com/pipoventures/surfaceplate",
                "defaultConfiguration": {"level": "warning" if finding.graceable else "error"},
            },
        )
        fingerprint = hashlib.sha256(f"{finding.code}|{finding.detail}".encode("utf-8")).hexdigest()[:32]
        uri = ".standards/INSTALL.json" if finding.code in _INSTALL_RECORD_CODES else str(
            (report.record or {}).get("profile_path") or "governance/application-profile.yaml"
        )
        results.append(
            {
                "ruleId": finding.code,
                "level": "warning" if finding.graceable else "error",
                "message": {"text": f"{finding.title}. {finding.detail} Fix: {finding.remedy}"},
                "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}],
                "partialFingerprints": {"surfaceplate/finding/v1": fingerprint},
                # SARIF 2.1.0 has no field for "which subject is this about", and its
                # `properties` bag is the specified place for exactly that (§3.8). Consumers that
                # do not know this framework ignore it; those that do can group a code-scan
                # upload by topic without a lookup table.
                "properties": {"topic": finding.topic, "topicName": finding.topic_name},
            }
        )
    document = {
        "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "surfaceplate",
                        "version": _checker_version(),
                        "informationUri": "https://github.com/pipoventures/surfaceplate",
                        "rules": list(rules.values()),
                    }
                },
                "invocations": [
                    {
                        "executionSuccessful": True,
                        "exitCode": report.exit_code,
                        "exitCodeDescription": report.verdict,
                    }
                ],
                "results": results,
            }
        ],
    }
    return json.dumps(document, indent=2)


RENDERERS = {"text": render_text, "json": render_json, "sarif": render_sarif}


def run(repo: Path, today: _dt.date, no_grace: bool, staged: bool, output: str = "text",
        currency: bool = False) -> int:
    """Evaluate, print in the chosen format, and return the exit code."""
    report = evaluate(repo, today, no_grace, staged, currency)
    print(RENDERERS[output](report))
    return report.exit_code


class _Parser(argparse.ArgumentParser):
    """A usage error exits 3, not argparse's 2: `DR-49` gives 2 to "not installed"."""

    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        sys.stderr.write(f"error: {message}\n")
        sys.exit(3)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="surfaceplate check", description="Check conformance to Surfaceplate.")
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository to check (default: current directory).",
    )
    parser.add_argument(
        "--no-grace",
        action="store_true",
        help="Ignore any grace window and fail on any finding.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Also check the staged snapshot for prerequisite gates the local hook blocks on.",
    )
    parser.add_argument(
        "--format",
        choices=sorted(RENDERERS),
        default="text",
        help="Output format: text (default), json, or sarif (2.1.0).",
    )
    parser.add_argument(
        "--currency",
        action="store_true",
        help=(
            "Also report whether the installed standard is the published one. Makes ONE "
            "request, to pypi.org. Off by default, so the hook and a local run stay offline. "
            "Advisory only - it can never fail the check. A repository declining the call sets "
            "adoption.currency_check.enabled: false in its profile, with a rationale."
        ),
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    # DR-66. Answer the probe and stop. This must come before every other branch, including
    # the --repo checks: the probe establishes that a delegating hook REACHES this checker,
    # and a probe that could fail for an unrelated reason would not establish it. Nothing is
    # read, nothing is checked, nothing is written.
    if args.probe:
        print(PROBE_TOKEN)
        return 0

    repo = Path(args.repo).resolve()
    # Code item 13: a missing directory, a file, and an uninstalled repository each get their
    # own message - the first two are usage errors, the third is SP001 and exit 2.
    if not repo.exists():
        print(f"error: {repo} does not exist", file=sys.stderr)
        return 3
    if repo.is_file():
        print(f"error: {repo} is a file, not a directory", file=sys.stderr)
        return 3
    if not repo.is_dir():
        print(f"error: {repo} is not a directory", file=sys.stderr)
        return 3
    if args.staged and not git_available(repo):
        print("error: --staged requires a readable Git repository", file=sys.stderr)
        return 3
    try:
        return run(repo, _dt.date.today(), args.no_grace, args.staged, output=args.format,
                   currency=args.currency)
    except Exception as exc:  # noqa: BLE001 - `DR-49`: an internal error is its own exit code
        print(f"error: the checker failed internally: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
