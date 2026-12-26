"""Tests for .github/scripts/template-sync.sh.

Each test stands up a tiny in-memory "template" git repo plus a "child" git
repo, runs the sync script with controlled inputs, and asserts on the
resulting file contents + GITHUB_OUTPUT entries.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests._helpers import GIT_IDENTITY_ENV, REPO_ROOT, commit_all, init_test_repo

SCRIPT = REPO_ROOT / ".github" / "scripts" / "template-sync.sh"


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def parse_outputs(github_output: Path) -> dict[str, str]:
    """Parse a GITHUB_OUTPUT file, rejecting what the real runner rejects.

    The runner reads `key=value` one line at a time, so a value that spans lines
    leaves its continuation sitting on its own; finding no `=` there, the runner
    aborts the whole step with `Unable to process file command 'output'
    successfully. Invalid format`. A parser that skipped such a line would call a
    file green that kills the sync in production, and multi-line values are
    exactly what `cap_body_field` produces the moment a cap fires — so the strict
    read is what makes any capping test mean anything at all.
    """
    text = github_output.read_text(encoding="utf-8")
    result: dict[str, str] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line and "=" not in line.split("<<", 1)[0]:
            key, sentinel = line.split("<<", 1)
            i += 1
            collected: list[str] = []
            while i < len(lines) and lines[i] != sentinel:
                collected.append(lines[i])
                i += 1
            result[key] = "\n".join(collected)
        elif "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
        elif line.strip():
            raise AssertionError(
                f"line {i + 1} of GITHUB_OUTPUT is neither a key=value nor a "
                f"heredoc header, so the runner would abort the step: {line!r}"
            )
        i += 1
    return result


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """Sandbox with a child repo and a sibling template repo. Tests access
    them as `workdir / "child"` and `workdir / "template"`; run_sync() copies
    the template into `child/_template` so the script's relative paths line up."""
    init_test_repo(tmp_path / "child")
    init_test_repo(tmp_path / "template")
    return tmp_path


def declare_sync_paths(template_copy: Path, sync_paths: str) -> None:
    """Write the template workflow whose `env.SYNC_PATHS` the sync reads."""
    write(
        template_copy / ".github" / "workflows" / "template-sync.yaml",
        yaml.safe_dump({"env": {"SYNC_PATHS": sync_paths}}),
    )


def run_sync(
    child: Path,
    template: Path,
    *,
    sync_paths: str,
    exclude_paths: str = "",
    opt_in_paths: str = "",
    path_prefix: Path | None = None,
) -> tuple[subprocess.CompletedProcess, Path]:
    template_copy = child / "_template"
    if template_copy.exists():
        subprocess.run(["rm", "-rf", str(template_copy)], check=True)
    subprocess.run(["cp", "-a", str(template), str(template_copy)], check=True)
    declare_sync_paths(template_copy, sync_paths)

    output_file = child.parent / f"github_output_{child.name}.txt"
    output_file.write_text("", encoding="utf-8")
    work = child.parent / f"work_{child.name}"
    work.mkdir(exist_ok=True)

    env = {
        **os.environ,
        **GIT_IDENTITY_ENV,
        "EXCLUDE_PATHS": exclude_paths,
        "OPT_IN_PATHS": opt_in_paths,
        "GITHUB_OUTPUT": str(output_file),
        "TEMPLATE_SYNC_WORK_DIR": str(work),
    }
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=child, env=env, capture_output=True, text=True
    )
    return result, output_file


@pytest.mark.parametrize(
    "base, local, template_after, expect_conflicts, expect_local_after",
    [
        # Auto-merge: local matches the base, only template advanced.
        (
            "line1\nline2\nline3\n",
            "line1\nline2\nline3\n",
            "line1\nLINE2-CHANGED\nline3\n",
            "false",
            "line1\nLINE2-CHANGED\nline3\n",
        ),
        # 3-way conflict: both sides changed the same line.
        (
            "shared\n",
            "LOCAL change\n",
            "TEMPLATE change\n",
            "true",
            None,  # conflict markers checked specially below
        ),
    ],
    ids=["auto-merge", "3way-conflict"],
)
def test_3way_merge_outcomes(
    workdir: Path,
    base: str,
    local: str,
    template_after: str,
    expect_conflicts: str,
    expect_local_after: str | None,
) -> None:
    child = workdir / "child"
    template = workdir / "template"
    # Establish a shared base, sync the child against it, then advance both sides.
    write(template / "config" / "a.txt", base)
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", local)
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "a.txt", template_after)
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == expect_conflicts
    body = (child / "config" / "a.txt").read_text(encoding="utf-8")
    if expect_local_after is not None:
        assert body == expect_local_after
    else:
        assert "<<<<<<<" in body and ">>>>>>>" in body
        assert "config/a.txt" in outputs["conflict_files"]


def test_adds_new_file_from_template(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "hello.txt", "from template\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "hello.txt").read_text(
        encoding="utf-8"
    ) == "from template\n"
    outputs = parse_outputs(output_file)
    assert outputs["has_changes"] == "true"
    assert outputs["has_conflicts"] == "false"
    assert outputs["has_deletions"] == "false"


def test_adds_a_single_file_sync_path_entry(workdir: Path) -> None:
    """SYNC_PATHS carries `.github/tool-versions.sh`, a FILE that no directory
    entry covers. `.github/scripts` syncs install-mergiraf.sh, which sources that
    pin, so the entry that brings it must work on its own."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / ".github" / "tool-versions.sh", "MERGIRAF_VERSION=v0.0.1\n")
    commit_all(template)

    result, output_file = run_sync(
        child, template, sync_paths=".github/tool-versions.sh"
    )
    assert result.returncode == 0, result.stderr

    synced = child / ".github" / "tool-versions.sh"
    assert synced.read_text(encoding="utf-8") == "MERGIRAF_VERSION=v0.0.1\n"
    assert parse_outputs(output_file)["has_changes"] == "true"


def test_a_file_sync_path_absent_from_the_template_is_skipped(workdir: Path) -> None:
    """A template that has not added the file yet must leave the rest of the sync
    running, not abort it."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "same\n")
    commit_all(template)

    result, _ = run_sync(child, template, sync_paths="config .github/tool-versions.sh")
    assert result.returncode == 0, result.stderr
    assert "not found in template, skipping" in result.stdout
    assert (child / "config" / "a.txt").read_text(encoding="utf-8") == "same\n"
    assert not (child / ".github" / "tool-versions.sh").exists()


def test_no_changes_when_files_identical(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "same\n")
    sha = commit_all(template)
    write(child / "config" / "a.txt", "same\n")
    # The sync script writes the SHA with a trailing newline; match it here so
    # rewriting the file doesn't itself count as a change.
    (child / ".template-version").write_text(f"{sha}\n", encoding="utf-8")
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_changes"] == "false"
    assert outputs["has_conflicts"] == "false"


def test_keeps_local_when_only_local_changed(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"

    write(template / "config" / "a.txt", "shared\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "local-customized\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    # Template advances with an unrelated commit so the SHA differs.
    write(template / "other.txt", "noop\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "false"
    assert (child / "config" / "a.txt").read_text(
        encoding="utf-8"
    ) == "local-customized\n"


def test_no_base_conflict_when_local_differs_without_prev_sha(workdir: Path) -> None:
    """First-sync collision: file exists in both but no .template-version."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "template version\n")
    commit_all(template)
    write(child / "config" / "a.txt", "local version\n")
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert "config/a.txt" in outputs["conflict_files"]
    # Both versions survive as conflict markers. The sync used to `cp` the
    # template over the local file and tell the reader to restore whatever it
    # had just destroyed; a first sync is exactly when the adopter's own
    # content is least recoverable, so nothing here overwrites it.
    merged = (child / "config" / "a.txt").read_text(encoding="utf-8")
    assert "local version" in merged
    assert "template version" in merged
    assert "<<<<<<<" in merged and ">>>>>>>" in merged
    assert "local version" in outputs["conflict_report"]
    assert "template version" in outputs["conflict_report"]


def test_conflict_report_is_capped_for_many_no_base_files(workdir: Path) -> None:
    """Many no-merge-base files must not produce an unbounded PR body. The report
    becomes the create-pull-request body (passed through the environment); an
    oversized body aborts PR creation with E2BIG ("Argument list too long"). The
    report is capped, and the branch itself carries the complete record: every
    conflicted file holds markers, so nothing load-bearing is lost."""
    child = workdir / "child"
    template = workdir / "template"
    big_local = "".join(f"local line {i}\n" for i in range(700))
    big_template = "".join(f"template line {i}\n" for i in range(700))
    for n in range(12):
        write(template / "config" / f"f{n}.txt", big_template)
        write(child / "config" / f"f{n}.txt", big_local)
    commit_all(template)
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    report = outputs["conflict_report"]
    # Capped well under the exec arg/env limit (60 KB budget + a short note).
    # Uncapped this would be ~120 KB (12 files x head -500 of the per-file diff).
    assert len(report.encode()) <= 62000, len(report.encode())
    assert "truncated" in report
    # The note's own words, not a marker: every per-file explanation quotes
    # `<<<<<<<` verbatim, so asserting the marker passes with no note at all.
    assert "exceeded the PR-body size limit" in report
    for n in range(12):
        merged = (child / "config" / f"f{n}.txt").read_text(encoding="utf-8")
        assert "<<<<<<<" in merged and ">>>>>>>" in merged


def test_detects_deleted_files(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"

    write(template / "config" / "a.txt", "x\n")
    write(template / "config" / "b.txt", "y\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "x\n")
    write(child / "config" / "b.txt", "y\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    (template / "config" / "b.txt").unlink()
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_deletions"] == "true"
    assert "config/b.txt" in outputs["deleted_files"]
    # Deletion is *reported*, not enacted — the local file must still exist.
    assert (child / "config" / "b.txt").exists()


def test_excluded_paths_are_not_synced(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "from template\n")
    write(template / "other" / "b.txt", "also from template\n")
    commit_all(template)

    result, _ = run_sync(
        child, template, sync_paths="config other", exclude_paths="other"
    )
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "a.txt").exists()
    assert not (child / "other" / "b.txt").exists()


def test_the_reusable_sync_workflow_is_never_delivered(workdir: Path) -> None:
    """A consumer runs the template's reusable sync workflow by remote ref, so a
    local copy would be a definition nothing in the consumer calls."""
    child = workdir / "child"
    template = workdir / "template"
    write(
        template / ".github" / "workflows" / "template-sync-reusable.yaml",
        "on: workflow_call\n",
    )
    write(template / ".github" / "workflows" / "lint.yaml", "on: push\n")
    commit_all(template)

    result, _ = run_sync(child, template, sync_paths=".github/workflows")
    assert result.returncode == 0, result.stderr

    assert (child / ".github" / "workflows" / "lint.yaml").exists()
    assert not (
        child / ".github" / "workflows" / "template-sync-reusable.yaml"
    ).exists()


def test_per_file_excludes_within_synced_directory(workdir: Path) -> None:
    """Individual files within a synced directory can be excluded."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "keep.txt", "keep this\n")
    write(template / "config" / "skip.txt", "skip this\n")
    commit_all(template)

    result, output_file = run_sync(
        child,
        template,
        sync_paths="config",
        exclude_paths="config/skip.txt",
    )
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "keep.txt").read_text(encoding="utf-8") == "keep this\n"
    assert not (child / "config" / "skip.txt").exists()


def test_a_directory_exclusion_covers_the_files_under_it(workdir: Path) -> None:
    """An EXCLUDE_PATHS entry that names a directory keeps every file under it out.

    The sync tests one file path at a time, so an equality-only match never
    recognises the directory entry and copies each file in anyway. That is the
    silent form of the failure: the exclusion is present, and it excludes
    nothing.
    """
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "keep" / "a.txt", "from template\n")
    write(template / "config" / "skip" / "b.txt", "also from template\n")
    write(template / "config" / "skipper.txt", "sibling, not excluded\n")
    commit_all(template)

    result, _ = run_sync(
        child, template, sync_paths="config", exclude_paths="config/skip"
    )
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "keep" / "a.txt").exists()
    assert not (child / "config" / "skip" / "b.txt").exists()
    # The `/`* arm must require the separator: a sibling that merely shares the
    # prefix is not under the excluded directory.
    assert (child / "config" / "skipper.txt").exists()


def test_a_directory_opt_in_covers_the_files_under_it(workdir: Path) -> None:
    """An OPT_IN_PATHS entry that names a directory covers every file under it."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "always.txt", "always synced\n")
    write(template / "config" / "opt-in" / "a.txt", "only on request\n")
    commit_all(template)

    result, _ = run_sync(
        child, template, sync_paths="config", opt_in_paths="config/opt-in"
    )
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "always.txt").exists()
    assert not (child / "config" / "opt-in" / "a.txt").exists()


def test_a_file_the_adopter_deleted_is_not_re_added(workdir: Path) -> None:
    """A template file the adopter deleted after a sync stays deleted.

    Case 1 copies in any template file the adopter lacks, so a deletion there
    used to survive only until the next sync. A commit in the adopter that
    deleted the path is the adopter saying it does not want the file.
    """
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "kept.txt", "x\n")
    write(template / "config" / "unwanted.txt", "y\n")
    write(template / "config" / "never-adopted.txt", "w\n")
    prev_sha = commit_all(template)
    # The child took both files at the last sync, then deleted one. The deletion
    # commit is the evidence the sync reads.
    write(child / "config" / "kept.txt", "x\n")
    write(child / "config" / "unwanted.txt", "y\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    (child / "config" / "unwanted.txt").unlink()
    commit_all(child)
    write(template / "config" / "brand-new.txt", "z\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    assert not (child / "config" / "unwanted.txt").exists()
    # The adopter never had either file, so nothing there says it is unwanted. A
    # template file the adopter has not adopted must still arrive — including one
    # the template already shipped at the recorded version, which is the case
    # that being "present in the template at PREV_SHA" would wrongly decline.
    assert (child / "config" / "brand-new.txt").exists()
    assert (child / "config" / "never-adopted.txt").exists()
    assert parse_outputs(output_file)["declined_files"].split() == [
        "config/unwanted.txt"
    ]


def test_a_first_sync_still_adds_every_template_file(workdir: Path) -> None:
    """Without a recorded template version nothing was delivered before, so the
    declined-file check must not swallow the whole first sync."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "x\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "a.txt").exists()
    assert "declined_files" not in parse_outputs(output_file)


def test_a_list_entry_that_names_nothing_is_reported(workdir: Path) -> None:
    """An EXCLUDE_PATHS or OPT_IN_PATHS entry naming a path the template does not
    ship covers nothing, and it does so silently. The run reports it so a
    misspelled or stale entry is visible instead of reading as though it covers
    a file."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "x\n")
    commit_all(template)

    result, output_file = run_sync(
        child,
        template,
        sync_paths="config",
        exclude_paths="config/a.txt config/gone",
        opt_in_paths="config/never-shipped",
    )
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["inert_entries"].split() == [
        "config/gone",
        "config/never-shipped",
    ]
    assert "list entry names nothing in the template" in result.stdout


def test_opt_in_path_absent_locally_is_not_introduced(workdir: Path) -> None:
    """The collision guard: a repo that never had the release workflow must not
    be handed one. Two publishers on one default branch race the same semver
    bump, and the loser fails with an npm 404 that names no duplicate."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "always.txt", "always synced\n")
    write(template / "config" / "opt-in.txt", "only if you already have it\n")
    commit_all(template)

    result, _ = run_sync(
        child,
        template,
        sync_paths="config",
        opt_in_paths="config/opt-in.txt",
    )
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "always.txt").exists()
    assert not (child / "config" / "opt-in.txt").exists()
    assert "Opt-in only, not present locally: config/opt-in.txt" in result.stdout


def test_opt_in_path_present_locally_is_updated(workdir: Path) -> None:
    """Opting in is creating the file once — after that it syncs like any other."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "opt-in.txt", "v1 adopted earlier\n")
    prev_sha = commit_all(template)
    write(child / "config" / "opt-in.txt", "v1 adopted earlier\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "opt-in.txt", "v2 from template\n")
    commit_all(template)

    result, _ = run_sync(
        child,
        template,
        sync_paths="config",
        opt_in_paths="config/opt-in.txt",
    )
    assert result.returncode == 0, result.stderr
    assert (child / "config" / "opt-in.txt").read_text(
        encoding="utf-8"
    ) == "v2 from template\n"


def test_per_file_exclude_suppresses_deletion_report(workdir: Path) -> None:
    """Files excluded by EXCLUDE_PATHS should not be reported as deleted."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "x\n")
    write(template / "config" / "b.txt", "y\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "x\n")
    write(child / "config" / "b.txt", "y\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    (template / "config" / "b.txt").unlink()
    commit_all(template)

    result, output_file = run_sync(
        child,
        template,
        sync_paths="config",
        exclude_paths="config/b.txt",
    )
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_deletions"] == "false"


def test_writes_template_version_with_trailing_newline(workdir: Path) -> None:
    """The .template-version file MUST end with a trailing newline; the
    `test_no_changes_when_files_identical` invariant depends on it."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "x\n")
    sha = commit_all(template)

    result, _ = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    assert (child / ".template-version").read_text(encoding="utf-8") == f"{sha}\n"


def test_symlink_in_child_is_left_untouched(workdir: Path) -> None:
    """A child path that is a symlink (e.g. a dotfiles repo pointing
    .claude/settings.json into a repo it clones at runtime) must be preserved,
    not overwritten. A dangling symlink previously crashed `cp`; a live one
    would clobber the link target instead of the link."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "template content\n")
    commit_all(template)

    # Child has config/a.txt as a *dangling* symlink into a sibling repo that
    # does not exist in this checkout.
    (child / "config").mkdir(parents=True, exist_ok=True)
    (child / "config" / "a.txt").symlink_to("../../other-repo/a.txt")
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    link = child / "config" / "a.txt"
    assert link.is_symlink()
    assert os.readlink(link) == "../../other-repo/a.txt"
    assert "Skipping symlink: config/a.txt" in result.stdout
    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "false"


def test_symlinked_directory_in_child_is_left_untouched(workdir: Path) -> None:
    """When the child made a whole directory a (dangling) symlink, files the
    template wants to write inside it must be skipped — mkdir -p on a symlinked
    dir fails outright, and writing through it would escape into the link
    target. Mirrors a dotfiles repo whose .claude/hooks -> ../claude-guard/hooks."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "nested" / "a.txt", "template content\n")
    commit_all(template)

    (child / "config").mkdir(parents=True, exist_ok=True)
    (child / "config" / "nested").symlink_to("../../other-repo/nested")
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    assert (child / "config" / "nested").is_symlink()
    assert "Skipping under symlinked dir: config/nested/a.txt" in result.stdout
    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "false"


def test_fails_loudly_without_github_output(workdir: Path) -> None:
    """Missing GITHUB_OUTPUT should fail loudly, not silently write to /dev/null."""
    template = workdir / "template"
    write(template / "config" / "a.txt", "x\n")
    commit_all(template)
    template_copy = workdir / "child" / "_template"
    subprocess.run(["cp", "-a", str(template), str(template_copy)], check=True)
    declare_sync_paths(template_copy, "config")

    env = {
        **os.environ,
        **GIT_IDENTITY_ENV,
        # No GITHUB_OUTPUT set
    }
    env.pop("GITHUB_OUTPUT", None)
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=workdir / "child",
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "GITHUB_OUTPUT" in result.stderr


def test_survives_self_overwrite_with_longer_file(workdir: Path) -> None:
    """The script lives under a synced path, so a sync overwrites its own file
    mid-run. When the replacement is LONGER than the running file, a bash that
    keeps reading the on-disk script resumes at a stale byte offset and dies
    with "unexpected EOF". The script must re-exec from an immutable copy so
    self-overwrite (even with a longer, deliberately broken tail) is harmless.

    Runs the CHILD's own committed copy (relative path), not the repo SCRIPT,
    because only overwriting the file bash is executing triggers the bug. CI runs
    the template's copy, but the script still ships under a synced path, so a
    consumer that runs its own copy by hand hits this. Removing the re-exec guard
    flips this test red.
    """
    child = workdir / "child"
    template = workdir / "template"
    script_rel = ".github/scripts/template-sync.sh"
    script_bytes = SCRIPT.read_text(encoding="utf-8")

    # Base == the current script; child adopts it verbatim (Case 5 later). The
    # script runs the wrapper beside it, which sources the pin file, so a real
    # child carries both.
    deps = {
        rel: (REPO_ROOT / rel).read_text(encoding="utf-8")
        for rel in (".github/scripts/run-with-pyyaml.sh", ".github/tool-versions.sh")
    }
    write(template / script_rel, script_bytes)
    prev_sha = commit_all(template)
    write(child / script_rel, script_bytes)
    for rel, text in deps.items():
        write(child / rel, text)
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    # Template advances to an identical prefix + a longer, broken tail. Because
    # the prefix is byte-identical, an unguarded bash resuming past `main "$@"`
    # lands exactly on the broken tail and crashes.
    broken_tail = '\n# padding past original EOF\necho "unterminated quote\n'
    write(template / script_rel, script_bytes + broken_tail)
    commit_all(template)

    template_copy = child / "_template"
    subprocess.run(["cp", "-a", str(template), str(template_copy)], check=True)
    declare_sync_paths(template_copy, ".github/scripts")
    output_file = child.parent / "github_output_selfoverwrite.txt"
    output_file.write_text("", encoding="utf-8")
    work = child.parent / "work_selfoverwrite"
    work.mkdir(exist_ok=True)
    env = {
        **os.environ,
        **GIT_IDENTITY_ENV,
        "EXCLUDE_PATHS": "",
        "GITHUB_OUTPUT": str(output_file),
        "TEMPLATE_SYNC_WORK_DIR": str(work),
    }
    # Invoke the child's own copy relatively, the way a consumer's manual run does.
    result = subprocess.run(
        ["bash", script_rel], cwd=child, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    # The child's on-disk copy was overwritten with the longer template version.
    assert (child / script_rel).read_text(encoding="utf-8").endswith(broken_tail)


def test_silent_downgrade_is_surfaced_loudly(workdir: Path) -> None:
    """A "clean" 3-way auto-merge that drops adopter content must be reported,
    not trusted. RED without the count_dropped_lines guard: the file still
    auto-merges and loses the line, but has_downgrades stays absent/false.

    Scenario reproduces a stale merge base: the base still carries a line the
    template later removed while the local copy also carried it and independently
    added its own line. git merges cleanly (template's deletion + local's
    addition are disjoint), so the removed line vanishes with no conflict.
    """
    child = workdir / "child"
    template = workdir / "template"

    # The template's deletion (top) and the local's addition (bottom) sit in
    # disjoint regions with unchanged context between, so git merges cleanly
    # rather than conflicting — that is what makes the drop SILENT.
    base = "ADOPTER-OWNED\nA\nB\nC\nD\nE\n"
    write(template / "config" / "a.txt", base)
    prev_sha = commit_all(template)

    # Local diverged from base by appending a line far from ADOPTER-OWNED, while
    # keeping ADOPTER-OWNED (both-sides-changed merge path, not adopt-template).
    write(child / "config" / "a.txt", "ADOPTER-OWNED\nA\nB\nC\nD\nE\nLOCAL-ADD\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    # Template advanced by REMOVING ADOPTER-OWNED at the top.
    write(template / "config" / "a.txt", "A\nB\nC\nD\nE\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    merged = (child / "config" / "a.txt").read_text(encoding="utf-8")
    # The merge was clean (no conflict markers) and did drop the adopter line...
    assert "<<<<<<<" not in merged
    assert "ADOPTER-OWNED" not in merged
    assert "LOCAL-ADD" in merged
    # ...so it must be surfaced as a downgrade, not silently accepted.
    assert outputs["has_downgrades"] == "true"
    assert "config/a.txt" in outputs["downgrade_files"]
    assert "config/a.txt" in outputs["downgrade_report"]


def test_benign_auto_merge_reports_no_downgrade(workdir: Path) -> None:
    """A disjoint 3-way merge that preserves every local line must NOT be flagged
    as a downgrade — guards against the detector crying wolf on normal merges."""
    child = workdir / "child"
    template = workdir / "template"

    base = "common\n"
    write(template / "config" / "a.txt", base)
    prev_sha = commit_all(template)

    write(child / "config" / "a.txt", "common\nLOCAL-ADD\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    write(template / "config" / "a.txt", "common\nTEMPLATE-ADD\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    merged = (child / "config" / "a.txt").read_text(encoding="utf-8")
    assert "LOCAL-ADD" in merged and "TEMPLATE-ADD" in merged
    assert outputs["has_downgrades"] == "false"


def test_the_changelog_names_only_commits_that_moved_a_file_here(
    workdir: Path,
) -> None:
    """The body's job is to say WHY the tree changed. A raw `git log` of the
    template cannot: most of its commits touch paths a given adopter never
    syncs. Each entry here names a commit and the files it moved in THIS repo,
    and a commit that moved none is counted, not listed."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "synced.txt", "base\n")
    write(template / "elsewhere" / "ignored.txt", "base\n")
    prev_sha = commit_all(template)
    write(child / "config" / "synced.txt", "base\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    # One commit the adopter feels, one it cannot: `elsewhere` is not synced.
    write(template / "config" / "synced.txt", "moved\n")
    subprocess.run(
        ["git", "commit", "-am", "feat(config): move the synced file"],
        cwd=template,
        check=True,
        env={**os.environ, **GIT_IDENTITY_ENV},
        capture_output=True,
    )
    write(template / "elsewhere" / "ignored.txt", "moved\n")
    subprocess.run(
        ["git", "commit", "-am", "chore(elsewhere): move an unsynced file"],
        cwd=template,
        check=True,
        env={**os.environ, **GIT_IDENTITY_ENV},
        capture_output=True,
    )

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    changelog = parse_outputs(output_file)["changelog"]

    assert "feat(config): move the synced file" in changelog
    assert "- `config/synced.txt`" in changelog
    # The unsynced commit is accounted for, never listed.
    assert "chore(elsewhere)" not in changelog
    assert "1 other template commit(s) in that range touched nothing" in changelog


def test_a_file_no_commit_in_range_explains_is_listed_apart(workdir: Path) -> None:
    """A path synced for the first time has no commit in `PREV_SHA..HEAD` that
    touched it, and dropping it would make the body read as though nothing else
    changed."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "old.txt", "base\n")
    write(template / "config" / "new.txt", "arrives now\n")
    prev_sha = commit_all(template)
    write(child / "config" / "old.txt", "base\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "old.txt", "moved\n")
    subprocess.run(
        ["git", "commit", "-am", "feat(config): move the old file"],
        cwd=template,
        check=True,
        env={**os.environ, **GIT_IDENTITY_ENV},
        capture_output=True,
    )

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    changelog = parse_outputs(output_file)["changelog"]

    assert "no commit in that range" in changelog
    assert "- `config/new.txt`" in changelog


def test_bookkeeping_paths_stay_out_of_the_unexplained_list(workdir: Path) -> None:
    """`.template-version` is rewritten by this script and the template ships
    none, so no commit can ever explain it; `_template` is the template checkout,
    untracked in the child. Both would sit under "no commit in that range" on every
    single sync, which is the noise the attributed changelog exists to remove."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "base\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "base\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "a.txt", "moved\n")
    subprocess.run(
        ["git", "commit", "-am", "feat(config): move the file"],
        cwd=template,
        check=True,
        env={**os.environ, **GIT_IDENTITY_ENV},
        capture_output=True,
    )

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    outputs = parse_outputs(output_file)

    assert ".template-version" not in outputs["changelog"]
    assert "_template" not in outputs["changelog"]
    assert outputs["changed_files"].split() == ["config/a.txt"]


def test_the_template_checkout_outlives_the_sync_but_never_reaches_its_commit(
    workdir: Path,
) -> None:
    """Every step after the sync runs its script from `_template`, so the sync
    must leave that checkout in place. create-pull-request then stages with
    `git add -A`, so the child's git must not see it, or the sync PR would commit
    the whole template under `_template/`."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "a\n")
    commit_all(template)
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    assert (child / "_template" / "config" / "a.txt").is_file()
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=child,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sorted(line[3:] for line in status) == [".template-version", "config/a.txt"]
    assert parse_outputs(output_file)["changed_paths"].split() == [
        ".template-version",
        "config/a.txt",
    ]


def test_a_merge_commit_is_not_counted_as_touching_nothing(workdir: Path) -> None:
    """`git show --name-only` prints no files for a merge, so a merge would land
    in the "touched nothing this repo syncs" count while being exactly the commit
    that carried the file. Its branch commits are already in range."""
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "base\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "base\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    env = {**os.environ, **GIT_IDENTITY_ENV}
    run = lambda *a: subprocess.run(  # noqa: E731
        a, cwd=template, check=True, env=env, capture_output=True
    )
    run("git", "switch", "-c", "feature")
    write(template / "config" / "a.txt", "moved\n")
    run("git", "commit", "-am", "feat(config): move the file")
    run("git", "switch", "-")
    run("git", "merge", "--no-ff", "-m", "Merge pull request #1", "feature")

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    changelog = parse_outputs(output_file)["changelog"]

    assert "feat(config): move the file" in changelog
    assert "touched nothing this repo syncs" not in changelog


@pytest.mark.parametrize("with_merge_base", [True, False], ids=["3way", "no-base"])
@pytest.mark.parametrize(
    "ci_path",
    [
        ".github/workflows/ci.yaml",
        ".github/actions/report/action.yaml",
        ".github/scripts/lib-decide-range.sh",
    ],
    ids=["workflow", "composite-action", "step-script"],
)
def test_a_ci_loaded_conflict_keeps_the_local_file_free_of_markers(
    workdir: Path, with_merge_base: bool, ci_path: str
) -> None:
    """GitHub parses these files, so a conflict marker in one makes it
    unparseable: the run starts with zero jobs and a red that names no cause.
    The sync keeps the local file whole and reports the template's version."""
    child = workdir / "child"
    template = workdir / "template"
    local_text = "local-side\n"

    if with_merge_base:
        write(template / ci_path, "base-side\n")
        prev_sha = commit_all(template)
        (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    write(child / ci_path, local_text)
    commit_all(child)
    write(template / ci_path, "template-side\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths=".github")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert ci_path in outputs["markerless_files"]
    # Never in conflict_files: that output is template-sync-resolve.sh's input, documented as
    # marker-bearing paths. mergiraf hands a marker-free file back unchanged, the resolver scores
    # that DETERMINISTIC, and auto-merge then lands a sync whose body says to port it by hand.
    assert ci_path not in outputs.get("conflict_files", "")
    # The local file is untouched, so CI can still load it.
    assert (child / ci_path).read_text(encoding="utf-8") == local_text
    # The template's version still reaches the reviewer.
    assert "template-side" in outputs["conflict_report"]
    assert "NOT applied" in outputs["conflict_report"]


def test_a_marker_conflict_is_not_listed_as_markerless(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"

    write(template / "config" / "a.txt", "shared\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "LOCAL change\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "a.txt", "TEMPLATE change\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert "config/a.txt" in outputs["conflict_files"]
    assert "markerless_files" not in outputs
    body = (child / "config" / "a.txt").read_text(encoding="utf-8")
    assert "<<<<<<< local" in body
    # `||||||| base`, from `git merge-file --diff3`. mergiraf re-merges from that section, so
    # without it template-sync-resolve.sh's structural tier resolves nothing and every conflict
    # falls to the model tier — with no check going red to say so.
    assert "||||||| base" in body


def test_template_adopting_a_downstream_file_does_not_clobber_it(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"

    # Last synced state: the template does not carry config/a.txt at all.
    write(template / "unrelated.txt", "seed\n")
    prev_sha = commit_all(template)
    write(child / "config" / "a.txt", "shared\nlocal work since the port\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)

    # The template later adopts the file, at the state it had when ported.
    write(template / "config" / "a.txt", "shared\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert "config/a.txt" in outputs["conflict_files"]
    body = (child / "config" / "a.txt").read_text(encoding="utf-8")
    assert "local work since the port" in body
    assert "<<<<<<< local" in body and ">>>>>>> template" in body
    assert "||||||| base" in body


def test_a_merge_that_could_not_run_fails_the_sync(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"

    (template / "config").mkdir(parents=True)
    (template / "config" / "a.bin").write_bytes(b"base\x00\n")
    prev_sha = commit_all(template)
    (child / "config").mkdir(parents=True)
    (child / "config" / "a.bin").write_bytes(b"local\x00\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    (template / "config" / "a.bin").write_bytes(b"template\x00\n")
    commit_all(template)

    result, _ = run_sync(child, template, sync_paths="config")
    assert result.returncode != 0
    assert "git merge-file failed on" in result.stderr
    # The local file is left exactly as it was — a failed merge writes nothing.
    assert (child / "config" / "a.bin").read_bytes() == b"local\x00\n"


def test_an_empty_side_on_a_first_sync_is_reported_markerless(workdir: Path) -> None:
    """An empty local file merges CLEAN against the empty base, so no markers land.

    Taking that merge would replace the adopter's file with the template's and leave nothing in
    the tree to show a merge was skipped, which is the same loss the no-base path exists to stop.
    """
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "template version\n")
    commit_all(template)
    write(child / "config" / "a.txt", "")
    commit_all(child)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert "config/a.txt" in outputs["markerless_files"]
    assert "config/a.txt" not in outputs.get("conflict_files", "")
    assert (child / "config" / "a.txt").read_text(encoding="utf-8") == ""
    assert "template version" in outputs["conflict_report"]


def test_the_conflict_path_list_is_never_capped(workdir: Path) -> None:
    """conflict_files feeds template-sync-resolve.sh, not the PR body.

    A cap would both drop paths the resolver must see and append prose the resolver would split
    as whitespace-separated paths, which template-sync-push.sh then hands to `git add`.
    """
    child = workdir / "child"
    template = workdir / "template"
    # Long enough that the space-joined list clears the 8000-byte cap the other lists take,
    # so a cap re-applied here would actually fire and this case would go red.
    names = [f"{'deliberately-long-path-segment-' * 7}{n}.txt" for n in range(40)]
    for name in names:
        write(template / "config" / name, "shared\n")
    prev_sha = commit_all(template)
    for name in names:
        write(child / "config" / name, "LOCAL change\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    for name in names:
        write(template / "config" / name, "TEMPLATE change\n")
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    listed = outputs["conflict_files"].split()
    assert sorted(listed) == sorted(f"config/{name}" for name in names)
    assert "truncated" not in outputs["conflict_files"]


def test_a_truncated_path_list_keeps_its_notice_in_the_body(workdir: Path) -> None:
    """The PR body renders a capped list with `read -ra`, which reads one line.

    cap_body_field puts its notice after a blank line, so a renderer that stops at the first line
    drops the notice and presents the shortened list as the complete one.
    """
    body_script = REPO_ROOT / ".github" / "scripts" / "template-sync-pr-body.sh"
    out = workdir / "body.md"
    truncated = "config/a.txt config/b.txt\n\n… list truncated; the sync log names every deleted file."
    subprocess.run(
        ["bash", str(body_script)],
        check=True,
        env={
            **os.environ,
            "TEMPLATE_REPO": "o/r",
            "TEMPLATE_SHA_SHORT": "abc1234",
            "PR_BODY_PATH": str(out),
            "DELETED_FILES": truncated,
        },
        capture_output=True,
        text=True,
    )
    rendered = out.read_text(encoding="utf-8")
    assert "- `config/a.txt`" in rendered
    assert "- `config/b.txt`" in rendered
    assert "list truncated" in rendered
    # The notice is prose, not one bullet per word.
    assert "- `truncated;`" not in rendered


def test_a_markerless_entry_survives_the_report_cap(workdir: Path) -> None:
    """The report is the ONLY copy of a markerless conflict's template-side change.

    A marker-bearing file keeps its content on the branch, so losing its report entry costs
    nothing. A markerless one loses the change for good: the sync still advances
    `.template-version`, so the next run sees the template file as unchanged and never reports it.
    """
    child = workdir / "child"
    template = workdir / "template"
    # Enough marker-bearing conflicts to blow the 40 KB report cap on their own.
    filler = "x" * 300
    for n in range(20):
        write(
            child / "config" / f"f{n}.txt",
            "".join(f"L{i} {filler}\n" for i in range(60)),
        )
        write(
            template / "config" / f"f{n}.txt",
            "".join(f"T{i} {filler}\n" for i in range(60)),
        )
    write(child / ".github" / "workflows" / "ci.yaml", "local-side\n")
    write(template / ".github" / "workflows" / "ci.yaml", "template-side\n")
    commit_all(child)
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config .github")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    report = outputs["conflict_report"]
    assert "truncated" in report, "the cap must fire, or this case proves nothing"
    assert ".github/workflows/ci.yaml" in outputs["markerless_files"]
    # The entry's own heading and its diff line, not a phrase the cap note also carries.
    assert "### `.github/workflows/ci.yaml`" in report
    assert "+template-side" in report
    # The marker-bearing section must start after a blank line, or the kept-local section's
    # closing </details> swallows its first heading into the HTML block.
    first_marked = report.index("### `config/")
    assert report[first_marked - 2 : first_marked] == "\n\n"


def test_kept_local_entries_take_the_report_cap_before_marked_ones(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kept-local entries that alone exceed the cap are cut with a note naming the template SHA
    to diff against, and no marker-bearing entry survives in their place."""
    monkeypatch.setenv("CONFLICT_REPORT_MAX_BYTES", "3000")
    child = workdir / "child"
    template = workdir / "template"
    filler = "x" * 100
    for n in range(4):
        write(
            child / ".github" / "workflows" / f"w{n}.yaml", f"local {n} {filler}\n" * 10
        )
        write(
            template / ".github" / "workflows" / f"w{n}.yaml",
            f"tmpl {n} {filler}\n" * 10,
        )
    write(child / "config" / "a.txt", "local a\n")
    write(template / "config" / "a.txt", "template a\n")
    commit_all(child)
    commit_all(template)
    template_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=template,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    result, output_file = run_sync(child, template, sync_paths="config .github")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    report = outputs["conflict_report"]
    assert len(outputs["markerless_files"].split()) == 4
    assert "Kept-local entries truncated" in report
    assert template_sha in report
    # The kept-local entries took the cap, so the template side of one is still here.
    assert "+tmpl " in report
    assert "### `config/a.txt`" not in report
    assert len(report.encode()) <= 3000 + 600


def test_the_template_declares_which_paths_sync(workdir: Path) -> None:
    """A path the template renames must arrive on the FIRST sync after the rename.

    The child's own SYNC_PATHS still names the old path until a sync delivers the
    new workflow, so reading the child's copy ships the renamed file one cycle
    late, and the first sync carries a reader without the data it reads.
    """
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "a\n")
    write(template / "renamed" / "pin.txt", "pin\n")
    commit_all(template)
    commit_all(child)

    template_copy = child / "_template"
    subprocess.run(["cp", "-a", str(template), str(template_copy)], check=True)
    declare_sync_paths(template_copy, "config renamed")
    output_file = workdir / "github_output_declared.txt"
    output_file.write_text("", encoding="utf-8")
    work = workdir / "work_declared"
    work.mkdir()
    env = {
        **os.environ,
        **GIT_IDENTITY_ENV,
        # The child's stale list, which names only the pre-rename path.
        "SYNC_PATHS": "config",
        "GITHUB_OUTPUT": str(output_file),
        "TEMPLATE_SYNC_WORK_DIR": str(work),
    }
    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=child, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert (child / "renamed" / "pin.txt").read_text(encoding="utf-8") == "pin\n"
    assert (child / "config" / "a.txt").read_text(encoding="utf-8") == "a\n"


def test_the_sync_paths_reader_needs_no_pyyaml_on_the_system_python(
    workdir: Path,
) -> None:
    """A runner whose python3 lacks PyYAML (a container job, a self-hosted runner)
    must still read the template's SYNC_PATHS: uv supplies PyYAML at the pin."""
    shim = workdir / "bin"
    shim.mkdir()
    # -S drops site-packages, so this python3 imports the stdlib and nothing else.
    write(shim / "python3", f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    (shim / "python3").chmod(0o755)
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "a.txt", "a\n")
    commit_all(template)
    commit_all(child)

    result, _ = run_sync(child, template, sync_paths="config", path_prefix=shim)

    assert result.returncode == 0, result.stderr
    assert (child / "config" / "a.txt").read_text(encoding="utf-8") == "a\n"


def test_a_clean_json_merge_with_a_duplicate_member_is_a_conflict(
    workdir: Path,
) -> None:
    """Both sides adding the same top-level key merges "cleanly" into two keys.

    jq, Python and JavaScript keep the LAST one, so the repo's own block silently
    stops taking effect. The sync must keep the local file and report it.
    """
    child = workdir / "child"
    template = workdir / "template"
    base = '{\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    local = '{\n  "a": 1,\n  "enabledPlugins": {"local": true},\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    template_after = '{\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "enabledPlugins": {"tmpl": true},\n  "d": 4\n}\n'
    write(template / "config" / "settings.json", base)
    prev_sha = commit_all(template)
    write(child / "config" / "settings.json", local)
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "settings.json", template_after)
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert outputs["markerless_files"].split() == ["config/settings.json"]
    assert "enabledPlugins" in outputs["conflict_report"]
    assert (child / "config" / "settings.json").read_text(encoding="utf-8") == local


def test_a_clean_json_merge_that_does_not_parse_keeps_local(workdir: Path) -> None:
    """A merged .json that json.load refuses keeps the local file and is reported.

    JSONC is the common case: a comment both sides keep rides a clean line merge
    into a file json.load refuses. The sync must not abort with no pull request,
    and the report names the repository path, never the temporary merge file.
    """
    base = '{\n  // pinned\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    local = '{\n  // pinned\n  "a": 10,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    template_after = '{\n  // pinned\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "d": 40\n}\n'
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / "settings.json", base)
    prev_sha = commit_all(template)
    write(child / "config" / "settings.json", local)
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "settings.json", template_after)
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "true"
    assert outputs["markerless_files"].split() == ["config/settings.json"]
    assert "not valid JSON" in outputs["conflict_report"]
    assert (
        "merge_result_"
        not in outputs["conflict_report"] + result.stdout + result.stderr
    )
    assert (
        "CONFLICT (clean merge is not valid JSON, local kept): config/settings.json"
        in result.stdout
    )
    assert (child / "config" / "settings.json").read_text(encoding="utf-8") == local


def test_a_clean_json_merge_without_duplicates_still_merges(workdir: Path) -> None:
    child = workdir / "child"
    template = workdir / "template"
    base = '{\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    local = '{\n  "a": 1,\n  "local": true,\n  "b": 2,\n  "c": 3,\n  "d": 4\n}\n'
    template_after = (
        '{\n  "a": 1,\n  "b": 2,\n  "c": 3,\n  "tmpl": true,\n  "d": 4\n}\n'
    )
    merged = '{\n  "a": 1,\n  "local": true,\n  "b": 2,\n  "c": 3,\n  "tmpl": true,\n  "d": 4\n}\n'
    write(template / "config" / "settings.json", base)
    prev_sha = commit_all(template)
    write(child / "config" / "settings.json", local)
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / "settings.json", template_after)
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_conflicts"] == "false"
    assert (child / "config" / "settings.json").read_text(encoding="utf-8") == merged


@pytest.mark.parametrize("name", ["café.txt", 'has"quote.txt', "back\\slash.txt"])
def test_outputs_name_a_synced_path_git_would_quote(workdir: Path, name: str) -> None:
    """git quotes each of these names in `--name-only` and `ls-files`, so the sync
    emitted `changed_paths=".github/caf\\303\\251.txt"` — a path no later step can
    open. RED before the `-z` reads: the outputs carried the quoted spelling.
    """
    write(workdir / "template" / ".github" / name, "from the template\n")
    commit_all(workdir / "template")

    result, output_file = run_sync(
        workdir / "child", workdir / "template", sync_paths=".github"
    )
    assert result.returncode == 0, result.stderr
    outputs = parse_outputs(output_file)
    assert outputs["has_changes"] == "true", outputs
    assert f".github/{name}" in outputs["changed_paths"], outputs["changed_paths"]
    assert f".github/{name}" in outputs["changed_files"], outputs["changed_files"]


@pytest.mark.parametrize("name", ["café.txt", 'has"quote.txt', "back\\slash.txt"])
def test_detects_a_deletion_of_a_path_git_would_quote(workdir: Path, name: str) -> None:
    """`ls-tree -r --name-only` without `-z` listed `"config/caf\\303\\251.txt"`,
    which does not prefix-match `config/`, so the loop skipped the entry and the
    template's deletion never reached the child. RED before the `ls-tree -r --name-only -z`
    read — has_deletions stayed false for all three names.
    """
    child = workdir / "child"
    template = workdir / "template"

    write(template / "config" / "keep.txt", "x\n")
    write(template / "config" / name, "y\n")
    prev_sha = commit_all(template)
    write(child / "config" / "keep.txt", "x\n")
    write(child / "config" / name, "y\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    (template / "config" / name).unlink()
    commit_all(template)

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr

    outputs = parse_outputs(output_file)
    assert outputs["has_deletions"] == "true", result.stdout
    assert f"config/{name}" in outputs["deleted_files"], outputs["deleted_files"]


@pytest.mark.parametrize("name", ["café.txt", 'has"quote.txt', "back\\slash.txt"])
def test_the_changelog_attributes_a_path_git_would_quote(
    workdir: Path, name: str
) -> None:
    """`comm -12` intersects two path lists: the tree's own changes and the
    template commit's files. Both sides must spell the path the same way, so the
    `git show --pretty=format: --name-only -z` read matters as much as the diff
    read. RED before it — the commit landed in the "touched nothing" count and
    the file in the unexplained bucket.
    """
    child = workdir / "child"
    template = workdir / "template"
    write(template / "config" / name, "base\n")
    prev_sha = commit_all(template)
    write(child / "config" / name, "base\n")
    (child / ".template-version").write_text(prev_sha, encoding="utf-8")
    commit_all(child)
    write(template / "config" / name, "moved\n")
    commit_all(template, message="feat(config): move the quoted file")

    result, output_file = run_sync(child, template, sync_paths="config")
    assert result.returncode == 0, result.stderr
    changelog = parse_outputs(output_file)["changelog"]

    assert "feat(config): move the quoted file" in changelog, changelog
    assert f"- `config/{name}`" in changelog, changelog
    assert "touched nothing this repo syncs" not in changelog, changelog
