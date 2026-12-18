# Agent instructions

Repository-specific guidance goes outside the markers below. The block between the markers is managed by the Surfaceplate installer and will be overwritten on upgrade.

<!-- BEGIN SURFACEPLATE -->
## Surfaceplate

This repository operates under **Surfaceplate**, the Pipo Ventures Ltd software delivery
standard. The standard is installed, not copied: it lives in `.standards/`, and its files are
integrity-checked in CI. Do not edit anything under `.standards/`, `.agents/rules/` and `.agents/skills/` — raise changes against the
`surfaceplate` repository so every repository gets them.

**Binding rules, in force for every task in this repository:**

- **The standard's agent instructions are mandatory. Read them before acting.** Where anything in
  this file contradicts them, they win. Twelve topic documents are installed once per agent, each
  in the location that agent actually loads: `.agents/rules/surfaceplate-*.md` for coding agents. If your agent reads none of those,
  the canonical copies are in `.standards/topics/` and you are responsible for loading them.
- **The skills define the workflow for each kind of task. Use the matching skill.** Its required
  inputs, gates and mandatory stops are not optional. The same seven skills are installed once per
  agent, in the location that agent actually loads: `.agents/skills/*/SKILL.md` for coding agents. Same body, same gates,
  wherever they are installed.
- **Stop and ask** before anything touching methodology, a material output, a public contract or
  schema, provenance, a security boundary, an irreversible migration, or a release.
- **Never weaken a gate.** Do not skip, disable, suppress or loosen a test, hook, threshold or
  check, and do not regenerate golden files to match new output, without recorded human approval.
- **Report evidence, not intent.** State the commands you actually ran and their actual output.
  Never claim a change is approved, validated, signed off, or production-ready — you cannot grant
  those.
- The repository's control decisions are recorded in `governance/application-profile.yaml`. It is
  the authority for what applies here.

Everything outside these markers is this repository's own guidance and takes effect alongside the
standard, except where it would weaken it.
<!-- END SURFACEPLATE -->

# Surfaceplate

This repository publishes the standard above and installs it into itself (`--chain --agents agents`),
so the instructions installed here are the same ones every adopter receives.

**Why this section lives here**, recorded because its prior absence was a finding rather than an
oversight: until `F29` this repository had no `CLAUDE.md` at all, and its 501 lines of agent
instructions sat in `.github/instructions/`. `F29` closed with `CLAUDE.md` importing `@AGENTS.md`,
and under `ACT-118` (`DR-90`, 2026-12-18) `CLAUDE.md` retired directly into `AGENTS.md` alongside
the move from `.claude/` to `.agents/`.

## Working here

- **Fifteen suites**, and each reports a count on success so "everything passed" is distinguishable
  from "nothing ran". `.github/workflows/standard-self-check.yml` is the authority for the full set
  and the order — it runs every one and then asserts that every one actually ran. Seven need no
  optional dependency: `validate_contracts.py`, `test_install_and_check.py`, `check_identifiers.py`,
  `check_code_registers.py`, `check_vendored_current.py`, and `check_audit_packet.py` — which exists
  because `F50` let the item 9 hand-off name a file deleted three packets earlier — plus
  `test_repository_shapes.py`, which names the **properties of a repository** that change this
  framework's behaviour and covers them. That one exists because a person driving the wizard by hand
  found six defects in two afternoons (`F132`, `F142`, `F143`, `F144`, `F145`, `F147`) that fifty
  thousand checks could not reach: the suites walked every *decision* and never varied the
  *repository* the decisions were about. `F147` added the `candidates` axis and is the reason that
  list reads six rather than five — the count is corrected in the same change that adds one, which
  is the habit that keeps it true. Four more cover
  `adopt`: `test_adopt.py`, `test_provenance.py`, `test_discover.py`, `test_scaffold.py`. Three need `textual` and so must be run
  from the virtualenv (`.venv/bin/python`): `test_render.py`, `test_adopt_tui.py`, and
  `test_adopt_snapshots.py`, which also needs the `test` extra (`pytest`, `pytest-textual-snapshot`,
  `syrupy`) and holds golden SVGs under `tests/__snapshots__/` — never regenerated to absorb a
  difference nobody has explained. A fourth needs `textual` too: `test_adopt_matrix.py`, the
  combinatorial matrix (`DR-58`, `ACT-057`), which runs every reachable decision of `adopt` against
  a real repository, about three minutes, and compares its tracked report
  `audit/validation/ADOPT_MATRIX.md` byte for byte; a change to what the wizard asks regenerates it
  with `--write`, and the diff is read, never absorbed. `scripts/front_door.sh` is not a suite: it is every documented
  command run on a clean machine, by `.github/workflows/front-door.yml`.
  *(This line said "the five suites" until `ACT-033`, six suites after that stopped being true,
  thirteen until `ACT-057` and fourteen until `ACT-089`; it is corrected in the same change that adds
  one, which is the habit that keeps it true.)*
- After changing **any tracked file outside the excluded set**: `scripts/build_release.py`, reinstall
  from a clean source copy (`surfaceplate/install_standard.py --source surfaceplate --target . --chain --agents agents`),
  re-pin `adoption.framework_digest` from `.standards/INSTALL.json`, and
  then **build the manifest again, last**. The order matters and CI fails on it otherwise: the
  checker compares the profile against the install record, while `--verify-manifest` compares the
  manifest against the working tree, so pinning the digest after the final build leaves the manifest
  stale. The vendored copy under `.standards/` is what the hook and the installed workflow actually
  execute; source and vendored drifting apart is `F12`.
  *(`F170`: this line read "after changing anything the standard ships", which is the payload — and
  the manifest is not scoped to the payload. `build_release.py`'s `EXCLUDED_DIRS` names only `.git`,
  `dist`, `__pycache__`, `.venv`, `.ruff_cache`, `.scratch`, `.pytest_cache` and `.standards`, so
  `scripts/` and `tests/` are in it too. A change to a test file, made under this instruction and
  followed exactly, left the manifest stale and failed CI with every suite green.)*
- **A change adopters can see adds its `CHANGELOG.md` entry in the same pull request**, under
  `## Unreleased` at the end of the file, which runs oldest first. That means a new or changed
  check, a changed command, a changed installed file, or anything that can turn an adopter's run
  from pass to fail, which goes under *Breaking for adopters*. The release skill's step 5 then
  checks the section rather than writing it from memory. `F181` is why: `SP061` shipped to `main`
  unannounced while the only safeguard was that one release step, which had already missed once.
- **The fifteen suites are not what CI runs.** `standard-self-check.yml` reports seventeen outcomes:
  the fifteen, plus `manifest` (`build_release.py --verify-manifest`) and `conformance`
  (`check_conformance.py`). Running the suites and reporting the change verified is a narrower claim
  than it sounds, and `F170` is what it cost.
- **`org/HUMAN_ACTIONS.md` is what is waiting on a person.** Read it before proposing work: an item
  there is not blocked on effort and cannot be cleared by an agent with more time. `activity/register.md`
  records work and `org/FINDINGS.md` records defects; neither answered "what needs the maintainer?",
  which is why that file exists.
- `org/FINDINGS.md` is the single findings register and `org/decisions/` holds the decision records.
  A defect found here is recorded there, including when it is a defect in this framework itself.
