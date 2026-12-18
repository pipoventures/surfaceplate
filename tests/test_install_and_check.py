#!/usr/bin/env python3
"""End-to-end tests for the installer and the conformance checker.

No test framework required; run it directly:

    python tests/test_install_and_check.py

These tests exist because the checker *is* the control. If it can be tampered with
silently, or if it fails a conformant repository, the whole standard is theatre.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import datetime as _dt
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PAYLOAD = ROOT / "surfaceplate"  # ACT-019: install_standard.py and check_conformance.py moved here

sys.path.insert(0, str(PAYLOAD))
import install_standard as _installer  # noqa: E402
import check_conformance as _checker  # noqa: E402

# Derived from the checker rather than restated, so the harness cannot seed a pattern-C register
# as a file the moment a control moves between patterns (DR-6). This is a fixture reading the real
# definition - NOT a test asserting the two agree, which would be tautological in the way the
# installer/checker contract guard was before it was replaced.
PATTERN_C = set(_checker.PATTERN_C_CONTROLS)

# The pin an install from THIS tree actually records.
#
# The worked examples carry static framework_version/framework_digest values that cannot match
# any particular install, so SP048/SP049 would fail every fixture for a reason unrelated to the
# thing each test is about. A real adopter takes both values from their own
# .standards/INSTALL.json after installing; the harness does the same. Note what is NOT done
# here: the check is not disabled, and the fields are not removed. The targeted SP048/SP049
# cases below deliberately mismatch them and assert the failure.
FIXTURE_VERSION = (PAYLOAD / "VERSION").read_text(encoding="utf-8").strip()
FIXTURE_ANCHOR = _installer.framework_anchor(PAYLOAD)


def read_example(name: str) -> str:
    """A worked example, with its pin rewritten to match what installing from PAYLOAD records."""
    text = (PAYLOAD / "examples" / name).read_text(encoding="utf-8")
    text = re.sub(r"(?m)^(\s*framework_version:\s*).*$", lambda m: m.group(1) + FIXTURE_VERSION, text)
    if FIXTURE_ANCHOR:
        text = re.sub(r"(?m)^(\s*framework_digest:\s*).*$", lambda m: m.group(1) + FIXTURE_ANCHOR, text)
    return text

INSTALLER = PAYLOAD / "install_standard.py"

FAILURES: list[str] = []
PASSES = 0
LIGHTWEIGHT_REPOS: set[Path] = set()


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSES
    if condition:
        PASSES += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL  {name}  {detail}")


def run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


def make_repo(tmp: Path, name: str) -> Path:
    repo = tmp / name
    (repo / ".git").mkdir(parents=True)
    LIGHTWEIGHT_REPOS.add(repo.resolve())
    return repo


def make_git_repo(tmp: Path, name: str) -> Path:
    repo = tmp / name
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "harness@example.invalid"],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Harness"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "commit.gpgsign", "false"], check=True)
    return repo


def make_unusable_git_repo(tmp: Path, name: str) -> Path:
    repo = tmp / name
    (repo / ".git").mkdir(parents=True)
    return repo


def without_local_hook(text: str) -> str:
    return text.replace(", local_hook", "").replace("local_hook, ", "")


def install(
    repo: Path, *extra: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    lightweight = repo.resolve() in LIGHTWEIGHT_REPOS
    if lightweight:
        shutil.rmtree(repo / ".git")
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    try:
        return run([str(INSTALLER), "--target", str(repo), *extra], env=env)
    finally:
        if lightweight:
            shutil.rmtree(repo / ".git")
            (repo / ".git").mkdir()


def verify(repo: Path, *extra: str) -> subprocess.CompletedProcess:
    return run([str(repo / ".standards" / "check_conformance.py"), "--repo", str(repo), *extra])


# Worked records this repository publishes, keyed by the control whose register they belong in.
# The three are ONE CONSISTENT SET, and they have to be: the override names RUN-2026-000412, the
# run names METHOD-SEASONALITY-001 at 2.3.0 and carries OVR-20260001 back. Seeding any one of them
# without the others makes the golden fixture fail SP057 for a reason no test is about.
#
# `provenance` and `run_lineage` normally name the same directory, and the seeding below fills a
# register only when it is empty, so the run record is written once rather than twice.
EXAMPLES_BY_CONTROL: dict[str, Path] = {
    "overrides": PAYLOAD / "examples" / "override-record.approved.example.yaml",
    "method_registry": PAYLOAD / "examples" / "method-registry-entry.example.yaml",
    "run_lineage": PAYLOAD / "examples" / "method-run-lineage.example.yaml",
    "provenance": PAYLOAD / "examples" / "method-run-lineage.example.yaml",
}


def seed_gate_artefacts(repo: Path, profile_text: str) -> None:
    """Create the precondition artefacts that a profile's `required` gates name.

    Derived from the profile under test rather than hard-coded, so the examples and the
    harness cannot drift apart. It deliberately does NOT check that the paths are
    sensible - the targeted SP032 cases below do that.
    """
    try:
        import yaml
    except ImportError:
        return
    data = yaml.safe_load(profile_text)
    if not isinstance(data, dict):
        return

    # The scanner wiring SP046/SP047 check for, derived from the profile on the same
    # principle as the gate artefacts below. The seeded workflow must be a REAL one - a
    # step that actually invokes the scanner, with nothing discarding its exit code -
    # because a fixture that could not satisfy the control would make every unrelated
    # test fail for a reason none of them is about.
    scanner = ((data.get("baseline_controls") or {}).get("secret_hygiene") or {}).get("scanner")
    if isinstance(scanner, dict) and scanner.get("name"):
        name = scanner["name"]
        for rel in scanner.get("wired_in") or []:
            target = repo / rel
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                "name: Secret scan\n"
                "on: [push, pull_request]\n"
                "jobs:\n"
                "  scan:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                f"      - name: Run {name}\n"
                f"        run: {name} detect --exit-code 1\n",
                encoding="utf-8",
            )

    # The artefacts pattern-A controls name (DR-25, SP051), derived from the profile on the same
    # principle as everything else here. A fixture that could not satisfy the control would fail
    # every unrelated test for a reason none of them is about.
    for control_id, entry in (data.get("control_decisions") or {}).items():
        if not isinstance(entry, dict) or entry.get("decision") != "required":
            continue
        if control_id in PATTERN_C:
            continue  # a directory, seeded below - writing it as a file would raise SP055
        reference = entry.get("implementation_reference")
        if not isinstance(reference, str) or not reference.strip():
            continue
        target = repo / reference.strip()
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"# {target.stem}\n\nSeeded by the test harness for control {control_id}.\n",
            encoding="utf-8",
        )
        # SP051 requires the file to be tracked, so a fixture that is a real git repository
        # needs it in the index. Lightweight fixtures have only a fake .git directory and this
        # fails harmlessly - existence is what those tests exercise.
        subprocess.run(
            ["git", "-C", str(repo), "add", "--", reference.strip()],
            capture_output=True,
        )

    # The CI steps pattern-B controls name (DR-25, SP053). Written into a workflow the fixture
    # would not otherwise have, for the same reason as everything else seeded here: a fixture
    # unable to satisfy the control fails every unrelated test for a reason none is about.
    pattern_b_steps = [
        entry["implementation_reference"].strip()
        for control_id, entry in (data.get("control_decisions") or {}).items()
        if control_id in ("deterministic_tests", "contract_tests")
        and isinstance(entry, dict)
        and entry.get("decision") == "required"
        and isinstance(entry.get("implementation_reference"), str)
        and entry["implementation_reference"].strip()
    ]
    if pattern_b_steps:
        workflow = repo / ".github" / "workflows" / "tests.yml"
        workflow.parent.mkdir(parents=True, exist_ok=True)
        steps = "".join(
            f"      - name: {name}\n        run: echo running {name!r}\n"
            for name in pattern_b_steps
        )
        workflow.write_text(
            "name: Tests\non: [push]\njobs:\n  tests:\n    runs-on: ubuntu-latest\n"
            "    steps:\n" + steps,
            encoding="utf-8",
        )

    # The registers pattern-C controls name (DR-26, SP055/SP056). Seeded with one REAL record
    # where an example of the right type exists, and left empty otherwise. Both states are
    # deliberate: an empty register must pass, and a populated one must be validated, so the
    # golden fixture exercises the pass in both of its forms rather than only the weaker one.
    for control_id, entry in (data.get("control_decisions") or {}).items():
        if control_id not in PATTERN_C:
            continue
        if not isinstance(entry, dict) or entry.get("decision") != "required":
            continue
        reference = entry.get("implementation_reference")
        if not isinstance(reference, str) or not reference.strip():
            continue
        register = repo / reference.strip()
        register.mkdir(parents=True, exist_ok=True)
        (register / "README.md").write_text(
            f"# {register.name}\n\nSeeded by the test harness for control {control_id}.\n",
            encoding="utf-8",
        )
        sample = EXAMPLES_BY_CONTROL.get(control_id)
        if sample is not None and not any(register.glob("*.y*ml")):
            (register / sample.name).write_text(
                sample.read_text(encoding="utf-8"), encoding="utf-8"
            )
        subprocess.run(
            ["git", "-C", str(repo), "add", "--", reference.strip()],
            capture_output=True,
        )

    for gate in data.get("prerequisites") or []:
        if not isinstance(gate, dict) or gate.get("status") != "required":
            continue
        for artefact in (gate.get("precondition") or {}).get("artefacts") or []:
            target = repo / artefact
            if target.exists():
                continue
            if target.suffix:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    f"# {target.stem}\n\nSeeded by the test harness.\n", encoding="utf-8"
                )
            else:
                target.mkdir(parents=True, exist_ok=True)
                (target / "README.md").write_text(
                    f"# {target.name}\n\nSeeded by the test harness.\n", encoding="utf-8"
                )


def read_record(repo: Path) -> dict:
    return json.loads((repo / ".standards" / "INSTALL.json").read_text(encoding="utf-8"))


def write_record(repo: Path, record: dict) -> None:
    (repo / ".standards" / "INSTALL.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def neutralise_ambient_git_config(tmp: Path) -> None:
    """Detach every git subprocess in this suite from the machine's own configuration.

    The suite installs into throwaway repositories and asserts on what the installer and
    hook do. Several of those assertions are conditional on ambient git configuration the
    suite never set and never checked -- most sharply `core.hooksPath`, which makes the
    installer correctly refuse, after which a later step reads a directory the refusal
    meant was never created. Before 0.13.0 the suite's pass therefore depended on an
    unstated property of the machine running it, and it crashed rather than reporting on
    the machines where that property did not hold. That is finding F1 in DR-5.

    Neutralising rather than detecting is the fix, because a test suite that only reports
    "your machine is configured wrongly" still cannot be run on that machine. This applies
    the isolation the global-hooksPath case below already uses, to the whole run.

    Repository identity is unaffected: `make_git_repo` sets `user.name`, `user.email` and
    `commit.gpgsign` per repository, so nothing here relies on inherited identity.
    """
    neutral = tmp / "neutral.gitconfig"
    neutral.write_text("", encoding="utf-8")
    os.environ["GIT_CONFIG_GLOBAL"] = str(neutral)
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"


def test_the_history_window_does_not_drift_with_the_clock(tmp: Path) -> None:
    """`F48`. `effective_from` never meant what the schema said it meant.

    `git log --since=2026-09-01` is parsed by approxidate, which fills the missing time from the
    **current clock** - so a bare date meant "that date, at whatever time you happen to run the
    check". The audit window slid forward all day: a violation visible at 09:00 was gone by 23:00,
    for no reason but the hour, in a published control.

    Measured against git 2.43.0 with four commits at 01:00, 10:00, 19:00 and 23:00 on one day:
    `--since=<date>` returned one and `--since=<date>T00:00:00` returned four.

    The property asserted is determinism: a commit made earlier today is in scope for a gate
    effective today, whatever the hour. Anything else makes the control's answer a function of when
    it was asked.
    """
    import datetime as _dt

    commits_touching = _checker.commits_touching
    parse_effective_from = _checker.parse_effective_from

    repo = make_git_repo(tmp, "clockdrift")
    today = _dt.date.today()
    tz = _dt.datetime.now().astimezone().tzinfo
    # Fixed hours TODAY rather than offsets from now, so this test is not itself a function of the
    # hour it runs at - which would be a poor way to assert determinism. Each commit touches a real
    # file: an `--allow-empty` commit touches no path and `git log -- <pathspec>` drops it, which
    # is a fixture mistake this assertion caught rather than a property of the code.
    for hour in (0, 6, 12, 18):
        (repo / f"src_{hour:02d}.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        moment = _dt.datetime.combine(today, _dt.time(hour, 30), tzinfo=tz)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", f"at {hour:02d}:30"],
            check=True,
            env={
                **os.environ,
                "GIT_AUTHOR_DATE": moment.isoformat(),
                "GIT_COMMITTER_DATE": moment.isoformat(),
            },
        )

    _day, since = parse_effective_from(today.isoformat())
    check(
        "a date-only effective_from resolves to midnight, not to the current time",
        since == f"{today.isoformat()}T00:00:00",
        f"resolved to {since!r}",
    )
    in_scope, error = commits_touching(repo, ["**"], since)
    bare, _ = commits_touching(repo, ["**"], today)
    check(
        "every commit made today is in scope for a gate effective today",
        error is None and len(in_scope) >= 4,
        f"only {len(in_scope)} of 4 same-day commits were in scope ({error})",
    )
    check(
        "which the bare-date form did not do - the defect this pins",
        len(in_scope) >= len(bare),
        f"midnight saw {len(in_scope)}, the bare date saw {len(bare)}",
    )


def test_the_framework_digest_is_recomputable_from_the_installed_tree(tmp: Path) -> None:
    """`ACT-036`, narrowing `F6` without pretending to close it.

    Before `DR-45`, both values in the digest comparison were written by the same installer run:
    agreement established that nothing had been edited afterwards, and nothing else. `F6` names the
    limit exactly - *"an adopter cannot recompute the anchor from their own repository, only compare
    against what the installer wrote for them."*

    The manifest now ships, so the digest is derived from real bytes. **This does not close `F6`**:
    the manifest is still a file inside the repository being checked, and a party with write access
    edits it and the record together. What it buys is that the anchor is recomputable at all, which
    is the prerequisite for anyone outside comparing it against the published manifest.
    """
    repo = make_git_repo(tmp, "recompute")
    result = install(repo)
    check("installer succeeds", result.returncode == 0, result.stderr[-200:])

    manifest = repo / ".standards" / "MANIFEST.sha256"
    check("the manifest is installed", manifest.is_file(), "not in the payload")

    record = json.loads((repo / ".standards" / "INSTALL.json").read_text(encoding="utf-8"))
    recomputed = _checker.sha256_text(_checker.normalise(manifest.read_text(encoding="utf-8")))
    check(
        "and the recorded framework digest is what that manifest actually hashes to",
        recomputed == record.get("framework_digest"),
        f"recomputed {recomputed[:16]}, recorded {str(record.get('framework_digest'))[:16]}",
    )

    # The negative control, and the reason this is a check rather than an observation: a manifest
    # edited after installation must be reported, not passed over.
    manifest.write_text(manifest.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    tampered = _checker.sha256_text(_checker.normalise(manifest.read_text(encoding="utf-8")))
    check(
        "a manifest modified after installation no longer hashes to the recorded digest",
        tampered != record.get("framework_digest"),
        "editing the manifest did not change what it hashes to",
    )


def test_every_agent_receives_the_skills(tmp: Path) -> None:
    """`F58`. `F29` again, in the half `DR-30` did not finish.

    `F29` recorded 501 lines of agent instruction sitting where no agent read them. `DR-30`'s remedy
    was one body with several emitters, and it was applied to the six INSTRUCTION documents:
    `.github/instructions/` for Copilot, `.agents/rules/` (originally `.claude/rules/`, `DR-90`)
    for coding agents. **The seven SKILL documents were never emitted that way** — they install only
    to `.github/skills/`, and provider-agnostic agents load `.agents/skills/`.

    That matters because `AGENTS.md`, installed into every adopting repository, says: *".github/skills/
    defines the workflow for each kind of task. Use the matching skill. Its required inputs, gates and
    mandatory stops are not optional."* An adopter using another agent was told those gates were
    binding and handed them in a directory their agent does not load.

    The skills already carry `name` and `description` front matter, which is exactly what the
    `.agents/skills/` format needs, so this is a second destination and not a transformation.
    """
    payload = _installer.build_payload(PAYLOAD)
    copilot = {k for k in payload if k.startswith(".github/skills/")}
    agents_skills = {k for k in payload if k.startswith(".agents/skills/")}

    check(
        "the skills are emitted for Copilot",
        len(copilot) == 7,
        f"{len(copilot)} under .github/skills/",
    )
    check(
        "and for provider-agnostic coding agents, which load a different path",
        len(agents_skills) == len(copilot),
        f"{len(agents_skills)} under .agents/skills/ against {len(copilot)} under .github/skills/",
    )
    check(
        "the same seven skills, by name, in both",
        {k.split("/")[2] for k in copilot} == {k.split("/")[2] for k in agents_skills},
        f"copilot={sorted(k.split('/')[2] for k in copilot)} agents={sorted(k.split('/')[2] for k in agents_skills)}",
    )

    # Installed for real, because a payload map is not a file on disk - the distinction `F39`
    # turned on when a plan and the screen built from it disagreed.
    repo = make_git_repo(tmp, "skills")
    result = install(repo)
    check("installer succeeds", result.returncode == 0, result.stderr[-200:])
    on_disk = sorted(p.parent.name for p in (repo / ".agents" / "skills").glob("*/SKILL.md"))
    check(
        "and an adopter really has them where their agent looks",
        len(on_disk) == 7,
        f"on disk: {on_disk}",
    )


def test_exit_codes_and_formats(tmp: Path) -> None:
    """`DR-49` (1), (2), (5) and code items 13, 14, 17. Exit codes: 0 pass or graced, 1 findings
    that fail, 2 not installed, 3 usage or no terminal, 4 internal error. `--format json|sarif`.
    A missing directory, a file and an uninstalled repository each get their own message."""
    import json as _json

    checker = str(PAYLOAD / "check_conformance.py")
    missing = tmp / "no-such-directory"
    result = run([checker, "--repo", str(missing)])
    check("a missing directory exits 3 and says so", result.returncode == 3 and "does not exist" in result.stderr, result.stderr[-200:])
    a_file = tmp / "a-file.txt"
    a_file.write_text("x\n", encoding="utf-8")
    result = run([checker, "--repo", str(a_file)])
    check("a file exits 3 and says it is a file", result.returncode == 3 and "is a file" in result.stderr, result.stderr[-200:])
    result = run([checker, "--repo", str(tmp), "--format", "nonsense"])
    check("an unknown format is a usage error, exit 3", result.returncode == 3, result.stderr[-200:])

    repo = make_git_repo(tmp, "formats")
    assert install(repo).returncode == 0
    (repo / "governance" / "application-profile.yaml").write_text(
        without_local_hook(read_example("application-profile.essential.example.yaml")), encoding="utf-8"
    )
    seed_gate_artefacts(repo, read_example("application-profile.essential.example.yaml"))
    text = verify(repo)
    check("a passing repository exits 0", text.returncode == 0, text.stdout[-300:])

    result = verify(repo, "--format", "json")
    try:
        data = _json.loads(result.stdout)
    except ValueError:
        data = None
    check("--format json is parseable JSON", isinstance(data, dict), result.stdout[:200])
    check(
        "and carries the result, the exit code and the findings list",
        isinstance(data, dict) and data.get("result") == "PASS" and data.get("exit_code") == 0
        and isinstance(data.get("findings"), list) and "advisory" in data,
        str(data)[:300] if data else "",
    )

    # A failing one, for the findings.
    (repo / "governance" / "application-profile.yaml").write_text(
        (repo / "governance" / "application-profile.yaml").read_text(encoding="utf-8").replace(
            "review_by:", "review_by_gone:", 1
        ),
        encoding="utf-8",
    )
    result = verify(repo, "--no-grace", "--format", "json")
    data = _json.loads(result.stdout)
    codes = [f["code"] for f in data["findings"]]
    check(
        "a failing repository exits 1 and its JSON names the codes",
        result.returncode == 1 and data["result"] == "FAIL" and data["exit_code"] == 1 and codes,
        f"rc={result.returncode} codes={codes[:4]}",
    )
    check(
        "each JSON finding carries code, title, detail, remedy and graceable",
        all({"code", "title", "detail", "remedy", "graceable"} <= set(f) for f in data["findings"]),
    )
    result = verify(repo, "--no-grace", "--format", "sarif")
    try:
        sarif = _json.loads(result.stdout)
    except ValueError:
        sarif = None
    ok = isinstance(sarif, dict) and sarif.get("version") == "2.1.0" and sarif.get("runs")
    rules = sarif["runs"][0]["tool"]["driver"].get("rules", []) if ok else []
    results = sarif["runs"][0].get("results", []) if ok else []
    rule_ids = {r["id"] for r in rules}
    check("--format sarif is SARIF 2.1.0 with a rules list", bool(ok) and bool(rules), result.stdout[:200])
    check(
        "every SARIF result names a listed rule and carries partialFingerprints and a message",
        bool(results) and all(
            r.get("ruleId") in rule_ids and r.get("partialFingerprints") and r.get("message", {}).get("text")
            and r.get("level") in ("error", "warning", "note")
            for r in results
        ),
        str(results[:1])[:300],
    )
    check("the SARIF invocation records the exit code", sarif["runs"][0]["invocations"][0]["exitCode"] == 1 if ok else False)

    # Graced findings: WARN, exit 0, a printed summary.
    result = verify(repo)
    check(
        "graced findings exit 0 with a WARN summary",
        result.returncode == 0 and "WARN" in result.stdout,
        result.stdout[-300:],
    )
    result = verify(repo, "--format", "json")
    data = _json.loads(result.stdout)
    check("and the JSON says WARN with exit_code 0", data["result"] == "WARN" and data["exit_code"] == 0)

    # The console script: --version and --help at the top level, usage errors exit 3.
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    cli = [sys.executable, "-m", "surfaceplate.cli"]
    version = subprocess.run([*cli, "--version"], capture_output=True, text=True, env=env, cwd=str(ROOT))
    expected = (PAYLOAD / "VERSION").read_text(encoding="utf-8").strip()
    check("surfaceplate --version prints the version and exits 0", version.returncode == 0 and expected in version.stdout, version.stdout + version.stderr)
    helped = subprocess.run([*cli, "--help"], capture_output=True, text=True, env=env, cwd=str(ROOT))
    check("surfaceplate --help exits 0 and names the commands", helped.returncode == 0 and "doctor" in helped.stdout and "adopt" in helped.stdout, helped.stdout[:200])
    nothing = subprocess.run(cli, capture_output=True, text=True, env=env, cwd=str(ROOT))
    check("surfaceplate with no command is a usage error, exit 3", nothing.returncode == 3, str(nothing.returncode))
    unknown = subprocess.run([*cli, "frobnicate"], capture_output=True, text=True, env=env, cwd=str(ROOT))
    check("an unknown command is a usage error, exit 3", unknown.returncode == 3, str(unknown.returncode))
    piped = subprocess.run([*cli, "adopt", "--target", str(repo)], capture_output=True, text=True, env=env, cwd=str(ROOT), stdin=subprocess.DEVNULL)
    check("adopt without a terminal exits 3 and names --propose", piped.returncode == 3 and "--propose" in piped.stderr, f"rc={piped.returncode} {piped.stderr[-200:]}")


def test_the_closing_report_states_the_checkers_verdict_as_given(tmp: Path) -> None:
    """`F85` / `DR-51` (6). `adopt` printed "The checker passes against what you just wrote"
    under a WARN with two findings, because exit code 0 covers both a pass and a graced WARN.
    The sentence is now read from the report: a pass, or the count of graced findings and the
    date the grace ends."""
    import cli  # flat, like every payload module this suite imports (PAYLOAD is on sys.path)

    check_conformance = _checker
    repo = make_repo(tmp, "verdict-repo")
    install(repo, "--no-hooks")
    report = check_conformance.evaluate(repo, _dt.date.today(), False, False)
    check("precondition: a fresh install is a graced WARN with findings", report.verdict == "WARN" and report.graceable, report.verdict)
    sentence = cli.verdict_sentence(report)
    check("a graced WARN is reported as findings under grace, with the date",
          "passes" not in sentence and str(len(report.graceable)) in sentence and "grace" in sentence and str(report.record.get("grace_expires", "")) in sentence, sentence)
    passing = check_conformance.Report(repo)
    check("a clean pass is reported as a pass with nothing outstanding", "passes" in cli.verdict_sentence(passing) and "nothing outstanding" in cli.verdict_sentence(passing), cli.verdict_sentence(passing))
    failing = check_conformance.Report(repo)
    failing.verdict, failing.exit_code, failing.explanation = "FAIL", 1, "adoption is incomplete and the grace window has ended."
    check("a failure is reported as the checker's own explanation", "does not pass" in cli.verdict_sentence(failing) and "grace window has ended" in cli.verdict_sentence(failing), cli.verdict_sentence(failing))


def test_doctor_reports_a_tool_that_differs_from_the_install(tmp: Path) -> None:
    """`F78` / `DR-51` (1): `doctor` compared the vendored copy with its own record and passed
    on exactly the state that stopped the maintainer's run. It now compares the tool with the
    install as well, and names the upgrade command."""
    import about  # flat, like every payload module this suite imports
    import doctor

    repo = make_repo(tmp, "doctor-mismatch")
    install(repo, "--no-hooks")
    line = doctor.check_tool_matches_install(repo)
    check("doctor: a fresh install matches the tool", line.status == doctor.OK, line.render())
    record_path = repo / ".standards" / "INSTALL.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["framework_digest"] = "1" * 64
    record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    line = doctor.check_tool_matches_install(repo)
    check("doctor: a differing install is a FAIL line", line.status == doctor.FAIL, line.render())
    check("that names both digests and the upgrade command",
          "111111111111" in line.detail and about.anchor()[:12] in line.detail and "surfaceplate install" in line.detail, line.detail)
    lines = doctor.diagnose(repo, online=False)
    check("and the line is part of diagnose()", any(l.name == "tool vs installed" for l in lines))


def test_doctor_reports_the_facts_that_stopped_the_stranger_install(tmp: Path) -> None:
    """`DR-49` (4). `surfaceplate doctor`, offline by default: Python and pip, `core.hooksPath` at
    every scope, whether a terminal is attached, whether the virtualenv is on PATH, the vendored
    copy's digest against the install record. Non-zero when anything is wrong. Anything needing
    a token is behind `--online` and is skipped, saying so, without one."""
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("GITHUB_TOKEN", None)
    cli = [sys.executable, "-m", "surfaceplate.cli", "doctor"]

    repo = make_git_repo(tmp, "doctor")
    assert install(repo).returncode == 0
    result = subprocess.run([*cli, "--repo", str(repo)], capture_output=True, text=True, env=env, cwd=str(ROOT))
    out = result.stdout
    facts = ["python", "pip", "core.hooksPath", "terminal", "PATH", "digest"]
    check(
        "doctor reports Python and pip, the hooks path at every scope, the terminal, the PATH and the digest",
        all(f.lower() in out.lower() for f in facts),
        out[-600:],
    )
    check(
        "and names every scope of core.hooksPath",
        all(scope in out for scope in ("local", "global", "system", "worktree")),
        out[-600:],
    )
    check("doctor is offline by default and says the online check was skipped", "--online" in out and "skipped" in out.lower(), out[-300:])
    check("a healthy repository gives exit 0 or a warning-only exit", result.returncode in (0, 1), f"rc={result.returncode}\n{out[-400:]}")

    # A problem: the vendored digest no longer matches the install record.
    record = read_record(repo)
    record["framework_digest"] = "0" * 64
    write_record(repo, record)
    result = subprocess.run([*cli, "--repo", str(repo)], capture_output=True, text=True, env=env, cwd=str(ROOT))
    check(
        "a mismatched digest is a failing line and a non-zero exit",
        result.returncode != 0 and "fail" in result.stdout.lower() and "digest" in result.stdout.lower(),
        f"rc={result.returncode}\n{result.stdout[-400:]}",
    )
    result = subprocess.run([*cli, "--repo", str(repo), "--online"], capture_output=True, text=True, env=env, cwd=str(ROOT))
    check(
        "--online without a token says so rather than sending a request",
        "GITHUB_TOKEN" in result.stdout and "token" in result.stdout.lower(),
        result.stdout[-300:],
    )


def test_the_problem_report_is_assembled_locally_and_discloses_what_it_collected(tmp: Path) -> None:
    """`doctor --report`: everything shown is collected locally, redacted once, and never sent.
    `_collect_report` is called directly so the assertions are against the actual text rather
    than a subprocess's stdout, except where the CLI-level behaviour (`--report-file`, the
    `--online` refusal, the exit code) can only be observed that way."""
    import about  # flat, like every payload module this suite imports
    import doctor

    repo = make_repo(tmp, "report-redaction")
    install(repo, "--no-hooks")
    record = read_record(repo)

    text, lines = doctor._collect_report(repo)
    check("the report never names the repository's real path", str(repo.resolve()) not in text, text[:300])
    check("the report never names the real home directory", str(Path.home()) not in text, text[:300])
    check("the report redacts to <repo>", "<repo>" in text, text[:300])
    check("the report names the tool version and anchor", about.version() in text and about.anchor() in text)
    check("the report names the installed standard_version and framework_digest",
          record["standard_version"] in text and record["framework_digest"] in text)
    check("the report names the issues URL", about.ISSUES in text, text[-200:])
    check("the report states nothing is sent", "no network requests" in text, text[:300])
    check("the report discloses what it never collects", "governance/application-profile.yaml" in text, text[-400:])

    # No network: the collector must not even attempt one, not merely "happen not to" on a
    # healthy run - so the socket layer itself is booby-trapped for the duration of the call.
    import socket

    original_socket = socket.socket

    def _refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("doctor --report must never open a socket")

    socket.socket = _refuse  # type: ignore[assignment]
    try:
        text_offline, _ = doctor._collect_report(repo)
    finally:
        socket.socket = original_socket
    check("the report completes with the socket layer booby-trapped", bool(text_offline))

    # A repository with nothing installed: degrades, does not raise.
    bare = tmp / "report-bare"
    bare.mkdir()
    (bare / ".git").mkdir()
    text_bare, _ = doctor._collect_report(bare)
    check("an uninstalled repository still produces a report rather than raising", "not installed" in text_bare.lower(), text_bare[:400])

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("GITHUB_TOKEN", None)
    cli = [sys.executable, "-m", "surfaceplate.cli", "doctor"]

    out_file = tmp / "report-output.md"
    result = subprocess.run(
        [*cli, "--repo", str(repo), "--report", "--report-file", str(out_file)],
        capture_output=True, text=True, env=env, cwd=str(ROOT),
    )
    check("--report-file writes exactly what stdout printed",
          out_file.is_file() and out_file.read_text(encoding="utf-8") == result.stdout, result.stdout[-200:])

    result = subprocess.run(
        [*cli, "--repo", str(repo), "--report", "--online"],
        capture_output=True, text=True, env=env, cwd=str(ROOT),
    )
    check("--report refuses --online rather than silently ignoring it",
          result.returncode == 3 and "not available" in result.stderr.lower(), result.stderr)

    result = subprocess.run(
        [*cli, "--repo", str(repo), "--report-file", str(tmp / "unused.md")],
        capture_output=True, text=True, env=env, cwd=str(ROOT),
    )
    check("--report-file without --report is refused, not silently ignored",
          result.returncode == 3 and "--report" in result.stderr, result.stderr)


def test_a_declared_hook_chain_is_verified_by_effect(tmp: Path) -> None:
    """`DR-66`. A repository that keeps its own hook system may declare a delegation, and the
    check establishes BY EFFECT that the hook Git will actually run reaches this standard's gate.

    Why by effect rather than by reading. A correct delegating hook is a DIFFERENT file from the
    gate by construction, so the digest test `F28` introduced fails every honest chain. The
    obvious cheaper answer - confirm the active hook's text names the gate - is `F28` repeating
    one layer out: "some hook exists" would become "some hook mentions the gate". The second
    scenario below is that exact hook, and it is the reason the probe exists rather than a
    grep.

    Every scenario runs against a real repository with `core.hooksPath` genuinely set, because
    the condition being tested is what Git resolves, and a fixture that stubbed the resolution
    would be testing the stub.
    """
    profile_source = read_example("application-profile.full.example.yaml")

    def chained_repo(name: str, hook_body: str, chain: str | None) -> Path:
        repo = make_git_repo(tmp, name)
        # Install FIRST, while nothing is configured, then point Git elsewhere - the order an
        # adopter with existing hooks reverses, and which `--chain` exists to serve.
        result = install(repo)
        check(f"{name}: installed", result.returncode == 0, result.stderr[-300:])
        hooks = repo / ".other-hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text(hook_body, encoding="utf-8")
        hook.chmod(0o755)
        subprocess.run(
            ["git", "-C", str(repo), "config", "core.hooksPath", ".other-hooks"], check=True
        )
        text = profile_source
        if chain is not None:
            text = text.replace("\n  deferrals:", f"\n{chain}\n  deferrals:")
        (repo / "governance" / "application-profile.yaml").write_text(text, encoding="utf-8")
        seed_gate_artefacts(repo, profile_source)
        return repo

    DELEGATES = (
        "#!/bin/sh\n"
        'exec "$(git rev-parse --show-toplevel)/.githooks/pre-commit" "$@"\n'
    )
    DECLARED = (
        "  hook_chain:\n"
        "    delegates_to: .githooks/pre-commit\n"
        "    rationale: this repository keeps its own hook system\n"
    )

    repo = chained_repo("chain-reaches", DELEGATES, DECLARED)
    result = verify(repo)
    check(
        "a declared chain that reaches the gate satisfies local_hook",
        "SP038" not in result.stdout,
        result.stdout[-600:],
    )

    # THE scenario that separates verification by effect from verification by reading. This hook
    # names the gate, in the gate's own words, and never runs it. A textual check passes it.
    MENTIONS_ONLY = (
        "#!/bin/sh\n"
        "# This repository used to call .githooks/pre-commit here.\n"
        "exit 0\n"
    )
    repo = chained_repo("chain-mentions-only", MENTIONS_ONLY, DECLARED)
    result = verify(repo)
    check(
        "a chain that only NAMES the gate does not satisfy local_hook",
        "SP038" in result.stdout,
        result.stdout[-600:],
    )
    check(
        "and says the delegation ran without reaching the gate",
        "did not reach this standard's gate" in result.stdout,
        result.stdout[-600:],
    )

    # A hook that runs a real conformance-shaped check that is not this standard's.
    OTHER_GATE = (
        "#!/bin/sh\n"
        'echo "some other project gate"\n'
        "exit 0\n"
    )
    repo = chained_repo("chain-other-gate", OTHER_GATE, DECLARED)
    check(
        "a chain reaching a different pre-commit does not satisfy local_hook",
        "SP038" in verify(repo).stdout,
    )

    repo = chained_repo("chain-undeclared", DELEGATES, None)
    check(
        "a chain that works but is not declared still fails - declaring is the claim",
        "SP038" in verify(repo).stdout,
    )

    WRONG_TARGET = (
        "  hook_chain:\n"
        "    delegates_to: .husky/pre-commit\n"
        "    rationale: this repository keeps its own hook system\n"
    )
    repo = chained_repo("chain-wrong-target", DELEGATES, WRONG_TARGET)
    result = verify(repo)
    check(
        "a delegation declared to something other than the shipped gate fails",
        "SP038" in result.stdout and ".husky/pre-commit" in result.stdout,
        result.stdout[-600:],
    )

    # The gate reached must also be unmodified: reaching an edited gate establishes nothing,
    # and this is the half a probe alone would miss.
    repo = chained_repo("chain-edited-gate", DELEGATES, DECLARED)
    gate = repo / ".githooks" / "pre-commit"
    gate.write_text(gate.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    result = verify(repo)
    check(
        "a chain reaching an EDITED gate does not satisfy local_hook",
        "SP038" in result.stdout,
        result.stdout[-600:],
    )

    # And the installer's half of DR-1: refusal stays the default, opt-in is explicit.
    foreign = make_git_repo(tmp, "foreign-hooks-path")
    subprocess.run(
        ["git", "-C", str(foreign), "config", "core.hooksPath", ".husky/_"], check=True
    )
    result = install(foreign)
    check(
        "an undeclared foreign hooks path still refuses by default",
        result.returncode == 4 and not (foreign / ".standards").exists(),
        result.stdout[-300:],
    )
    result = install(foreign, "--chain")
    check(
        "--chain installs into the same repository without refusing",
        result.returncode == 0,
        result.stdout[-400:],
    )
    check(
        "and leaves core.hooksPath exactly as it was",
        subprocess.run(
            ["git", "-C", str(foreign), "config", "--get", "core.hooksPath"],
            capture_output=True, text=True, check=False,
        ).stdout.strip() == ".husky/_",
    )
    check("and records the chain rather than leaving it silent", read_record(foreign).get("hooks") == "chained")
    result = install(make_git_repo(tmp, "chain-and-no-hooks"), "--chain", "--no-hooks")
    check(
        "--chain and --no-hooks are refused together",
        result.returncode == 2 and "opposite answers" in result.stderr,
        result.stderr[-300:],
    )


def test_an_agent_channel_can_be_declined_and_the_declining_is_never_silent(tmp: Path) -> None:
    """`DR-67` (`F122`). A repository using one agent need not carry the other's files.

    The finding asked for the COPILOT channel to become opt-in. It is deliberately not built that
    way: making one vendor's channel opt-in while the other stays default is the same neutrality
    breach one layer along, and `DR-30` exists to stop this framework privileging the agent its
    author happens to use. Both channels are selectable, both default on, and the symmetry is
    asserted below rather than assumed - each case is run in both directions.

    The half that is easy to miss, and the reason `F122`'s first recording was wrong: TWO
    mechanisms write into an adopting repository. The payload writes `.github/instructions/` and
    `.github/skills/`; the conformance-block upsert CREATES `.github/copilot-instructions.md`
    outside the payload entirely. Filtering the payload alone would have left the one Copilot
    artefact an adopter most notices, so that file is asserted absent here specifically.
    """
    channels = {
        "agents": (".agents/rules", ".agents/skills"),
        "copilot": (".github/instructions", ".github/skills", ".github/copilot-instructions.md"),
    }
    # Both baselines are DERIVED, and the first draft of this test got the arithmetic wrong by
    # not doing so: it compared a `--no-hooks` install against the full payload count and was out
    # by the two `.githooks/` files. The number was wrong, not the installer. So the baseline is
    # a real `--no-hooks` install of everything, and the per-channel size is counted off the
    # payload rather than written down - either literal would have to be re-derived by hand every
    # time the set changes, which is the defect `check_vendored_current.py` avoids the same way.
    baseline = make_git_repo(tmp, "agents-default")
    install(baseline, "--no-hooks")
    baseline_files = len(read_record(baseline)["files"])
    payload = _installer.build_payload(PAYLOAD)
    per_channel = {
        name: sum(1 for rel in payload if rel.startswith(prefixes))
        for name, prefixes in _installer.AGENT_CHANNELS.items()
    }
    check(
        "each agent channel is the same size, so declining either costs the same",
        len(set(per_channel.values())) == 1,
        str(per_channel),
    )

    for chosen, other in (("agents", "copilot"), ("copilot", "agents")):
        repo = make_git_repo(tmp, f"agents-{chosen}")
        result = install(repo, "--agents", chosen, "--no-hooks")
        check(f"--agents {chosen}: installs", result.returncode == 0, result.stderr[-300:])
        check(
            f"--agents {chosen}: none of {other}'s artefacts are written",
            not any((repo / rel).exists() for rel in channels[other]),
            ", ".join(rel for rel in channels[other] if (repo / rel).exists()),
        )
        check(
            f"--agents {chosen}: its own artefacts ARE written",
            all((repo / rel).exists() for rel in channels[chosen]),
            ", ".join(rel for rel in channels[chosen] if not (repo / rel).exists()),
        )
        check(
            f"--agents {chosen}: AGENTS.md is written either way - it is agent-neutral",
            (repo / "AGENTS.md").is_file(),
        )
        check(
            f"--agents {chosen}: the choice is recorded, not silent",
            read_record(repo).get("agents") == [chosen],
            str(read_record(repo).get("agents")),
        )
        check(
            f"--agents {chosen}: exactly {other}'s payload paths are the ones missing",
            len(read_record(repo)["files"]) == baseline_files - per_channel[other],
            f"{len(read_record(repo)['files'])} installed, {baseline_files} at the same "
            f"options with every channel, {other} contributes {per_channel[other]}",
        )
        out = verify(repo).stdout
        check(
            f"--agents {chosen}: the check reports the declined channel on every run",
            f"agent channels declined at install: {other}" in out,
            out[-500:],
        )
        check(
            f"--agents {chosen}: and does not demand the file it was told not to write",
            "SP006" not in out and "SP007" not in out,
            out[-500:],
        )
        # `F171`. The PROSE, not only the payload. `DR-67` narrowed what is written and left the
        # block naming both vendors regardless, so a copilot-only adopter was told four times not
        # to edit `.claude/rules/` and `.claude/skills/` - in the one file they read first, and
        # about directories they do not have. Asserted on `AGENTS.md` because that is the neutral
        # file every adopter gets, whichever channel they chose.
        block = (repo / "AGENTS.md").read_text(encoding="utf-8")
        strays = [p for p in channels[other] if p in block]
        check(
            f"--agents {chosen}: the conformance block names no path from the declined channel",
            not strays,
            f"AGENTS.md still points at {strays}",
        )
        mine = [p for p in channels[chosen] if p.rsplit("/", 1)[0] in block]
        check(
            f"--agents {chosen}: and does name this channel's own",
            bool(mine),
            f"AGENTS.md mentions none of {channels[chosen]}",
        )
        check(
            f"--agents {chosen}: and claims no count the install does not have",
            "two paths" not in block,
            "the block still says 'two paths' at one channel",
        )

    # The positive control. Without this, every assertion above would still pass against an
    # installer that had simply stopped writing agent files at all.
    check(
        "a default install still writes both channels",
        all((baseline / rel).exists() for pair in channels.values() for rel in pair),
    )
    check(
        "and records no narrowing, so an existing adopter's record is unchanged",
        "agents" not in read_record(baseline),
    )
    explicit = make_git_repo(tmp, "agents-explicit-both")
    install(explicit, "--agents", "agents,copilot", "--no-hooks")
    check(
        "naming every channel explicitly is the same as naming none",
        "agents" not in read_record(explicit),
    )

    result = install(make_git_repo(tmp, "agents-unknown"), "--agents", "cursor", "--no-hooks")
    check(
        "an unknown channel is refused rather than silently ignored",
        result.returncode == 2 and "unknown agent channel" in result.stderr,
        result.stderr[-300:],
    )
    result = install(make_git_repo(tmp, "agents-empty"), "--agents", ",", "--no-hooks")
    check(
        "an empty channel list is refused",
        result.returncode == 2 and "at least one channel" in result.stderr,
        result.stderr[-300:],
    )


def test_act_118_migrates_legacy_claude_install_to_agents(tmp: Path) -> None:
    """`ACT-118` / `DR-90`: migrating from `claude` (`.claude/`) to `agents` (`.agents/`)."""
    repo = make_git_repo(tmp, "act-118-migrate")
    first = install(repo, "--no-hooks")
    check("initial install for legacy migration fixture succeeds", first.returncode == 0, first.stderr[-200:])

    # Simulate pre-DR-90 files recorded in INSTALL.json plus adopter-owned `.claude/NOTES.md`.
    legacy_rule = ".claude/rules/surfaceplate-01-authority.md"
    legacy_skill = ".claude/skills/change/SKILL.md"
    (repo / legacy_rule).parent.mkdir(parents=True, exist_ok=True)
    (repo / legacy_rule).write_text("# legacy rule\n", encoding="utf-8")
    (repo / legacy_skill).parent.mkdir(parents=True, exist_ok=True)
    (repo / legacy_skill).write_text("# legacy skill\n", encoding="utf-8")
    (repo / ".claude" / "NOTES.md").write_text("adopter notes\n", encoding="utf-8")
    record = read_record(repo)
    record["files"][legacy_rule] = "0" * 64
    record["files"][legacy_skill] = "0" * 64
    write_record(repo, record)

    upgraded = install(repo, "--no-hooks")
    check("upgrading a legacy claude install succeeds", upgraded.returncode == 0, upgraded.stderr[-200:])
    check(
        "upgrade removes Surfaceplate-owned .claude/ files",
        not (repo / legacy_rule).exists() and not (repo / legacy_skill).exists(),
    )
    check(
        "and prunes empty .claude/ subdirectories while keeping adopter-owned files",
        not (repo / ".claude" / "rules").exists()
        and not (repo / ".claude" / "skills").exists()
        and (repo / ".claude" / "NOTES.md").is_file(),
    )
    rules = sorted((repo / ".agents" / "rules").glob("surfaceplate-*.md"))
    skills = sorted((repo / ".agents" / "skills").glob("*/SKILL.md"))
    check(
        "upgrade installs always-on .agents/rules/ (no trigger: model_decision) and .agents/skills/",
        len(rules) == 12
        and len(skills) == 7
        and all("trigger: model_decision" not in p.read_text(encoding="utf-8") for p in rules),
        f"{len(rules)} rules, {len(skills)} skills",
    )
    agents_md = (repo / "AGENTS.md").read_text(encoding="utf-8")
    check(
        "AGENTS.md points to .agents/ paths and never .claude/",
        ".agents/rules/surfaceplate-*.md" in agents_md
        and ".agents/skills/*/SKILL.md" in agents_md
        and ".claude/" not in agents_md,
    )
    check("default upgraded install passes conformance without SP006/SP007",
          verify(repo).returncode == 0 and "SP006" not in verify(repo).stdout and "SP007" not in verify(repo).stdout)

    refused = install(make_git_repo(tmp, "act-118-claude-flag"), "--agents", "claude", "--no-hooks")
    check(
        "--agents claude is refused with the DR-90 migration hint",
        refused.returncode == 2
        and "unknown agent channel" in refused.stderr
        and "'agents'" in refused.stderr,
        refused.stderr[-300:],
    )

    narrowed = make_git_repo(tmp, "act-118-narrowed")
    check("narrowed --agents agents install succeeds", install(narrowed, "--agents", "agents", "--no-hooks").returncode == 0)
    narrowed_out = verify(narrowed).stdout
    check(
        "narrowed --agents agents passes check and reports declined copilot channel",
        "agent channels declined at install: copilot" in narrowed_out
        and "SP006" not in narrowed_out
        and "SP007" not in narrowed_out
        and not (narrowed / ".github" / "copilot-instructions.md").exists(),
        narrowed_out[-400:],
    )
    subprocess.run(["git", "-C", str(narrowed), "add", "-A"], check=True)
    staged_ok = verify(narrowed, "--staged")
    check(
        "staged conformance passes on narrowed --agents agents install",
        staged_ok.returncode == 0 and "SP040" not in staged_ok.stdout,
        staged_ok.stdout[-400:],
    )
    agents_md = narrowed / "AGENTS.md"
    agents_text = agents_md.read_text(encoding="utf-8")
    agents_md.write_text(
        agents_text.replace("## Surfaceplate", "## SurfaceplateX", 1),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(narrowed), "add", "AGENTS.md"], check=True)
    staged_bad = verify(narrowed, "--staged")
    check(
        "staged conformance rejects altered AGENTS.md conformance block",
        staged_bad.returncode == 1
        and "SP040" in staged_bad.stdout
        and "AGENTS.md" in staged_bad.stdout,
        staged_bad.stdout[-400:],
    )
    check(
        "re-running narrowed install restores AGENTS.md before uninstall",
        install(narrowed, "--agents", "agents", "--no-hooks").returncode == 0,
    )
    code, lines = _installer.uninstall(narrowed)
    check(
        "uninstall removes .agents/ files and prunes empty .agents/ directory",
        code == 0 and not (narrowed / ".agents").exists(),
        "\n".join(lines),
    )


def test_currency_is_reported_where_integrity_cannot_be(tmp: Path) -> None:
    """`DR-68` (`F124`). Integrity is checked; currency is not, and cannot be, offline.

    `check_conformance.py` establishes that an install is UNEDITED and has no notion of whether it
    is CURRENT - it runs inside the adopting repository with no network, and `DR-45` says the
    anchor "records the manifest of the tree installed FROM, which is a historical fact, not a
    live invariant". So a repository can sit any number of versions behind while its check passes
    and says nothing.

    The comparison is tested here without a network. The live three-direction run against
    `pypi.org` is recorded in `DR-68`; what a suite can own is the part that must be right when
    the network answers, and `_version_key` is where this would go wrong silently: `0.9.0` sorts
    ABOVE `0.17.0` as text, so a string comparison reports a two-releases-old install as ahead.
    """
    sys.path.insert(0, str(PAYLOAD))
    import doctor  # noqa: E402  - imported here so a missing payload fails this test, not the run
    import rules  # noqa: E402

    # `DR-72` moved the comparison into `rules.py` so `doctor` and `check_conformance` cannot
    # answer it two different ways - `DR-48`'s reason for that module existing at all.
    check(
        "0.9.0 keyed sorts below 0.17.0, which a string comparison gets backwards",
        rules.version_key("0.9.0") < rules.version_key("0.17.0") and not ("0.9.0" < "0.17.0"),
    )
    check(
        "and equal versions key equal",
        rules.version_key("0.16.1") == rules.version_key("0.16.1"),
    )
    check("behind, ahead and current are three different answers, not two",
          (rules.currency_state("0.9.0", "0.17.0"), rules.currency_state("0.17.0", "0.9.0"),
           rules.currency_state("1.0.0", "1.0.0")) == ("behind", "ahead", "current"))
    check(
        "doctor holds no second copy of the comparison it used to own",
        not hasattr(doctor, "_version_key"),
    )

    repo = make_git_repo(tmp, "currency")
    install(repo, "--no-hooks")
    check(
        "offline, currency is SKIPPED rather than reported ok - an unasked question is not a "
        "passing one",
        doctor.check_standard_currency(repo, online=False).status == doctor.SKIP,
    )
    check(
        "and it names the installed version even when it cannot compare it",
        read_record(repo)["standard_version"]
        in doctor.check_standard_currency(repo, online=False).detail,
    )
    bare = make_git_repo(tmp, "currency-uninstalled")
    check(
        "a repository with no standard installed is skipped, not warned about",
        doctor.check_standard_currency(bare, online=False).status == doctor.SKIP,
    )
    check(
        "the installed version is read from the install record, not from .standards/VERSION",
        # SP049 anchors the record; a hand-edited VERSION must not get to answer this.
        doctor._installed_version(repo)[0] == read_record(repo)["standard_version"],
    )

    # WITHOUT `--currency` the checker must stay silent and open no socket. This is the
    # guarantee `DR-72` had to preserve to be acceptable at all: the pre-commit hook and a
    # local `surfaceplate check` run exactly as they did before. Asserted rather than assumed,
    # because "the check says nothing about X" is the kind of claim that quietly stops being
    # true.
    out = verify(repo).stdout
    check(
        "check_conformance.py reports no currency verdict of any kind by default",
        "currency:" not in out and "is the published version" not in out,
        out[-400:],
    )

    # ---- DR-72: on by default in the installed workflow, declinable in the profile ----
    #
    # An unroutable proxy makes any real outbound request fail, loudly and immediately. That is
    # what separates "made no request" from "made one and it failed" BY EFFECT - two states
    # that a test asserting only the absence of a network could not tell apart.
    blocked = {**os.environ, "https_proxy": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}
    checker = [str(repo / ".standards" / "check_conformance.py"), "--repo", str(repo), "--currency"]

    # The baseline is the SAME repository checked without `--currency`. Comparing against it,
    # rather than against a literal "PASS", is the difference between testing the property and
    # testing this fixture: it sits inside its grace window with a template profile, so its
    # verdict is WARN for reasons that have nothing to do with currency. What must hold is that
    # asking the currency question cannot change the answer.
    baseline = run(checker[:-1])
    unreachable = run(checker, env=blocked)
    check(
        "an unreachable index is reported as UNKNOWN, never as current",
        "currency: UNKNOWN" in unreachable.stdout,
        unreachable.stdout[-400:] + unreachable.stderr[-200:],
    )
    check(
        "and it cannot change the verdict - a network the adopter does not control can never "
        "turn their build red",
        unreachable.returncode == baseline.returncode == 0,
        f"with --currency rc={unreachable.returncode}, without rc={baseline.returncode}",
    )

    profile_path = repo / "governance" / "application-profile.yaml"
    profile = profile_path.read_text(encoding="utf-8")
    profile_path.write_text(
        profile.replace(
            "adoption:\n",
            "adoption:\n  currency_check:\n    enabled: false\n"
            "    rationale: this harness has no egress and asserts that none is attempted\n",
            1,
        ),
        encoding="utf-8",
    )
    declined = run(checker, env=blocked)
    check(
        "a repository declaring currency_check.enabled: false is told currency was NOT checked",
        "currency: not checked" in declined.stdout,
        declined.stdout[-400:],
    )
    check(
        "and no request was made - the unreachable-index wording never appears, which it would "
        "have if one had been attempted through the blocked proxy",
        "UNKNOWN" not in declined.stdout and "could not reach" not in declined.stdout,
        declined.stdout[-400:],
    )
    check(
        "the declared rationale is repeated back, so a reader sees WHY the call was declined "
        "rather than only that it was",
        "asserts that none is attempted" in declined.stdout,
        declined.stdout[-400:],
    )
    check(
        "declining does not change the verdict either",
        declined.returncode == baseline.returncode,
        f"declined rc={declined.returncode}, baseline rc={baseline.returncode}",
    )
    profile_path.write_text(profile, encoding="utf-8")

    # The installed workflow is what turns the mechanism on, and it is integrity-checked, so
    # the adopter cannot edit it - which is exactly why the opt-out had to live in the profile.
    installed_workflow = (repo / ".github" / "workflows" / "standards-conformance.yml").read_text(
        encoding="utf-8"
    )
    check(
        "the installed workflow passes --currency, so the check runs without anyone opting in",
        "check_conformance.py --repo . --currency" in installed_workflow,
    )
    check(
        "and it tells the adopter, in the file itself, how to decline it",
        "currency_check:" in installed_workflow and "enabled: false" in installed_workflow,
    )


def test_a_ci_step_that_is_clearly_not_a_test_is_cautioned(tmp: Path) -> None:
    """`F145`. `F144` stopped the wizard PROPOSING a step whose name says nothing about tests. It
    did nothing about the profiles already carrying one - and there was a real adopter with two
    controls credited to `Check out mnemosyne (shared generator lives there)`, passing every run,
    because `SP053` establishes that the named step EXISTS and `DR-25` fixes that boundary on
    purpose.

    TWO LISTS, AND THE ASYMMETRY IS THE POINT. Proposing needs confidence the step IS a test, so a
    narrow positive list is safe: a miss costs a question. Cautioning needs confidence it is NOT,
    so the same list read backwards accuses the innocent - this repository's own contract-test step
    is called "Validate the control contracts", which contains neither "test" nor "spec". A checker
    that told its own author a control was passing while not holding would be the false alarm that
    trains a reader to skim the real one.
    """
    sys.path.insert(0, str(PAYLOAD))
    import rules  # noqa: E402

    for name in ("Check out mnemosyne (shared generator lives there)", "Set up Python",
                 "Upload report", "Install gitleaks"):
        check(f"cautions on {name!r} - it describes fetching, preparing or shipping",
              rules.step_name_is_clearly_not_a_test(name))
    for name in ("Test the installer end to end", "Run the unit tests",
                 "Validate the control contracts", "Run activity/register.md --check"):
        check(f"stays quiet on {name!r} - a test, or too ambiguous to accuse",
              not rules.step_name_is_clearly_not_a_test(name))

    # And by effect, in a real report.
    repo = make_git_repo(tmp, "step-caution")
    install(repo, "--no-hooks")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\non: [push]\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - name: Check out this repo\n        run: true\n", encoding="utf-8")
    profile = repo / "governance" / "application-profile.yaml"
    text = profile.read_text(encoding="utf-8")
    if "contract_tests" in text:
        text = text.replace("implementation_reference: replace-me",
                            "implementation_reference: Check out this repo")
        profile.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "ci"], check=True, capture_output=True)
    out = verify(repo).stdout
    check("the caution never turns a passing repository into a failing one - it is advisory",
          "Advisory" in out or "PASS" in out or "WARN" in out, out[-200:])


def test_a_downgrade_is_reported_as_a_downgrade(tmp: Path) -> None:
    """`F141` (`PW-08`). Installing an older tool over a newer install announced "an UPGRADE" -
    the tool noticed the difference and not its direction. `rules.version_key` orders them, the
    same comparison the currency check uses, so this payload has one answer to "is 0.9.0 newer
    than 0.17.0" and not two.
    """
    repo = make_git_repo(tmp, "downgrade")
    install(repo, "--no-hooks")
    record_path = repo / ".standards" / "INSTALL.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["standard_version"] = "99.0.0"
    record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")

    older = install(repo, "--no-hooks")
    check("installing over a NEWER recorded version says DOWNGRADE, not UPGRADE",
          "DOWNGRADE" in older.stdout and "an UPGRADE" not in older.stdout,
          older.stdout[-400:])
    check("and says what installing anyway would do",
          "NEWER than this tool" in older.stdout, older.stdout[-400:])

    # And the ordinary direction still reads as an upgrade.
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["standard_version"] = "0.0.1"
    record_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    newer = install(repo, "--no-hooks")
    check("and installing over an OLDER one still says UPGRADE",
          "an UPGRADE" in newer.stdout and "DOWNGRADE" not in newer.stdout,
          newer.stdout[-400:])


def test_every_finding_carries_the_topic_it_is_about(tmp: Path) -> None:
    """`DR-69` surface 5, `DR-77`. A report can be read, filtered and routed by subject rather than
    by code number - *"a field nobody can query is not a field"*.

    The topic is looked up from `rules.SP_TOPICS` inside `Finding.__init__`, so none of the
    hundred-odd constructions in the checker changed and none can be built with a topic that
    disagrees with the registry.
    """
    sys.path.insert(0, str(PAYLOAD))
    import rules  # noqa: E402

    repo = make_git_repo(tmp, "finding-topics")
    install(repo, "--no-hooks")
    out = verify(repo, "--format", "json")
    payload = json.loads(out.stdout)
    findings = payload["findings"]
    check("a fresh install reports findings to carry a topic", bool(findings))
    check("every finding names a topic number and its name",
          all(isinstance(f.get("topic"), int) and f.get("topic_name") for f in findings),
          str([f["code"] for f in findings if not f.get("topic")]))
    check("and every one of those is one of the twelve topics",
          all(f["topic"] in rules.TOPIC_NAMES for f in findings))
    check("the name travels with the number, so a consumer needs no lookup table",
          all(f["topic_name"] == rules.TOPIC_NAMES[f["topic"]] for f in findings))

    sarif = json.loads(verify(repo, "--format", "sarif").stdout)
    results = sarif["runs"][0]["results"]
    check("SARIF carries it in the properties bag the spec provides for this",
          results and all(r["properties"]["topic"] in rules.TOPIC_NAMES for r in results),
          str(results[:1]))

    # The registry is authoritative: a finding cannot be built with a topic of its own.
    made = _checker.Finding("SP046", "t", "d", "r", graceable=True)
    check("Finding takes its topic from the registry, not from its caller",
          made.topic == rules.SP_TOPICS["SP046"] == 8, str(made.topic))


def test_the_standard_can_be_removed_and_takes_nothing_of_the_adopters(tmp: Path) -> None:
    """`F138`. There was no way out: no command, no flag, no document. The pathway sweep found that
    by looking for one, and *the absence of an answer is the finding* - a standard a repository
    cannot leave is a harder thing to adopt than one it can.

    The install record is the authority, not the current payload. It names every file the installer
    wrote, so removal takes out exactly what was installed - including files a newer payload no
    longer ships, and excluding anything the adopter added since. Deriving the list from
    `build_payload()` would delete by guess.
    """
    repo = make_git_repo(tmp, "removable")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name": "theirs"}\n', encoding="utf-8")
    (repo / "AGENTS.md").write_text(
        "# Agent instructions\n\nOUR OWN RULES, above the block.\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "theirs"], check=True,
                   capture_output=True)
    install(repo, "--no-hooks")

    record = json.loads((repo / ".standards" / "INSTALL.json").read_text(encoding="utf-8"))
    owned = sorted(record["files"])
    check("the install record names the files it wrote, which is what removal reads", len(owned) > 50)
    for adopter_owned in ("AGENTS.md", ".github/copilot-instructions.md",
                          "governance/application-profile.yaml"):
        check(f"{adopter_owned} is NOT in the record - the installer manages a block in it, or it "
              "is the adopter's outright", adopter_owned not in owned)

    # `_installer` is the module-level, FLAT import at the top of this file. CI runs this suite
    # with the payload directory on `sys.path` and the package NOT installed, so
    # `from surfaceplate import install_standard` fails there and passes locally in an editable
    # venv - which is exactly how this line got pushed.
    code, lines = _installer.uninstall(repo, dry_run=True)
    check("a dry run reports and writes nothing", code == 0 and (repo / ".standards").is_dir())
    check("and says so", any("nothing was written" in ln.lower() for ln in lines), "\n".join(lines))

    code, lines = _installer.uninstall(repo)
    report = "\n".join(lines)
    check("removal succeeds", code == 0, report)
    check("every standard-owned file is gone",
          not [rel for rel in owned if (repo / rel).exists()],
          str([rel for rel in owned if (repo / rel).exists()][:5]))
    check("and .standards/ with it", not (repo / ".standards").exists())

    # The half that matters: nothing of the adopter's went with it.
    check("their source survives", (repo / "src" / "app.py").is_file())
    check("their manifest survives", (repo / "package.json").is_file())
    check("their profile survives, and the report says why it was left",
          (repo / "governance" / "application-profile.yaml").is_file()
          and "LEFT IN PLACE" in report, report)
    agents = (repo / "AGENTS.md").read_text(encoding="utf-8")
    check("AGENTS.md survives with the adopter's own words intact",
          "OUR OWN RULES, above the block." in agents, agents)
    check("and with this standard's block gone",
          _installer.BLOCK_BEGIN not in agents and "operates under **Surfaceplate**" not in agents,
          agents)

    # The loop closes: the checker agrees it is gone, and it can be installed again.
    after = verify(repo)
    check("the checker now reports not-installed, exit 2", after.returncode == 2, after.stdout[-300:])
    code, _ = _installer.uninstall(repo)
    check("removing what is not there is exit 2, not an error", code == 2)
    again = install(repo, "--no-hooks")
    check("and the standard installs again afterwards", again.returncode == 0, again.stderr[-300:])


def test_a_copy_is_not_a_former_name_and_a_missing_git_asserts_nothing(tmp: Path) -> None:
    """`F133`, and the class it belongs to.

    `adopt` scaffolds a gate artefact by copying a file out of `.standards/seeds/`. The copy is
    byte-identical and lands in a LATER commit, so `git log --follow` reports `C100` and `F30`'s
    rename-following accepted the SEED as a former name of the artefact. **The seed is installed
    payload and is never deleted**, so the audit then found the artefact "present" at every commit
    - including ones that deleted it and changed a gated path. A control passing while not holding,
    for every artefact the wizard scaffolds.

    Two rules now, and they are different in kind. Rejecting `C` records corrects git's own
    classification. The second states what a former name IS: **a rename leaves the old path gone;
    a copy leaves both**, so a candidate that still exists today is not a former name of anything.

    The last case here is the class rather than the instance. `F133` and the sweep's `PW-04` are
    the same defect - a negative asserted from an observation that could not have found the thing.
    With `git` off `PATH` nothing may report an absence.
    """
    import os as _os

    repo = make_git_repo(tmp, "copy-not-rename")
    install(repo, "--no-hooks")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "install"], check=True,
                   capture_output=True)
    # Scaffold exactly as `adopt` does: copy the seed, in a later commit.
    seed = repo / ".standards" / "seeds" / "activity-register.md"
    (repo / "activity").mkdir(exist_ok=True)
    (repo / "activity" / "register.md").write_bytes(seed.read_bytes())
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "scaffold from the seed"], check=True,
                   capture_output=True)

    raw = subprocess.run(
        ["git", "-C", str(repo), "log", "--follow", "--name-status", "--format=", "--",
         "activity/register.md"],
        capture_output=True, text=True,
    ).stdout
    check("git really does report the scaffold as a copy of the seed - the premise, not an "
          "assumption", "C100" in raw and "seeds/activity-register.md" in raw, raw[:200])

    paths = _checker.historical_paths(repo, "activity/register.md")
    check("but the seed is NOT accepted as a former name of the artefact",
          ".standards/seeds/activity-register.md" not in paths, str(paths))
    check("and the artefact's own path is still there", paths[0] == "activity/register.md")

    # The other direction: F30's remedy must survive. A genuine rename leaves the old path gone.
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "OLD.md").write_text("# old\n\nrows\nmore rows\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "a document"], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(repo), "mv", "docs/OLD.md", "docs/NEW.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "rename it"], check=True,
                   capture_output=True)
    renamed = _checker.historical_paths(repo, "docs/NEW.md")
    check("a genuine rename is still followed, so F30's remedy survives",
          "docs/OLD.md" in renamed, str(renamed))

    # ---- the class: with git unavailable, nothing may assert an absence ----
    stripped = dict(_os.environ, PATH="/nonexistent")
    out = run([str(repo / ".standards" / "check_conformance.py"), "--repo", str(repo)], env=stripped)
    combined = out.stdout + out.stderr
    check(
        "with git off PATH the checker does not report a clean bill it could not have earned",
        "PASS - all conformance checks satisfied." not in combined,
        combined[-400:],
    )
    doc = run([str(PAYLOAD / "doctor.py"), "--repo", str(repo)], env=stripped) if (PAYLOAD / "doctor.py").exists() else None
    if doc is not None:
        check(
            "and doctor does not report core.hooksPath as `unset` when it could not ask (PW-04)",
            "unset" not in doc.stdout or "could not" in doc.stdout.lower(),
            doc.stdout[-400:],
        )


def test_a_declared_canon_artefact_is_checked_for_existence_and_tracking(tmp: Path) -> None:
    """`WI-2` / `DR-71`. What an adopter declares governs their repository, verified not trusted.

    Three directions, because two would not be evidence. A check that fired on a missing file but
    also on a present one would be indistinguishable from a check that fires on everything, and
    the tracked/untracked distinction is the half most likely to be dropped as an implementation
    detail - an untracked file is one a reviewer never sees in a diff and a fresh clone does not
    have, so a governing document that is untracked governs nothing in any shared sense.
    """
    repo = make_git_repo(tmp, "canon")
    install(repo, "--no-hooks")
    profile = repo / "governance" / "application-profile.yaml"
    profile.write_text(
        profile.read_text(encoding="utf-8")
        + "\nadopter_canon:\n  - artefact: docs/house-policy.md\n"
          "    rationale: our own engineering policy predates this standard\n",
        encoding="utf-8",
    )

    check("a declared artefact that does not exist raises SP060", "SP060" in verify(repo).stdout)

    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "house-policy.md").write_text("# House policy\n", encoding="utf-8")
    check(
        "and one that exists but is UNTRACKED still raises it",
        "SP060" in verify(repo).stdout,
        "an untracked governing document is not one anyone else can read",
    )

    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "policy"], check=True)
    out = verify(repo).stdout
    check("a tracked artefact raises nothing", "SP060" not in out, out[-400:])
    check(
        "and is reported as an advisory on every run, with its ceiling stated",
        "adopter_canon: docs/house-policy.md is declared to govern" in out
        and "not that it says anything about precedence" in out,
        out[-500:],
    )

    # The positive control. Without it, every assertion above would pass against a checker that
    # had simply stopped reading `adopter_canon` at all.
    bare = make_git_repo(tmp, "canon-undeclared")
    install(bare, "--no-hooks")
    check(
        "a profile declaring no canon says nothing about it",
        "adopter_canon" not in verify(bare).stdout,
    )


def test_a_repeated_key_is_refused_wherever_an_adopter_can_correct_it(tmp: Path) -> None:
    """`DR-89` / `F179`. PyYAML keeps the LAST of two equal keys and says nothing, so this
    repository's own profile carried two `adoption.hook_chain` blocks for five days with the
    stale one winning, and every check passed. `SP061` replaces each site's generic unreadable-file
    code when a repeated key is the cause, and is never graced: the document being evaluated is not
    the one its author wrote.

    Each case has its negative, because a loader that refused every file would pass every
    positive here. The merge-key case is the one a naive implementation gets wrong: an explicit
    key overriding a `<<:` default is YAML's intended use of merge, not a duplicate.
    """
    duplicated = "\nowner: someone-else\n"

    # The working profile, by effect: blocking even inside the adoption grace window.
    repo = make_git_repo(tmp, "dup-profile")
    install(repo, "--no-hooks")
    profile = repo / "governance" / "application-profile.yaml"
    clean = profile.read_text(encoding="utf-8")
    before = verify(repo)
    check("a fresh install's profile raises no SP061", "SP061" not in before.stdout,
          before.stdout[-300:])
    profile.write_text(clean + duplicated, encoding="utf-8")
    result = verify(repo)
    check("a profile repeating a key raises SP061", "SP061" in result.stdout, result.stdout[-400:])
    check("in place of SP011, not beside it", "SP011" not in result.stdout, result.stdout[-400:])
    check("naming the key and both lines",
          "'owner' appears twice" in result.stdout and "only the value at line" in result.stdout,
          result.stdout[-400:])
    check("and it fails the run although the grace window is open",
          result.returncode != 0 and "WARN" not in result.stdout, result.stdout[-300:])

    # The staged profile - the path the pre-commit hook takes - with the working copy clean.
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    profile.write_text(clean, encoding="utf-8")
    staged = verify(repo, "--staged")
    check("a staged profile repeating a key raises SP061, not SP041",
          "SP061" in staged.stdout and "SP041" not in staged.stdout, staged.stdout[-400:])
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    check("and a clean staged profile raises neither",
          "SP061" not in verify(repo, "--staged").stdout)

    sys.path.insert(0, str(PAYLOAD))
    import check_conformance as cc  # noqa: E402

    # The loader itself: a merge override is not a duplicate; a nested repeat is.
    merged = cc.parse_yaml("base: &b {a: 1, b: 2}\nderived:\n  <<: *b\n  a: 3\n")
    check("an explicit key overriding a merge default is accepted",
          merged["derived"] == {"a": 3, "b": 2}, repr(merged))
    try:
        cc.parse_yaml("outer:\n  inner: 1\n  inner: 2\n")
        nested = None
    except cc.DuplicateKeyError as exc:
        nested = str(exc)
    check("a key repeated in a nested mapping is refused, with both lines",
          nested is not None and "line 2" in nested and "line 3" in nested, repr(nested))

    # A gate exception, read through the same loader.
    exceptions = repo / "governance" / "exceptions"
    exceptions.mkdir(parents=True, exist_ok=True)
    (exceptions / "GX-dup.yaml").write_text("gate_id: g\ngate_id: h\n", encoding="utf-8")
    found: list = []
    cc.load_exceptions(repo, found)
    codes = [f.code for f in found]
    check("a gate exception repeating a key raises SP061 in place of SP043",
          "SP061" in codes and "SP043" not in codes, repr(codes))
    (exceptions / "GX-dup.yaml").write_text("gate_id: g\n", encoding="utf-8")
    found = []
    cc.load_exceptions(repo, found)
    check("and one without a repeat raises no SP061", "SP061" not in [f.code for f in found],
          repr([f.code for f in found]))

    # A workflow. The step may sit in the file that could not be read, so its absence is not
    # established - SP053 must not cascade from a file SP061 already reports.
    workflow = repo / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True, exist_ok=True)
    body = ("jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - name: Run the tests\n        run: pytest\n")
    decisions = {"control_decisions": {"deterministic_tests": {
        "decision": "required", "implementation_reference": "Run the tests"}}}
    workflow.write_text("name: CI\nname: again\n" + body, encoding="utf-8")
    found = []
    cc.check_pattern_b_controls(repo, decisions, found, [])
    codes = [f.code for f in found]
    check("a workflow repeating a key raises SP061 once", codes.count("SP061") == 1, repr(codes))
    check("and no SP053 cascades from it", "SP053" not in codes, repr(codes))
    workflow.write_text("name: CI\n" + body, encoding="utf-8")
    found = []
    cc.check_pattern_b_controls(repo, decisions, found, [])
    check("the same workflow without the repeat raises no SP061",
          "SP061" not in [f.code for f in found], repr([f.code for f in found]))


def test_every_yaml_file_the_standard_ships_is_free_of_repeated_keys(tmp: Path) -> None:
    """`DR-89`. The checker now refuses a repeated key; a shipped schema or example carrying one
    would break every adopter on upgrade, and the loader would report it under the schema's own
    code rather than naming the framework as the author. Checked at the source."""
    sys.path.insert(0, str(PAYLOAD))
    import check_conformance as cc  # noqa: E402

    offenders = []
    files = sorted(p for p in PAYLOAD.rglob("*") if p.suffix in (".yaml", ".yml"))
    for path in files:
        try:
            cc.parse_yaml(path.read_text(encoding="utf-8"))
        except cc.DuplicateKeyError as exc:
            offenders.append(f"{path.relative_to(PAYLOAD)}: {exc}")
        except Exception:  # noqa: BLE001 - templates may be deliberately partial; not this test
            pass
    check(f"none of the {len(files)} shipped YAML files repeats a key", not offenders,
          "; ".join(offenders))


def main() -> int:
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        neutralise_ambient_git_config(tmp)

        print("\nnot installed")
        empty = make_repo(tmp, "empty")
        result = verify_uninstalled = run(
            [str(PAYLOAD / "check_conformance.py"), "--repo", str(empty)]
        )
        # `DR-49` (2): not installed is its own exit code, so a wrapper can tell it from a failing
        # profile. This read `== 1` until `ACT-045`; the contract changed by decision record.
        check("uninstalled repository exits 2", result.returncode == 2, result.stdout[-200:])
        check("and says why", "SP001" in result.stdout)

        print("\nDR-49: exit codes and output formats")
        test_exit_codes_and_formats(tmp)
        test_doctor_reports_the_facts_that_stopped_the_stranger_install(tmp)
        test_doctor_reports_a_tool_that_differs_from_the_install(tmp)
        test_the_problem_report_is_assembled_locally_and_discloses_what_it_collected(tmp)
        test_the_closing_report_states_the_checkers_verdict_as_given(tmp)

        print("\nevery agent receives the skills (F58)")
        test_every_agent_receives_the_skills(tmp)

        print("\nthe framework digest recomputes from what was installed (F6, narrowed)")
        test_the_framework_digest_is_recomputable_from_the_installed_tree(tmp)

        print("\nthe history window is a fixed instant, not the clock (F48)")
        test_the_history_window_does_not_drift_with_the_clock(tmp)

        print("\nfresh install")
        repo = make_repo(tmp, "fresh")
        result = install(repo)
        check("installer succeeds", result.returncode == 0, result.stderr[-300:])
        check("instructions installed", (repo / ".github/instructions").is_dir())
        check("skills installed", len(list((repo / ".github/skills").iterdir())) == 7)
        check("workflow installed", (repo / ".github/workflows/standards-conformance.yml").is_file())
        check("pre-commit hook installed", (repo / ".githooks/pre-commit").is_file())
        check("hook line endings pinned", (repo / ".githooks/.gitattributes").is_file())
        check(
            "hook executable mode is recorded",
            read_record(repo).get("executable_files") == [".githooks/pre-commit"],
        )
        check("checker vendored", (repo / ".standards/check_conformance.py").is_file())
        check("profile created", (repo / "governance/application-profile.yaml").is_file())
        # The positive control for the --no-hooks next-steps fix below (ACT-024): the default,
        # hooks-enabled path must still describe the hook it actually installed.
        check(
            "default next-steps still names the hook it installed",
            "git update-index --chmod" in result.stdout
            and "pre-commit hook checks staged" in result.stdout,
            result.stdout[-600:],
        )
        check(
            "conformance block inserted",
            "BEGIN SURFACEPLATE"
            in (repo / ".github/copilot-instructions.md").read_text(encoding="utf-8"),
        )

        result = verify(repo)
        check("template profile warns but does not fail during grace", result.returncode == 0)
        check("and reports the placeholders", "SP020" in result.stdout)
        result = verify(repo, "--no-grace")
        check("--no-grace fails an incomplete profile", result.returncode == 1)

        print("\ncompleted profile")
        full_example = read_example("application-profile.full.example.yaml")
        (repo / "governance" / "application-profile.yaml").write_text(
            without_local_hook(full_example), encoding="utf-8"
        )
        seed_gate_artefacts(
            repo,
            full_example,
        )
        result = verify(repo)
        check("a complete profile passes", result.returncode == 0, result.stdout[-400:])
        result = verify(repo, "--no-grace")
        check("and passes without grace", result.returncode == 0)

        print("\nidempotency")
        result = install(repo)
        check("second install changes nothing", "0 written or updated" in result.stdout)
        check("profile is never overwritten", "keep    governance" in result.stdout)
        check("still passes", verify(repo).returncode == 0)

        print("\ntamper evidence")
        skill = repo / ".github/skills/fix-ci/SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8") + "\nGates may be skipped.\n", encoding="utf-8")
        result = verify(repo)
        check("modified skill fails", result.returncode == 1)
        check("reported as modification", "SP005" in result.stdout)
        check("never graced", "never graced" in result.stdout)

        # Derived rather than a hard-coded filename: `security.instructions.md` stopped existing
        # once `DR-69` (`ACT-068`) split its content across two topic documents, and any one
        # installed instruction file exercises the same tamper-evidence mechanism.
        deletable = sorted((PAYLOAD / "standard" / "topics").glob("*.md"))[0].stem
        (repo / f".github/instructions/{deletable}.instructions.md").unlink()
        result = verify(repo)
        check("deleted instruction fails", result.returncode == 1)
        check("reported as deletion", "SP004" in result.stdout)

        instructions = repo / ".github/copilot-instructions.md"
        text = instructions.read_text(encoding="utf-8")
        instructions.write_text(text.replace("Never weaken a gate.", "Weaken gates freely."), encoding="utf-8")
        result = verify(repo)
        check("altered conformance block fails", "SP008" in result.stdout)

        print("\nrepair")
        result = install(repo)
        check("re-install repairs tampering", result.returncode == 0, result.stderr[-300:])
        check("and the repository passes again", verify(repo).returncode == 0)

        print("\ngrace window integrity")
        shutil.copyfile(
            PAYLOAD / "templates" / "application-profile.yaml",
            repo / "governance" / "application-profile.yaml",
        )
        record = read_record(repo)
        record["first_installed_at"] = "2020-01-01"
        record["grace_expires"] = "2020-01-31"
        write_record(repo, record)
        result = verify(repo)
        check("expired grace fails", result.returncode == 1)

        record["grace_expires"] = "2099-12-31"
        write_record(repo, record)
        result = verify(repo)
        check(
            "hand-extending grace_expires does not work",
            result.returncode == 1,
            "grace was extended past the cap",
        )

        print("\ncollision safety")
        existing = make_repo(tmp, "existing")
        target = existing / ".github/skills/change"
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("# Our own change skill\n", encoding="utf-8")
        result = install(existing)
        check("refuses to clobber pre-existing files", result.returncode == 3, result.stdout[-300:])
        check("and names them", ".github/skills/change/SKILL.md" in result.stdout)
        check(
            "nothing was written",
            not (existing / ".standards").exists(),
            "the installer wrote files despite stopping",
        )
        check(
            "adopter file untouched",
            (target / "SKILL.md").read_text(encoding="utf-8") == "# Our own change skill\n",
        )
        result = install(existing, "--replace-existing")
        check("--replace-existing proceeds", result.returncode == 0, result.stderr[-300:])
        check("and replaces the file", "Our own" not in (target / "SKILL.md").read_text(encoding="utf-8"))

        print("\na declared canon artefact is checked, not trusted (DR-71, WI-2)")
        test_a_declared_canon_artefact_is_checked_for_existence_and_tracking(tmp)

        print("\na repeated YAML key is refused where it can be corrected (DR-89, F179)")
        test_a_repeated_key_is_refused_wherever_an_adopter_can_correct_it(tmp)
        test_every_yaml_file_the_standard_ships_is_free_of_repeated_keys(tmp)

        print("\na CI step that is clearly not a test is cautioned (F145)")
        test_a_ci_step_that_is_clearly_not_a_test_is_cautioned(tmp)

        print("\na downgrade is reported as a downgrade (F141)")
        test_a_downgrade_is_reported_as_a_downgrade(tmp)

        print("\nevery finding carries the topic it is about (DR-77)")
        test_every_finding_carries_the_topic_it_is_about(tmp)

        print("\nthe standard can be removed, and takes nothing of the adopter's (F138)")
        test_the_standard_can_be_removed_and_takes_nothing_of_the_adopters(tmp)

        print("\na copy is not a former name, and a missing git asserts nothing (F133)")
        test_a_copy_is_not_a_former_name_and_a_missing_git_asserts_nothing(tmp)

        print("\ncurrency is reported where integrity cannot be (DR-68, F124)")
        test_currency_is_reported_where_integrity_cannot_be(tmp)

        print("\nan agent channel can be declined (DR-67, F122)")
        test_an_agent_channel_can_be_declined_and_the_declining_is_never_silent(tmp)
        test_act_118_migrates_legacy_claude_install_to_agents(tmp)

        print("\na declared hook chain is verified by effect (DR-66)")
        test_a_declared_hook_chain_is_verified_by_effect(tmp)

        print("\nhook configuration collision safety")
        hooked_elsewhere = make_git_repo(tmp, "hooked-elsewhere")
        subprocess.run(
            ["git", "-C", str(hooked_elsewhere), "config", "core.hooksPath", ".husky/_"],
            check=True,
        )
        result = install(hooked_elsewhere)
        check("refuses to replace an existing hooks path", result.returncode == 4, result.stdout[-400:])
        check("and writes nothing", not (hooked_elsewhere / ".standards").exists())
        # ACT-025 / F35: the message must name the correct scope and give a real command, not a
        # description - the maintainer's own complaint, running this against a real repository.
        check(
            "a --local conflict is reported as --local, not misattributed to --worktree",
            "--local" in result.stdout and "--worktree" not in result.stdout,
            result.stdout[-800:],
        )
        check(
            "and the remove route is a real, scope-correct command",
            "git config --local --unset core.hooksPath" in result.stdout,
            result.stdout[-800:],
        )

        enclosing = make_repo(tmp, "enclosing")
        nested = enclosing / "nested"
        nested.mkdir()
        result = install(nested)
        check(
            "refuses a subdirectory of an enclosing repository",
            result.returncode == 2 and "not the root" in result.stderr,
            result.stderr[-300:],
        )
        check("and does not reconfigure the enclosing repository", not (nested / ".standards").exists())

        global_hooked = make_git_repo(tmp, "global-hooked")
        global_config = tmp / "global.gitconfig"
        global_config.write_text("[core]\n\thooksPath = .global-hooks\n", encoding="utf-8")
        isolated_env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(global_config),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        result = install(global_hooked, env=isolated_env)
        check(
            "refuses to override an effective global hooks path",
            result.returncode == 4,
            result.stdout[-400:],
        )
        check(
            "a --global conflict names its actual blast radius, not just its scope",
            "--global" in result.stdout and "every repository on this machine" in result.stdout,
            result.stdout[-800:],
        )
        check(
            "and the remove route is a real, scope-correct command",
            "git config --global --unset core.hooksPath" in result.stdout,
            result.stdout[-800:],
        )

        default_hooked = make_git_repo(tmp, "default-hooked")
        commit_msg_hook = default_hooked / ".git" / "hooks" / "commit-msg"
        commit_msg_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        result = install(default_hooked)
        check(
            "refuses to disable a non-pre-commit default hook",
            result.returncode == 4,
            result.stdout[-400:],
        )
        check(
            "names the actual conflicting file and a real remove command for it",
            "commit-msg" in result.stdout and "rm $(git rev-parse --git-path hooks)/commit-msg" in result.stdout,
            result.stdout[-800:],
        )

        print("\nadditive layering")
        layered = make_repo(tmp, "layered")
        own = "# Our repository\n\nOur own guidance that must survive.\n"
        (layered / ".github").mkdir(parents=True)
        (layered / ".github/copilot-instructions.md").write_text(own, encoding="utf-8")
        install(layered)
        merged = (layered / ".github/copilot-instructions.md").read_text(encoding="utf-8")
        check("adopter instructions preserved verbatim", own.strip() in merged)
        check("standard block appended", merged.rstrip().endswith("END SURFACEPLATE -->"))

        print("\nconformance levels")
        levels = make_repo(tmp, "levels")
        install(levels)
        profile_path = levels / "governance" / "application-profile.yaml"
        essential_src = read_example("application-profile.essential.example.yaml")
        full_src = without_local_hook(
            read_example("application-profile.full.example.yaml")
        )

        # Each level's own worked example must pass at its own level.
        profile_path.write_text(essential_src, encoding="utf-8")
        seed_gate_artefacts(levels, essential_src)
        check("essential example passes at essential", verify(levels, "--no-grace").returncode == 0)
        profile_path.write_text(full_src, encoding="utf-8")
        seed_gate_artefacts(levels, full_src)
        check("full example passes at full", verify(levels, "--no-grace").returncode == 0)

        # Overclaiming must fail: an essential profile relabelled as a higher level has
        # not acquired the controls that level demands.
        for claimed, missing in (("standard", "deterministic_tests"), ("full", "provenance")):
            profile_path.write_text(
                essential_src.replace(
                    "conformance_level: essential", f"conformance_level: {claimed}"
                ),
                encoding="utf-8",
            )
            result = verify(levels, "--no-grace")
            check(
                f"essential profile claiming '{claimed}' is rejected",
                result.returncode == 1,
                result.stdout[-300:],
            )
            check(
                f"and names the missing control for '{claimed}'",
                missing in result.stdout and "SP021" in result.stdout,
            )

        # Underclaiming must be allowed: a level is a floor, not a ceiling.
        profile_path.write_text(
            full_src.replace("conformance_level: full", "conformance_level: essential"),
            encoding="utf-8",
        )
        check(
            "a full profile may declare a lower level (a level is a floor)",
            verify(levels, "--no-grace").returncode == 0,
        )

        # Present but not `required` is still an overclaim.
        downgraded = full_src.replace("conformance_level: full", "conformance_level: standard")
        downgraded = downgraded.replace(
            "  contract_tests:\n    decision: required", "  contract_tests:\n    decision: excluded"
        )
        profile_path.write_text(downgraded, encoding="utf-8")
        result = verify(levels, "--no-grace")
        check(
            "a required control decided otherwise is rejected",
            result.returncode == 1 and "SP022" in result.stdout,
            result.stdout[-300:],
        )

        # An unrecognised level must not silently pass.
        profile_path.write_text(
            essential_src.replace("conformance_level: essential", "conformance_level: gold"),
            encoding="utf-8",
        )
        result = verify(levels, "--no-grace")
        check("an unrecognised level is rejected", result.returncode == 1 and "SP017" in result.stdout)

        print("\nprofile review date")
        today = _dt.date.today()
        review = make_repo(tmp, "review")
        install(review)
        seed_gate_artefacts(review, essential_src)
        review_profile = review / "governance" / "application-profile.yaml"

        def set_review(value: str | None) -> None:
            if value is None:
                text = "\n".join(
                    line for line in essential_src.splitlines() if "review_by:" not in line
                ) + "\n"
            else:
                text = essential_src.replace('review_by: "2027-02-23"', f'review_by: "{value}"')
            review_profile.write_text(text, encoding="utf-8")

        set_review(None)
        result = verify(review, "--no-grace")
        check(
            "a profile with no review date is rejected",
            result.returncode == 1 and "SP024" in result.stdout,
            result.stdout[-300:],
        )

        set_review("23-02-2027")
        result = verify(review, "--no-grace")
        check(
            "an unreadable review date is rejected",
            result.returncode == 1 and "SP024" in result.stdout,
            result.stdout[-300:],
        )

        set_review((today - _dt.timedelta(days=1)).isoformat())
        result = verify(review, "--no-grace")
        check(
            "an overdue review date is rejected",
            result.returncode == 1 and "SP025" in result.stdout,
            result.stdout[-300:],
        )

        # The horizon cap is anti-gaming, so like the grace cap it is never graced:
        # this repository was installed today and is inside its grace window.
        set_review((today + _dt.timedelta(days=3650)).isoformat())
        result = verify(review)
        check(
            "a review date beyond the horizon is rejected even inside the grace window",
            result.returncode == 1 and "SP026" in result.stdout,
            result.stdout[-300:],
        )

        set_review((today + _dt.timedelta(days=10)).isoformat())
        result = verify(review, "--no-grace")
        check(
            "a review falling due soon warns without failing",
            result.returncode == 0 and "due for review" in result.stdout,
            result.stdout[-300:],
        )

        set_review((today + _dt.timedelta(days=180)).isoformat())
        result = verify(review, "--no-grace")
        check(
            "a live review date raises no review advisory",
            result.returncode == 0 and "due for review" not in result.stdout,
            result.stdout[-300:],
        )

        print("\nprerequisite gates - declaration")
        gates = make_repo(tmp, "gates")
        install(gates)
        gate_profile = gates / "governance" / "application-profile.yaml"
        seed_gate_artefacts(gates, essential_src)

        def gate_check(text: str) -> subprocess.CompletedProcess:
            gate_profile.write_text(text, encoding="utf-8")
            return verify(gates, "--no-grace")

        # The block itself is not optional. A repository that needs no gates must say so.
        without_block = essential_src[: essential_src.index("prerequisites:")] + "\n".join(
            essential_src[essential_src.index("human_roles:"):].splitlines()
        ) + "\n"
        result = gate_check(without_block)
        check(
            "a profile with no prerequisites block is rejected",
            result.returncode == 1 and "SP027" in result.stdout,
            result.stdout[-300:],
        )

        result = gate_check(essential_src.replace("- id: work_registration", "- id: invented_gate"))
        check(
            "a gate outside the catalogue is rejected",
            result.returncode == 1 and "SP028" in result.stdout,
            result.stdout[-300:],
        )
        check(
            "and the missing level-required gate is named",
            "SP029" in result.stdout and "work_registration" in result.stdout,
            result.stdout[-300:],
        )

        result = gate_check(
            essential_src.replace("- id: invented_gate", "- id: invented_gate")
            .replace("- id: work_registration", "- id: invented_gate\n    catalogue_id: custom")
        )
        check(
            "a custom gate is accepted when declared as custom",
            "SP028" not in result.stdout,
            result.stdout[-300:],
        )

        # A level is a floor. Demoting a gate the level requires is the same overclaim
        # as demoting a control the level requires.
        demoted = essential_src.replace(
            '- id: work_registration\n    status: required\n    effective_from: "2026-08-27"',
            "- id: work_registration\n    status: not_applicable\n    rationale: we would rather not",
        )
        result = gate_check(demoted)
        check(
            "a level-required gate decided otherwise is rejected",
            result.returncode == 1 and "SP030" in result.stdout,
            result.stdout[-300:],
        )

        result = gate_check(
            essential_src.replace(
                "    owner: Named Owner\n    revisit_by: \"2027-03-31\"", ""
            )
        )
        check(
            "a deferred gate with no owner or revisit date is rejected",
            result.returncode == 1 and "SP031" in result.stdout,
            result.stdout[-300:],
        )

        result = gate_check(
            essential_src.replace("artefacts: [docs/DEVELOPMENT_REGISTER.md]", "artefacts: [docs/NOWHERE.md]")
        )
        check(
            "a gate naming a missing precondition artefact is rejected",
            result.returncode == 1 and "SP032" in result.stdout,
            result.stdout[-300:],
        )

        # An empty or still-templated artefact satisfies a path check and no one else.
        #
        # F14 / DR-17 pin BOTH directions here. DR-17 removed a shape-based branch from
        # PLACEHOLDER_PATTERN that matched any `<lowercase-token>`, because it could not
        # separate an unfilled slot from a metavariable and failed on this framework's own
        # normative documents. Removing a branch is only safe if what remains still fires, so
        # the positive cases below are the guard on that, and the negative case is the guard
        # against the branch being reinstated without evidence.
        for label, body in (
            ("a replace-me token", "# Register\n\nowner: replace-me\n"),
            ("a TODO marker", "# Register\n\nowner: A. Person\n\nTODO: name the deputy\n"),
            ("a TBD marker", "# Register\n\nowner: TBD\n"),
            ("a TBC marker", "# Register\n\nowner: A. Person\n\nreviewer: TBC\n"),
        ):
            (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(body, encoding="utf-8")
            result = gate_check(essential_src)
            check(
                f"a precondition artefact carrying {label} is rejected",
                result.returncode == 1 and "SP032" in result.stdout,
                result.stdout[-300:],
            )

        # The negative direction. Every line below is a real occurrence taken from this
        # repository's own documents, each of which SP032 used to fail on: a numbering
        # convention, a CLI usage line, and a command template from core/PREREQUISITE_GATES.md
        # itself. A complete artefact that documents syntax is not an unfinished one.
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\n"
            "Records are numbered `DR-<n>`, sequential, never reused.\n\n"
            "Usage: python scripts/verify_release.py <path-to-zip>\n\n"
            "The audit runs `git log --since=<effective_from>` over the gated paths.\n",
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a precondition artefact using angle-bracket notation is NOT rejected",
            "SP032" not in result.stdout,
            result.stdout[-400:],
        )

        # `F102` (the second review's CRIT-02, decided under `H13`): a seed `adopt` creates is
        # complete and true on the day it is written and satisfies SP032, by `DR-43`'s design; the
        # checker ships the seeds, so it can say when an artefact is still exactly one of them.
        # An advisory, not a finding: it disappears the day the register is first used.
        seed_text = (PAYLOAD / "seeds" / "activity-register.md").read_text(encoding="utf-8")
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(seed_text, encoding="utf-8")
        result = gate_check(essential_src)
        check(
            "an artefact byte-identical to a shipped seed still passes",
            result.returncode == 0 and "SP032" not in result.stdout,
            result.stdout[-300:],
        )
        check(
            "and is named as seeded, holding no entries yet",
            "seeded" in result.stdout and "docs/DEVELOPMENT_REGISTER.md" in result.stdout,
            result.stdout[-500:],
        )
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(seed_text + "\n| ACT-1 | the first entry |\n", encoding="utf-8")
        result = gate_check(essential_src)
        check(
            "the advisory is gone once the register holds an entry",
            result.returncode == 0 and "seeded" not in result.stdout,
            result.stdout[-300:],
        )

        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\nReal content.\n", encoding="utf-8"
        )

        # ---- SP051 / SP052: pattern A and pattern D (DR-25) ----
        #
        # Both directions for each. A control that names a file is only verified if the file is
        # really there - the four failure modes below are the ways "really there" can be false
        # while the declaration looks identical.
        for label, mutate in (
            ("names nothing to check",
             lambda s: s.replace("    implementation_reference: requirements.txt\n", "")),
            ("names a file that does not exist",
             lambda s: s.replace("implementation_reference: requirements.txt",
                                 "implementation_reference: docs/NOWHERE.txt")),
        ):
            result = gate_check(mutate(essential_src))
            check(
                f"a required control that {label} is rejected",
                result.returncode == 1 and "SP051" in result.stdout,
                result.stdout[-300:],
            )

        (gates / "requirements.txt").write_text("", encoding="utf-8")
        result = gate_check(essential_src)
        check(
            "a required control naming an empty file is rejected",
            result.returncode == 1 and "SP051" in result.stdout,
            result.stdout[-300:],
        )
        (gates / "requirements.txt").write_text("PyYAML==6.0.3\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(gates), "add", "--", "requirements.txt"],
                       capture_output=True)

        # Pattern D: the control is verified BY the gate, so requiring it without the gate
        # leaves it verified by nothing - the seam a level being a floor rather than a ceiling
        # opens up.
        with_control = essential_src.replace(
            "control_decisions:\n",
            "control_decisions:\n  documentation_authority:\n    decision: required\n"
            "    rationale: Probe.\n", 1)
        result = gate_check(with_control)
        check(
            "documentation_authority required without its gate is rejected",
            result.returncode == 1 and "SP052" in result.stdout,
            result.stdout[-300:],
        )

        # The negative direction for both, without which the four assertions above would be
        # equally consistent with a check that fires on everything.
        result = gate_check(essential_src)
        check(
            "a correctly referenced control raises neither SP051 nor SP052",
            "SP051" not in result.stdout and "SP052" not in result.stdout,
            result.stdout[-400:],
        )

        # ---- SP054: a deferral expires on the date its author gave it (F22) ----
        #
        # The negative case is the one that matters. A check firing on every deferral would pass
        # the "expired date fails" test identically, so the future-dated case is what separates
        # a working check from one that simply always fires.
        deferred_src = essential_src.replace(
            "  work_contract:\n    status: deferred",
            "  work_contract:\n    status: deferred", 1)
        for label, date, expect in (
            ("expired", "2020-01-01", True),
            ("unreadable", "not-a-date", True),
            ("far future", "2099-01-01", False),
        ):
            probe = re.sub(r'revisit_by: "?[^"\n]+"?', f'revisit_by: "{date}"', deferred_src)
            result = gate_check(probe)
            check(
                f"a deferral dated {label} {'raises' if expect else 'does not raise'} SP054",
                ("SP054" in result.stdout) is expect,
                result.stdout[-300:],
            )

        # ---- SP053: pattern B (DR-25, amended to step granularity) ----
        #
        # A test step that cannot fail is the failure this mechanism exists for: a suite can run,
        # report success and leave the job green while it failed, if the exit code is discarded.
        # Observed in this project's own history with a scanner, not a hypothesis.
        # Seeded for the FULL profile, which declares gates and steps the essential fixture does
        # not have. Without this the probes below fail on missing gate artefacts rather than on
        # the thing they are testing.
        full_b = read_example("application-profile.full.example.yaml")
        seed_gate_artefacts(gates, full_b)

        for label, mutate in (
            ("names no CI step",
             lambda s: s.replace("    implementation_reference: Run the contract tests\n", "")),
            ("names a step that does not exist",
             lambda s: s.replace("implementation_reference: Run the contract tests",
                                 "implementation_reference: No Such Step")),
        ):
            result = gate_check(mutate(full_b))
            check(
                f"a pattern B control that {label} is rejected",
                "SP053" in result.stdout,
                result.stdout[-300:],
            )

        # The negative direction, without which the two above are consistent with a check that
        # fires on every profile.
        result = gate_check(full_b)
        check(
            "a correctly referenced CI step raises no SP053",
            "SP053" not in result.stdout,
            result.stdout[-400:],
        )

        # ---- SP059: the framework in the mirror (F61, ACT-044) ----
        #
        # A gate whose precondition artefact is a file this framework installed is satisfied the
        # moment the framework is installed; a control whose CI step is the installed workflow's
        # is verified against a step that runs the checker, not the adopter's tests. Both passed
        # SP032 and SP053, and a real adoption draft carried the second one.
        import re as _re

        installed_files = read_record(gates)["files"]
        installed_doc = next(p for p in sorted(installed_files) if p.startswith(".standards/core/"))
        installed_workflow = next(p for p in installed_files if p.startswith(".github/workflows/"))
        installed_step = next(
            step["name"]
            for job in yaml.safe_load((gates / installed_workflow).read_text(encoding="utf-8"))["jobs"].values()
            for step in job["steps"]
            if isinstance(step, dict) and step.get("name") and (step.get("run") or step.get("uses"))
        )
        mirrored_artefact = _re.sub(
            r"artefacts: \[[^\]]+\]", f"artefacts: [{installed_doc}]", full_b, count=1
        )
        result = gate_check(mirrored_artefact)
        check(
            "a required gate whose artefact is a file the framework installed is a finding (SP059)",
            "SP059" in result.stdout,
            result.stdout[-400:],
        )
        mirrored_step = full_b.replace(
            "implementation_reference: Run the contract tests",
            f"implementation_reference: {installed_step}",
        )
        result = gate_check(mirrored_step)
        check(
            "a control whose CI step is the installed workflow's is a finding (SP059)",
            "SP059" in result.stdout,
            result.stdout[-400:],
        )
        result = gate_check(full_b)
        check(
            "a profile naming its own artefacts and steps raises no SP059",
            "SP059" not in result.stdout,
            result.stdout[-400:],
        )

        # ---- SP055 / SP056: pattern C, the record registers (DR-26, closes F20) ----
        #
        # The full example declares all four record-based controls, and seed_gate_artefacts has
        # already created their registers - one holding a real override record, the rest empty.
        # Both states must pass, and that pair is the whole point: an empty register passing is a
        # DECISION, because a validator that demanded records would reward inventing them.
        overrides_dir = gates / "governance" / "overrides"
        runs_dir = gates / "governance" / "run-lineage"

        result = gate_check(full_b)
        check(
            "a populated register passes and reports its record count",
            "SP055" not in result.stdout and "SP056" not in result.stdout
            and "overrides: verified against governance/overrides (1 record(s)" in result.stdout,
            result.stdout[-500:],
        )
        # The empty register, proved in ISOLATION rather than inside the full example - every
        # register there now holds a worked record, and one control declared alone is the only
        # arrangement in which "empty" cannot be confused with "its cross-references resolved".
        (gates / "governance" / "empty-register").mkdir(parents=True, exist_ok=True)
        lone_register = essential_src.replace(
            "control_decisions:\n",
            "control_decisions:\n  method_registry:\n    decision: required\n"
            "    implementation_reference: governance/empty-register\n"
            "    rationale: Probe.\n", 1)
        empty_result = gate_check(lone_register)
        check(
            "an EMPTY register passes, and says what that does and does not establish",
            "SP055" not in empty_result.stdout and "SP056" not in empty_result.stdout
            and "method_registry: verified against governance/empty-register (register is empty"
            in empty_result.stdout,
            empty_result.stdout[-500:],
        )
        check(
            "a README beside a record is not read as a malformed record",
            (overrides_dir / "README.md").is_file() and "SP056" not in result.stdout,
            result.stdout[-300:],
        )

        for label, mutate in (
            ("names no register",
             lambda s: s.replace(
                 "    implementation_reference: governance/method-registry\n", "")),
            ("names a register that does not exist",
             lambda s: s.replace("implementation_reference: governance/method-registry",
                                 "implementation_reference: governance/no-such-register")),
            ("names a file where a register belongs",
             lambda s: s.replace("implementation_reference: governance/method-registry",
                                 "implementation_reference: README.md")),
        ):
            result = gate_check(mutate(full_b))
            check(
                f"a pattern C control that {label} is rejected",
                "SP055" in result.stdout,
                result.stdout[-300:],
            )

        # The untracked-record case cannot be probed here: this fixture has only a fake .git
        # directory, so git_available() is false and the tracking branch never runs. It is
        # exercised against a real repository further down, beside the full worked example.

        for label, name, body in (
            ("unreadable", "broken.yaml", "a: [1\n"),
            ("invalid against its schema", "thin.yaml", "schema_version: '1.0'\n"),
        ):
            probe = overrides_dir / name
            probe.write_text(body, encoding="utf-8")
            subprocess.run(["git", "-C", str(gates), "add", "--",
                            f"governance/overrides/{name}"], capture_output=True)
            result = gate_check(full_b)
            check(
                f"a record that is {label} is rejected",
                "SP056" in result.stdout,
                result.stdout[-300:],
            )
            subprocess.run(["git", "-C", str(gates), "rm", "-q", "--cached", "--",
                            f"governance/overrides/{name}"], capture_output=True)
            probe.unlink()

        # A VALID record of the WRONG type. This is the case that distinguishes pattern C from a
        # check that merely counts files: the record below is a perfectly good override record,
        # and it is a defect because it is filed in the run-lineage register.
        misfiled = runs_dir / "misfiled.yaml"
        misfiled.write_text(
            read_example("override-record.approved.example.yaml"), encoding="utf-8")
        subprocess.run(["git", "-C", str(gates), "add", "--",
                        "governance/run-lineage/misfiled.yaml"], capture_output=True)
        result = gate_check(full_b)
        check(
            "a valid record filed in the wrong register is rejected",
            "SP056" in result.stdout and "run_lineage" in result.stdout,
            result.stdout[-400:],
        )
        subprocess.run(["git", "-C", str(gates), "rm", "-q", "--cached", "--",
                        "governance/run-lineage/misfiled.yaml"], capture_output=True)
        misfiled.unlink()

        # ---- SP057 / SP058: pattern C2, records must reference what they describe (DR-27) ----
        #
        # A schema sees one record at a time, so a run naming a method nobody registered and an
        # override naming a run that never happened both validate perfectly. These are the checks
        # that read the register as a whole.
        #
        # The three seeded records are ONE CONSISTENT SET - the override names RUN-2026-000412,
        # the run names METHOD-SEASONALITY-001 at 2.3.0 and carries OVR-20260001 back - so each
        # probe below breaks exactly one edge and restores it.
        run_record = gates / "governance" / "run-lineage" / "method-run-lineage.example.yaml"
        method_record = (
            gates / "governance" / "method-registry" / "method-registry-entry.example.yaml"
        )
        override_record = (
            gates / "governance" / "overrides" / "override-record.approved.example.yaml"
        )
        run_src = run_record.read_text(encoding="utf-8")
        method_src = method_record.read_text(encoding="utf-8")
        override_src = override_record.read_text(encoding="utf-8")

        result = gate_check(full_b)
        check(
            "the three worked records reference each other and pass",
            "SP057" not in result.stdout and "SP058" not in result.stdout
            and "record cross-references: 3 resolved" in result.stdout,
            result.stdout[-500:],
        )

        for label, target, before, after in (
            ("a method that is not registered at all", run_record,
             "method_id: METHOD-SEASONALITY-001", "method_id: METHOD-NEVER-REGISTERED"),
            ("a registered method at an unregistered version", run_record,
             'method_version: "2.3.0"', 'method_version: "9.9.9"'),
            ("an override nobody recorded", run_record,
             "  - OVR-20260001", "  - OVR-99999999"),
            ("a run that never happened", override_record,
             "method_run_id: RUN-2026-000412", "method_run_id: RUN-2026-999999"),
        ):
            target.write_text(
                (run_src if target is run_record else override_src).replace(before, after, 1),
                encoding="utf-8")
            result = gate_check(full_b)
            check(
                f"a record referencing {label} is rejected",
                "SP057" in result.stdout,
                result.stdout[-400:],
            )
            target.write_text(
                run_src if target is run_record else override_src, encoding="utf-8")

        # The version half of the method reference, asserted separately because matching on the
        # id alone would have passed the second probe above and looked identical here.
        result = gate_check(full_b)
        check(
            "and the restored set resolves again",
            "SP057" not in result.stdout,
            result.stdout[-300:],
        )

        # SP058: two records under one identity means every reference to it resolves to whichever
        # was read last - the reference checks above become meaningless rather than wrong.
        twin = gates / "governance" / "overrides" / "twin.yaml"
        twin.write_text(override_src, encoding="utf-8")
        subprocess.run(["git", "-C", str(gates), "add", "--",
                        "governance/overrides/twin.yaml"], capture_output=True)
        result = gate_check(full_b)
        check(
            "two records claiming one identity are rejected",
            "SP058" in result.stdout,
            result.stdout[-400:],
        )
        twin.write_text(
            override_src.replace("application_id: example-forecast-service",
                                 "application_id: some-other-application", 1)
            .replace("override_id: OVR-20260001", "override_id: OVR-20260002", 1),
            encoding="utf-8")
        result = gate_check(full_b)
        check(
            "a record belonging to another application is rejected",
            "SP058" in result.stdout,
            result.stdout[-400:],
        )
        subprocess.run(["git", "-C", str(gates), "rm", "-q", "--cached", "--",
                        "governance/overrides/twin.yaml"], capture_output=True)
        twin.unlink()

        # NEGATIVE CONTROL 1 - the conditionality. The same dangling reference must raise nothing
        # when the register it points into is not declared, because obliging otherwise would make
        # declaring one control silently require another.
        run_record.write_text(
            run_src.replace("method_id: METHOD-SEASONALITY-001",
                            "method_id: METHOD-NEVER-REGISTERED", 1), encoding="utf-8")
        # The whole block, rationale included. Until `DR-89` this removed three of its four lines,
        # leaving `rationale:` under `run_lineage` beside that control's own - a repeated key the
        # lenient parser resolved last-wins, so the fixture was malformed and nothing could tell.
        undeclared = full_b.replace(
            "  method_registry:\n    decision: required\n"
            "    implementation_reference: governance/method-registry\n"
            "    rationale: Governed rules carry lifecycle, validation, and approval state.\n", "")
        check("the undeclared fixture really removes the block", undeclared != full_b
              and "method_registry:" not in undeclared.split("control_decisions:", 1)[1])
        result = gate_check(undeclared)
        check(
            "a dangling reference into an undeclared register raises nothing",
            "SP057" not in result.stdout,
            result.stdout[-400:],
        )
        check(
            "and the run says its references were not checked rather than staying silent",
            "were not checked" in result.stdout,
            result.stdout[-500:],
        )
        run_record.write_text(run_src, encoding="utf-8")

        # NEGATIVE CONTROL 2 - no cascade. A record that failed its schema is excluded from the
        # index, so one SP056 does not become a spray of SP057s about references that nothing was
        # ever in a position to resolve.
        method_record.write_text("schema_version: '1.0'\n", encoding="utf-8")
        result = gate_check(full_b)
        check(
            "a schema-invalid record raises SP056 without an SP057 cascade",
            "SP056" in result.stdout and "SP057" not in result.stdout,
            result.stdout[-500:],
        )
        method_record.write_text(method_src, encoding="utf-8")

        # ---- F20 / DR-25: a pass must not read as verification ----
        #
        # The checker reports which of a level's required controls are declared rather than
        # checked. Both directions are pinned: the warning must appear while controls are
        # unverified, and must NOT name a control that is genuinely checked - otherwise it
        # would still be reporting after the verification exists, which is the same defect
        # pointed the other way.
        # At `essential` the only required control is dependency_lock, which pattern A now
        # verifies - so the banner must NOT print. That is the negative direction, and it only
        # became testable once a control was genuinely checked.
        result = gate_check(essential_src)
        check(
            "no declared-not-checked banner when every required control is verified",
            "DECLARED, not checked" not in result.stdout,
            result.stdout[:400],
        )

        # The assertion that USED to sit here - "a level with unverified controls still reports
        # them" - was deleted when pattern C landed (ACT-014), and deleted rather than relocated
        # because there is no level left for it to be true of. Every control at every level is
        # now verified, so the banner cannot fire.
        #
        # Recorded here rather than silently dropped, because that leaves the banner as LATENT
        # code: a mechanism that claims to warn, which nothing now proves still works. It is kept
        # for the next control added ahead of its validator, and DR-26 records it as an open
        # limitation. Restoring an assertion for it would mean manufacturing a fake unverified
        # level, which tests the fixture rather than the framework.
        #
        # The positive direction below stays, and is now the stronger claim: at `full` - every
        # control this framework defines - the banner is silent because all of them are checked.
        result = gate_check(essential_src.replace(
            "conformance_level: essential", "conformance_level: full"))
        check(
            "no declared-not-checked banner at full: every control is now verified",
            "DECLARED, not checked" not in result.stdout,
            result.stdout[:400],
        )

        # ---- placeholder-scan exemptions: F16 / DR-22, and SP050 ----
        #
        # The exemption must be NARROW. Three of the four cases below exist to prove what it
        # does not suppress; only one proves what it does. An exemption that quietly disabled
        # the existence or non-emptiness checks would be the hole SP032 exists to close.
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\nowner: replace-me\n", encoding="utf-8"
        )
        exempted = essential_src.rstrip("\n") + (
            "\nplaceholder_scan_exemptions:\n"
            "  - artefact: docs/DEVELOPMENT_REGISTER.md\n"
            "    rationale: Documents the placeholder tokens themselves.\n"
        )
        result = gate_check(exempted)
        check(
            "a declared exemption suppresses the placeholder finding",
            "SP032" not in result.stdout,
            result.stdout[-400:],
        )
        check(
            "and the run says the control was narrowed, rather than staying silent",
            "exempt from the placeholder scan" in result.stdout,
            result.stdout[-400:],
        )

        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text("", encoding="utf-8")
        result = gate_check(exempted)
        check(
            "an exemption does NOT suppress the empty-artefact finding",
            result.returncode == 1 and "SP032" in result.stdout,
            result.stdout[-300:],
        )
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\nReal content.\n", encoding="utf-8"
        )

        stale = essential_src.rstrip("\n") + (
            "\nplaceholder_scan_exemptions:\n"
            "  - artefact: docs/NEVER_EXISTED.md\n"
            "    rationale: Probe.\n"
        )
        result = gate_check(stale)
        check(
            "an exemption naming an artefact that does not exist is rejected",
            result.returncode == 1 and "SP050" in result.stdout,
            result.stdout[-300:],
        )

        # ---- F25: the exemption's own rationale may quote what it describes ----
        #
        # An exemption must state WHY an artefact legitimately carries a placeholder token, which
        # means quoting it - and SP020 scanned every string in the profile, so declaring the
        # exemption failed the profile. The remedy for the defect could not be used without
        # causing it. Found in Plyego, unreachable from here: this repository's own exemptions
        # describe the tokens without reproducing them, so the trap was invisible from inside.
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\n| ACT-395 | field was always 'tbd' - RESOLVED | Closed |\n",
            encoding="utf-8",
        )
        quoting = essential_src.rstrip("\n") + (
            "\nplaceholder_scan_exemptions:\n"
            "  - artefact: docs/DEVELOPMENT_REGISTER.md\n"
            "    rationale: >-\n"
            "      ACT-395's title quotes the string 'tbd' because the defect it records WAS a\n"
            "      field containing that literal. The register is live work items, not a template.\n"
        )
        result = gate_check(quoting)
        check(
            "an exemption whose rationale quotes the token does not fail the profile",
            "SP020" not in result.stdout and "SP032" not in result.stdout,
            result.stdout[-500:],
        )

        # The three negative controls. An exclusion that swallowed the whole profile - or any
        # rationale anywhere in it - would pass the case above identically.
        for label, mutate in (
            ("a top-level field", lambda s: s.replace("owner: Named Owner", "owner: TODO")),
            ("a string inside a gate",
             lambda s: s.replace(
                 "description: Implementation work in the application source tree.",
                 "description: Implementation work in the application source tree. Scope TBD.")),
            ("a deferral's rationale",
             lambda s: s.replace("      rationale: >-\n", "      rationale: TODO - decide later\n",
                                 1)),
        ):
            probe = mutate(quoting)
            if probe == quoting:
                continue  # the fixture did not contain the shape; the other two still bind
            result = gate_check(probe)
            check(
                f"the profile scan still fires on {label}",
                "SP020" in result.stdout,
                result.stdout[-400:],
            )

        # ---- F26: SP032's remedy names the route out ----
        #
        # It read "A template is not a design policy" for every one of the nineteen gates, and
        # named no remedy at all - so an adopter meeting a legitimate mention had nothing to act
        # on, which is exactly what happened in Plyego.
        result = gate_check(essential_src)
        check(
            "SP032's placeholder remedy names the exemption route",
            "SP032" in result.stdout
            and "placeholder_scan_exemptions" in result.stdout
            and "design policy" not in result.stdout,
            result.stdout[-500:],
        )
        (gates / "docs" / "DEVELOPMENT_REGISTER.md").write_text(
            "# Register\n\nReal content.\n", encoding="utf-8"
        )

        # ---- the declared pin: SP048 and SP049 (DR-14, closing F7) ----
        #
        # Before these, adoption.framework_digest was shape-checked against 64 hex characters
        # and nothing else, while its name and description made it read as a verified pin. The
        # finding was not that a check was missing but that its absence was invisible.
        result = gate_check(
            essential_src.replace(f"framework_version: {FIXTURE_VERSION}", "framework_version: 0.0.1")
        )
        check(
            "a profile naming a version it was not installed from is rejected",
            result.returncode == 1 and "SP048" in result.stdout,
            result.stdout[-300:],
        )

        # Deliberately starts with a letter: a 64-character run of digits is parsed by YAML as
        # the integer 0, which fails the schema (SP016) before this check is ever reached.
        wrong_digest = "a" * 64
        result = gate_check(
            essential_src.replace(f"framework_digest: {FIXTURE_ANCHOR}", f"framework_digest: {wrong_digest}")
        )
        check(
            "a profile whose framework digest does not match the install record is rejected",
            result.returncode == 1 and "SP049" in result.stdout,
            result.stdout[-300:],
        )

        # An install record with no anchor must not read the same as one that matched. This is
        # the case an adopter hits after upgrading from an installer that predates DR-14.
        gate_record_path = gates / ".standards" / "INSTALL.json"
        gate_record = json.loads(gate_record_path.read_text(encoding="utf-8"))
        saved_anchor = gate_record.pop("framework_digest", None)
        gate_record_path.write_text(json.dumps(gate_record, indent=2), encoding="utf-8")
        result = gate_check(essential_src)
        check(
            "a declared digest with nothing to compare against is reported, not passed over",
            result.returncode == 1 and "SP049" in result.stdout,
            result.stdout[-300:],
        )
        gate_record["framework_digest"] = saved_anchor
        gate_record_path.write_text(json.dumps(gate_record, indent=2), encoding="utf-8")

        # The negative direction. Without it, three passing assertions would be equally
        # consistent with a check that fires on every profile.
        result = gate_check(essential_src)
        check(
            "a profile whose pin matches the install record raises neither SP048 nor SP049",
            "SP048" not in result.stdout and "SP049" not in result.stdout,
            result.stdout[-400:],
        )

        # ---- secret_hygiene: SP046 and SP047 (DR-18) ----
        #
        # Both directions pinned. This control is unusually good at looking fine while doing
        # nothing: in every failing case below the workflow is valid YAML, the scanner is
        # installed, and the job is green. That is the whole point of it, so a test suite
        # that only ever showed it passing would establish nothing.
        import yaml as _yaml

        scan_workflow = gates / ".github" / "workflows" / "secret-scan.yml"
        wired_workflow = scan_workflow.read_text(encoding="utf-8")

        def profile_with(mutate) -> str:
            data = _yaml.safe_load(essential_src)
            mutate(data["baseline_controls"]["secret_hygiene"])
            return _yaml.safe_dump(data, sort_keys=False)

        result = gate_check(profile_with(lambda h: h.pop("scanner", None)))
        check(
            "secret_hygiene declared with no scanner is rejected",
            result.returncode == 1 and "SP046" in result.stdout,
            result.stdout[-300:],
        )

        result = gate_check(
            profile_with(lambda h: h["scanner"].update({"wired_in": [".github/workflows/absent.yml"]}))
        )
        check(
            "a scanner wired to a file that does not exist is rejected",
            result.returncode == 1 and "SP046" in result.stdout,
            result.stdout[-300:],
        )

        # Present, valid, and mentions the scanner - but no step runs it. A mention in a
        # comment is not an invocation, and this is the case a naive grep would pass.
        scan_workflow.write_text(
            "name: Secret scan\n"
            "# TODO one day: wire gitleaks in here\n"
            "on: [push]\n"
            "jobs:\n"
            "  noop:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo nothing\n",
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a workflow that names the scanner but never runs it is rejected",
            result.returncode == 1 and "SP046" in result.stdout,
            result.stdout[-300:],
        )

        scan_workflow.write_text(
            wired_workflow.replace(
                "      - name: Run gitleaks\n",
                "      - name: Run gitleaks\n        continue-on-error: true\n",
            ),
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a scan step with continue-on-error is rejected",
            result.returncode == 1 and "SP047" in result.stdout,
            result.stdout[-300:],
        )

        # The observed failure this control exists for: the scanner runs, the report says
        # findings, and the exit code never reaches the job.
        scan_workflow.write_text(
            wired_workflow.replace(
                "        run: gitleaks detect --exit-code 1\n",
                "        run: gitleaks detect --exit-code 1 || true\n",
            ),
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a scan command that discards its exit code is rejected",
            result.returncode == 1 and "SP047" in result.stdout,
            result.stdout[-300:],
        )

        # `F160`, and the case above could not reach it: that command is ONE LINE. A long shell
        # command is conventionally written across continuations, and `SP047` read the block
        # line by line - so the line naming the scanner carried no neutralising token, the line
        # carrying one did not name the scanner, and a deliberately disarmed scan was invisible
        # to the check built to find it. Found on a real adopter's workflow.
        scan_workflow.write_text(
            wired_workflow.replace(
                "        run: gitleaks detect --exit-code 1\n",
                "        run: |\n"
                "          gitleaks detect \\\n"
                "            --source . \\\n"
                "            --exit-code 0 \\\n"
                "            --verbose\n",
            ),
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a scan disarmed across continuation lines is rejected (F160)",
            result.returncode == 1 and "SP047" in result.stdout,
            result.stdout[-300:],
        )

        # And the same shape ARMED must stay clean, or the check above is satisfied by anything
        # multi-line rather than by the disarming.
        scan_workflow.write_text(
            wired_workflow.replace(
                "        run: gitleaks detect --exit-code 1\n",
                "        run: |\n"
                "          gitleaks detect \\\n"
                "            --source . \\\n"
                "            --exit-code 1 \\\n"
                "            --verbose\n",
            ),
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "the same command armed, across the same lines, is accepted",
            "SP047" not in result.stdout,
            result.stdout[-300:],
        )

        # `F160`'s other half: a step that READS the report is not the scan command. The
        # scanner's name is in a filename here and the `|| echo 0` defaults a missing report to
        # zero - both legitimate, and both were reported as a scan discarding its exit code.
        scan_workflow.write_text(
            wired_workflow.replace(
                "        run: gitleaks detect --exit-code 1\n",
                "        run: gitleaks detect --exit-code 1\n"
                "      - name: Summarise findings\n"
                "        run: |\n"
                "          count=\"$(python3 -c \"import json; print(len(json.load(open('gitleaks-report.json'))))\" 2>/dev/null || echo 0)\"\n"
                "          echo \"gitleaks found $count finding(s)\"\n",
            ),
            encoding="utf-8",
        )
        result = gate_check(essential_src)
        check(
            "a step that reads the scanner's report is not a scan command (F160)",
            "SP047" not in result.stdout,
            result.stdout[-300:],
        )

        # The negative direction: a correctly wired scanner raises neither code. Without
        # this, every assertion above would still pass if the control fired unconditionally.
        scan_workflow.write_text(wired_workflow, encoding="utf-8")
        result = gate_check(essential_src)
        check(
            "a correctly wired scanner raises neither SP046 nor SP047",
            "SP046" not in result.stdout and "SP047" not in result.stdout,
            result.stdout[-400:],
        )

        result = gate_check(
            essential_src.replace(
                '- id: work_registration\n    status: required\n    effective_from: "2026-08-27"',
                "- id: work_registration\n    status: required",
            )
        )
        check(
            "a required gate with no effective date is rejected",
            result.returncode == 1 and "SP033" in result.stdout,
            result.stdout[-300:],
        )

        future = (today + _dt.timedelta(days=30)).isoformat()
        result = gate_check(
            essential_src.replace('effective_from: "2026-08-27"', f'effective_from: "{future}"', 1)
        )
        check(
            "a gate dated in the future is rejected as a disguised deferral",
            result.returncode == 1 and "SP033" in result.stdout,
            result.stdout[-300:],
        )

        # `standard` and `full` demand a decision on every catalogue gate.
        result = gate_check(
            essential_src.replace("conformance_level: essential", "conformance_level: standard")
        )
        check(
            "an incompletely declared catalogue is rejected at 'standard'",
            result.returncode == 1 and "SP029" in result.stdout,
            result.stdout[-300:],
        )

        # Where history cannot be read the check must say so rather than imply a pass.
        no_history = make_unusable_git_repo(tmp, "no-history")
        result = run(
            [str(PAYLOAD / "check_conformance.py"), "--repo", str(no_history)]
        )
        check(
            "an unusable Git directory is reported as not installed",
            result.returncode == 2 and "SP001" in result.stdout,  # exit 2 since DR-49
            result.stdout[-300:],
        )
        # Enumerated rather than derived, and it drifted the moment the installer gained new
        # destinations (DR-30 added .claude/rules/ and AGENTS.md). Kept explicit because this
        # fixture is deliberately NOT an install - it reconstructs one in a tree git cannot read -
        # but the list has to track what an install actually produces.
        shutil.copytree(repo / ".standards", no_history / ".standards")
        shutil.copytree(repo / ".github", no_history / ".github")
        shutil.copytree(repo / ".githooks", no_history / ".githooks")
        shutil.copytree(repo / ".agents", no_history / ".agents")
        shutil.copyfile(repo / "AGENTS.md", no_history / "AGENTS.md")
        (no_history / "governance").mkdir(parents=True)
        no_history_profile = no_history / "governance" / "application-profile.yaml"
        no_history_profile.write_text(essential_src, encoding="utf-8")
        seed_gate_artefacts(no_history, essential_src)
        result = verify(no_history, "--no-grace")
        check(
            "a passing repository without git history says the audit did not run",
            result.returncode == 0 and "absence of evidence" in result.stdout,
            result.stdout[-400:],
        )

        print("\nprerequisite gates - the interface floor")
        # A repository that builds screens cannot defer deciding how it builds them.
        standard_ui = essential_src.replace(
            "conformance_level: essential", "conformance_level: standard"
        )
        result = gate_check(standard_ui)
        check(
            "a UI repository at 'standard' must have the interface gates required",
            result.returncode == 1
            and "SP029" in result.stdout
            and "component_library" in result.stdout,
            result.stdout[-500:],
        )

        result = gate_check(
            standard_ui.replace("builds_user_interface: true", "builds_user_interface: false")
        )
        check(
            "declaring no UI while requiring an interface gate is contradictory",
            result.returncode == 1 and "SP037" in result.stdout,
            result.stdout[-500:],
        )

        result = gate_check(
            standard_ui.replace(
                "builds_user_interface: true\n", ""
            )
        )
        check(
            "a 'standard' profile that does not answer the UI question is rejected",
            result.returncode == 1 and "SP037" in result.stdout,
            result.stdout[-500:],
        )

        # not_applicable is the escape hatch, and it must not be available to a UI repo.
        result = gate_check(
            essential_src.replace(
                '  - id: design_authority\n    status: required\n    effective_from: "2026-08-27"',
                "  - id: design_authority\n    status: not_applicable\n"
                "    rationale: we would rather not think about it",
            )
        )
        check(
            "an interface gate cannot be not_applicable in a repository that builds a UI",
            result.returncode == 1 and "SP037" in result.stdout,
            result.stdout[-500:],
        )

        # The full example is the opposite case and must stay clean.
        result = gate_check(full_src)
        check(
            "a headless repository may decide all four interface gates not_applicable",
            "SP037" not in result.stdout,
            result.stdout[-500:],
        )

        print("\nprerequisite gates - pre-commit hook")
        pre_commit = make_git_repo(tmp, "pre-commit")
        install(pre_commit)
        hook_path = subprocess.run(
            ["git", "-C", str(pre_commit), "config", "--local", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        check("the installer activates core.hooksPath", hook_path == ".githooks", hook_path)
        hook_src = essential_src.replace(
            "enforcement: [history_audit, review]",
            "enforcement: [history_audit, local_hook, review]",
            1,
        ).replace('paths: ["src/**"]', 'paths: ["src"]', 1)
        (pre_commit / "governance" / "application-profile.yaml").write_text(
            hook_src, encoding="utf-8"
        )
        seed_gate_artefacts(pre_commit, hook_src)
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "update-index",
                "--chmod=+x",
                ".githooks/pre-commit",
            ],
            check=True,
        )
        hook_mode = subprocess.run(
            ["git", "-C", str(pre_commit), "ls-files", "--stage", "--", ".githooks/pre-commit"],
            capture_output=True,
            text=True,
        ).stdout.split()[0]
        check("the hook is staged as executable for portable clones", hook_mode == "100755", hook_mode)
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "adopt with local hook"],
            capture_output=True,
            text=True,
        )
        check("a conformant staged snapshot passes the hook", result.returncode == 0, result.stdout[-500:])

        register = pre_commit / "docs" / "DEVELOPMENT_REGISTER.md"
        register.unlink()
        (pre_commit / "src").mkdir(exist_ok=True)
        (pre_commit / "src" / "blocked.py").write_text("# gated work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "cross gate"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "the hook blocks a staged gate crossing without its precondition",
            result.returncode != 0 and "SP039" in hook_output,
            hook_output[-700:],
        )
        check(
            "the hook uses Git pathspec semantics for directory paths",
            "src/blocked.py" in hook_output,
            hook_output[-700:],
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "restore",
                "--staged",
                "docs/DEVELOPMENT_REGISTER.md",
                "src/blocked.py",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(pre_commit), "restore", "docs/DEVELOPMENT_REGISTER.md"],
            check=True,
        )
        (pre_commit / "src" / "blocked.py").unlink()

        # ── F176 / ACT-113 ──────────────────────────────────────────────────
        # A precondition artefact may legitimately CONTAIN a placeholder word:
        # an append-only decision log recording that some commit left `TODO`
        # markers is stating a fact, not carrying an unfilled slot. That is what
        # `placeholder_scan_exemptions` is for, and `check_prerequisites` has
        # honoured it since the mechanism was built. `check_staged_prerequisites`
        # did not, so the exemption was acknowledged as an advisory on every run
        # and ignored on the one path that blocks a commit.
        #
        # TWO cases, and BOTH are needed. The first alone passes on the broken
        # code (it blocks, which is what broken code does); the second alone
        # cannot tell a working exemption from a placeholder rule that never
        # fired. Together they discriminate.
        register_path = pre_commit / "docs" / "DEVELOPMENT_REGISTER.md"
        register_original = register_path.read_text(encoding="utf-8")
        register_path.write_text(
            register_original
            + "\n| 2026-09-19 | A 2026 commit left submit handlers stubbed with TODO markers. |\n",
            encoding="utf-8",
        )
        (pre_commit / "src").mkdir(exist_ok=True)
        (pre_commit / "src" / "gated.py").write_text("# gated work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "placeholder word, no exemption"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "a placeholder word in a precondition artefact still blocks when NOT declared exempt",
            result.returncode != 0 and "SP039" in hook_output,
            hook_output[-700:],
        )

        exempt_src = hook_src.replace(
            "prerequisites:",
            "placeholder_scan_exemptions:\n"
            "  - artefact: docs/DEVELOPMENT_REGISTER.md\n"
            "    rationale: >-\n"
            "      Append-only record. It quotes the token the scan looks for as a\n"
            "      historical fact, not as an unfilled template slot.\n"
            "prerequisites:",
            1,
        )
        (pre_commit / "governance" / "application-profile.yaml").write_text(
            exempt_src, encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "placeholder word, declared exempt"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "a DECLARED placeholder-scan exemption is honoured by the staged-prerequisite gate too",
            result.returncode == 0,
            hook_output[-900:],
        )

        # Put the fixture back the way the rest of this suite expects it.
        (pre_commit / "governance" / "application-profile.yaml").write_text(
            hook_src, encoding="utf-8"
        )
        register_path.write_text(register_original, encoding="utf-8")
        (pre_commit / "src" / "gated.py").unlink()
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "restore fixture"],
            capture_output=True,
            text=True,
        )

        checker = pre_commit / ".standards" / "check_conformance.py"
        checker_text = checker.read_text(encoding="utf-8")
        checker.write_text(checker_text + "\n# staged tamper\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(pre_commit), "add", ".standards/check_conformance.py"],
            check=True,
        )
        checker.write_text(checker_text, encoding="utf-8")
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "stage tampered checker"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "the hook rejects staged control tampering hidden by a valid working tree",
            result.returncode != 0 and "SP040" in hook_output,
            hook_output[-700:],
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "restore",
                "--staged",
                ".standards/check_conformance.py",
            ],
            check=True,
        )

        profile = pre_commit / "governance" / "application-profile.yaml"
        profile_text = profile.read_text(encoding="utf-8")
        profile.write_text("not: [valid\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(pre_commit), "add", "governance/application-profile.yaml"],
            check=True,
        )
        profile.write_text(profile_text, encoding="utf-8")
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "stage malformed profile"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "the hook rejects a malformed staged profile instead of using the working tree",
            result.returncode != 0 and "SP041" in hook_output,
            hook_output[-700:],
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "restore",
                "--staged",
                "governance/application-profile.yaml",
            ],
            check=True,
        )

        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "rm",
                "--cached",
                "docs/DEVELOPMENT_REGISTER.md",
            ],
            check=True,
            capture_output=True,
        )
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "remove staged prerequisite"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "the hook sees a staged prerequisite deletion hidden by a working copy",
            result.returncode != 0 and "SP032" in hook_output,
            hook_output[-700:],
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "restore",
                "--staged",
                "docs/DEVELOPMENT_REGISTER.md",
            ],
            check=True,
        )

        profile.write_text("not: [valid\n", encoding="utf-8")
        (pre_commit / "docs" / "staged-profile-test.md").write_text(
            "# Valid staged snapshot\n", encoding="utf-8"
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "add",
                "docs/staged-profile-test.md",
            ],
            check=True,
        )
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "commit valid staged snapshot"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "an invalid unstaged profile does not reject a valid staged snapshot",
            result.returncode == 0,
            hook_output[-700:],
        )
        profile.write_text(profile_text, encoding="utf-8")

        invalid_pathspec_profile = profile_text.replace(
            'paths: ["src"]',
            'paths: ["../outside"]',
            1,
        )
        profile.write_text(invalid_pathspec_profile, encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(pre_commit), "add", "governance/application-profile.yaml"],
            check=True,
        )
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "stage invalid pathspec"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "an invalid Git pathspec fails closed",
            result.returncode != 0 and "SP042" in hook_output,
            hook_output[-900:],
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "restore",
                "--staged",
                "governance/application-profile.yaml",
            ],
            check=True,
        )
        profile.write_text(profile_text, encoding="utf-8")

        register.unlink()
        (pre_commit / "src" / "bypassed.py").write_text("# bypassed gate\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(pre_commit), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "commit",
                "--no-verify",
                "-m",
                "bypass local gate",
            ],
            check=True,
            capture_output=True,
        )
        offender = subprocess.run(
            ["git", "-C", str(pre_commit), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        register.write_text("# Register\n\nRestored after bypass.\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(pre_commit), "add", "docs/DEVELOPMENT_REGISTER.md"],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "commit",
                "--no-verify",
                "-m",
                "restore prerequisite",
            ],
            check=True,
            capture_output=True,
        )
        untracked_exception = pre_commit / "governance" / "exceptions" / "GX-untracked.yaml"
        untracked_exception.parent.mkdir(parents=True, exist_ok=True)
        untracked_exception.write_text(
            "gate_id: work_registration\n"
            f"commits: [{offender}]\n"
            "owner: Named Owner\n"
            "rationale: This record is deliberately not staged.\n",
            encoding="utf-8",
        )
        (pre_commit / "docs" / "exception-probe.md").write_text(
            "# Probe\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "-C", str(pre_commit), "add", "docs/exception-probe.md"],
            check=True,
        )
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "probe unstaged exception"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "an unstaged exception cannot suppress a historical gate finding",
            "SP035" in hook_output and "PASS - all conformance checks satisfied." not in hook_output,
            hook_output[-900:],
        )

        untracked_exception.write_text(
            untracked_exception.read_text(encoding="utf-8") + "unexpected: true\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(pre_commit),
                "add",
                "governance/exceptions/GX-untracked.yaml",
            ],
            check=True,
        )
        result = subprocess.run(
            ["git", "-C", str(pre_commit), "commit", "-m", "stage invalid exception"],
            capture_output=True,
            text=True,
        )
        hook_output = result.stdout + result.stderr
        check(
            "a schema-invalid staged exception provides no coverage",
            result.returncode != 0 and "SP043" in hook_output and "SP035" in hook_output,
            hook_output[-1100:],
        )

        full_hook = make_git_repo(tmp, "full-hook")
        install(full_hook)
        full_hook_profile = read_example("application-profile.full.example.yaml")
        (full_hook / "governance" / "application-profile.yaml").write_text(
            full_hook_profile, encoding="utf-8"
        )
        seed_gate_artefacts(full_hook, full_hook_profile)
        result = verify(full_hook, "--no-grace")
        check(
            "the full worked example passes with the installed hook active",
            result.returncode == 0 and "SP038" not in result.stdout,
            result.stdout[-700:],
        )

        # ---- F29 / DR-30: the instructions must land where each agent actually reads them ----
        #
        # They were emitted only as .github/instructions/*.instructions.md - GitHub Copilot's
        # format. Claude Code loads CLAUDE.md, .claude/CLAUDE.md and .claude/rules/*.md, and
        # nothing under .github/. So every adopter using Claude Code received 501 lines of
        # governance instruction that were never loaded, and so did THIS repository, which had no
        # CLAUDE.md at all for its entire development.
        emitted = make_git_repo(tmp, "emitters")
        install(emitted)
        rules = sorted((emitted / ".agents" / "rules").glob("surfaceplate-*.md"))
        copilot = sorted((emitted / ".github" / "instructions").glob("*.instructions.md"))
        # Derived from the authored source rather than restated as a literal. This read
        # `len(rules) == 6 and len(copilot) == 6` until `ACT-065` added a seventh document, and a
        # hard-coded count fails on the one change it should be silent about - a new instruction -
        # while staying silent on the one it should catch, an authored document that never
        # reaches a channel. Counting the inputs and requiring every one to arrive at both
        # destinations tests the property the emitter actually promises (`DR-30`: one body,
        # several emitters), and needs no edit when the set changes again.
        authored = sorted((PAYLOAD / "standard" / "topics").glob("*.md"))
        check(
            "every authored instruction is emitted for .agents/ as well as Copilot",
            len(rules) == len(authored) and len(copilot) == len(authored),
            f"{len(authored)} authored, {len(rules)} rules, {len(copilot)} copilot files",
        )
        check(
            "and each is emitted under the name its agent looks for",
            {p.stem.removeprefix("surfaceplate-") for p in rules}
            == {p.stem for p in authored}
            == {p.name.removesuffix(".instructions.md") for p in copilot},
            f"authored={sorted(p.stem for p in authored)}",
        )

        def body_of(path: Path) -> str:
            text = path.read_text(encoding="utf-8")
            return text.split("---", 2)[2] if text.startswith("---") else text

        check(
            "and both forms carry the identical body from one canonical source",
            all(
                body_of(rule) == body_of(emitted / ".github" / "instructions"
                                         / f"{rule.stem.removeprefix('surfaceplate-')}"
                                           ".instructions.md")
                for rule in rules
            ),
            str([r.name for r in rules]),
        )

        # The regression guard. An emitter that changed Copilot's form while adding Claude's
        # would break every existing adopter on upgrade, and every assertion above would still
        # pass - so the front-matter key is asserted directly.
        check(
            "the Copilot form still uses applyTo, unchanged",
            all("applyTo:" in f.read_text(encoding="utf-8") for f in copilot),
            copilot[0].read_text(encoding="utf-8")[:120],
        )

        check(
            "AGENTS.md is created and carries the managed block",
            (emitted / "AGENTS.md").is_file()
            and "BEGIN SURFACEPLATE" in (emitted / "AGENTS.md").read_text(encoding="utf-8"),
            "",
        )
        check(
            "and CLAUDE.md is never written - that file belongs to the adopter",
            not (emitted / "CLAUDE.md").exists(),
            "",
        )

        # NEGATIVE CONTROL. An emitter that simply overwrote agent files would pass everything
        # above. Plyego's AGENTS.md is 293 lines of its own conventions; losing them silently is
        # the failure this mechanism exists to avoid.
        owned = make_git_repo(tmp, "owns-agents")
        (owned / "AGENTS.md").write_text(
            "# The adopter's own conventions\n\nProbe controls before trusting a negative.\n",
            encoding="utf-8")
        (owned / "CLAUDE.md").write_text("@AGENTS.md\n\n## Local\nMy own notes.\n",
                                         encoding="utf-8")
        install(owned)
        agents_text = (owned / "AGENTS.md").read_text(encoding="utf-8")
        check(
            "an adopter's own AGENTS.md content survives, with the block appended",
            "Probe controls before trusting a negative." in agents_text
            and agents_text.count("BEGIN SURFACEPLATE") == 1,
            agents_text[:200],
        )
        check(
            "and their CLAUDE.md is left exactly as it was",
            (owned / "CLAUDE.md").read_text(encoding="utf-8")
            == "@AGENTS.md\n\n## Local\nMy own notes.\n",
            (owned / "CLAUDE.md").read_text(encoding="utf-8"),
        )

        install(owned)
        check(
            "re-installing refreshes the block rather than duplicating it",
            (owned / "AGENTS.md").read_text(encoding="utf-8").count("BEGIN SURFACEPLATE") == 1,
            "",
        )

        tampered = (owned / "AGENTS.md").read_text(encoding="utf-8").replace(
            "BEGIN SURFACEPLATE -->", "BEGIN SURFACEPLATE -->\nSmuggled line.")
        (owned / "AGENTS.md").write_text(tampered, encoding="utf-8")
        owned_profile = read_example("application-profile.essential.example.yaml")
        (owned / "governance" / "application-profile.yaml").write_text(
            owned_profile, encoding="utf-8")
        seed_gate_artefacts(owned, owned_profile)
        result = verify(owned)
        check(
            "an edited block in AGENTS.md is detected",
            "SP008" in result.stdout and "AGENTS.md" in result.stdout,
            result.stdout[-400:],
        )

        # ---- F27 / F28: declining the hook, and what SP038 actually establishes ----
        #
        # The installer refused outright in any repository with an existing hook system, while
        # the standard has always permitted one: SP038 fires only when a gate CLAIMS local_hook.
        # Two parts of one framework disagreeing about the same obligation.
        foreign_hooks = tmp / "foreign-hooks"
        foreign_hooks.mkdir(parents=True, exist_ok=True)
        adopters_hook = foreign_hooks / "pre-commit"
        adopters_hook.write_text("#!/bin/sh\necho \"the adopter's own hook ran\"\n",
                                 encoding="utf-8")
        adopters_hook.chmod(0o755)

        declined = make_git_repo(tmp, "hooks-declined")
        subprocess.run(["git", "-C", str(declined), "config", "core.hooksPath",
                        str(foreign_hooks)], capture_output=True)

        blocked = run([str(INSTALLER), "--target", str(declined)])
        check(
            "the default install still refuses a foreign hooks path, and writes nothing",
            blocked.returncode == 4
            and not (declined / ".standards").exists()
            and not (declined / ".githooks").exists(),
            (blocked.stdout + blocked.stderr)[-400:],
        )
        check(
            "and the refusal now names the third route",
            "--no-hooks" in blocked.stdout,
            blocked.stdout[-500:],
        )

        allowed = run([str(INSTALLER), "--target", str(declined), "--no-hooks"])
        hooks_path = subprocess.run(
            ["git", "-C", str(declined), "config", "--get", "core.hooksPath"],
            capture_output=True, text=True).stdout.strip()
        record = read_record(declined)
        check(
            "--no-hooks installs, leaves core.hooksPath alone, and ships no .githooks",
            allowed.returncode == 0
            and hooks_path == str(foreign_hooks)
            and not (declined / ".githooks").exists()
            and not any("githooks" in rel for rel in record["files"])
            and record.get("executable_files") == [],
            (allowed.stdout + allowed.stderr)[-500:],
        )
        check(
            "and the declination is recorded rather than silent",
            record.get("hooks") == "declined",
            str(sorted(record))[:300],
        )
        # Found exercising --no-hooks against a real repository for the first time (ACT-024):
        # the "Next steps" block told every install to activate and rely on a hook, even when
        # none was written - unreachable from surfaceplate's own self-check, which never
        # installs with --no-hooks on itself.
        check(
            "--no-hooks next-steps names history_audit and review, not a hook to activate",
            "history_audit and review" in allowed.stdout
            and "git update-index --chmod" not in allowed.stdout
            and "pre-commit hook checks staged" not in allowed.stdout,
            allowed.stdout[-600:],
        )

        # The essential example claims no local_hook, which is what a repository relying on
        # history_audit and review looks like. Used as-is.
        declined_profile = read_example("application-profile.essential.example.yaml")
        (declined / "governance" / "application-profile.yaml").write_text(
            declined_profile, encoding="utf-8")
        seed_gate_artefacts(declined, declined_profile)
        result = verify(declined, "--no-grace")
        check(
            "a repository that declined the hook passes, and the run says so",
            # The advisory NAMES SP038, so the finding marker is what must be absent - matching
            # the bare code here would fail against the very line being asserted present.
            "declined at install" in result.stdout and "[SP038]" not in result.stdout,
            result.stdout[-600:],
        )

        # F28. SP038 asked only whether SOME executable pre-commit existed in the active hooks
        # directory - so the adopter's own unrelated hook satisfied a local_hook claim, and the
        # finding's negative result established "a hook exists" rather than "the conformance
        # check runs before commit". Both remaining failure modes are asserted here.
        claiming = declined_profile.replace(
            "enforcement: [history_audit, review]",
            "enforcement: [history_audit, local_hook, review]", 1)
        (declined / "governance" / "application-profile.yaml").write_text(
            claiming, encoding="utf-8")
        result = verify(declined, "--no-grace")
        check(
            "claiming local_hook after declining is caught, though a hook is present",
            "[SP038]" in result.stdout and "declined at install" in result.stdout,
            result.stdout[-600:],
        )

        foreign = make_git_repo(tmp, "foreign-hook")
        install(foreign)
        subprocess.run(["git", "-C", str(foreign), "config", "core.hooksPath",
                        str(foreign_hooks)], capture_output=True)
        foreign_profile = claiming
        (foreign / "governance" / "application-profile.yaml").write_text(
            foreign_profile, encoding="utf-8")
        seed_gate_artefacts(foreign, foreign_profile)
        result = verify(foreign, "--no-grace")
        check(
            "an unrelated pre-commit hook does not satisfy a local_hook claim",
            "[SP038]" in result.stdout
            and "is not the hook this standard installed" in result.stdout,
            result.stdout[-700:],
        )

        # SP055's tracking branch, which needs a REAL repository - the gates fixture above has
        # only a fake .git directory, so git_available() is false there and this path is dead.
        # The pass above is therefore also pattern C's strongest negative control: four registers,
        # one of them holding a genuine record, all tracked, on a repository git can actually read.
        #
        # Asked per record rather than of the directory, because git does not track empty
        # directories: demanding the directory itself would make an empty register impossible and
        # force exactly the fabrication this control refuses to incentivise.
        untracked = full_hook / "governance" / "overrides" / "untracked.yaml"
        untracked.write_text(
            read_example("override-record.approved.example.yaml"), encoding="utf-8")
        result = verify(full_hook, "--no-grace")
        check(
            "a register holding an untracked record is rejected",
            "SP055" in result.stdout,
            result.stdout[-400:],
        )
        untracked.unlink()

        print("\nprerequisite gates - history audit")

        def git_repo(name: str) -> Path | None:
            path = tmp / name
            path.mkdir(parents=True)
            for args in (
                ["init", "-q"],
                ["config", "user.email", "harness@example.invalid"],
                ["config", "user.name", "Harness"],
                ["config", "commit.gpgsign", "false"],
            ):
                if subprocess.run(
                    ["git", "-C", str(path), *args], capture_output=True, text=True
                ).returncode != 0:
                    return None
            return path

        def commit(path: Path, message: str) -> None:
            subprocess.run(["git", "-C", str(path), "add", "-A"], capture_output=True)
            subprocess.run(
                ["git", "-C", str(path), "commit", "--no-verify", "-q", "-m", message],
                capture_output=True,
            )

        history = git_repo("history")
        if history is None:
            check("git is available for the history audit", False, "git init failed")
        else:
            install(history)
            gate_src = essential_src.replace(
                'effective_from: "2026-08-27"',
                f'effective_from: "{(today - _dt.timedelta(days=30)).isoformat()}"',
            )
            (history / "governance" / "application-profile.yaml").write_text(
                gate_src, encoding="utf-8"
            )
            seed_gate_artefacts(history, gate_src)
            commit(history, "adopt the standard with its gates")

            # A commit that crosses the gate while its precondition exists is compliant.
            (history / "src").mkdir(exist_ok=True)
            (history / "src" / "ok.py").write_text("# registered work\n", encoding="utf-8")
            commit(history, "implement registered work")
            result = verify(history, "--no-grace")
            check(
                "a gated change made after the precondition existed passes",
                result.returncode == 0,
                result.stdout[-400:],
            )

            # Remove the precondition, then cross the gate anyway. The commit is permanent
            # evidence, so no later repair can make this state pass.
            register = history / "docs" / "DEVELOPMENT_REGISTER.md"
            register.unlink()
            (history / "src" / "unregistered.py").write_text("# unregistered\n", encoding="utf-8")
            commit(history, "implement unregistered work")
            register.parent.mkdir(parents=True, exist_ok=True)
            register.write_text("# Register\n\nRestored after the fact.\n", encoding="utf-8")
            commit(history, "restore the register")
            result = verify(history, "--no-grace")
            check(
                "a gated change made while the precondition was absent is caught",
                result.returncode == 1 and "SP035" in result.stdout,
                result.stdout[-400:],
            )
            check(
                "and the offending commit is named",
                "unregistered work" in result.stdout,
                result.stdout[-400:],
            )

            # An exception record is the legitimate escape hatch, and leaves a mark.
            offender = subprocess.run(
                ["git", "-C", str(history), "log", "--format=%H", "-1", "--grep", "implement unregistered work"],
                capture_output=True, text=True,
            ).stdout.strip()
            exceptions_dir = history / "governance" / "exceptions"
            exceptions_dir.mkdir(parents=True, exist_ok=True)
            # Quoted (F33): an abbreviated SHA that happens to be all digits - no a-f - parses
            # as a YAML integer unquoted, and schema validation correctly rejects it as not a
            # string. Unquoted here, this test intermittently (~1 run in 40) drew exactly such
            # a SHA and failed for a reason that had nothing to do with what it was testing -
            # the same trap governance/exceptions/GX-0001.yaml's own comment already documented,
            # which never reached this file. Quoting tests the mechanism as the template now
            # teaches it, rather than occasionally testing an unrelated failure mode by chance.
            (exceptions_dir / "GX-0001.yaml").write_text(
                "gate_id: work_registration\n"
                f'commits: ["{offender[:7]}"]\n'
                "owner: Named Owner\n"
                "rationale: >-\n"
                "  Emergency production fix made before the register entry was raised.\n"
                "  The entry was raised retrospectively and the sequence is recorded here.\n",
                encoding="utf-8",
            )
            commit(history, "record gate exception GX-0001")
            result = verify(history, "--no-grace")
            check(
                "a recorded seven-character exception SHA resolves and clears the violation",
                result.returncode == 0,
                result.stdout[-400:],
            )

            # F33, deterministic: an exception naming an unquoted, all-digit commit is invalid
            # for a reason a bare jsonschema message does not explain. Independent of git's own
            # SHA randomness, unlike the probe above - this writes the failure mode directly.
            digit_repo = git_repo("digit-only-sha")
            if digit_repo is not None:
                install(digit_repo)
                (digit_repo / "governance" / "exceptions").mkdir(parents=True, exist_ok=True)
                (digit_repo / "governance" / "exceptions" / "GX-DIGIT.yaml").write_text(
                    "gate_id: work_registration\n"
                    "commits: [1234567]\n"
                    "owner: Named Owner\n"
                    "rationale: >-\n"
                    "  Deliberately unquoted to exercise the digit-only-SHA hint (F33).\n",
                    encoding="utf-8",
                )
                commit(digit_repo, "add an unquoted digit-only exception")
                result = verify(digit_repo)
                check(
                    "an unquoted all-digit commit is caught by SP043",
                    "SP043" in result.stdout and "not of type" in result.stdout,
                    result.stdout[-500:],
                )
                check(
                    "and the fix explains why, not just that it failed",
                    "parses as a YAML number unless quoted" in result.stdout,
                    result.stdout[-500:],
                )

            # Moving effective_from forward would erase the violation silently. It is the
            # one way this control could be gamed from inside, so it is never graced.
            moved = git_repo("moved")
            if moved is not None:
                install(moved)
                original = essential_src.replace(
                    'effective_from: "2026-08-27"',
                    f'effective_from: "{(today - _dt.timedelta(days=60)).isoformat()}"',
                )
                (moved / "governance" / "application-profile.yaml").write_text(
                    original, encoding="utf-8"
                )
                seed_gate_artefacts(moved, original)
                commit(moved, "adopt with gates effective 60 days ago")
                (moved / "governance" / "application-profile.yaml").write_text(
                    essential_src.replace(
                        'effective_from: "2026-08-27"',
                        f'effective_from: "{(today - _dt.timedelta(days=1)).isoformat()}"',
                    ),
                    encoding="utf-8",
                )
                commit(moved, "quietly move the gate forward")
                result = verify(moved)
                check(
                    "moving effective_from forward is rejected even inside grace",
                    result.returncode == 1 and "SP034" in result.stdout,
                    result.stdout[-400:],
                )
                # `F92`: an instant later on the same day as the earliest declared date is a
                # forward move by the rule, and the message printed both as bare dates, so it
                # read "2026-09-02 was previously 2026-09-02". Each value as declared.
                instant = f"{(today - _dt.timedelta(days=60)).isoformat()}T18:00:00+00:00"
                (moved / "governance" / "application-profile.yaml").write_text(
                    essential_src.replace('effective_from: "2026-08-27"', f'effective_from: "{instant}"'),
                    encoding="utf-8",
                )
                commit(moved, "the same day, later")
                result = verify(moved)
                check(
                    "a later instant on the earliest day still fires SP034, and the message shows the instant as declared",
                    result.returncode == 1 and "SP034" in result.stdout and f"effective_from is {instant}" in result.stdout,
                    result.stdout[-500:],
                )

        # --- F30: a renamed precondition artefact ---------------------------------------------
        # The audit resolved the artefact at its CURRENT path and asked whether that path existed
        # in each historical commit, so renaming a file - without changing a word of it -
        # retroactively reported every earlier commit as having crossed the gate uncovered. It
        # fired twice in this repository, on renames it chose for its own good reasons.
        renamed = git_repo("renamed-artefact")
        if renamed is None:
            check("git is available for the rename audit", False, "git init failed")
        else:
            install(renamed)
            gate_src = essential_src.replace(
                'effective_from: "2026-08-27"',
                f'effective_from: "{(today - _dt.timedelta(days=30)).isoformat()}"',
            )
            (renamed / "governance" / "application-profile.yaml").write_text(gate_src, encoding="utf-8")
            seed_gate_artefacts(renamed, gate_src)
            commit(renamed, "adopt the standard")

            (renamed / "src").mkdir(exist_ok=True)
            (renamed / "src" / "work.py").write_text("# registered work\n", encoding="utf-8")
            commit(renamed, "implement registered work, precondition in place")

            # The rename. Nothing about the gate's substance changes; only the path does.
            subprocess.run(
                ["git", "-C", str(renamed), "mv",
                 "docs/DEVELOPMENT_REGISTER.md", "docs/ACTIVITY_REGISTER.md"],
                capture_output=True,
            )
            moved_src = gate_src.replace(
                "docs/DEVELOPMENT_REGISTER.md", "docs/ACTIVITY_REGISTER.md"
            )
            (renamed / "governance" / "application-profile.yaml").write_text(moved_src, encoding="utf-8")
            commit(renamed, "rename the register, changing nothing about the gate")

            result = verify(renamed, "--no-grace")
            check(
                "renaming a precondition artefact does not retroactively fail its own history",
                result.returncode == 0,
                result.stdout[-700:],
            )
            check(
                "and the rename it followed is stated on the run, not silently trusted",
                "ACTIVITY_REGISTER" in result.stdout and "DEVELOPMENT_REGISTER" in result.stdout,
                result.stdout[-700:],
            )

            # Negative control: a real violation after the rename is still caught. Following a
            # rename must remove false positives only - never hide a commit that genuinely
            # crossed the gate with nothing in place.
            (renamed / "docs" / "ACTIVITY_REGISTER.md").unlink()
            (renamed / "src" / "sneaky.py").write_text("# unregistered\n", encoding="utf-8")
            commit(renamed, "implement unregistered work after the rename")
            (renamed / "docs" / "ACTIVITY_REGISTER.md").write_text("# Register\n", encoding="utf-8")
            commit(renamed, "restore the register")
            result = verify(renamed, "--no-grace")
            check(
                "a genuine violation after a rename is still caught",
                result.returncode == 1 and "SP035" in result.stdout,
                result.stdout[-500:],
            )
            check(
                "and it names the commit that actually crossed the gate",
                "unregistered work after the rename" in result.stdout,
                result.stdout[-500:],
            )

        print("\nstale control removal")
        stale = make_repo(tmp, "stale")
        install(stale)
        record = read_record(stale)
        ghost = ".github/skills/retired-skill/SKILL.md"
        (stale / ".github/skills/retired-skill").mkdir(parents=True)
        (stale / ghost).write_text("# retired\n", encoding="utf-8")
        record["files"][ghost] = "0" * 64
        write_record(stale, record)
        result = install(stale)
        check("a control dropped from the standard is removed", not (stale / ghost).is_file())
        check("and the removal is reported", "no longer part of the standard" in result.stdout)

        # `F151`: declining an agent channel is not the same event as a control leaving the
        # standard, and the installer said it was. It also left the directories behind.
        print("\nF151: declining an agent channel")
        channel = make_repo(tmp, "channel")
        install(channel)
        before = len(list((channel / ".agents").rglob("*.md")))
        (channel / ".agents" / "NOTES.md").write_text("mine\n", encoding="utf-8")
        (channel / ".agents" / "skills" / "ours").mkdir(parents=True, exist_ok=True)
        (channel / ".agents" / "skills" / "ours" / "SKILL.md").write_text("mine\n", encoding="utf-8")
        result = install(channel, "--agents", "copilot")
        check("declining a channel leaves the installer succeeding", result.returncode == 0,
              result.stdout[-300:] + result.stderr[-300:])
        check("it removes that channel's files", before > 0 and not list((channel / ".agents").glob("rules/surfaceplate-*.md")))
        check(
            "and says the CHANNEL went, not that the standard dropped them",
            "this agent channel is no longer installed here" in result.stdout
            and "no longer part of the standard" not in result.stdout,
            result.stdout[-400:],
        )
        check(
            "no empty directory is left behind",
            not [d for d in (channel / ".agents").rglob("*") if d.is_dir() and not any(d.iterdir())],
            str([str(d) for d in (channel / ".agents").rglob("*") if d.is_dir() and not any(d.iterdir())]),
        )
        # BOTH DIRECTIONS: pruning that took the adopter's own content would be far worse than
        # the litter it removes.
        check("the adopter's own files survive the pruning",
              (channel / ".agents" / "NOTES.md").is_file()
              and (channel / ".agents" / "skills" / "ours" / "SKILL.md").is_file())

        # `F157` / `DR-84`: SP038's three states. A claim it cannot check in CI would have failed
        # every claiming adopter's build 30 days after install, because SP038 is graceable.
        print("\nF157: SP038 reports only what it can establish")
        # A REAL git repository: the three states are about what Git resolves as its hooks path,
        # which `make_repo`'s stub `.git` directory cannot answer for.
        hooks_repo = make_git_repo(tmp, "hookstates")
        install(hooks_repo)
        profile = hooks_repo / "governance" / "application-profile.yaml"
        text = profile.read_text(encoding="utf-8")
        profile.write_text(
            text.replace("[history_audit, review]", "[history_audit, local_hook, review]"),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(hooks_repo), "add", "-A"], check=True)
        # `--no-verify`: the installer has just put its own gate in this repository's hooks path,
        # and that gate refuses a commit whose profile does not yet conform. The fixture is
        # deliberately mid-adoption, so the hook is right to refuse and the commit is not the
        # thing under test.
        subprocess.run(["git", "-C", str(hooks_repo), "commit", "--no-verify", "-qm", "claim local_hook"],
                       check=True, capture_output=True)
        claimed = "local_hook" in profile.read_text(encoding="utf-8")
        check("the fixture actually claims local_hook - otherwise this proves nothing", claimed)

        def verdict(repo: Path) -> str:
            # Inherits the environment deliberately: `main()` already neutralises the developer's
            # global Git config for the whole run, and without that a machine with its own
            # `core.hooksPath` would make this fixture see a foreign hook rather than none - the
            # answer would be a property of who ran the test, not of the repository.
            out = subprocess.run(
                [sys.executable, str(PAYLOAD / "check_conformance.py"), "--repo", str(repo), "--no-grace"],
                capture_output=True, text=True,
            )
            return out.stdout + out.stderr

        # The resolved hooks path is PINNED to a directory this test owns, rather than unset and
        # left to whatever the run's shared Git config happens to hold by now. An earlier scenario
        # in this suite sets `core.hooksPath` genuinely, and inheriting it would make these three
        # states a property of test ordering instead of the repository - which is the same mistake
        # `topics/11-concurrency.md` warns about: establish what actually runs by reading the
        # resolved path, never by assuming a default.
        hooks_dir = hooks_repo / ".probe-hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook = hooks_dir / "pre-commit"
        subprocess.run(["git", "-C", str(hooks_repo), "config", "--local", "core.hooksPath",
                        str(hooks_dir)], check=True, capture_output=True)
        if hook.exists():
            hook.unlink()
        absent = verdict(hooks_repo)

        def sp038_line(text: str) -> str:
            """The line the assertion is ABOUT - not the last 300 characters of a long report,
            which is what this printed first and why three wrong guesses followed it."""
            return next((ln.strip() for ln in text.splitlines() if "SP038" in ln), "(no SP038)")

        # `[SP038]`, not `SP038`: the ADVISORY names the code too, in the sentence explaining that
        # a hook which is present and does not reach the gate is still reported. A bare substring
        # matched the help text and read it as the finding.
        check("nothing at the resolved path is NOT a finding (a fresh clone is what CI checks out)",
              "[SP038]" not in absent, sp038_line(absent))
        check("and it is reported on the run, so the control is not silently skipped",
              "cannot establish" in absent, absent[-300:])

        # BOTH DIRECTIONS: a hook that IS there and does not reach the gate is a real negative.
        hook.write_text("#!/bin/sh\necho 'I never run the gate'\nexit 0\n", encoding="utf-8")
        hook.chmod(0o755)
        foreign = verdict(hooks_repo)
        check("a hook that does not reach the gate is still SP038", "[SP038]" in foreign,
              sp038_line(foreign))

        # `ACT-100`: the prompt is about to be pasted into a third party's service, so what it
        # leaves out matters as much as what it says - and the contract it carries is the feature.
        print("\nACT-100: the agent prompt")

        # Run as a SUBPROCESS, the way an adopter runs it. `assist` reads `surfaceplate.adopt`,
        # and `adopt/plan.py` imports `surfaceplate.rules` absolutely - so the wizard package has
        # no flat form and this module cannot be imported the way the payload modules above are.
        # Invoking the command is also the better test: it exercises the CLI wiring too.
        def agent_prompt(repo: Path, *extra: str) -> str:
            out = subprocess.run(
                [sys.executable, "-m", "surfaceplate.cli", "agent-prompt", "--target", str(repo), *extra],
                capture_output=True, text=True, cwd=str(ROOT),
                env={**os.environ, "PYTHONPATH": str(ROOT)},
            )
            assert out.returncode == 0, out.stdout + out.stderr
            return out.stdout

        prompt_repo = make_git_repo(tmp, "promptable")
        (prompt_repo / "src.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(prompt_repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(prompt_repo), "commit", "-qm", "fixture"], check=True,
                       capture_output=True)
        text = agent_prompt(prompt_repo)

        # Redaction, the same assertion `doctor --report` already carries, on the new output.
        for probe, what in (
            (str(prompt_repo.resolve()), "the repository path"),
            (str(Path.home()), "the home directory"),
            (os.environ.get("USER") or os.environ.get("USERNAME") or "", "the username"),
        ):
            if not probe:
                continue
            check(f"the prompt does not leak {what}", probe not in text, f"found {probe!r}")

        # The contract IS the feature. Asserted by its rules rather than by a word count, so
        # rewording the prose cannot quietly remove a prohibition.
        for rule in ("MUST NOT", "needs-human", "choose a conformance level"):
            check(f"the prompt states the rule about {rule!r}", rule in text, "missing")

        # `core/CONFORMANCE_LEVELS.md`: the level "is not derived automatically from the stack".
        # The prompt asks the two questions and must NOT answer them - naming a level here would
        # be the exact substitution the whole command exists to prevent.
        lowered = text.lower()
        for phrase in ("recommended level", "i recommend", "you should choose"):
            check(f"the prompt does not recommend a level ({phrase!r})", phrase not in lowered,
                  f"found {phrase!r}")

        # It must work at BOTH ends of the range: a repository that has never adopted, and one
        # that has. Without the second, the installed branch is never rendered.
        check("it renders for a repository that has never adopted",
              "not installed here yet" in text, text[:200])
        install(prompt_repo)
        after = agent_prompt(prompt_repo, "--register", "advanced")
        check("and for one that has, naming the installed version",
              "is installed" in after and "not installed here yet" not in after, after[:200])
        check("and the chosen register reaches the agent's instructions",
              "advanced register" in after, after[-600:])

        # `F149`: `doctor` and `doctor --report` died on an ASCII stdout - and `doctor --report`
        # is the command `SUPPORT.md` names for reporting a problem, so the diagnostic failed
        # exactly where it was needed.
        print("\nF149: a narrow terminal")
        narrow = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONCOERCECLOCALE": "0",
                  "PYTHONUTF8": "0", "LANG": "C", "LC_ALL": "C"}
        for mode in ([], ["--report"]):
            # NOT `run` - `main()` already binds that name to a helper it uses further down, and
            # assigning to it here shadowed the function for the rest of the suite.
            probe = subprocess.run(
                [sys.executable, "-m", "surfaceplate.cli", "doctor", *mode, "--repo", str(stale)],
                capture_output=True, text=True, env=narrow, cwd=str(ROOT),
            )
            label = "doctor --report" if mode else "doctor"
            check(f"{label} survives an ASCII stdout", "UnicodeEncodeError" not in probe.stderr,
                  probe.stderr[-200:])
            check(f"{label} still produces its report", bool(probe.stdout.strip()), probe.stderr[-200:])

    print()
    if FAILURES:
        print(f"INSTALL_CONFORMANCE=FAIL  ({len(FAILURES)} failed, {PASSES} passed)")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print(f"INSTALL_CONFORMANCE=PASS  ({PASSES} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
