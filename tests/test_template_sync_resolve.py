"""template-sync-resolve.sh installs the claude CLI only when the model tier runs.

The resolver's ladder shells out to `claude`, which the runner image does not provide. The
install runs inside the model tier, so a sync that mergiraf settles, or that has
no login, never depends on an npm download. A failed install costs the model
tier alone: the script still exits 0 and reports the file unresolved, so the
marker gate restores it instead of the whole resolve step being skipped.

The script and its lib/ run from a scratch copy, with a stub mergiraf and a stub
resolver (its install-claude-cli.sh, lib.sh and run-ladder.py), so each tier's
choice is observed without a network or a model.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._helpers import REPO_ROOT

SCRIPTS = REPO_ROOT / ".github" / "scripts"
CONFLICTED = "<<<<<<< local\nmine\n=======\ntheirs\n>>>>>>> template\n"

STUB_INSTALLER = """#!/usr/bin/env bash
echo install >>"$CALLS"
exit "$INSTALL_EXIT"
"""
STUB_MERGIRAF = """#!/usr/bin/env bash
echo merged
"""
# The real lib.sh defines its functions behind the load-once flag that the
# template's own shared-names.bash also sets.
STUB_RESOLVER_LIB = """[[ -n "${_SHARED_NAMES_SOURCED:-}" ]] && return 0
harness_unwritable_matches() {
  printf '%s\\n' "$@" | grep '^\\.claude/' || true
}
"""
STUB_LADDER = """import json, os
rungs = [os.environ.get(f"RUNG_{i}_TOKEN", "") for i in range(1, 9)]
with open(os.environ["CALLS"], "a") as calls:
    calls.write("ladder:" + ",".join(rungs) + "\\n")
with open(os.environ["GITHUB_OUTPUT"], "a") as out:
    out.write("by_model=ladder-output\\n")
sidecar = os.environ["SIDECAR_PATHS"].split()
for path in os.environ["CONFLICT_LIST"].split():
    if path not in sidecar:
        with open(path, "w") as f:
            f.write("resolved\\n")
fanout = os.environ["FANOUT_DIR"]
os.makedirs(fanout)
resolutions = {}
for i, path in enumerate(sidecar):
    scratch = os.path.join(fanout, f"{i}.resolved")
    answer = os.path.basename(path)
    if answer == "delivered":
        with open(scratch, "w") as f:
            f.write("resolved\\n")
    elif answer == "linked":
        os.symlink("/etc/hostname", scratch)
    elif answer == "empty":
        open(scratch, "w").close()
    resolutions[path] = None if answer == "declined" else scratch
with open(os.path.join(fanout, "sidecar-resolutions.json"), "w") as f:
    json.dump(resolutions, f)
raise SystemExit(int(os.environ["LADDER_EXIT"]))
"""

LOGIN = {"CLAUDE_CODE_OAUTH_TOKEN": "tok"}


def run_resolve(
    tmp_path: Path,
    *,
    mergiraf: bool,
    logins: dict[str, str],
    install_exit: int,
    files: tuple[str, ...] = ("f.txt",),
    ladder_exit: int = 0,
):
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS / "lib", scripts / "lib")
    shutil.copy(SCRIPTS / "template-sync-resolve.sh", scripts)
    resolver = tmp_path / "resolver"
    (resolver / "auto-resolve").mkdir(parents=True)
    (resolver / "install-claude-cli.sh").write_text(STUB_INSTALLER, encoding="utf-8")
    (resolver / "auto-resolve" / "run-ladder.py").write_text(
        STUB_LADDER, encoding="utf-8"
    )
    (resolver / "auto-resolve" / "lib.sh").write_text(
        STUB_RESOLVER_LIB, encoding="utf-8"
    )
    mergiraf_bin = tmp_path / "mergiraf"
    mergiraf_bin.write_text(STUB_MERGIRAF, encoding="utf-8")
    mergiraf_bin.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    for name in files:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(CONFLICTED, encoding="utf-8")
    calls = tmp_path / "calls"
    calls.touch()
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", str(scripts / "template-sync-resolve.sh")],
        cwd=work,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_")},
            **logins,
            "RUNNER_TEMP": str(tmp_path),
            "CONFLICT_FILES": " ".join(files),
            "PR_NUMBER": "1",
            "RESOLVER_DIR": str(resolver),
            "GITHUB_OUTPUT": str(output),
            "MERGIRAF_BIN": str(mergiraf_bin) if mergiraf else "no-such-mergiraf",
            "CALLS": str(calls),
            "INSTALL_EXIT": str(install_exit),
            "LADDER_EXIT": str(ladder_exit),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1)
        for line in output.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    return calls.read_text(encoding="utf-8").split(), outputs


@pytest.mark.parametrize(
    (
        "mergiraf",
        "logins",
        "install_exit",
        "calls",
        "deterministic",
        "by_model",
        "unresolved",
    ),
    [
        # mergiraf settles everything: the model tier, and its install, never run.
        (True, LOGIN, 0, [], "f.txt", "", ""),
        # No login: the model tier is skipped, so nothing is installed.
        (False, {}, 0, [], "", "", "f.txt"),
        # The install fails: the ladder is not run and the file stays unresolved.
        (False, LOGIN, 1, ["install"], "", "", "f.txt"),
        # The install succeeds: the ladder runs and resolves the file.
        (False, LOGIN, 0, ["install", "ladder:,,,,,,tok,"], "", "f.txt", ""),
    ],
)
def test_the_claude_cli_is_installed_only_when_the_model_tier_runs(
    tmp_path, mergiraf, logins, install_exit, calls, deterministic, by_model, unresolved
):
    seen, outputs = run_resolve(
        tmp_path, mergiraf=mergiraf, logins=logins, install_exit=install_exit
    )
    assert seen == calls
    assert (outputs["deterministic"], outputs["by_model"], outputs["unresolved"]) == (
        deterministic,
        by_model,
        unresolved,
    )


def test_every_set_login_reaches_the_ladder_in_order(tmp_path):
    """Each login keeps its own rung number, so the ladder's log names its secret."""
    seen, _ = run_resolve(
        tmp_path,
        mergiraf=False,
        logins={
            "CLAUDE_CODE_OAUTH_TOKEN": "last",
            "CLAUDE_CODE_OAUTH_TOKEN_FALLBACK": "",
            "CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_2": "second",
            "CLAUDE_CODE_OAUTH_TOKEN_FALLBACK_6": "sixth",
        },
        install_exit=0,
    )
    assert seen == ["install", "ladder:,second,,,,sixth,last,"]


@pytest.mark.parametrize("ladder_exit", [0, 1])
def test_a_path_claude_cannot_edit_is_installed_from_its_scratch_file(
    tmp_path, ladder_exit
):
    """A ladder that fails on one file still delivers the others."""
    _, outputs = run_resolve(
        tmp_path,
        mergiraf=False,
        logins=LOGIN,
        install_exit=0,
        files=("f.txt", ".claude/delivered"),
        ladder_exit=ladder_exit,
    )
    assert (outputs["by_model"], outputs["unresolved"]) == (
        "f.txt .claude/delivered",
        "",
    )
    installed = tmp_path / "work" / ".claude" / "delivered"
    assert installed.read_text(encoding="utf-8") == "resolved\n"


@pytest.mark.parametrize("answer", ["declined", "empty", "linked"])
def test_a_scratch_file_with_no_usable_resolution_leaves_the_markers(tmp_path, answer):
    _, outputs = run_resolve(
        tmp_path,
        mergiraf=False,
        logins=LOGIN,
        install_exit=0,
        files=("f.txt", f".claude/{answer}"),
    )
    assert (outputs["by_model"], outputs["unresolved"]) == (
        "f.txt",
        f".claude/{answer}",
    )
    kept = tmp_path / "work" / ".claude" / answer
    assert kept.read_text(encoding="utf-8") == CONFLICTED
