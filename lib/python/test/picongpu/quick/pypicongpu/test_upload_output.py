"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Tests for publishing simulation outputs
(lib/python/picongpu/pypicongpu/upload_output.py), the output size policy
(lib/python/picongpu/pypicongpu/upload_policy.py) and the ``picongpu
upload-output`` CLI subcommand.
"""

import json
import logging
import re
import os
import shutil
import subprocess
from unittest.mock import patch

import pytest

from picongpu import cli
from picongpu.pypicongpu import archive_config
from picongpu.pypicongpu import shared_repo
from picongpu.pypicongpu import upload_output as upload_output_module
from picongpu.pypicongpu import upload_policy

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="requires git")


def _git(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(map(str, args))} failed: {result.stdout}\n{result.stderr}")
    return result.stdout.strip()


def _init_repo(path):
    path.mkdir(parents=True)
    _git("init", "-b", "main", cwd=path)
    _git("config", "user.name", "Test", cwd=path)
    _git("config", "user.email", "test@example.com", cwd=path)


def _make_repository(tmp_path):
    seed = tmp_path / "seed"
    _init_repo(seed)
    blob = seed / "runs/seed/setup/seed.bin"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(os.urandom(64))
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)

    shared = tmp_path / "shared.git"
    _git("clone", "--bare", str(seed), str(shared), cwd=tmp_path)
    _git("config", "uploadpack.allowFilter", "true", cwd=shared)
    return shared


def _make_run_dir(tmp_path, *, run_uuid="run-uuid-1", with_metadata=True, metadata=None):
    run_dir = tmp_path / "my_run"
    metadata_path = run_dir / "input" / "metadata" / "pypicongpu_runner.json"
    metadata_path.parent.mkdir(parents=True)
    if with_metadata:
        metadata_path.write_text(json.dumps({"run_uuid": run_uuid} if metadata is None else metadata))
    return run_dir


def _make_full_run(tmp_path, *, run_uuid="run-uuid-1", with_link_script=True):
    run_dir = _make_run_dir(tmp_path, run_uuid=run_uuid)
    (run_dir / "input" / "param.txt").write_text("input payload\n")
    tbg = run_dir / "tbg"
    tbg.mkdir()
    (tbg / "submit.start").write_text("#!/bin/bash\necho submit\n")
    (run_dir / "submission_information.txt").write_text("job 12345\n")
    if with_link_script:
        (run_dir / "link_results.sh").write_text('#!/bin/bash\nln -s "$REAL_OUTPUT" "$1"\n')
    cache = run_dir / ".cwl_cache" / "0123456789abcdef0123456789abcdef" / "simOutput"
    cache.mkdir(parents=True)
    (cache / "simData.h5").write_text("field data\n")
    (run_dir / ".hidden").write_text("hidden payload\n")
    return run_dir


def _target(repository, cache=None, **overrides):
    target = {"type": "git", "repository": str(repository)}
    if cache is not None:
        target["cache"] = str(cache)
    target.update(overrides)
    return target


def _rc_params(targets, **overrides):
    values = {
        "archive": targets,
        "author": "A",
        "email": "a@b",
    }
    values.update(overrides)
    return values


def _tree_entries(shared, prefix):
    output = _git("ls-tree", "-r", "main", prefix, cwd=shared)
    entries = {}
    for line in output.splitlines():
        meta, _, path = line.partition("\t")
        mode, kind, sha = meta.split()
        entries[path[len(prefix) + 1 :]] = (mode, sha)
    return entries


def test_find_run_uuid_reads_organised_run_dir(tmp_path):
    run_dir = _make_run_dir(tmp_path, run_uuid="abc123")
    assert upload_output_module.find_run_uuid(run_dir) == "abc123"


def test_find_run_uuid_falls_back_to_setup_metadata(tmp_path):
    run_dir = tmp_path / "setup"
    metadata = run_dir / "metadata" / "pypicongpu_runner.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"run_uuid": "from-setup"}))
    assert upload_output_module.find_run_uuid(run_dir) == "from-setup"


def test_find_run_uuid_missing_metadata_errors(tmp_path):
    run_dir = tmp_path / "empty_run"
    run_dir.mkdir()
    with pytest.raises(upload_output_module.UploadOutputError, match="run metadata"):
        upload_output_module.find_run_uuid(run_dir)


def test_find_run_uuid_missing_key_errors(tmp_path):
    run_dir = _make_run_dir(tmp_path, metadata={"run_dir": "/somewhere"})
    with pytest.raises(upload_output_module.UploadOutputError, match="run_uuid"):
        upload_output_module.find_run_uuid(run_dir)


# --- payload / policy unit tests -------------------------------------------


def test_policy_defaults():
    limits = upload_policy.OutputLimits()
    assert limits.max_total_size == 10_000_000_000
    assert limits.max_file_size == 3_000_000_000
    assert limits.max_files == 20_000
    assert upload_policy.DEFAULT_MAX_TOTAL_SIZE == 10_000_000_000
    assert upload_policy.DEFAULT_MAX_FILE_SIZE == 3_000_000_000
    assert upload_policy.DEFAULT_MAX_FILES == 20_000


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("100", 100),
        ("500MB", 500_000_000),
        ("4GiB", 4 * 1024**3),
        ("3G", 3 * 1024**3),
        ("2T", 2 * 1024**4),
        ("10K", 10 * 1024),
        ("2MiB", 2 * 1024**2),
        ("1KiB", 1024),
        ("1TB", 1000**4),
    ],
)
def test_parse_size_units(text, expected):
    assert upload_policy.parse_size(text) == expected


@pytest.mark.parametrize("text", ["0", "-1", "", "1XB", "1.5GB", "4GiBB", "abc"])
def test_parse_size_rejects_invalid(text):
    with pytest.raises(ValueError):
        upload_policy.parse_size(text)


def test_resolve_upload_options_per_target_and_cli_overrides(tmp_path):
    target = archive_config.parse_archive_targets(
        {
            "archive": {
                "type": "git",
                "repository": "/repo",
                "branch": "trunk",
                "max_total_size": "2GB",
                "max_file_size": "1GiB",
                "max_files": 123,
                "exclude": [".cwl_cache", "*.tmp"],
                "annex_remote": "custom",
                "annex_jobs": 4,
            }
        }
    )[0]
    options = upload_output_module.resolve_upload_options(target)
    assert options.name == "archive"
    assert options.required is True
    assert options.repository == "/repo"
    assert options.branch == "trunk"
    assert options.limits.max_total_size == 2_000_000_000
    assert options.limits.max_file_size == 1024**3
    assert options.limits.max_files == 123
    assert options.exclude == (".cwl_cache", "*.tmp")
    assert options.annex_remote == "custom"
    assert options.annex_jobs == 4

    overridden = upload_output_module.resolve_upload_options(
        target,
        max_total_size="500MB",
        max_file_size=1024,
        max_files=7,
        exclude=["*.log"],
    )
    assert overridden.repository == "/repo"
    assert overridden.branch == "trunk"
    assert overridden.limits.max_total_size == 500_000_000
    assert overridden.limits.max_file_size == 1024
    assert overridden.limits.max_files == 7
    assert overridden.exclude == ("*.log",)


def test_invalid_archive_config_names_key(tmp_path):
    with patch.object(upload_output_module, "rc_params", _rc_params(_target("/unused", max_files="many"))):
        with pytest.raises(archive_config.ArchiveConfigError, match="max_files"):
            upload_output_module.upload_output(_make_full_run(tmp_path))


def test_cli_invalid_values_exit_2(tmp_path, capsys):
    run_dir = _make_full_run(tmp_path)
    for args in (
        ["upload-output", str(run_dir), "--dry-run", "--max-total-size", "0"],
        ["upload-output", str(run_dir), "--dry-run", "--max-file-size", "4XB"],
        ["upload-output", str(run_dir), "--dry-run", "--max-files", "0"],
        ["upload-output", str(run_dir), "--dry-run", "--exclude", "/absolute"],
        ["upload-output", str(run_dir), "--dry-run", "--exclude", "../escape"],
    ):
        with pytest.raises(SystemExit) as error:
            cli.main(args)
        assert error.value.code == 2


def test_invalid_config_cli_exit_1_and_names_key(tmp_path, capsys):
    run_dir = _make_full_run(tmp_path)
    with patch.object(
        upload_output_module,
        "rc_params",
        _rc_params(_target("/unused", tmp_path / "cache", max_files=0)),
    ):
        assert cli.main(["upload-output", str(run_dir), "--dry-run"]) == 1
    assert "max_files" in capsys.readouterr().err


def test_plan_counts_hardlinks_and_sparse_logical_sizes_and_dereferences_symlinks(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "data.txt").write_text("0123456789")
    (run_dir / "hardlink.txt").symlink_to("data.txt")  # symlink duplicate counts separately
    os.link(run_dir / "data.txt", run_dir / "hardlink2.txt")
    with (run_dir / "sparse.bin").open("wb") as handle:
        handle.truncate(100_000)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content\n")
    (run_dir / "outside-link.txt").symlink_to(outside)
    plan = upload_output_module.plan_output_upload(run_dir)
    entries = {entry.path: entry for entry in plan.files}
    assert entries["outside-link.txt"].source == outside.resolve()
    assert entries["data.txt"].size == 10
    assert entries["hardlink.txt"].size == 10
    assert entries["hardlink2.txt"].size == 10
    assert entries["sparse.bin"].size == 100_000
    assert plan.selected_bytes == 100_000 + 10 * 3 + len(b"outside content\n")
    assert plan.manifest is None


def test_plan_warning_band_at_80_percent(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "big.txt").write_text("x" * 85)
    limits = upload_policy.OutputLimits(max_total_size=1000, max_file_size=100, max_files=100)
    plan = upload_policy.build_output_plan(run_dir, limits)
    assert any("85%" in warning for warning in plan.warnings)
    accepted = upload_policy.build_output_plan(
        run_dir, upload_policy.OutputLimits(max_total_size=1000, max_file_size=200, max_files=100)
    )
    assert not accepted.rejected


def test_plan_collects_all_violations(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "a.txt").write_text("x" * 30)
    (run_dir / "b.txt").write_text("y" * 30)
    limits = upload_policy.OutputLimits(max_total_size=20, max_file_size=10, max_files=1)
    plan = upload_policy.build_output_plan(run_dir, limits)
    kinds = {violation.kind for violation in plan.violations}
    assert kinds == {"max-file-size", "max-total-size", "max-files"}
    message = upload_policy.format_rejection(plan)
    assert "a.txt" in message and "b.txt" in message
    assert "--max-total-size" in message and "--skip-oversized" in message


def test_skip_oversized_manifest_content_and_recheck(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / ".cwl_cache").mkdir(parents=True)
    (run_dir / ".cwl_cache" / "cached.txt").write_text("cached\n")
    (run_dir / "small.txt").write_text("small\n")
    (run_dir / "large.bin").write_bytes(b"z" * 50)
    limits = upload_policy.OutputLimits(max_total_size=10_000, max_file_size=20, max_files=100)
    plan = upload_policy.build_output_plan(run_dir, limits, exclude_patterns=(".cwl_cache",), skip_oversized=True)
    assert not plan.rejected
    assert [entry.path for entry in plan.files] == ["small.txt"]
    assert plan.manifest is not None
    manifest = json.loads(plan.manifest.content)
    assert manifest["exclude_patterns"] == [".cwl_cache"]
    assert manifest["excluded_paths"] == [".cwl_cache"]
    assert manifest["skipped"] == [
        {"path": "large.bin", "size_bytes": 50, "limit_bytes": 20, "reason": "max-file-size"}
    ]
    assert plan.selected_count == 2  # small + manifest
    assert plan.selected_bytes == len(b"small\n") + plan.manifest.size

    # hard count/total limits are re-checked after skipping
    too_small_total = upload_policy.OutputLimits(max_total_size=10, max_file_size=20, max_files=100)
    rejected = upload_policy.build_output_plan(
        run_dir, too_small_total, exclude_patterns=(".cwl_cache",), skip_oversized=True
    )
    assert rejected.rejected

    too_few = upload_policy.OutputLimits(max_total_size=10_000, max_file_size=20, max_files=1)
    rejected_count = upload_policy.build_output_plan(
        run_dir, too_few, exclude_patterns=(".cwl_cache",), skip_oversized=True
    )
    assert any(violation.kind == "max-files" for violation in rejected_count.violations)


def test_skip_oversized_everything_rejected(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "large.txt").write_text("x" * 50)
    plan = upload_policy.build_output_plan(
        run_dir,
        upload_policy.OutputLimits(max_total_size=1000, max_file_size=10, max_files=100),
        skip_oversized=True,
    )
    assert any(violation.kind == "empty" for violation in plan.violations)


def test_manifest_collision_is_error(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "payload.txt").write_text("data")
    (run_dir / upload_policy.MANIFEST_NAME).write_text("{}")
    with pytest.raises(upload_policy.PayloadScanError, match="collide"):
        upload_policy.build_output_plan(
            run_dir,
            upload_policy.OutputLimits(),
            exclude_patterns=("*.tmp",),
        )


def test_scan_rejects_secret_names_and_dangling_cycle_special(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "ok.txt").write_text("data")

    secret = tmp_path / "secret_run"
    secret.mkdir()
    (secret / "s3.env").write_text("AWS_SECRET_ACCESS_KEY=x")
    with pytest.raises(upload_policy.PayloadScanError, match="secret"):
        upload_policy.scan_payload(secret)

    dotgit = tmp_path / "dotgit_run"
    (dotgit / ".git").mkdir(parents=True)
    (dotgit / ".git" / "config").write_text("secret")
    with pytest.raises(upload_policy.PayloadScanError, match="secret"):
        upload_policy.scan_payload(dotgit)

    dangling = tmp_path / "dangling_run"
    dangling.mkdir()
    (dangling / "link").symlink_to(tmp_path / "missing")
    with pytest.raises(upload_policy.PayloadScanError, match="dangling"):
        upload_policy.scan_payload(dangling)

    cycle = tmp_path / "cycle_run"
    (cycle / "sub").mkdir(parents=True)
    (cycle / "sub" / "loop").symlink_to(cycle)
    with pytest.raises(upload_policy.PayloadScanError, match="cycle"):
        upload_policy.scan_payload(cycle)

    special = tmp_path / "special_run"
    special.mkdir()
    os.mkfifo(special / "pipe")
    with pytest.raises(upload_policy.PayloadScanError, match="special"):
        upload_policy.scan_payload(special)

    if os.geteuid() != 0:
        unreadable = tmp_path / "unreadable_run"
        unreadable.mkdir()
        locked = unreadable / "locked.txt"
        locked.write_text("secret")
        locked.chmod(0)
        try:
            with pytest.raises(upload_policy.PayloadScanError, match="not readable"):
                upload_policy.scan_payload(unreadable)
        finally:
            locked.chmod(0o600)

    assert upload_policy.scan_payload(run_dir).files[0].path == "ok.txt"


# --- publishing on the plain path ------------------------------------------


def test_upload_output_publishes_full_run_dir(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="abc123")

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        results = upload_output_module.upload_output(run_dir)
    assert results["archive"].published

    entries = _tree_entries(shared, "runs/abc123/output")
    assert "input/metadata/pypicongpu_runner.json" in entries
    assert "input/param.txt" in entries
    assert "tbg/submit.start" in entries
    assert "submission_information.txt" in entries
    assert "link_results.sh" in entries
    assert ".cwl_cache/0123456789abcdef0123456789abcdef/simOutput/simData.h5" in entries
    assert ".hidden" in entries
    assert upload_policy.MANIFEST_NAME not in entries
    assert _git("show", "main:runs/abc123/output/input/param.txt", cwd=shared) == "input payload"
    assert _git("show", "main:runs/abc123/output/.hidden", cwd=shared) == "hidden payload"
    assert (cache / "runs/abc123/output/tbg/submit.start").read_text().startswith("#!/bin/bash")


def test_upload_output_dereferences_symlinks_at_link_path(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="sym123")
    stdout = tmp_path / "stdout"
    stdout.mkdir()
    (stdout / "data.txt").write_text("linked content\n")
    (run_dir / "simOutput").mkdir()
    (run_dir / "simOutput" / "output").symlink_to(stdout, target_is_directory=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content\n")
    (run_dir / "outside-link.txt").symlink_to(outside)
    (run_dir / "internal-link.txt").symlink_to("input/param.txt")

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        results = upload_output_module.upload_output(run_dir)
    assert results["archive"].published

    entries = _tree_entries(shared, "runs/sym123/output")
    assert entries["simOutput/output/data.txt"][0] == "100644"
    assert entries["outside-link.txt"][0] == "100644"
    assert entries["internal-link.txt"][0] == "100644"
    assert _git("show", "main:runs/sym123/output/simOutput/output/data.txt", cwd=shared) == "linked content"
    assert _git("show", "main:runs/sym123/output/outside-link.txt", cwd=shared) == "outside content"
    assert _git("show", "main:runs/sym123/output/internal-link.txt", cwd=shared) == "input payload"


def test_upload_output_excludes_and_manifest(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="exc123")
    (run_dir / "scratch.tmp").write_text("scratch\n")

    with patch.object(
        upload_output_module,
        "rc_params",
        _rc_params(_target(shared, cache, exclude=[".cwl_cache"])),
    ):
        results = upload_output_module.upload_output(run_dir, exclude=[".cwl_cache", "*.tmp"])
    assert results["archive"].published

    entries = _tree_entries(shared, "runs/exc123/output")
    assert ".cwl_cache" not in {path.split("/")[0] for path in entries}
    assert "scratch.tmp" not in entries
    assert upload_policy.MANIFEST_NAME in entries
    manifest = json.loads(_git("show", f"main:runs/exc123/output/{upload_policy.MANIFEST_NAME}", cwd=shared))
    assert manifest["exclude_patterns"] == ["*.tmp", ".cwl_cache"]
    assert manifest["excluded_paths"] == [".cwl_cache", "scratch.tmp"]
    assert manifest["skipped"] == []
    assert _git("show", "main:runs/exc123/output/input/param.txt", cwd=shared) == "input payload"


def test_upload_output_skip_oversized_writes_manifest(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="skip123")
    (run_dir / "large.dat").write_bytes(b"\x00\x01" * 100)

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        first = upload_output_module.upload_output(
            run_dir,
            max_file_size=100,
            skip_oversized=True,
            exclude=[".cwl_cache"],
        )
        second = upload_output_module.upload_output(
            run_dir,
            max_file_size=100,
            skip_oversized=True,
            exclude=[".cwl_cache"],
        )
    assert first["archive"].published
    assert second["archive"].status == "already-published"

    entries = _tree_entries(shared, "runs/skip123/output")
    assert "large.dat" not in entries
    manifest = json.loads(_git("show", f"main:runs/skip123/output/{upload_policy.MANIFEST_NAME}", cwd=shared))
    assert manifest["excluded_paths"] == [".cwl_cache"]
    assert manifest["skipped"] == [
        {"path": "large.dat", "size_bytes": 200, "limit_bytes": 100, "reason": "max-file-size"}
    ]


def test_upload_output_requires_archive_target(tmp_path):
    run_dir = _make_full_run(tmp_path)
    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        with pytest.raises(upload_output_module.UploadOutputError, match="archive"):
            upload_output_module.upload_output(run_dir)


def test_upload_output_rejects_legacy_shared_repo_config(tmp_path):
    run_dir = _make_full_run(tmp_path)
    with patch.object(
        upload_output_module,
        "rc_params",
        {"shared_repo": "/repo", "shared_repo_cache": "/cache"},
    ):
        with pytest.raises(archive_config.ArchiveConfigError, match="archive") as error:
            upload_output_module.upload_output(run_dir)
    assert "shared_repo" in str(error.value)


def test_upload_output_requires_output_content_target(tmp_path):
    run_dir = _make_full_run(tmp_path)
    config = _rc_params(_target("/repo", content=["setup"]))
    with patch.object(upload_output_module, "rc_params", config):
        with pytest.raises(upload_output_module.UploadOutputError, match="output"):
            upload_output_module.upload_output(run_dir)
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 1


def test_upload_output_is_idempotent_and_conflicts(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="abc123")

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        first = upload_output_module.upload_output(run_dir)
        count = _git("rev-list", "--count", "main", cwd=shared)
        second = upload_output_module.upload_output(run_dir)
        assert _git("rev-list", "--count", "main", cwd=shared) == count
        (run_dir / "input" / "param.txt").write_text("changed")
        with pytest.raises(shared_repo.SharedRepoError, match="different content"):
            upload_output_module.upload_output(run_dir)
    assert first["archive"].published
    assert second["archive"].status == "already-published"
    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_upload_output_uses_target_branch_and_cache(tmp_path):
    shared = _make_repository(tmp_path)
    _git("branch", "trunk", "main", cwd=shared)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="override")

    config = _rc_params(_target(shared, cache, branch="trunk"))
    with patch.object(upload_output_module, "rc_params", config):
        results = upload_output_module.upload_output(run_dir)
    assert results["archive"].published

    assert _git("show", "trunk:runs/override/output/input/param.txt", cwd=shared) == "input payload"


# --- CLI, dry run and policy rejection -------------------------------------


def test_cli_upload_output_publishes_and_reports_idempotency(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="cli123")

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        assert cli.main(["upload-output", str(run_dir)]) == 0
        assert "Published" in capsys.readouterr().out
        assert _git("show", "main:runs/cli123/output/input/param.txt", cwd=shared) == "input payload"

        count = _git("rev-list", "--count", "main", cwd=shared)
        assert cli.main(["upload-output", str(run_dir)]) == 0
        assert "already published" in capsys.readouterr().out
        assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_cli_upload_output_uses_configured_branch_and_cache(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    _git("branch", "trunk", "main", cwd=shared)
    initial_main = _git("rev-parse", "main", cwd=shared)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="override123")

    config = _rc_params(_target(shared, cache, branch="trunk"))
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 0
        assert "Published" in capsys.readouterr().out

    assert _git("show", "trunk:runs/override123/output/input/param.txt", cwd=shared) == "input payload"
    assert _git("rev-parse", "main", cwd=shared) == initial_main


def test_cli_removed_single_target_override_flags_are_rejected(tmp_path):
    for flag in ("--repository", "--branch", "--cache"):
        with pytest.raises(SystemExit) as error:
            cli.main(["upload-output", str(tmp_path / "run"), flag, "value"])
        assert error.value.code == 2


def test_cli_upload_output_errors_are_exit_1_with_stderr(tmp_path, capsys):
    run_dir = _make_full_run(tmp_path)
    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        assert cli.main(["upload-output", str(run_dir)]) == 1
    assert "archive" in capsys.readouterr().err

    shared = _make_repository(tmp_path / "repo")
    cache = tmp_path / "cache"
    empty_run = _make_run_dir(tmp_path / "no-uuid-run", with_metadata=False)
    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        assert cli.main(["upload-output", str(empty_run)]) == 1
    assert "metadata" in capsys.readouterr().err

    dangling_run = _make_full_run(tmp_path / "dangling")
    (dangling_run / "broken").symlink_to(tmp_path / "nowhere")
    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        assert cli.main(["upload-output", str(dangling_run)]) == 1
    assert "dangling" in capsys.readouterr().err


def test_cli_upload_output_conflict_is_nonzero_with_stderr(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="conflict123")

    with patch.object(upload_output_module, "rc_params", _rc_params(_target(shared, cache))):
        assert cli.main(["upload-output", str(run_dir)]) == 0
        capsys.readouterr()
        (run_dir / "input" / "param.txt").write_text("changed")
        assert cli.main(["upload-output", str(run_dir)]) == 1
    assert "different content" in capsys.readouterr().err


def test_cli_dry_run_inventory_and_no_repo_access(tmp_path, capsys, monkeypatch):
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="dry123")
    (run_dir / "large.log").write_text("L" * 50)
    (run_dir / "scratch.tmp").write_text("tmp\n")

    def forbidden(*args, **kwargs):
        raise AssertionError("dry run must not access the repository or cache")

    monkeypatch.setattr(shared_repo, "_cache_path", forbidden)
    monkeypatch.setattr(shared_repo, "_publish_locked", forbidden)

    config = _rc_params(_target(tmp_path / "missing.git"))
    with patch.object(upload_output_module, "rc_params", config):
        assert (
            cli.main(
                [
                    "upload-output",
                    str(run_dir),
                    "--dry-run",
                    "--max-file-size",
                    "1KiB",
                    "--exclude",
                    "*.tmp",
                ]
            )
            == 0
        )
    out = capsys.readouterr().out
    assert "Selected:" in out
    assert "Excluded:" in out
    assert "Largest selected files:" in out
    assert "Extension breakdown:" in out
    assert "large.log" in out
    assert ".txt" in out
    assert not cache.exists()


def test_cli_policy_rejection_exit_3_before_repo_mutation(tmp_path, capsys):
    run_dir = _make_full_run(tmp_path, run_uuid="reject123")
    (run_dir / "too-big.bin").write_bytes(b"\x00" * 100)
    cache = tmp_path / "cache"
    shared = tmp_path / "missing.git"

    config = _rc_params(_target(shared, cache))
    # dry run returns 3 and still prints the inventory
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--dry-run", "--max-file-size", "10", "--max-files", "1"]) == 3
    captured = capsys.readouterr()
    assert "Selected:" in captured.out
    assert "too-big.bin" in captured.err
    assert "would be rejected" in captured.err

    # actual upload rejects before creating a cache path/lock or touching the repository
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--max-file-size", "10"]) == 3
    assert "too-big.bin" in capsys.readouterr().err
    assert not cache.exists()
    assert not (tmp_path / "cache.lock").exists()
    assert not shared.exists()


def test_cli_config_exclude_used_and_cli_replaces_it(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir = _make_full_run(tmp_path, run_uuid="cfgexclude")
    (run_dir / "keep.log").write_text("log\n")
    config = _rc_params(_target(shared, cache, exclude=["input"]))
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 0
    entries = _tree_entries(shared, "runs/cfgexclude/output")
    assert not any(path.startswith("input/") for path in entries)
    assert "keep.log" in entries

    run_dir2 = _make_full_run(tmp_path / "second", run_uuid="cfgexclude2")
    (run_dir2 / "drop.log").write_text("log\n")
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir2), "--exclude", "*.log"]) == 0
    entries2 = _tree_entries(shared, "runs/cfgexclude2/output")
    assert "input/param.txt" in entries2
    assert "drop.log" not in entries2


# --- multi-target configuration and selection ------------------------------


def _multi_target_config(shared_a, shared_b, cache_a, cache_b, **extra):
    return _rc_params(
        [
            _target(shared_a, cache_a, name="primary"),
            _target(shared_b, cache_b, name="mirror"),
        ],
        **extra,
    )


def test_upload_output_multiple_targets_per_target_plans_and_manifests(tmp_path):
    shared_a = _make_repository(tmp_path / "a")
    shared_b = _make_repository(tmp_path / "b")
    shared_setup = _make_repository(tmp_path / "setup")
    setup_head = _git("rev-parse", "main", cwd=shared_setup)
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    run_dir = _make_full_run(tmp_path, run_uuid="multi1")
    (run_dir / "scratch.tmp").write_text("scratch\n")

    config = _rc_params(
        [
            _target(shared_a, cache_a, name="primary", exclude=[".cwl_cache"]),
            _target(shared_b, cache_b, name="mirror", exclude=["*.tmp"]),
            _target(shared_setup, tmp_path / "cache-setup", name="setup-only", content=["setup"]),
        ]
    )
    with patch.object(upload_output_module, "rc_params", config):
        results = upload_output_module.upload_output(run_dir)

    assert set(results) == {"primary", "mirror"}
    assert all(result.published for result in results.values())

    entries_a = _tree_entries(shared_a, "runs/multi1/output")
    assert ".cwl_cache" not in {path.split("/")[0] for path in entries_a}
    assert "scratch.tmp" in entries_a
    manifest_a = json.loads(_git("show", f"main:runs/multi1/output/{upload_policy.MANIFEST_NAME}", cwd=shared_a))
    assert manifest_a["exclude_patterns"] == [".cwl_cache"]
    assert manifest_a["excluded_paths"] == [".cwl_cache"]

    entries_b = _tree_entries(shared_b, "runs/multi1/output")
    assert ".cwl_cache" in {path.split("/")[0] for path in entries_b}
    assert "scratch.tmp" not in entries_b
    manifest_b = json.loads(_git("show", f"main:runs/multi1/output/{upload_policy.MANIFEST_NAME}", cwd=shared_b))
    assert manifest_b["exclude_patterns"] == ["*.tmp"]
    assert manifest_b["excluded_paths"] == ["scratch.tmp"]

    assert _git("rev-parse", "main", cwd=shared_setup) == setup_head


def test_cli_upload_output_archive_selection_and_errors(tmp_path, capsys):
    shared_a = _make_repository(tmp_path / "a")
    shared_b = _make_repository(tmp_path / "b")
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    run_dir = _make_full_run(tmp_path, run_uuid="select1")
    config = _rc_params(
        [
            _target(shared_a, cache_a, name="primary"),
            _target(shared_b, cache_b, name="mirror"),
            _target(tmp_path / "setup-repo", tmp_path / "cache-setup", name="setup-only", content=["setup"]),
        ]
    )
    initial_a = _git("rev-parse", "main", cwd=shared_a)

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--archive", "mirror"]) == 0
    out = capsys.readouterr().out
    assert "mirror" in out and "Published" in out
    assert _git("rev-parse", "main", cwd=shared_a) == initial_a
    assert _tree_entries(shared_b, "runs/select1/output")["input/param.txt"][0] == "100644"

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--archive", "nope"]) == 2
    err = capsys.readouterr().err
    assert "nope" in err and "primary" in err and "mirror" in err
    assert "setup-only" not in err

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--archive", "setup-only"]) == 2
    err = capsys.readouterr().err
    assert "setup-only" in err and "primary" in err and "mirror" in err


def test_upload_output_per_target_limit_rejection_and_cli_override(tmp_path, capsys):
    shared_a = _make_repository(tmp_path / "a")
    shared_b = _make_repository(tmp_path / "b")
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    run_dir = _make_full_run(tmp_path / "run", run_uuid="limit1")
    (run_dir / "large.bin").write_text("x" * 50)
    config = _rc_params(
        [
            _target(shared_a, cache_a, name="first", max_file_size=1000),
            _target(shared_b, cache_b, name="second", max_file_size=10),
        ]
    )
    initial_a = _git("rev-parse", "main", cwd=shared_a)
    initial_b = _git("rev-parse", "main", cwd=shared_b)

    # the second target rejects the large file; preflight rejects everything
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 3
    err = capsys.readouterr().err
    assert "first" not in err
    assert "second" in err and "large.bin" in err and "would be rejected" in err
    assert _git("rev-parse", "main", cwd=shared_a) == initial_a
    assert _git("rev-parse", "main", cwd=shared_b) == initial_b
    assert not cache_a.exists() and not cache_b.exists()

    # a global CLI limit applies to all selected targets
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--max-file-size", "1000"]) == 0
    assert _git("rev-parse", "main", cwd=shared_a) != initial_a
    assert _git("rev-parse", "main", cwd=shared_b) != initial_b
    assert "large.bin" in _tree_entries(shared_a, "runs/limit1/output")
    assert "large.bin" in _tree_entries(shared_b, "runs/limit1/output")


def test_cli_exclude_override_replaces_each_target_list(tmp_path, capsys):
    shared_a = _make_repository(tmp_path / "a")
    shared_b = _make_repository(tmp_path / "b")
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    run_dir = _make_full_run(tmp_path, run_uuid="exclude-multi")
    (run_dir / "scratch.tmp").write_text("scratch\n")
    config = _rc_params(
        [
            _target(shared_a, cache_a, name="first", exclude=[".cwl_cache"]),
            _target(shared_b, cache_b, name="second", exclude=["*.tmp"]),
        ]
    )

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--exclude", "input"]) == 0

    for shared in (shared_a, shared_b):
        entries = _tree_entries(shared, "runs/exclude-multi/output")
        assert not any(path.startswith("input/") for path in entries)
        assert ".cwl_cache" in {path.split("/")[0] for path in entries}
        assert "scratch.tmp" in entries
        manifest = json.loads(_git("show", f"main:runs/exclude-multi/output/{upload_policy.MANIFEST_NAME}", cwd=shared))
        assert manifest["exclude_patterns"] == ["input"]
        assert manifest["excluded_paths"] == ["input"]


def test_upload_output_preflight_collects_all_rejections(tmp_path, capsys):
    shared_a = _make_repository(tmp_path / "a")
    shared_b = _make_repository(tmp_path / "b")
    cache_a = tmp_path / "cache-a"
    cache_b = tmp_path / "cache-b"
    run_dir = _make_full_run(tmp_path, run_uuid="reject-all")
    (run_dir / "too-big.bin").write_bytes(b"\x00" * 50)
    config = _rc_params(
        [
            _target(shared_a, cache_a, name="first", max_file_size=5),
            _target(shared_b, cache_b, name="second", max_file_size=6),
        ]
    )
    initial_a = _git("rev-parse", "main", cwd=shared_a)
    initial_b = _git("rev-parse", "main", cwd=shared_b)

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 3
    captured = capsys.readouterr()
    assert "first" in captured.err and "second" in captured.err
    assert captured.err.count("would be rejected") == 2
    assert _git("rev-parse", "main", cwd=shared_a) == initial_a
    assert _git("rev-parse", "main", cwd=shared_b) == initial_b
    assert not cache_a.exists() and not cache_b.exists()


def test_upload_output_optional_target_failure_is_warning(tmp_path, capsys, caplog):
    shared = _make_repository(tmp_path / "good")
    config = _rc_params(
        [
            _target(tmp_path / "missing.git", tmp_path / "cache-bad", name="optional-bad", required=False),
            _target(shared, tmp_path / "cache-good", name="required-good"),
        ]
    )
    run_dir = _make_full_run(tmp_path / "run", run_uuid="optional1")

    with caplog.at_level(logging.WARNING):
        with patch.object(upload_output_module, "rc_params", config):
            assert cli.main(["upload-output", str(run_dir)]) == 0
    assert "optional-bad" in caplog.text
    assert "required-good" in capsys.readouterr().out
    assert _git("show", "main:runs/optional1/output/input/param.txt", cwd=shared) == "input payload"


def test_upload_output_required_failure_exits_nonzero(tmp_path, capsys):
    shared = _make_repository(tmp_path / "good")
    config = _rc_params(
        [
            _target(shared, tmp_path / "cache-good", name="optional-good", required=False),
            _target(tmp_path / "missing.git", tmp_path / "cache-bad", name="required-bad"),
        ]
    )
    run_dir = _make_full_run(tmp_path / "run", run_uuid="required1")

    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir)]) == 1
    err = capsys.readouterr().err
    assert "required-bad" in err
    # the optional target before the required one was already published
    assert _git("show", "main:runs/required1/output/input/param.txt", cwd=shared) == "input payload"


def test_cli_dry_run_per_target_inventory_and_rejection(tmp_path, capsys, monkeypatch):
    run_dir = _make_full_run(tmp_path / "run", run_uuid="dry-multi")
    (run_dir / "large.log").write_text("L" * 50)
    (run_dir / "scratch.tmp").write_text("tmp\n")

    def forbidden(*args, **kwargs):
        raise AssertionError("dry run must not access the repository or cache")

    monkeypatch.setattr(shared_repo, "_cache_path", forbidden)
    monkeypatch.setattr(shared_repo, "_publish_locked", forbidden)

    config = _rc_params(
        [
            _target(tmp_path / "missing-a", tmp_path / "cache-a", name="first", max_file_size=20),
            _target(tmp_path / "missing-b", tmp_path / "cache-b", name="second", max_file_size=1000),
        ]
    )
    with patch.object(upload_output_module, "rc_params", config):
        assert cli.main(["upload-output", str(run_dir), "--dry-run"]) == 3
    captured = capsys.readouterr()
    assert "Archive target 'first'" in captured.out
    assert "Archive target 'second'" in captured.out
    assert captured.out.count("Selected:") == 2
    assert "first" in captured.err and "would be rejected" in captured.err
    assert "second" not in captured.err
    assert not (tmp_path / "cache-a").exists() and not (tmp_path / "cache-b").exists()

    accepting = _rc_params(
        [
            _target(tmp_path / "missing-a", tmp_path / "cache-a", name="first", max_file_size=1000),
            _target(tmp_path / "missing-b", tmp_path / "cache-b", name="second", max_file_size=1000),
        ]
    )
    with patch.object(upload_output_module, "rc_params", accepting):
        assert cli.main(["upload-output", str(run_dir), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Archive target 'first'" in captured.out
    assert "Archive target 'second'" in captured.out


# --- annex route integration -----------------------------------------------


def _has_git_annex():
    return shutil.which("git-annex") is not None


requires_annex = pytest.mark.skipif(not _has_git_annex(), reason="requires git-annex")


def _make_annex_repository(tmp_path, *, rules=None):
    seed = tmp_path / "seed"
    _init_repo(seed)
    rules = rules or (
        "* annex.backend=MD5E\n"
        "**/.git* annex.largefiles=nothing\n"
        "* annex.largefiles=((mimeencoding=binary)and(largerthan=0))\n"
    )
    (seed / ".gitattributes").write_text(rules)
    (seed / "README.txt").write_text("seed text\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)
    _git("annex", "init", cwd=seed)
    remote_dir = tmp_path / "s3-remote"
    remote_dir.mkdir()
    _git(
        "annex",
        "initremote",
        "s3",
        "type=directory",
        f"directory={remote_dir}",
        "encryption=none",
        "autoenable=true",
        cwd=seed,
    )
    uuid = _git("show", "git-annex:remote.log", cwd=seed).split()[0]
    shared = tmp_path / "shared.git"
    _git("clone", "--bare", str(seed), str(shared), cwd=tmp_path)
    _git("config", "uploadpack.allowFilter", "true", cwd=shared)
    return shared, remote_dir, uuid


def _preconfigure_annex_cache(shared, cache, remote_dir, uuid):
    url = shared.absolute().as_uri()
    _git("clone", "--filter=blob:none", "--sparse", url, str(cache), cwd=shared.parent)
    _git("config", "remote.s3.annex-directory", str(remote_dir), cwd=cache)
    _git("config", "remote.s3.annex-uuid", uuid, cwd=cache)


def _configure_annex_consumer(consumer, remote_dir, uuid):
    _git("config", "user.name", "Test", cwd=consumer)
    _git("config", "user.email", "test@example.com", cwd=consumer)
    _git("config", "remote.s3.annex-directory", str(remote_dir), cwd=consumer)
    _git("config", "remote.s3.annex-uuid", uuid, cwd=consumer)
    result = subprocess.run(["git", "annex", "init"], cwd=consumer, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"git annex init failed: {result.stdout}\n{result.stderr}"


def _verify_annex_consumer_remote(consumer, remote="s3"):
    result = subprocess.run(
        ["git", "annex", "verifyremote", remote],
        cwd=consumer,
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(r"--safe\s+(\d+)", result.stdout + result.stderr)
    if match:
        _git("annex", "verifyremote", remote, "--safe", match.group(1), cwd=consumer)


@requires_annex
def test_annex_push_output_text_binary_split_single_parent_and_consumer(tmp_path):
    shared, remote_dir, uuid = _make_annex_repository(tmp_path)
    cache = tmp_path / "cache"
    _preconfigure_annex_cache(shared, cache, remote_dir, uuid)
    initial_annex = _git("rev-parse", "git-annex", cwd=shared)

    payload = tmp_path / "output"
    payload.mkdir()
    (payload / "text.txt").write_text("plain text\n")
    binary = b"\x00\x01\x02binary payload\xff"
    (payload / "data.bin").write_bytes(binary)
    # directory symlink dereferences before the annex rules apply
    stdout = tmp_path / "stdout"
    stdout.mkdir()
    (stdout / "nested.bin").write_bytes(b"\x00nested")
    (payload / "simOutput").symlink_to(stdout, target_is_directory=True)

    assert (
        shared_repo.push_directory(
            payload,
            "annex1",
            shared,
            target="output",
            cache_dir=cache,
            author="A",
            email="a@b",
            required=True,
        )
        is True
    )

    parents = _git("rev-list", "--parents", "-1", "main", cwd=shared).split()
    assert len(parents) == 2  # single-parent annex commit
    entries = _tree_entries(shared, "runs/annex1/output")
    assert entries["text.txt"][0] == "100644"
    assert entries["data.bin"][0] == "120000"
    assert entries["simOutput/nested.bin"][0] == "120000"
    assert _git("show", "main:runs/annex1/output/text.txt", cwd=shared) == "plain text"
    assert "annex/objects" in _git("show", "main:runs/annex1/output/data.bin", cwd=shared)
    assert _git("rev-parse", "git-annex", cwd=shared) != initial_annex

    # idempotent and conflict
    assert (
        shared_repo.push_directory(
            payload,
            "annex1",
            shared,
            target="output",
            cache_dir=cache,
            author="A",
            email="a@b",
            required=True,
        )
        is False
    )
    (payload / "text.txt").write_text("changed\n")
    with pytest.raises(shared_repo.SharedRepoError, match="different content"):
        shared_repo.push_directory(
            payload,
            "annex1",
            shared,
            target="output",
            cache_dir=cache,
            author="A",
            email="a@b",
            required=True,
        )
    (payload / "text.txt").write_text("plain text\n")

    # consumer with git annex get retrieves exact bytes
    consumer = tmp_path / "consumer"
    _git("clone", str(shared), str(consumer), cwd=tmp_path)
    _configure_annex_consumer(consumer, remote_dir, uuid)
    _verify_annex_consumer_remote(consumer)
    _git("annex", "get", "runs/annex1/output/data.bin", cwd=consumer)
    _git("annex", "get", "runs/annex1/output/simOutput/nested.bin", cwd=consumer)
    assert (consumer / "runs/annex1/output/data.bin").read_bytes() == binary
    assert (consumer / "runs/annex1/output/simOutput/nested.bin").read_bytes() == b"\x00nested"
    assert (consumer / "runs/annex1/output/text.txt").read_text() == "plain text\n"


@requires_annex
def test_annex_push_setup_route(tmp_path):
    shared, remote_dir, uuid = _make_annex_repository(tmp_path)
    cache = tmp_path / "cache"
    _preconfigure_annex_cache(shared, cache, remote_dir, uuid)
    setup = tmp_path / "setup"
    setup.mkdir()
    (setup / "run.txt").write_text("setup text\n")
    (setup / "binary.dat").write_bytes(b"\x00setup binary")
    assert shared_repo.push_setup(
        setup,
        "setupan1",
        shared,
        cache_dir=cache,
        author="A",
        email="a@b",
        required=True,
    )
    entries = _tree_entries(shared, "runs/setupan1/setup")
    assert entries["run.txt"][0] == "100644"
    assert entries["binary.dat"][0] == "120000"
    assert len(_git("rev-list", "--parents", "-1", "main", cwd=shared).split()) == 2


@requires_annex
def test_annex_copy_happens_before_any_git_ref_push(tmp_path, monkeypatch):
    shared, remote_dir, uuid = _make_annex_repository(tmp_path)
    cache = tmp_path / "cache"
    _preconfigure_annex_cache(shared, cache, remote_dir, uuid)
    payload = tmp_path / "output"
    payload.mkdir()
    (payload / "data.bin").write_bytes(b"\x00binary")

    seen = []
    original = shared_repo._copy_annex_content

    def wrapped(cache_arg, prefix, remote, jobs, index_env):
        seen.append(
            (
                _git("rev-parse", "main", cwd=shared),
                _git("rev-parse", "git-annex", cwd=shared),
            )
        )
        return original(cache_arg, prefix, remote, jobs, index_env)

    monkeypatch.setattr(shared_repo, "_copy_annex_content", wrapped)
    before = (_git("rev-parse", "main", cwd=shared), _git("rev-parse", "git-annex", cwd=shared))
    assert shared_repo.push_directory(
        payload, "order1", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
    )
    assert seen == [before]
    after = (_git("rev-parse", "main", cwd=shared), _git("rev-parse", "git-annex", cwd=shared))
    assert after[0] != before[0]
    assert after[1] != before[1]


@requires_annex
def test_annex_copy_failure_pushes_no_refs(tmp_path, monkeypatch):
    shared, remote_dir, uuid = _make_annex_repository(tmp_path)
    cache = tmp_path / "cache"
    _preconfigure_annex_cache(shared, cache, remote_dir, uuid)
    payload = tmp_path / "output"
    payload.mkdir()
    (payload / "data.bin").write_bytes(b"\x00binary")
    before = (_git("rev-parse", "main", cwd=shared), _git("rev-parse", "git-annex", cwd=shared))

    def fail(*args, **kwargs):
        raise shared_repo.SharedRepoError("simulated copy failure")

    monkeypatch.setattr(shared_repo, "_copy_annex_content", fail)
    with pytest.raises(shared_repo.SharedRepoError, match="simulated copy failure"):
        shared_repo.push_directory(
            payload, "failcopy", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
        )
    assert (_git("rev-parse", "main", cwd=shared), _git("rev-parse", "git-annex", cwd=shared)) == before
    assert _git("status", "--porcelain", cwd=cache) == ""


@requires_annex
def test_annex_refuses_binary_on_non_annex_target_and_secret_guard(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    payload = tmp_path / "output"
    payload.mkdir()
    (payload / "data.bin").write_bytes(b"\x00binary")
    before = _git("rev-parse", "main", cwd=shared)
    with pytest.raises(shared_repo.SharedRepoError, match="binary content"):
        shared_repo.push_directory(
            payload, "refuse1", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
        )
    assert _git("rev-parse", "main", cwd=shared) == before
    assert _git("rev-parse", "HEAD", cwd=cache) == before

    for secret_name in ("s3.env", ".git"):
        secret_payload = tmp_path / f"secret-{secret_name.strip('.')}"
        secret_payload.mkdir()
        (secret_payload / "seed").mkdir()
        if secret_name == ".git":
            (secret_payload / ".git").mkdir()
            (secret_payload / ".git" / "config").write_text("secret\n")
        else:
            (secret_payload / "s3.env").write_text("AWS_SECRET_ACCESS_KEY=x\n")
        secret_cache = tmp_path / f"cache-{secret_name.strip('.')}"
        with pytest.raises(shared_repo.SharedRepoError, match="secret"):
            shared_repo.push_directory(
                secret_payload,
                "secret1",
                shared,
                target="output",
                cache_dir=secret_cache,
                author="A",
                email="a@b",
                required=True,
            )
        assert not secret_cache.exists()


def test_verify_annex_remote_parses_safe_and_tolerates_missing_command(tmp_path, monkeypatch):
    calls = []

    def fake_prompt(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            ["git", "annex", *args],
            0,
            stdout="If so, run:  git-annex verifyremote s3 --safe 7\n",
            stderr="",
        )

    monkeypatch.setattr(shared_repo, "_annex", fake_prompt)
    shared_repo._verify_annex_remote(tmp_path, "s3")
    assert calls == [("verifyremote", "s3"), ("verifyremote", "s3", "--safe", "7")]

    calls.clear()

    def fake_verified(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            ["git", "annex", *args], 0, stdout="There have been no changes.\n", stderr=""
        )

    monkeypatch.setattr(shared_repo, "_annex", fake_verified)
    shared_repo._verify_annex_remote(tmp_path, "s3")
    assert calls == [("verifyremote", "s3")]

    def fake_old(*args, **kwargs):
        return subprocess.CompletedProcess(
            ["git", "annex", *args], 1, stdout="", stderr="git-annex: Unknown command 'verifyremote'.\n"
        )

    monkeypatch.setattr(shared_repo, "_annex", fake_old)
    shared_repo._verify_annex_remote(tmp_path, "s3")


def test_annex_prerequisites_remote_and_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_repo.shutil, "which", lambda name: "/usr/bin/git-annex")
    monkeypatch.setattr(shared_repo, "_annex_remote_config", lambda cache, remote: {"name": "s3", "type": "S3"})
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    with pytest.raises(shared_repo.SharedRepoError, match="credentials"):
        shared_repo._check_annex_prerequisites(tmp_path, "s3")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    shared_repo._check_annex_prerequisites(tmp_path, "s3")

    def remote_config(cache, remote):
        if remote != "s3":
            raise shared_repo.SharedRepoError(
                f"annex special remote {remote!r} is not configured in git-annex:remote.log"
            )
        return {"name": "s3", "type": "directory"}

    monkeypatch.setattr(shared_repo, "_annex_remote_config", remote_config)
    with pytest.raises(shared_repo.SharedRepoError, match="not configured"):
        shared_repo._check_annex_prerequisites(tmp_path, "missing")


@requires_annex
def test_annex_missing_remote_prerequisite_refuses(tmp_path):
    shared, remote_dir, uuid = _make_annex_repository(tmp_path)
    cache = tmp_path / "cache"
    _preconfigure_annex_cache(shared, cache, remote_dir, uuid)
    payload = tmp_path / "output"
    payload.mkdir()
    (payload / "data.bin").write_bytes(b"\x00binary")
    with pytest.raises(shared_repo.SharedRepoError, match="not configured"):
        shared_repo.push_directory(
            payload,
            "missingremote",
            shared,
            target="output",
            cache_dir=cache,
            author="A",
            email="a@b",
            required=True,
            annex_remote="missing",
        )
    assert _git("rev-parse", "main", cwd=shared) == _git("rev-parse", "main", cwd=shared)


def test_public_api_does_not_require_datalad():
    assert upload_output_module.upload_output is not None


@requires_annex
def test_upload_output_multi_target_with_plain_and_annex_target(tmp_path):
    plain_shared = _make_repository(tmp_path / "plain")
    annex_shared, remote_dir, uuid = _make_annex_repository(tmp_path / "annex")
    cache_plain = tmp_path / "cache-plain"
    cache_annex = tmp_path / "cache-annex"
    _preconfigure_annex_cache(annex_shared, cache_annex, remote_dir, uuid)
    initial_annex = _git("rev-parse", "git-annex", cwd=annex_shared)

    run_dir = _make_full_run(tmp_path / "run", run_uuid="annex-multi")
    (run_dir / "data.bin").write_bytes(b"\x00\x01binary payload")
    config = _rc_params(
        [
            _target(
                plain_shared,
                cache_plain,
                name="plain",
                exclude=[".cwl_cache", "*.bin"],
            ),
            _target(
                annex_shared,
                cache_annex,
                name="annex",
                exclude=[".cwl_cache"],
                annex_remote="s3",
                annex_jobs=2,
            ),
        ]
    )
    with patch.object(upload_output_module, "rc_params", config):
        results = upload_output_module.upload_output(run_dir)

    assert set(results) == {"plain", "annex"}
    assert all(result.published for result in results.values())

    plain_entries = _tree_entries(plain_shared, "runs/annex-multi/output")
    assert "data.bin" not in plain_entries
    assert "input/param.txt" in plain_entries
    annex_entries = _tree_entries(annex_shared, "runs/annex-multi/output")
    assert annex_entries["data.bin"][0] == "120000"
    assert annex_entries["input/param.txt"][0] == "100644"
    assert _git("rev-parse", "git-annex", cwd=annex_shared) != initial_annex
