#!/usr/bin/env python3
"""Surfaceplate - installer.

Installs, or upgrades, the standard into a target repository.

Design rules, in priority order:

1. **Never destroy the adopter's own work.** The installer owns a fixed, named set of
   files. It writes those, and nothing else. It appends to the repository's own Copilot
   instructions between markers; it never rewrites the surrounding content. It creates
   the application profile only if one does not already exist, and never overwrites it.
2. **Additive layering, per agent.** The standard owns ``.github/instructions/*.instructions.md``
   and ``.github/skills/`` for Copilot, and ``.agents/rules/`` and ``.agents/skills/`` for
   provider-agnostic coding agents. Each is read *in addition to* the repository's own
   instructions — ``.github/copilot-instructions.md`` and ``CLAUDE.md`` stay the adopter's,
   untouched.
3. **Idempotent.** Running it twice changes nothing the second time.
4. **Honest about upgrades.** Files that the previous version installed and this version
   no longer ships are removed, so a stale control cannot linger.

Usage::

    python surfaceplate/install_standard.py --target C:\\path\\to\\repo
    python surfaceplate/install_standard.py --target ../my-repo --dry-run
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import stat
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_conformance  # noqa: E402  (needs the sys.path insert above)
import rules  # noqa: E402  (DR-48: the set both this file and the checker reason about)

VENDOR_DIR = ".standards"
PROFILE_PATH = "governance/application-profile.yaml"
# DR-67 (F122, F123). The agents this standard emits for, held once in `rules.py` and imported
# by both this file and the checker.
#
# Every install wrote BOTH channels, so a repository using one agent received the other's entire
# set - 14 artefacts each, counting the `.github/copilot-instructions.md` the block upsert creates
# outside the payload.
#
# The finding that raised this asked for the COPILOT channel to become opt-in. Deliberately not
# done that way: making one vendor's channel opt-in while the other stays default is the same
# neutrality breach one layer along, and `DR-30` exists precisely to stop this framework
# privileging the agent its author happens to use. Both channels are selectable, both are on by
# default, and no existing adopter's install changes.
AGENT_CHANNELS = rules.AGENT_CHANNELS
AGENT_BLOCK_PROSE = rules.AGENT_BLOCK_PROSE

COPILOT_INSTRUCTIONS = ".github/copilot-instructions.md"
# The neutral canonical instruction file DR-12 committed to and never built. Read by Codex,
# Cursor and others; Claude Code reads CLAUDE.md, so an adopter using it imports @AGENTS.md.
AGENTS_FILE = "AGENTS.md"
WORKFLOW_TARGET = ".github/workflows/standards-conformance.yml"
HOOK_TARGET = ".githooks/pre-commit"

# What each installed file IS. DR-20.
#
# The payload is kept whole deliberately - an adopter must be able to read the rules of the
# version they pinned, offline, with tamper-detection, and `core/PREREQUISITE_GATES.md` has
# changed normatively across releases. But keeping it whole has one real cost: every upgrade
# shows a 27-file diff that is mostly prose, which trains a reviewer to wave installer diffs
# through - and the same diff carries the checker. Separating the report is what makes the
# review surface honest without giving up any of the properties above.
#
# ENFORCING - code that executes. A change here changes behaviour.
# CONTRACT  - machine-parsed by the checker. A change here changes what validates.
# REFERENCE - read by people. A change here changes what the rules SAY, which matters, but
#             cannot alter what runs.
#
# The contract paths are DERIVED from the checker's own constants rather than restated: the
# checker decides which schemas it parses, and a copy here would agree on the day it was
# written and quietly stop agreeing afterwards. Same principle as DR-6.
CLASS_ENFORCING = "enforcing"
CLASS_CONTRACT = "contract"
CLASS_REFERENCE = "reference"


def split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Split `---` front matter from the body. Values are kept verbatim, unparsed.

    Deliberately not YAML: these files carry two scalar keys, and the emitted front matter must
    reproduce the source's quoting exactly rather than round-trip through a parser that would
    normalise it. A quoting change here would rewrite every adopter's instruction files on the
    next upgrade for no reason.
    """
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    if not match:
        return {}, text
    front: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            front[key.strip()] = value.strip()
    return front, match.group(2)


# DR-69 (ACT-068). A topic document may carry a normative part (context and reasoning, for
# the human reading the canonical copy) and an imperative part (the directives an agent needs
# every turn), in one file, marked by this heading. Only the imperative part reaches
# `.agents/rules/` and `.github/instructions/` - the destinations an agent loads every turn -
# which is the other direction F29 can fail in: shipping a whole reasoning-rich document into a
# file loaded every turn is the same waste in a new shape.
IMPERATIVE_MARKER = re.compile(r"^## For agents\b", re.MULTILINE)


def extract_imperative(body: str) -> str:
    """The imperative part of an instruction body, or the whole body where none is marked.

    A document not yet restructured under the topic axis has no marker, and is emitted whole,
    unchanged - this is every agent-instruction document until Step 2 (`ACT-068`) migrates it,
    and it is why this function is additive rather than a rewrite of the emission loop.
    """
    match = IMPERATIVE_MARKER.search(body)
    return body[match.start():] if match else body


def payload_text(src: "Path | str") -> str:
    """A payload entry is either a file to copy or already-rendered content to write.

    Rendered entries arrived with the per-agent emitters: the same instruction body is written to
    two destinations with different front matter, so there is no single file on disk to copy.
    """
    return normalise(src if isinstance(src, str) else src.read_text(encoding="utf-8"))


def classify(rel: str) -> str:
    """Which review class an installed path belongs to."""
    if rel in (
        f"{VENDOR_DIR}/check_conformance.py",
        f"{VENDOR_DIR}/rules.py",  # `DR-48`: imported and executed by the checker
        HOOK_TARGET,
        WORKFLOW_TARGET,
    ):
        return CLASS_ENFORCING
    if rel in (check_conformance.SCHEMA_PATH, check_conformance.EXCEPTION_SCHEMA_PATH):
        return CLASS_CONTRACT
    return CLASS_REFERENCE

BLOCK_BEGIN = "<!-- BEGIN SURFACEPLATE -->"
BLOCK_END = "<!-- END SURFACEPLATE -->"

DEFAULT_GRACE_DAYS = 30


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalise(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def repo_root() -> Path:
    """The package's own payload root.

    A single `.parent`, not `.parent.parent`. Before ACT-019 this file lived in `scripts/`, a
    sibling of `standard/`, `schemas/` and the rest, so finding them meant stepping out one level
    first. Since the move to `surfaceplate/`, this file lives INSIDE the payload tree, so its own
    directory already IS the payload root.

    That one-line difference is also why this needed no `importlib.resources` rewrite. `DR-10`
    flagged that "`repo_root()`...resolve[s] repository-root directories that do not exist under
    a wheel install" - true of the OLD layout, where the payload sat outside any importable
    package. Now the payload is the package: `Path(__file__).resolve().parent` resolves correctly
    for a git checkout, a normal (unpacked) `pip install`, and an editable install alike, because
    pip unpacks a wheel to real files on disk in every ordinary configuration. It does not cover a
    legacy zip-safe install - recorded as a deliberate boundary in `DR-31`, not built against a
    hypothetical no adopter has asked for.
    """
    return Path(__file__).resolve().parent


def framework_anchor(source: Path) -> str | None:
    """sha256 of the source tree's MANIFEST.sha256, or None if there is no manifest.

    DR-14's distribution-identity anchor. The manifest, not the release archive: the archive's
    digest is not reproducible, because `build_release.py` writes zip entries with their mtimes,
    so the maintainer's own tooling can only re-verify an archive it already has. The manifest is
    a pure function of tree content - one line per payload file, path-sorted, LF-forced - so its
    digest is recomputable by anyone holding the tree, on a machine that is not the adopter's.
    That was the question DR-10 set and could not answer.

    Returns None rather than raising when no manifest exists, because installing from a partial
    tree is legitimate. The checker then reports that the anchor is unverifiable, which must not
    read the same as an anchor that matched.
    """
    manifest = source / "MANIFEST.sha256"
    if not manifest.is_file():
        return None
    return sha256_text(normalise(manifest.read_text(encoding="utf-8")))


def build_payload(source: Path, agents: tuple[str, ...] | None = None) -> dict[str, Path]:
    """Map target-relative path -> source file. This is the complete set of files the
    standard owns in an adopting repository.

    `agents` narrows the per-agent destinations to the channels named (DR-67). `None` means
    every channel, which is the default and what every caller outside the installer passes -
    the drift guard, the release manifest and the code-register check all reason about the
    complete set, not about one adopter's choice.
    """
    payload: dict[str, Path] = {}

    # ONE BODY, SEVERAL EMITTERS (F29, DR-30). The instructions live once, agent-neutrally, in
    # standard/topics/. Each agent then receives the IMPERATIVE part in the file it actually
    # reads (DR-69, ACT-068), with that agent's own front-matter key for path scoping.
    #
    # This was six Copilot-format files and nothing else, so every adopter using Claude Code
    # received 501 lines of governance instruction that were never loaded - and so did this
    # repository, for its entire development. The destination is the whole point; the content
    # was never the problem.
    for path in sorted((source / "standard" / "topics").glob("*.md")):
        name = path.stem
        front, body = split_front_matter(path.read_text(encoding="utf-8"))
        imperative = extract_imperative(body)
        scope = front.get("scope", '"**"')
        description = front.get("description", "")
        # GitHub Copilot: .github/instructions/*.instructions.md, scoped with `applyTo`.
        payload[f".github/instructions/{name}.instructions.md"] = (
            f"---\napplyTo: {scope}\ndescription: {description}\n---\n{imperative}"
        )
        # Provider-agnostic agents (`DR-90`): .agents/rules/*.md, scoped with `paths` when narrower
        # than `**`, always-on without `trigger: model_decision`. Additive by design - it cannot
        # collide with an adopter's own AGENTS.md or CLAUDE.md.
        paths_block = (
            "" if scope.strip('"\' ') == "**" else f"paths:\n  - {scope}\n"
        )
        payload[f".agents/rules/surfaceplate-{name}.md"] = (
            f"---\n{paths_block}description: {description}\n---\n{imperative}"
        )

    # The skills get the same treatment as the instructions above, and `F58` is why they did not
    # until now. `DR-30`'s remedy for `F29` was applied to the six instruction documents and stopped
    # there - so the seven skills installed to `.github/skills/` only, while `AGENTS.md` told every
    # adopter that "`.github/skills/` defines the workflow for each kind of task ... its required
    # inputs, gates and mandatory stops are not optional". An adopter running Claude Code was handed
    # binding gates in a directory their agent does not read. That is `F29` exactly: instructions
    # sitting where nothing loads them, discovered the same way, one layer along.
    #
    # No transformation is needed, unlike the instructions - a SKILL.md already carries the `name`
    # and `description` front matter both agents want, so this is a second destination and nothing
    # more. The body is written once and stays one file.
    for skill in sorted((source / "standard" / ".github" / "skills").iterdir()):
        if skill.is_dir() and (skill / "SKILL.md").is_file():
            payload[f".github/skills/{skill.name}/SKILL.md"] = skill / "SKILL.md"
            payload[f".agents/skills/{skill.name}/SKILL.md"] = skill / "SKILL.md"

    payload[WORKFLOW_TARGET] = source / "standard" / ".github" / "workflows" / "standards-conformance.yml"

    for hook_file in sorted((source / "standard" / ".githooks").iterdir()):
        if hook_file.is_file():
            payload[f".githooks/{hook_file.name}"] = hook_file

    # The checker travels with the standard so an adopting repository needs nothing else.
    # check_conformance.py sits beside this file now, not under a scripts/ subdirectory - the
    # ACT-019 move flattened that one level of indirection along with everything else.
    payload[f"{VENDOR_DIR}/check_conformance.py"] = source / "check_conformance.py"
    # `DR-48`: the rules the checker and the wizard share, imported by the vendored checker as a
    # sibling. A payload addition under `DR-20`'s membership principle: an adopter cannot run the
    # checker they pinned without it.
    payload[f"{VENDOR_DIR}/rules.py"] = source / "rules.py"
    payload[f"{VENDOR_DIR}/VERSION"] = source / "VERSION"
    payload[f"{VENDOR_DIR}/conformance-block.md"] = source / "standard" / "conformance-block.md"

    # The canonical, agent-neutral copies travel too, both normative and imperative parts
    # together. An agent this framework has never heard of can be pointed at one location
    # instead of being told to guess which emitted form applies.
    for path in sorted((source / "standard" / "topics").glob("*.md")):
        payload[f"{VENDOR_DIR}/topics/{path.name}"] = path

    for schema in sorted((source / "schemas").glob("*.yaml")):
        payload[f"{VENDOR_DIR}/schemas/{schema.name}"] = schema
    payload[f"{VENDOR_DIR}/schemas/README.md"] = source / "schemas" / "README.md"

    for doc in sorted((source / "core").glob("*.md")):
        payload[f"{VENDOR_DIR}/core/{doc.name}"] = doc

    for template in sorted((source / "templates").iterdir()):
        if template.is_file():
            payload[f"{VENDOR_DIR}/templates/{template.name}"] = template

    for example in sorted((source / "examples").iterdir()):
        if example.is_file():
            payload[f"{VENDOR_DIR}/examples/{example.name}"] = example

    for adapter in sorted((source / "adapters").glob("*.md")):
        payload[f"{VENDOR_DIR}/adapters/{adapter.name}"] = adapter

    # `F102`: the seeds `adopt` creates travel with the checker, so the vendored checker can say
    # when a gate's artefact is still exactly one of them (an advisory, never a finding).
    for seed in sorted((source / "seeds").iterdir()):
        if seed.is_file():
            payload[f"{VENDOR_DIR}/seeds/{seed.name}"] = seed

    # `DR-45`: the manifest itself, so an adopter can RECOMPUTE the framework digest rather than
    # only compare two values this installer wrote. `DR-20`'s membership principle admits a file an
    # adopter "cannot correctly apply, VERIFY, or understand the version it pinned without", and
    # until now the anchor `DR-14` introduced was unverifiable from inside an adopting repository -
    # a limit `F6` names explicitly.
    #
    # It does not let an adopter verify their INSTALLED files: the manifest covers the release
    # tree's own paths (`surfaceplate-<version>/...`, 167 of them) and some payload files are
    # transformed on the way in, so the two sets are not comparable. What it enables is one
    # comparison against the published manifest, which is the only value in this arrangement that
    # comes from outside the repository being checked.
    manifest = source / "MANIFEST.sha256"
    if manifest.is_file():
        payload[".standards/MANIFEST.sha256"] = manifest

    if agents is not None:
        # Applied once, here at the end, over the assembled set rather than threaded through the
        # emission loops. A filter that has to be remembered at each site is a filter that will be
        # forgotten at the next one, which is F58's shape exactly: DR-30's per-agent pattern was
        # applied to the instructions and not to the skills, and nobody noticed for five releases.
        declined = tuple(
            prefix
            for name, prefixes in AGENT_CHANNELS.items()
            if name not in agents
            for prefix in prefixes
        )
        if declined:
            payload = {
                rel: src for rel, src in payload.items() if not rel.startswith(declined)
            }

    return payload


def verify_source(source: Path, payload: dict[str, Path]) -> list[str]:
    # Rendered entries have no file to verify - they are generated from a canonical body
    # that IS verified, under its own payload key. Checking them would look for a path that
    # was never meant to exist.
    return [
        str(src)
        for src in payload.values()
        if not isinstance(src, str) and not src.is_file()
    ]


def detect_collisions(target: Path, payload: dict[str, Path], previous: dict) -> list[str]:
    """Files that already exist at a standard-owned path but were not put there by a
    previous install of this standard.

    This matters. Both reference repositories already carry hand-written skills and
    instructions with exactly the names the standard uses. Overwriting them without
    saying so would silently delete stack-specific guidance and replace it with
    stack-neutral guidance - a regression dressed up as an installation.
    """
    already_ours = set(previous.get("files", {}))
    collisions = []
    for rel in payload:
        if rel in already_ours:
            continue
        if (target / rel).is_file():
            collisions.append(rel)
    return sorted(collisions)


def write_file(target: Path, content: str, dry_run: bool) -> bool:
    """Write only if the content differs. Returns True if a change was made."""
    if target.is_file() and normalise(target.read_text(encoding="utf-8")) == content:
        return False
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return True


def git(target: Path, *args: str) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(target), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return 127, ""
    return result.returncode, result.stdout.strip()


def git_repository_available(target: Path) -> bool:
    code, top_level = git(target, "rev-parse", "--show-toplevel")
    if code != 0 or not top_level:
        return False
    return Path(top_level).resolve() == target.resolve()


def standard_hook_path_configured(target: Path, value: str) -> bool:
    expanded = Path(os.path.expanduser(value))
    configured = expanded if expanded.is_absolute() else target / expanded
    return configured.resolve() == (target / ".githooks").resolve()


# Deliberately NOT including --worktree. It only has storage independent of --local when
# extensions.worktreeConfig is enabled, which is rare; without it, git silently reads --worktree
# from the same file as --local, and checking --worktree first (as an earlier version of this
# code did) reports every plain --local setting as worktree-scoped - a real bug this project
# caught in its own manual testing (ACT-025): a scope report that is actively wrong is worse than
# the "which scope?" gap this function exists to close. --local, --global and --system are always
# genuinely distinct storage, so precedence among only those three is unambiguous.
_HOOKS_PATH_SCOPES = ("local", "global", "system")

_SCOPE_BLAST_RADIUS = {
    "local": "this repository alone",
    "global": "every repository on this machine, not just this one",
    "system": "every repository for every user on this machine, not just this one",
}


def hooks_path_scope(target: Path) -> tuple[str, str] | None:
    """(scope, value) for whichever git config scope actually set core.hooksPath, or None.

    `git config --get core.hooksPath` (no scope flag) reports the EFFECTIVE value but never
    which scope set it - and scope is the fact a human needs to judge blast radius. A value set
    `--global` or `--system` applies to every repository on the machine; `--local` is scoped to
    this repository alone. Found necessary while explaining a real refusal to the maintainer, who
    could not tell from the original message whether the conflict was about this one repository
    or the whole machine - which turned out to be the single most decision-relevant fact
    (`ACT-025`, `F35`).
    """
    for scope in _HOOKS_PATH_SCOPES:
        code, value = git(target, "config", f"--{scope}", "--get", "core.hooksPath")
        if code == 0 and value:
            return scope, value
    return None


@dataclass
class HookConflict:
    """Why installation must stop before changing hook activation, in enough detail to act on.

    `kind` distinguishes the two shapes this can take, because they need different guidance:
    `core.hooksPath` already points somewhere else (`hooks_path`, `scope` and `configured` set),
    or the default hooks directory already holds real hook files with nothing configuring
    `core.hooksPath` at all (`default_dir`, `hook_files` set).
    """

    kind: str  # "hooks_path" | "default_dir"
    scope: str | None = None
    configured: str | None = None
    hook_files: tuple[str, ...] = ()


def hook_configuration_conflict(target: Path) -> HookConflict | None:
    """Return why installation must stop before changing hook activation, or None."""
    if not git_repository_available(target):
        return None

    code, configured = git(target, "config", "--get", "core.hooksPath")
    if code == 0 and configured:
        if standard_hook_path_configured(target, configured):
            return None
        resolved = hooks_path_scope(target)
        scope = resolved[0] if resolved else None
        return HookConflict(kind="hooks_path", scope=scope, configured=configured)

    code, default_hooks = git(target, "rev-parse", "--git-path", "hooks")
    if code == 0 and default_hooks:
        directory = Path(default_hooks)
        if not directory.is_absolute():
            directory = target / directory
        hooks = sorted(
            path.name
            for path in directory.iterdir()
            if path.is_file() and not path.name.endswith(".sample")
        ) if directory.is_dir() else []
        if hooks:
            return HookConflict(kind="default_dir", hook_files=tuple(hooks))
    return None


def hook_conflict_message(conflict: HookConflict) -> str:
    """The STOPPED message for a hook conflict - explains the fact, names the blast radius,
    and gives each route a genuine next step rather than a description of an outcome.

    `F35` (`ACT-025`): the version this replaces named three routes and only one of them
    (`--no-hooks`) was actually something a reader could type. "Reconcile" and "Remove" described
    outcomes with no step to reach them, and nothing said whether the conflict concerned this one
    repository or the whole machine - discovered when the maintainer ran this installer against a
    real repository for the first time and could not tell either from the message alone.
    """
    lines: list[str] = []
    if conflict.kind == "hooks_path":
        scope = conflict.scope
        configured = conflict.configured
        radius = _SCOPE_BLAST_RADIUS.get(scope or "", "an unknown scope - re-run with --no-hooks")
        lines.append("STOPPED - Git hooks for this repository already run from somewhere else.")
        lines.append("")
        lines.append(
            "Git runs hooks from one location per repository, chosen by the `core.hooksPath` "
            "setting. That setting is currently set"
        )
        if scope:
            lines.append(f"  at the --{scope} level, to {configured!r} - which affects {radius}.")
        else:
            lines.append(f"  to {configured!r}; which scope set it could not be determined.")
        lines.append("")
        lines.append(
            "Installing here would set core.hooksPath=.githooks for this repository, which would"
        )
        lines.append(f"silently stop whatever is already configured at {configured!r} from running.")
        lines.append("")
        lines.append("Three ways forward:")
        lines.append(
            "  1. Keep what you have, skip the local hook: re-run with --no-hooks. Everything"
        )
        lines.append(
            "     else installs; this repository relies on history_audit and review instead of a"
        )
        lines.append(
            "     local hook, and the conformance check says so on every run. Fully reversible,"
        )
        lines.append("     and touches nothing outside this repository.")
        if scope:
            lines.append(f"  2. Remove the --{scope} setting, once you've decided it's no longer needed:")
            lines.append(f"       git config --{scope} --unset core.hooksPath")
            if scope in ("global", "system"):
                lines.append(f"     This affects {radius}.")
        else:
            lines.append("  2. Remove the setting once you've decided it's no longer needed:")
            lines.append("       git config --unset core.hooksPath")
        lines.append(
            "  3. Reconcile: keep both. Read what's actually at the configured path first - don't"
        )
        lines.append(
            "     assume. A common pattern (this machine's own global hook, if that's what's set,"
        )
        lines.append(
            "     may already use it) is a delegation wrapper that forwards to this repository's"
        )
        lines.append(
            "     own default hook path ($(git -C <repo> rev-parse --git-path hooks)/pre-commit)"
        )
        lines.append(
            "     rather than enforcing anything itself. If yours already does this, installing"
        )
        lines.append(
            "     the standard hook at that default path - not .githooks - and configuring"
        )
        lines.append("     nothing further would work without touching the existing setting at all.")
    else:
        lines.append("STOPPED - this repository already has its own hook files at the default path:")
        for name in conflict.hook_files:
            lines.append(f"  {name}")
        lines.append("")
        lines.append(
            "Configuring core.hooksPath=.githooks would stop Git from running these. Three ways"
        )
        lines.append("forward:")
        lines.append(
            "  1. Keep what you have, skip the local hook: re-run with --no-hooks. This repository"
        )
        lines.append(
            "     relies on history_audit and review instead, and the conformance check says so"
        )
        lines.append("     on every run. Fully reversible.")
        lines.append("  2. Remove these files, once you've decided they're no longer needed:")
        for name in conflict.hook_files:
            lines.append(f"       rm $(git rev-parse --git-path hooks)/{name}")
        lines.append(
            "  3. Reconcile: read what each file above actually does, then fold its logic into"
        )
        lines.append(
            "     .githooks/pre-commit once installed (or have it delegate there), and remove the"
        )
        lines.append("     original from the default path so Git does not run both.")
    return "\n".join(lines)


def configure_standard_hook(target: Path, dry_run: bool) -> tuple[bool, str]:
    """Activate the tracked hook. Returns (success, action description)."""
    if not git_repository_available(target):
        return True, "warning hook file installed, but Git hook activation was not possible"

    code, configured = git(target, "config", "--get", "core.hooksPath")
    if code == 0 and standard_hook_path_configured(target, configured):
        return True, f"keep    core.hooksPath={configured}"
    if dry_run:
        return True, "configure core.hooksPath=.githooks"

    code, _ = git(target, "config", "--local", "core.hooksPath", ".githooks")
    if code != 0:
        return False, "error: could not configure core.hooksPath=.githooks"
    return True, "configure core.hooksPath=.githooks"


def _english_list(items: list[str]) -> str:
    """`a`, `a and b`, `a, b and c` - so the block reads as prose at one channel or at three."""
    if len(items) <= 1:
        return items[0] if items else ""
    return f"{', '.join(items[:-1])} and {items[-1]}"


def render_conformance_block(block: str, agents: tuple[str, ...] | None) -> str:
    """Name only the channels this repository is actually getting (`F171`).

    `DR-67` made the channels selectable and narrowed the payload and the one Copilot artefact the
    upsert creates outside it. The block's PROSE stayed fixed, so a repository installed with
    `--agents copilot` was told four times not to edit `.claude/rules/` and `.claude/skills/` -
    directories it does not have - in the file every adopter reads first. It also read "Same body,
    same gates, two paths", which is simply false at one channel.

    Rendered HERE, once, from `rules.AGENT_BLOCK_PROSE`, rather than by filtering at each of the
    three spans that mention a vendor: `DR-67`'s own reasoning, that a filter which must be
    remembered at several sites is one that will be forgotten at the next, and `F58` is what that
    costs. The digest recorded in `INSTALL.json` is taken from the rendered text, so the checker
    compares the adopter's block against what was actually written to them.
    """
    chosen = tuple(agents) if agents is not None else tuple(AGENT_CHANNELS)
    ordered = [name for name in AGENT_CHANNELS if name in chosen]

    managed = [f"`{VENDOR_DIR}/`"]
    for name in ordered:
        # The payload prefixes, less the one file that is not a directory: the sentence is about
        # what not to EDIT, and `.github/copilot-instructions.md` is covered by its own markers.
        managed += [f"`{p}`" for p in AGENT_CHANNELS[name] if p.endswith("/")]

    topics = [f"`{AGENT_BLOCK_PROSE[n][1]}` for {AGENT_BLOCK_PROSE[n][0]}" for n in ordered]
    skills = [f"`{AGENT_BLOCK_PROSE[n][2]}` for {AGENT_BLOCK_PROSE[n][0]}" for n in ordered]

    for token, value in (
        ("{managed_paths}", _english_list(managed)),
        ("{topic_locations}", _english_list(topics)),
        ("{skill_locations}", _english_list(skills)),
    ):
        block = block.replace(token, value)
    return block


def upsert_conformance_block(
    target_repo: Path, block: str, dry_run: bool, rel: str = COPILOT_INSTRUCTIONS,
    header_title: str = "Copilot instructions",
) -> str:
    """Insert or refresh the conformance block. Content outside the markers is preserved.

    Used for more than one destination since DR-30. An adopter's AGENTS.md is THEIRS - Plyego's
    is 293 lines of repo-specific convention - so the standard takes a marker-delimited block
    inside it rather than owning the file. Everything outside the markers survives, and a
    re-install refreshes only what is between them.
    """
    path = target_repo / rel
    wrapped = f"{BLOCK_BEGIN}\n{block.strip()}\n{BLOCK_END}"

    if not path.is_file():
        header = (
            f"# {header_title}\n\n"
            "Repository-specific guidance goes outside the markers below. The block between the "
            "markers is managed by the Surfaceplate installer and will be "
            "overwritten on upgrade.\n\n"
        )
        new_text = header + wrapped + "\n"
        action = "created"
    else:
        existing = normalise(path.read_text(encoding="utf-8"))
        if BLOCK_BEGIN in existing and BLOCK_END in existing:
            before = existing.split(BLOCK_BEGIN, 1)[0]
            after = existing.split(BLOCK_END, 1)[1]
            new_text = before + wrapped + after
            action = "unchanged" if new_text == existing else "refreshed"
        else:
            separator = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            new_text = existing + separator + wrapped + "\n"
            action = "appended"

    if action != "unchanged" and not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_text, encoding="utf-8", newline="\n")
    return action


def install(
    source: Path,
    target: Path,
    grace_days: int,
    dry_run: bool,
    replace_existing: bool,
    no_hooks: bool = False,
    chain: bool = False,
    agents: tuple[str, ...] | None = None,
) -> int:
    payload = build_payload(source, agents=agents)
    # F27. The hook is one enforcement route of three, and SP038 fires only when a gate
    # actually claims `local_hook` - so the standard has always permitted a repository with no
    # surfaceplate hook while the installer refused to produce one. Declining removes the hook
    # from the payload entirely rather than writing a file nothing will call.
    if no_hooks:
        # The WHOLE directory, not just the hook. `.githooks/` also carries a `.gitattributes`,
        # and removing only the hook left an orphan directory holding one file that governs a
        # hook which is not there - caught by the probe rather than by reading the code.
        payload = {
            rel: src for rel, src in payload.items() if not rel.startswith(".githooks/")
        }

    missing = verify_source(source, payload)
    if missing:
        print("error: the standard is incomplete; these source files are missing:", file=sys.stderr)
        for item in missing:
            print(f"  {item}", file=sys.stderr)
        return 2

    version = (source / "VERSION").read_text(encoding="utf-8").strip()
    record_path = target / VENDOR_DIR / "INSTALL.json"
    previous: dict = {}
    if record_path.is_file():
        try:
            previous = json.loads(record_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt record is replaced, not trusted
            previous = {}

    mode = "upgrade" if previous else "install"
    print(f"Surfaceplate {version} - {mode}{' (dry run)' if dry_run else ''}")
    print(f"source: {source}")
    print(f"target: {target}")
    if previous.get("standard_version"):
        print(f"currently installed: {previous['standard_version']}")
    print()

    # F9. Until this existed, the previously-installed version was printed as a courtesy and
    # acted on by nothing, while the checker's remediation text said "re-run the installer" with
    # no version attached. A repository whose standard-owned files were edited, repaired by
    # running a DIFFERENT version, ends up conformant against a standard it never adopted - and
    # every output along the way reads like a successful repair.
    #
    # Reported, not refused. Upgrading is the ordinary path and must not be blocked; what was
    # missing is that it was indistinguishable from restoring.
    if previous.get("standard_version") and previous["standard_version"] != version:
        # `F141` (`PW-08`): this said "an UPGRADE" for any difference, so installing an older tool
        # over a newer install announced a DOWNGRADE as its opposite. The tool noticed the
        # difference and not its direction. `rules.version_key` orders them - the same comparison
        # the currency check uses (`DR-72`), so there is one answer to "is 0.9.0 newer than
        # 0.17.0" in this payload and not two.
        try:
            from surfaceplate import rules as _rules
        except ImportError:  # imported flat, with the payload directory itself on the path
            import rules as _rules  # type: ignore[no-redef]
        direction = _rules.currency_state(previous["standard_version"], version)
        # `currency_state(installed, published)` answers about the INSTALLED side, so `ahead`
        # means the install is newer than this tool: a downgrade.
        label = {"behind": "an UPGRADE", "ahead": "a DOWNGRADE"}.get(direction, "a CHANGE")
        print(
            f"NOTE: this is {label}, {previous['standard_version']} -> {version}, not a "
            f"restore."
        )
        if direction == "ahead":
            print(
                "      The version installed here is NEWER than this tool. Installing anyway "
                "replaces it"
            )
            print(
                "      with the older files. If that is not what you meant, stop and upgrade the "
                "tool instead."
            )
        print(
            "      Standard-owned files will be replaced with this version's files and the"
        )
        print(
            "      install record rewritten to match. If you came here from an SP004/SP005"
        )
        print(
            f"      integrity failure expecting to repair {previous['standard_version']}, stop:"
        )
        print(
            f"      run the {previous['standard_version']} installer instead, or accept this as"
        )
        print("      a deliberate upgrade and re-read the conformance result afterwards.")
        print()

    # Not consulted when hooks are declined: there is no conflict to have, because nothing
    # will be configured. Checking anyway would refuse an install that touches no hook at all.
    #
    # DR-1, implemented by DR-66: refusal stays the DEFAULT, and chaining is opted into rather
    # than composed silently. `--chain` installs the gate and leaves core.hooksPath exactly as
    # it was, so the adopter's own hook keeps running and is responsible for calling the gate.
    # What makes this different from the silent chaining DR-1 rejected is that nothing here
    # infers, understands, or preserves another tool's directory contract: the installer writes
    # a gate and configures nothing, and the conformance check separately verifies BY EFFECT
    # that the adopter's chain reaches it. An unreached gate is a finding, not a silent pass.
    hook_conflict = None if (no_hooks or chain) else hook_configuration_conflict(target)
    if hook_conflict:
        print(hook_conflict_message(hook_conflict))
        print("Nothing has been written.")
        return 4

    collisions = detect_collisions(target, payload, previous)
    if collisions and not replace_existing:
        print("STOPPED - this repository already has its own files at paths the standard owns:")
        for rel in collisions:
            print(f"  {rel}")
        print()
        print("Installing would overwrite them. That is a decision for the repository owner, not")
        print("for the installer, because the existing files may carry stack-specific guidance")
        print("that the stack-neutral standard does not reproduce.")
        print()
        print("Choose one:")
        print("  * Reconcile first: fold anything worth keeping from those files into the")
        print("    standard, or into content that sits outside the standard-owned paths, then")
        print("    re-run with --replace-existing.")
        print("  * Move them aside (for example to .github/instructions-local/) and re-run.")
        print("  * Re-run with --replace-existing if you have decided the standard supersedes them.")
        print()
        print("Nothing has been written.")
        return 3
    if collisions:
        print(f"Replacing {len(collisions)} pre-existing file(s) at standard-owned paths, as")
        print("instructed by --replace-existing:")
        for rel in collisions:
            print(f"  replace {rel}")
        print()

    written, changed = 0, 0
    changed_by_class = {CLASS_ENFORCING: [], CLASS_CONTRACT: [], CLASS_REFERENCE: []}
    digests: dict[str, str] = {}
    for rel, src in payload.items():
        content = payload_text(src)
        digests[rel] = sha256_text(content)
        if write_file(target / rel, content, dry_run):
            changed += 1
            changed_by_class[classify(rel)].append(rel)
            print(f"  write   {rel}")
        if rel == HOOK_TARGET and not dry_run:
            hook_path = target / rel
            hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        written += 1

    # Remove controls the previous version installed that this version no longer ships - and say
    # WHICH of the two reasons applies, because they are different facts (`F151`).
    #
    # `(no longer part of the standard)` was printed for both, and for a declined channel it is
    # simply untrue: `.agents/rules/surfaceplate-01-authority.md` is still very much part of the
    # standard, and an adopter who reads that line and later wonders where Topic 1 went has been
    # told the wrong thing about their own repository.
    declined_prefixes = tuple(
        prefix
        for name, prefixes in AGENT_CHANNELS.items()
        if agents is not None and name not in agents
        for prefix in prefixes
    )
    stale = sorted(set(previous.get("files", {})) - set(payload))
    for rel in stale:
        path = target / rel
        if path.is_file():
            why = (
                "this agent channel is no longer installed here"
                if declined_prefixes and rel.startswith(declined_prefixes)
                else "no longer part of the standard"
            )
            print(f"  remove  {rel}  ({why})")
            if not dry_run:
                path.unlink()
                # `F151`: and take the directory with it when nothing is left. Declining a channel
                # left empty directories behind - `.agents/rules` and seven skill folders -
                # which read as "the standard is installed here" to anyone looking, and to any
                # tool that tests a path rather than its contents. `_prune_empty` is the same
                # function `uninstall` uses, and it stops at anything the adopter still owns.
                _prune_empty(path.parent, target)

    block = render_conformance_block(
        (source / "standard" / "conformance-block.md").read_text(encoding="utf-8"), agents
    )
    # AGENTS.md is agent-neutral and always written. `.github/copilot-instructions.md` is
    # Copilot's own file and is created by this upsert rather than by the payload (F122), so
    # declining that channel has to skip it here as well - filtering the payload alone would
    # have left the one Copilot artefact an adopter most notices.
    block_targets = [(AGENTS_FILE, "Agent instructions")]
    if agents is None or "copilot" in agents:
        block_targets.insert(0, (COPILOT_INSTRUCTIONS, "Copilot instructions"))
    for rel, title in block_targets:
        action = upsert_conformance_block(target, block, dry_run, rel=rel, header_title=title)
        print(f"  {action:<7} {rel}")

    if no_hooks:
        print("  declined  the pre-commit hook, and core.hooksPath is left as it was")
    elif chain:
        print(f"  write   {HOOK_TARGET}, and core.hooksPath is left as it was")
        print("            your own hook must call it; the conformance check verifies that")
    else:
        hook_ok, hook_action = configure_standard_hook(target, dry_run)
        print(f"  {hook_action}")
        if not hook_ok:
            return 2

    profile = target / PROFILE_PATH
    if profile.is_file():
        print(f"  keep    {PROFILE_PATH}  (yours; never overwritten)")
    else:
        template = source / "templates" / "application-profile.yaml"
        print(f"  create  {PROFILE_PATH}  (from template - you must complete it)")
        if not dry_run:
            profile.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, profile)

    today = _dt.date.today()
    # The first install date is never reset, so re-running the installer cannot extend
    # the grace window.
    first_installed = previous.get("first_installed_at") or today.isoformat()
    record = {
        "standard": "surfaceplate",
        "standard_version": version,
        "installed_at": today.isoformat(),
        "first_installed_at": first_installed,
        "grace_expires": (
            _dt.date.fromisoformat(first_installed) + _dt.timedelta(days=grace_days)
        ).isoformat(),
        "profile_path": PROFILE_PATH,
        "conformance_block_digest": sha256_text(block.strip()),
        # DR-14. Recorded so the profile's declared framework_digest has something to be
        # checked against; until this existed the field was shape-checked and nothing more (F7).
        "framework_digest": framework_anchor(source),
        "files": digests,
        "executable_files": [] if no_hooks else [HOOK_TARGET],
    }
    # Recorded rather than silent (F27, DR-29). A declination that leaves no trace is the shape
    # this framework exists to catch: the check would pass and nothing would distinguish "staged
    # changes are gated" from "nothing gates them". Absent means installed, so every record
    # written before 0.17.0 reads correctly without migration.
    # DR-67. Recorded when narrowed, for the reason every other choice here is recorded: a
    # narrowed install and a full one otherwise leave identical records, and the checker cannot
    # tell a declined channel from a deleted one without being told which was chosen.
    if agents is not None and set(agents) != set(AGENT_CHANNELS):
        record["agents"] = sorted(agents)
    if no_hooks:
        record["hooks"] = "declined"
    # DR-66. Recorded for the same reason declining is: a chained install and a normal one
    # otherwise leave identical records, and the difference is exactly what a later reader
    # needs in order to know whether core.hooksPath was this standard's doing.
    elif chain:
        record["hooks"] = "chained"
    record_text = json.dumps(record, indent=2, sort_keys=True) + "\n"
    if not dry_run:
        record_path.parent.mkdir(parents=True, exist_ok=True)
        record_path.write_text(record_text, encoding="utf-8", newline="\n")
    print(f"  write   {VENDOR_DIR}/INSTALL.json")

    print()
    print(f"{written} standard-owned file(s); {changed} written or updated; {len(stale)} removed.")

    # Broken out so an upgrade can be reviewed proportionately (DR-20). A documentation
    # change and a change to the code that decides pass/fail are not the same event, and a
    # single combined count invites treating them as one.
    if changed:
        print()
        print("What changed, by review class:")
        for cls, label in (
            (CLASS_ENFORCING, "enforcing  (code that runs - review this closely)"),
            (CLASS_CONTRACT, "contract   (parsed by the checker - changes what validates)"),
            (CLASS_REFERENCE, "reference  (read by people - changes what the rules say)"),
        ):
            items = changed_by_class[cls]
            print(f"  {len(items):>3}  {label}")
            for rel in items:
                print(f"       {rel}")
        if not changed_by_class[CLASS_ENFORCING] and not changed_by_class[CLASS_CONTRACT]:
            print()
            print("  Nothing that executes or validates changed in this upgrade.")
    print(f"Grace window ends {record['grace_expires']}. After that the check fails.")
    print()
    print("Next steps:")
    print(f"  1. Complete {PROFILE_PATH}. Worked examples: {VENDOR_DIR}/examples/")
    print(f"  2. Run: python {VENDOR_DIR}/check_conformance.py")
    print("  3. Stage the installer output.")
    if no_hooks:
        # Found exercising this path for the first time against a real repository (ACT-024):
        # every step below was printed unconditionally, telling a --no-hooks install to activate
        # and rely on a hook that was never written. Surfaceplate's own self-install always keeps
        # the hook, so nothing had ever run this branch for real before this. The declined route
        # is real conformance (DR-29's "hooks: declined" record, checked via SP038) - its own
        # instructions should say so, not describe the other route.
        print("  4. Commit the result. No local hook was installed - history_audit and review")
        print("     are what enforces this. Nothing checks staged changes before they commit.")
        print("  5. Open a pull request.")
    elif chain:
        print(f"  4. Run: git update-index --chmod=+x {HOOK_TARGET}")
        print(f"  5. Make your own pre-commit hook run {HOOK_TARGET} and propagate its exit")
        print("     code. core.hooksPath was left as it was; nothing here changed it.")
        print("  6. Declare it in the profile so the check can verify it:")
        print("       adoption:")
        print("         hook_chain:")
        print(f"           delegates_to: {HOOK_TARGET}")
        print("           rationale: <why this repository keeps its own hook system>")
        print("  7. Commit the result. The check runs your hook with SURFACEPLATE_HOOK_PROBE")
        print("     set and reports SP038 if it does not reach the gate.")
        print("  8. Open a pull request.")
    else:
        print(f"  4. Run: git update-index --chmod=+x {HOOK_TARGET}")
        print("  5. Commit the result. The installed pre-commit hook checks staged changes.")
        print("  6. Open a pull request.")
    if dry_run:
        print("\nDry run: nothing was written.")
    try:
        from surfaceplate import about
    except ImportError:  # imported flat, with the payload directory itself on the path (CI)
        import about  # type: ignore[no-redef]

    print(f"\nSomething wrong, or a check looks wrong? {about.ISSUES}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install or upgrade Surfaceplate in a repository."
    )
    parser.add_argument("--target", required=True, help="Path to the repository to install into.")
    parser.add_argument(
        "--source",
        default=None,
        help="Path to the standards repository (default: the repository containing this script).",
    )
    parser.add_argument(
        "--grace-days",
        type=int,
        default=DEFAULT_GRACE_DAYS,
        help=f"Days from first install before the check hard-fails (default: {DEFAULT_GRACE_DAYS}).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would change, write nothing.")
    parser.add_argument(
        "--replace-existing",
        action="store_true",
        help=(
            "Overwrite the repository's own pre-existing files at standard-owned paths. "
            "Only use this once you have decided the standard supersedes them."
        ),
    )
    parser.add_argument(
        "--no-hooks",
        action="store_true",
        help=(
            "Do not install the pre-commit hook and do not touch core.hooksPath. For a "
            "repository with its own hook system. The declination is recorded in INSTALL.json "
            "and reported by every conformance check."
        ),
    )
    parser.add_argument(
        "--agents",
        default=None,
        help=(
            "Comma-separated agent channels to install, from: "
            + ", ".join(sorted(AGENT_CHANNELS))
            + ". Default: all of them. A repository that uses one agent need not carry the "
            "other's instruction and skill files. The choice is recorded in INSTALL.json and "
            "reported by every conformance check."
        ),
    )
    parser.add_argument(
        "--chain",
        action="store_true",
        help=(
            "Install the pre-commit hook but leave core.hooksPath alone, for a repository "
            "whose hooks already run from somewhere else and whose own hook will call this "
            "one. Declare adoption.hook_chain in the profile; the conformance check then "
            "verifies by effect that the chain reaches the gate (DR-66)."
        ),
    )
    args = parser.parse_args(argv)

    agents: tuple[str, ...] | None = None
    if args.agents is not None:
        agents = tuple(dict.fromkeys(a.strip() for a in args.agents.split(",") if a.strip()))
        unknown = [a for a in agents if a not in AGENT_CHANNELS]
        if unknown:
            print(
                f"error: unknown agent channel(s): {', '.join(unknown)}. "
                f"Known: {', '.join(sorted(AGENT_CHANNELS))}",
                file=sys.stderr,
            )
            if "claude" in unknown:
                print(
                    "Note: the 'claude' channel was replaced by 'agents' (.agents/rules/ and "
                    ".agents/skills/) in DR-90.",
                    file=sys.stderr,
                )
            return 2
        if not agents:
            print(
                # `F172`: the second sentence used to read "To install no agent instructions at
                # all, do not install the standard." That is FALSE, and false about this
                # framework's own neutrality claim: `AGENTS.md` and `.standards/topics/` are agent
                # instructions, they are written whatever is chosen here (`DR-67` (3)), and a
                # repository using neither named vendor is served by them. The floor of one is a
                # real constraint and is stated as one; what it is not is "no instructions".
                "error: --agents needs at least one channel, from: "
                f"{', '.join(sorted(AGENT_CHANNELS))}.\n"
                "Whichever you choose, AGENTS.md and the canonical topic documents under "
                ".standards/topics/ are installed either way - those are agent-neutral, and an "
                "agent that reads neither named vendor's directory is expected to load them.\n"
                "There is no way to install the vendor mirrors for no vendor at all: pick the "
                "closest, or raise an issue for your agent at "
                "https://github.com/pipoventures/surfaceplate/issues.",
                file=sys.stderr,
            )
            return 2

    if args.chain and args.no_hooks:
        print(
            "error: --chain and --no-hooks are opposite answers to the same question. "
            "--chain installs the gate for your own hook to call; --no-hooks installs no "
            "gate at all.",
            file=sys.stderr,
        )
        return 2

    source = Path(args.source).resolve() if args.source else repo_root()
    target = Path(args.target).resolve()

    if not target.is_dir():
        print(f"error: target {target} is not a directory", file=sys.stderr)
        return 2
    if target == source:
        print("error: refusing to install the standard into itself", file=sys.stderr)
        return 2
    if not git_repository_available(target):
        print(
            f"error: target {target} is not the root of a readable Git working tree",
            file=sys.stderr,
        )
        return 2

    return install(
        source,
        target,
        args.grace_days,
        args.dry_run,
        args.replace_existing,
        no_hooks=args.no_hooks,
        chain=args.chain,
        agents=agents,
    )


# ---------------------------------------------------------------------------
# Removal (`F138`, `DR-75`). Until now there was none: no command, no flag, no document, and the
# pathway sweep found that by looking. A standard a repository cannot leave is a harder thing to
# adopt than one it can, and "you can get out" is part of what makes "try it" a reasonable ask.
#
# THE RECORD IS THE AUTHORITY, NOT THE CURRENT PAYLOAD. `.standards/INSTALL.json` lists every file
# this installer wrote, with the digest it wrote. Removing what the RECORD names removes exactly
# what was installed - including files a newer payload no longer ships, and excluding anything the
# adopter added since. Deriving the list from `build_payload()` instead would delete by guess.
#
# Three things are never removed, and each is stated in the output rather than left to be noticed:
# the adopter's own content outside the managed blocks, their application profile (their decisions,
# not this framework's), and anything not in the record.

def uninstall(target: Path, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """Remove the standard from `target`. Returns `(exit_code, lines)`.

    `2` when nothing is installed - the same code `check` uses for that state, so a wrapper can
    tell "not installed" from "failed".
    """
    lines: list[str] = []
    record_path = target / ".standards" / "INSTALL.json"
    if not record_path.is_file():
        return 2, [f"Surfaceplate is not installed in {target}: {record_path} is absent."]

    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return 4, [f"{record_path} is unreadable: {type(exc).__name__}: {exc}"]

    recorded: dict = record.get("files") or {}
    removed: list[str] = []
    modified: list[str] = []
    already_gone: list[str] = []

    for rel in sorted(recorded):
        path = target / rel
        if not path.is_file():
            already_gone.append(rel)
            continue
        try:
            current = sha256_text(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            current = None
        if current is not None and current != recorded[rel]:
            modified.append(rel)
        removed.append(rel)
        if not dry_run:
            path.unlink()

    # The two files the installer manages a BLOCK inside. The file is the adopter's; only the
    # block is ours, so the block goes and the file stays - even if what remains is empty, because
    # an empty `AGENTS.md` the adopter created is still theirs to delete.
    blocks_cleared: list[str] = []
    for rel in ("AGENTS.md", ".github/copilot-instructions.md"):
        path = target / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        start, end = text.find(BLOCK_BEGIN), text.find(BLOCK_END)
        if start < 0 or end < 0:
            continue
        cleaned = (text[:start] + text[end + len(BLOCK_END):]).rstrip() + "\n"
        blocks_cleared.append(rel)
        if not dry_run:
            path.write_text(cleaned, encoding="utf-8")

    # The hook path, only where this installer is what set it.
    hooks_unset = False
    code, value = git(target, "config", "--local", "--get", "core.hooksPath")
    if code == 0 and value.strip().rstrip("/") == ".githooks":
        hooks_unset = True
        if not dry_run:
            git(target, "config", "--local", "--unset", "core.hooksPath")

    if not dry_run:
        for directory in sorted({(target / rel).parent for rel in removed}, reverse=True):
            _prune_empty(directory, target)
        standards = target / ".standards"
        if standards.is_dir():
            shutil.rmtree(standards)
        _prune_empty(standards.parent, target)

    lines.append(f"{'Would remove' if dry_run else 'Removed'}: {len(removed)} file(s) named in the install record")
    if already_gone:
        lines.append(f"  {len(already_gone)} were already absent")
    if modified:
        lines.append(f"  {len(modified)} had been EDITED since install, and are removed anyway "
                     "(they are standard-owned; if any of it was yours, recover it from git):")
        lines.extend(f"    {rel}" for rel in modified)
    for rel in blocks_cleared:
        lines.append(f"{'Would clear' if dry_run else 'Cleared'} the managed block in {rel}; the rest of that file is untouched")
    if hooks_unset:
        lines.append(f"{'Would unset' if dry_run else 'Unset'} core.hooksPath (it pointed at .githooks)")
    lines.append(f"{'Would remove' if dry_run else 'Removed'} .standards/, including the install record")

    profile = target / str(record.get("profile_path") or PROFILE_PATH)
    if profile.is_file():
        lines.append("")
        lines.append(f"LEFT IN PLACE: {profile.relative_to(target)} - your control decisions are yours, "
                     "not this framework's, and nothing here deletes the record of what you decided. "
                     "Delete it yourself if you want it gone.")
    lines.append("Nothing outside the install record was touched.")
    if dry_run:
        lines.append("")
        lines.append("Dry run: nothing was written.")
    return 0, lines


def _prune_empty(directory: Path, stop: Path) -> None:
    """Remove `directory` and its now-empty parents, never passing `stop` and never removing a
    directory that still holds anything of the adopter's."""
    current = directory
    while current != stop and stop in current.parents:
        try:
            next(current.iterdir())
            return
        except StopIteration:
            current.rmdir()
        except OSError:
            return
        current = current.parent


# THE ENTRY POINT IS LAST, and it has to be (`F152`).
#
# `ACT-081` appended the removal section - `uninstall`, `_prune_empty`, some 125 lines - BELOW this
# block, where it had sat since the file was written. Everything after `if __name__ == "__main__"`
# is unbound when the file is executed as a script, because `main()` runs before the interpreter
# reaches it. Imported, the whole module executes first and it all works, which is why `uninstall`
# via `surfaceplate uninstall` never showed a symptom and nothing caught it.
#
# It surfaced when `install()` - reachable as a script - first called `_prune_empty`:
# `NameError: name '_prune_empty' is not defined`, after one file had already been deleted. A
# half-completed removal is the worst shape this could have taken.
#
# `tests/check_code_registers.py` now refuses any definition below this line, so the trap cannot be
# reset by the next person appending a section to the end of a file.
if __name__ == "__main__":
    raise SystemExit(main())
