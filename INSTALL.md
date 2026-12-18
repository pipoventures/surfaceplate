# Installing Surfaceplate

Two commands. Then one file to fill in.

---

## What you are installing

| Path | Owner | What it is |
|---|---|---|
| `.github/instructions/*.instructions.md` | The standard | Rules the AI assistant must follow. Copilot reads these automatically, **in addition to** your own `copilot-instructions.md`. |
| `.github/skills/*/SKILL.md` | The standard | The workflow for each kind of task: change, bug fix, review, CI fix, dependency update, security review, release. |
| `.github/workflows/standards-conformance.yml` | The standard | The CI check. |
| `.githooks/pre-commit` | The standard | The local commit-time check. The installer activates it with `core.hooksPath=.githooks`. |
| `.agents/rules/surfaceplate-*.md` | The standard | Always-on rules the coding agent loads automatically. |
| `.agents/skills/*/SKILL.md` | The standard | The seven task workflows in the provider-agnostic `.agents/` layout. |
| `.github/instructions/*.instructions.md` | The standard | The same instructions, in the form GitHub Copilot loads. |
| `.standards/topics/*.md` | The standard | The canonical copies, each carrying its full normative and imperative content. If your agent reads neither form above, point it here. |
| `AGENTS.md` | **You**, apart from the marked block | The installer inserts a conformance block and preserves everything outside it. Your own content is never touched. |
| `.standards/` | The standard | A pinned copy of the standard, the schemas, and the checker. Machine-managed. Do not edit. |
| `.github/copilot-instructions.md` | **You** | Your own guidance. The installer appends a marked block; everything outside the markers is untouched. |
| `governance/application-profile.yaml` | **You** | Your repository's control decisions. Created from a template, never overwritten. |

No product file is touched. The installer also sets the repository-local Git configuration
`core.hooksPath=.githooks`. If another hook path or a default pre-commit hook already exists, the
installer stops before writing anything so the existing automation is not silently disabled.

**If your repository already has its own governing document, declare it.** Optional, in the
profile:

```yaml
adopter_canon:
  - artefact: docs/engineering-policy.md
    rationale: predates this standard and governs our release process
```

It means: where that artefact and this standard disagree, that artefact governs **in this
repository**. It binds yours and no one else's — nothing outside this standard's own published
documents is ever a condition of adopting it, and one adopter's declaration is never citable to
another. `SP060` checks the artefact exists and is tracked; it cannot check that it says anything
about precedence, or that anyone honours it. Declare nothing and the default in Topic 1 applies:
this standard governs the surfaces it specifies, your own instructions govern the rest (`DR-71`).

**If you use one agent channel and not the other, install only its channel.** `--agents agents`,
`--agents copilot`, or both (the default). Each channel is twelve topic files and seven skills,
plus — for Copilot — a created `.github/copilot-instructions.md`. Declining one writes none of
them. `AGENTS.md` is written either way, because it is agent-neutral. The choice is recorded in
`.standards/INSTALL.json` and reported by every conformance check, so a repository that declined a
channel is never mistaken for one whose agent is reading rules it was never given (`DR-67`, `DR-90`).

**If you have your own hook system and intend to keep it, you have two routes: `--no-hooks` and `--chain`.** Take `--chain` if your hook can call this standard's gate, and `--no-hooks` if you want no gate at all.

**`--chain`** installs `.githooks/pre-commit` and leaves `core.hooksPath` exactly as it was. Your own hook runs it and propagates its exit code; you then declare the arrangement in the profile:

```yaml
adoption:
  hook_chain:
    delegates_to: .githooks/pre-commit
    rationale: why this repository keeps its own hook system
```

The declaration is what makes the claim checkable, not what excuses it. The conformance check runs the hook Git will actually run with `SURFACEPLATE_HOOK_PROBE` set and requires this standard's gate to answer, so a hook that merely *mentions* the gate, or reaches a gate that has been edited since install, still raises `SP038` (`DR-1`, `DR-66`). What it does not do is detect a hook that deliberately forges the answer — detection, not prevention, as everywhere else here.

**`--no-hooks`.** The hook is
one enforcement route of three: a profile whose gates declare `enforcement: [history_audit, review]`
is fully conformant without it. `--no-hooks` writes no `.githooks/`, leaves `core.hooksPath` exactly
as it was, and records the declination in `.standards/INSTALL.json` so every conformance check
reports it. What you give up is stated rather than implied: nothing will check staged changes before
they are committed, and a gate violation is caught by the history audit after the commit rather than
before it. Declaring `local_hook` enforcement anyway is a finding (`SP038`), and that check compares
the hook Git will actually run against the one this standard installed — an unrelated pre-commit
hook does not satisfy the claim.

**And you can take it out again.** `surfaceplate uninstall --target <repo>` removes exactly what
was installed — it reads `.standards/INSTALL.json`, which records every file the installer wrote,
rather than guessing from whatever the current version would install. Your own content is not
touched: the managed block is stripped from `AGENTS.md` and `.github/copilot-instructions.md` and
the rest of those files stays, and **`governance/application-profile.yaml` is never removed**,
because your control decisions are yours. `--dry-run` shows you the list first. Knowing you can
leave is part of what makes trying it reasonable.

---

## Install

```bash
# once, into a virtual environment on your machine
python3 -m venv .venv && . .venv/bin/activate
pip install 'git+https://github.com/pipoventures/surfaceplate@main'

# then, for each repository
surfaceplate doctor
surfaceplate install --target /path/to/your-repo --dry-run
surfaceplate install --target /path/to/your-repo
surfaceplate check --repo /path/to/your-repo
```

**`@main` is the current tip of the default branch, not a release** (`F154`). `pip freeze` will
record the commit it resolved to, and two people running that line a week apart may not get the
same code. There is no versioned install to point at yet — the PyPI name is reserved and unused,
and the published tags stop at `0.16.1`. Pin the commit yourself if you need two machines to agree:
`pip install 'git+https://github.com/pipoventures/surfaceplate@<sha>'`.

Always run `--dry-run` first. It writes nothing and shows you exactly what would change.
`surfaceplate doctor` says, one line each, what on this machine would stop the next commands: a
global `core.hooksPath`, a Python without pip, a virtual environment the hook cannot find, an
installed copy of the standard that is not the release this tool ships (`adopt` refuses until it
is upgraded, and names the command).

**If `doctor` warns about `core.hooksPath`, the install above will stop** — it refuses rather than
replace a hook path you set. That is not a failure to work around; it is the third command telling
you the truth about the machine. Two supported answers, both in "Hooks" below: `--chain` keeps your
hook system and delegates to the standard's gate, and `--no-hooks` installs no hook at all and
leaves the other two enforcement routes doing the work. Pick one and re-run; nothing was written.

Working from a clone instead? From inside the clone, `python surfaceplate/install_standard.py
--target ...` does the same thing without installing anything: the installable package is the
`surfaceplate/` directory inside the clone.

Requirements: Python 3.10 or later, plus `PyYAML` and `jsonschema` in an interpreter available to
the hook. The virtual environment above provides them; `pip install` into the system interpreter
does not work on most current Linux distributions, whose Python is a PEP 668 interpreter that
refuses it ("externally-managed-environment") or ships without pip ("No module named pip"). The
distribution's own packages are the other route:

```bash
sudo apt install python3-yaml python3-jsonschema
```

The hook resolves an interpreter from `PATH` and requires one that can import **both** packages.
If you install into a virtual environment, that environment must be on `PATH` when you commit, or
the hook will refuse to run and the commit will fail closed. It fails closed deliberately: a hook
that skipped its check on a missing dependency would be worse than no hook.

The standard remains application-stack neutral: these packages run the governance contracts, not
the adopting repository's product code.

`core.hooksPath` is local Git configuration, not a tracked repository setting. The person running
the installer gets the hook immediately. In every later clone, run the installer once to activate
the tracked hook. Do not set `core.hooksPath` directly: the installer first checks effective local,
worktree, global and system configuration and every existing hook type, so activation cannot
silently disable another hook system.

Before the first adoption commit, preserve the hook's executable mode in Git:

```bash
git add .githooks
git update-index --chmod=+x .githooks/pre-commit
```

The staged check refuses mode `100644`, even on Windows where the hook can still run locally,
because a Linux clone would ignore that committed hook.

### If the installer stops

If your repository already has files where the standard puts its own — for example a hand-written
`.github/skills/change/SKILL.md` — the installer **stops and writes nothing**, and lists the
conflicts.

It also stops if the effective `core.hooksPath` comes from repository, worktree, global or system
configuration, or if the default hooks directory contains any active hook type. Setting a new
hooks path changes where Git looks for every hook, not only `pre-commit`; silently disabling an
existing `commit-msg` or `pre-push` hook would be a regression.

That is deliberate. Those files may contain stack-specific guidance the stack-neutral standard
does not reproduce, and losing it silently would be a regression. See
[`RECONCILIATION.md`](RECONCILIATION.md) for how to resolve it. Only use `--replace-existing` once
you have decided the standard supersedes what is there.

---

## Complete your application profile

`governance/application-profile.yaml` is the only file you have to write. It records what controls
apply to this repository and why.

**Recommended: run `surfaceplate adopt`.** It asks what only you can tell it, proposes the rest
from your repository and this framework's own worked examples, shows every value with where it
came from, and writes a complete, schema-valid profile only once you approve the review — with the
origin of every value recorded beside it in `governance/application-profile.provenance.yaml`. It
never selects a level or makes a scope decision on your behalf: every gate is decided by you, one
key each. Needs the `adopt` extra (`pip install 'surfaceplate[adopt] @ git+https://github.com/pipoventures/surfaceplate@main'`,
or `python -m pip install textual==8.2.8` alongside a git-clone install) and a real terminal.
Without one, `surfaceplate adopt --propose --target <repo>` writes the proposal and an answers
record in which every decision only a human can make says `needs-human`; complete those lines and
`surfaceplate adopt --answers <file>` replays the record through the same code. `surfaceplate
install`/`check` need nothing beyond `PyYAML` and `jsonschema`. Once it has written the profile,
the checker runs against it and says what is still missing.

**A third route, if the terminal itself is the difficulty.** `surfaceplate agent-prompt --target
<repo>` prints a prompt to paste into an AI coding assistant — Claude Code, Codex, Copilot,
whichever you already use. It carries what this repository looks like (counts, never file
contents, redacted the same way `doctor --report` is), the command sequence, and a contract the
agent is held to: it may run the commands and explain every decision in plain English, and it may
**not** write a value into any `needs-human` line, choose your conformance level, or decide a
gate's status. `--register advanced` switches the explanations it is told to use from the plain
register to the one that assumes the vocabulary.

Two things to know before you use it. **Read the prompt before you paste it** — it lists at the
end exactly what it left out, and pasting it sends that content to whichever provider your
assistant uses. And **nothing makes an agent obey a prompt**: the contract is text, and the
profile's provenance record cannot today tell a value you typed from one an agent typed on your
behalf. `org/decisions/DR-85.md` records that limit rather than leaving it to be discovered.

The steps below are what `surfaceplate adopt` does on your behalf — read them if you are filling
the profile in by hand instead, or want to understand what a generated profile actually contains.

1. Choose a conformance level — `essential`, `standard`, or `full`. See
   `.standards/core/CONFORMANCE_LEVELS.md`. Choosing a lower level is a legitimate, recorded
   decision; pretending to a higher one is not.
2. Copy the shape of the nearest worked example in `.standards/examples/`.
3. Replace **every** placeholder. The check fails on any that remain.
4. Fill in the `adoption` block: which version of the standard, its digest, the date, the
   maintainer, the decision record, and `review_by`.

`review_by` is the date by which a human must re-read the profile and confirm it still describes
the repository. Nothing automated can tell that a repository has outgrown the level it declared —
the files are intact, the schema is satisfied, and the claim is simply no longer true. 180 days is
the suggested interval; 400 is the furthest ahead the checker will accept. Once the date passes,
the check fails.

---

## Declare your prerequisite gates

The `prerequisites` block is the second thing you have to write — or, again, what `surfaceplate
adopt` writes for you, one gate at a time. A gate is a rule of the shape *"X must exist before Y
may begin"*. Read `.standards/core/PREREQUISITE_GATES.md` first.

1. Every level requires at least `work_registration`. `standard` and `full` require more, and also
   require that **every** catalogue gate is declared — `required`, `deferred`, or
   `not_applicable`, each with a reason. `not_applicable` is a good answer; an omitted gate is not.
2. For each gate you decide `required`, name the `precondition.artefacts` that must exist and the
   `gated_activity.paths` they gate. These are your paths, not ours.
3. Set `effective_from` to your adoption date. History before that date is out of scope, which is
   what lets you adopt a gate without rewriting the past.

**`effective_from` can never move forward.** The checker reads your profile's own git history,
recovers the earliest date each gate has ever declared, and fails if the current value is later —
because moving it forward silently discards every violation in between. That finding is never
graced. It can move backward freely.

If a gate was genuinely crossed — an emergency fix, a commit made before adoption was understood —
record it in `governance/exceptions/` using `.standards/templates/gate-exception.yaml`. It clears
exactly the commits it names. A growing pile of exception records is a signal that the gate is
scoped wrongly, and should be treated as one.

---

## Verify

```bash
surfaceplate check --repo .          # or: python .standards/check_conformance.py
```

Run it locally before you push. `--format json` and `--format sarif` give the same report as data;
exit codes are `0` pass or graced, `1` findings that fail, `2` not installed, `3` usage error, `4`
internal error. Every code the checker can report is listed in
`.standards/core/CONFORMANCE_LEVELS.md`. **If GitHub Actions is not enabled for your repository, this is
also what the installed pre-commit hook runs automatically** — see "Where this check actually
runs" below.

Three possible outcomes:

- **PASS** — conformant. An `Advisory` section may still appear; it is informational, not a
  failure.
- **WARN** — your profile is incomplete, but you are inside the adoption grace window. Exit code 0,
  so CI stays green. The message tells you when that stops being true.
- **FAIL** — either the window has closed, or standard-owned files have been altered or deleted.

Integrity failures are **never** graced. If a skill, instruction or the conformance block has been
edited locally, the check fails immediately and says which file. Re-run the installer to repair it.

For prerequisite gates declaring `local_hook`, the hook reads the **staged snapshot**, not merely
the working tree. A gated file cannot be committed while its prerequisite is unstaged, deleted,
empty or still a template. These findings are never graced.

---

## Where this check actually runs

The installer places a workflow at `.github/workflows/standards-conformance.yml`. It runs on pull
requests and on pushes to the default branch — **if GitHub Actions is enabled**.

Where a repository or its organisation has Actions **disabled**, the workflow is installed but
**dormant**: it will never run, and no status check appears on a pull request. In that case:

- the activated pre-commit hook still runs the conformance check and staged prerequisite checks
  before ordinary commits in that clone;
- `git commit --no-verify` can bypass the hook, so the repository has local enforcement but no
  unavoidable server-side enforcement;
- a later conformance run audits history and exposes a bypassed prerequisite gate.

The workflow is installed either way, so that enablement is a switch rather than a migration.

**On another forge.** The installed workflow is a GitHub Actions file and is inert anywhere else
(`DR-62`: 1.0 supports GitHub; other forges are 1.x work, taken up when an adopter on one appears).
Nothing else the standard installs assumes a forge: the hook, the local run and the checker itself
are unchanged. To run the same check in GitLab CI or any other system, add a job that checks out
the full history and runs the command above, `python .standards/check_conformance.py --repo .`,
and require it to pass in whatever your forge offers as a merge rule. Leave the Actions file in
place: the integrity check expects it, and it costs nothing where it never runs.

**A workflow that runs is still not enforcement.** Even where Actions is enabled, the check is
self-administered until an organisation ruleset requires its status check — a repository admin can
edit or delete the workflow. Do not read the presence of the workflow file, or a green run, as
evidence that anything is being enforced.

---

## The grace window

You get **30 days from first install** to complete your profile. The clock starts at first install
and does not reset when you re-run the installer or hand-edit the recorded expiry date — the
checker caps the window independently. This is intentional: a grace window that can be extended is
an opt-out with a friendlier name.

---

## Upgrading

```bash
cd surfaceplate && git pull
# the outer "surfaceplate" above is whatever you named your clone; the inner one below is the
# fixed package directory inside it - the two are coincidentally the same word, not the same thing
python surfaceplate/install_standard.py --target /path/to/your-repo --dry-run
```

The installer reports exactly what changes, removes controls the new version has dropped, never
touches your profile, and refreshes the marked block in your Copilot instructions while leaving
your own content alone. It also installs and activates the tracked pre-commit hook. Running it
twice in a row changes nothing the second time.

---

## Frequently asked

**Does this replace our existing Copilot instructions?**
No. Copilot reads `.github/instructions/*.instructions.md` *in addition to*
`.github/copilot-instructions.md`. Your file stays yours; the standard adds a marked block to it
stating the precedence rules.

**Can I edit a skill to suit our repository?**
Not in place — the integrity check will fail, by design. If a change is genuinely needed,
[raise it against the standard](https://github.com/pipoventures/surfaceplate/issues) so every
repository benefits. If it is truly repository-specific, put it in your own
`copilot-instructions.md` or in an instruction file the standard does not own.

**What if the check is wrong?**
Then the checker has a defect and it should be fixed here, not worked around there.
[Raise it](https://github.com/pipoventures/surfaceplate/issues). Do not delete the workflow.

**Can I bypass the pre-commit hook?**
Git permits `git commit --no-verify`; a client-side hook cannot prevent that. The history audit is
the backstop: a bypassed prerequisite violation remains in the commit graph and causes later
conformance checks to fail until a specific, attributable exception is recorded.

**Does the AI assistant actually obey this?**
It follows the instructions and skills far more consistently than free-text guidance, but it is
not a control system. The conformance check is the control; the instructions are the steer. Do not
confuse the two — and note that where Actions is disabled, the control only runs when the hook fires
or someone runs it by hand.
