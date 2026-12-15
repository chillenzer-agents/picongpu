"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Tests for publishing simulation outputs
(lib/python/picongpu/pypicongpu/upload_output.py) and the
``picongpu upload-output`` CLI subcommand.
"""

import json
import os
import shutil
import subprocess
from unittest.mock import patch

import pytest

from picongpu import cli
from picongpu.pypicongpu import shared_repo
from picongpu.pypicongpu import upload_output as upload_output_module

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="requires git")


def _git(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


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


def _write_link_script(run_dir, target):
    script = run_dir / "link_results.sh"
    script.write_text(f'#!/bin/bash\nln -s "{target}" "$1"\n')
    return script


def _make_run_with_link(tmp_path, *, run_uuid="run-uuid-1", target_name="real_simOutput"):
    run_dir = _make_run_dir(tmp_path, run_uuid=run_uuid)
    real_output = tmp_path / target_name
    real_output.mkdir()
    (real_output / "simData.h5").write_text("field data\n")
    nested = real_output / "checkpoints" / "step_0001"
    nested.mkdir(parents=True)
    (nested / "checkpoint.txt").write_text("checkpoint data\n")
    _write_link_script(run_dir, real_output)
    return run_dir, real_output


def _rc_params(shared, cache, **overrides):
    values = {
        "shared_repo": str(shared),
        "shared_repo_cache": str(cache),
        "author": "A",
        "email": "a@b",
    }
    values.update(overrides)
    return values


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


def test_resolve_output_dir_follows_link_results_script(tmp_path):
    run_dir, real_output = _make_run_with_link(tmp_path)
    assert upload_output_module.resolve_output_dir(run_dir) == real_output.resolve()


def test_resolve_output_dir_uses_direct_sim_output(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    direct = run_dir / "simOutput"
    direct.mkdir()
    (direct / "simData.h5").write_text("direct")
    assert upload_output_module.resolve_output_dir(run_dir) == direct.resolve()


def test_resolve_output_dir_accepts_symlinked_direct_sim_output(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    real_output = tmp_path / "elsewhere"
    real_output.mkdir()
    (run_dir / "simOutput").symlink_to(real_output)
    assert upload_output_module.resolve_output_dir(run_dir) == real_output.resolve()


def test_resolve_output_dir_errors_when_target_was_cleaned_up(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    cleaned = tmp_path / "cleaned_up"
    _write_link_script(run_dir, cleaned)
    with pytest.raises(upload_output_module.UploadOutputError, match="cleaned up|does not exist"):
        upload_output_module.resolve_output_dir(run_dir)


def test_resolve_output_dir_rejects_non_directory_target(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    not_a_directory = tmp_path / "output_file"
    not_a_directory.write_text("not a directory")
    _write_link_script(run_dir, not_a_directory)
    with pytest.raises(upload_output_module.UploadOutputError, match="not a directory"):
        upload_output_module.resolve_output_dir(run_dir)


def test_resolve_output_dir_errors_without_output_or_link_script(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    with pytest.raises(upload_output_module.UploadOutputError, match="no simulation output"):
        upload_output_module.resolve_output_dir(run_dir)


def test_resolve_output_dir_errors_when_link_script_fails(tmp_path):
    run_dir = _make_run_dir(tmp_path)
    (run_dir / "link_results.sh").write_text("#!/bin/bash\nexit 3\n")
    with pytest.raises(upload_output_module.UploadOutputError, match="could not resolve"):
        upload_output_module.resolve_output_dir(run_dir)


def test_upload_output_publishes_output_target(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, _ = _make_run_with_link(tmp_path, run_uuid="abc123")

    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert upload_output_module.upload_output(run_dir)

    assert _git("show", "main:runs/abc123/output/simData.h5", cwd=shared) == "field data"
    assert _git("show", "main:runs/abc123/output/checkpoints/step_0001/checkpoint.txt", cwd=shared) == "checkpoint data"
    assert not _git("ls-tree", "main", "runs/abc123/setup", cwd=shared)
    assert (cache / "runs/abc123/output/simData.h5").read_text() == "field data\n"


def test_upload_output_is_idempotent_on_second_call(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, _ = _make_run_with_link(tmp_path, run_uuid="abc123")

    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert upload_output_module.upload_output(run_dir) is True
        count = _git("rev-list", "--count", "main", cwd=shared)
        assert upload_output_module.upload_output(run_dir) is False

    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_upload_output_changed_content_conflicts(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, real_output = _make_run_with_link(tmp_path, run_uuid="abc123")

    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert upload_output_module.upload_output(run_dir) is True
        count = _git("rev-list", "--count", "main", cwd=shared)
        (real_output / "simData.h5").write_text("changed")
        with pytest.raises(shared_repo.SharedRepoError, match="different content"):
            upload_output_module.upload_output(run_dir)

    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_upload_output_requires_shared_repo(tmp_path):
    run_dir, _ = _make_run_with_link(tmp_path)
    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        with pytest.raises(upload_output_module.UploadOutputError, match="shared_repo"):
            upload_output_module.upload_output(run_dir)


def test_upload_output_repository_override_works_without_configured_repo(tmp_path):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, _ = _make_run_with_link(tmp_path, run_uuid="override")

    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        assert upload_output_module.upload_output(run_dir, repository=shared, branch="main", cache_dir=cache)

    assert _git("show", "main:runs/override/output/simData.h5", cwd=shared) == "field data"


def test_cli_upload_output_publishes_and_reports_idempotency(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, _ = _make_run_with_link(tmp_path, run_uuid="cli123")

    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert cli.main(["upload-output", str(run_dir)]) == 0
        assert "Published" in capsys.readouterr().out
        assert _git("show", "main:runs/cli123/output/simData.h5", cwd=shared) == "field data"

        count = _git("rev-list", "--count", "main", cwd=shared)
        assert cli.main(["upload-output", str(run_dir)]) == 0
        assert "already published" in capsys.readouterr().out
        assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_cli_upload_output_overrides_configuration(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    _git("branch", "trunk", "main", cwd=shared)
    initial_main = _git("rev-parse", "main", cwd=shared)
    cache = tmp_path / "cache"
    run_dir, _ = _make_run_with_link(tmp_path, run_uuid="override123")

    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        assert (
            cli.main(
                [
                    "upload-output",
                    str(run_dir),
                    "--repository",
                    str(shared),
                    "--branch",
                    "trunk",
                    "--cache",
                    str(cache),
                ]
            )
            == 0
        )
        assert "Published" in capsys.readouterr().out

    assert _git("show", "trunk:runs/override123/output/simData.h5", cwd=shared) == "field data"
    assert _git("rev-parse", "main", cwd=shared) == initial_main


def test_cli_upload_output_errors_are_nonzero_with_stderr(tmp_path, capsys):
    run_dir, _ = _make_run_with_link(tmp_path)

    with patch.object(upload_output_module, "rc_params", {"author": "A", "email": "a@b"}):
        assert cli.main(["upload-output", str(run_dir)]) != 0
    assert "shared_repo" in capsys.readouterr().err

    shared = _make_repository(tmp_path / "repo")
    cache = tmp_path / "cache"
    empty_run = _make_run_dir(tmp_path / "no-uuid-run", with_metadata=False)
    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert cli.main(["upload-output", str(empty_run)]) != 0
    assert "metadata" in capsys.readouterr().err

    missing_output_run = _make_run_dir(tmp_path / "missing-output-run")
    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert cli.main(["upload-output", str(missing_output_run)]) != 0
    assert "simulation output" in capsys.readouterr().err


def test_cli_upload_output_conflict_is_nonzero_with_stderr(tmp_path, capsys):
    shared = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    run_dir, real_output = _make_run_with_link(tmp_path, run_uuid="conflict123")

    with patch.object(upload_output_module, "rc_params", _rc_params(shared, cache)):
        assert cli.main(["upload-output", str(run_dir)]) == 0
        capsys.readouterr()
        (real_output / "simData.h5").write_text("changed")
        assert cli.main(["upload-output", str(run_dir)]) != 0
    assert "different content" in capsys.readouterr().err
