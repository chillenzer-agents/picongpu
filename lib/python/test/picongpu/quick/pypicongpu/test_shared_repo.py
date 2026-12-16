"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

import logging
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from picongpu.picmi.simulation import Simulation
from picongpu.pypicongpu import shared_repo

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
    blob.write_bytes(os.urandom(2 * 1024 * 1024))
    _git("add", ".", cwd=seed)
    _git("commit", "-m", "seed", cwd=seed)

    shared = tmp_path / "shared.git"
    _git("clone", "--bare", str(seed), str(shared), cwd=tmp_path)
    _git("config", "uploadpack.allowFilter", "true", cwd=shared)
    return shared, _git("rev-parse", "main:runs/seed/setup/seed.bin", cwd=shared)


def _setup_with(path, name, content):
    path.mkdir()
    (path / name).write_text(content)
    return path


def test_push_setup_publishes_run(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)

    assert _git("show", "main:runs/abc123/setup/run.txt", cwd=shared) == "payload"
    assert (cache / "runs/abc123/setup/run.txt").read_text() == "payload"
    assert len(_git("rev-list", "--max-parents=0", "main", cwd=shared).splitlines()) == 2
    assert "abc123" in _git("log", "-1", "--format=%s", "main", cwd=shared)
    assert len(_git("rev-list", "--parents", "-1", "main", cwd=shared).split()) == 3


def test_push_setup_is_idempotent(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)
    count = _git("rev-list", "--count", "main", cwd=shared)

    assert not shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)
    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_push_setup_refuses_existing_uuid_with_different_content(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)
    count = _git("rev-list", "--count", "main", cwd=shared)
    (setup / "run.txt").write_text("changed")

    with pytest.raises(shared_repo.SharedRepoError, match="different content"):
        shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)
    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_push_setup_downloads_no_other_run_content(tmp_path):
    shared, seed_blob = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "abc123", shared, cache_dir=cache, author="A", email="a@b", required=True)

    objects = _git("rev-list", "--objects", "--all", "--missing=print", cwd=cache)
    assert f"?{seed_blob}" in objects.splitlines()
    assert not (cache / "runs/seed").exists()


def test_concurrent_writer_and_rejected_push_are_retried(tmp_path):
    shared, _ = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    first = _setup_with(tmp_path / "first", "a.txt", "a")
    assert shared_repo.push_setup(first, "first", shared, cache_dir=cache, author="A", email="a@b", required=True)

    foreign = tmp_path / "foreign"
    _git("clone", str(shared), str(foreign), cwd=tmp_path)
    _git("config", "user.name", "Foreign", cwd=foreign)
    _git("config", "user.email", "foreign@example.com", cwd=foreign)
    (foreign / "runs/foreign/setup").mkdir(parents=True)
    (foreign / "runs/foreign/setup/f.txt").write_text("foreign")
    _git("add", ".", cwd=foreign)
    _git("commit", "-m", "foreign", cwd=foreign)
    _git("push", "origin", "main", cwd=foreign)

    marker = shared / "rejected-once"
    # The container image sets a global core.hooksPath, so pin this repository's hooks.
    _git("config", "core.hooksPath", str(shared / "hooks"), cwd=shared)
    hook = shared / "hooks/pre-receive"
    hook.write_text(
        f'#!/bin/sh\nmarker="{marker}"\nif [ ! -e "$marker" ]; then\n    : > "$marker"\n    exit 1\nfi\nexit 0\n'
    )
    hook.chmod(0o755)

    second = _setup_with(tmp_path / "second", "b.txt", "b")
    assert shared_repo.push_setup(second, "second", shared, cache_dir=cache, author="A", email="a@b", required=True)

    assert marker.exists()
    for revision in ("main:runs/first/setup/a.txt", "main:runs/second/setup/b.txt", "main:runs/foreign/setup/f.txt"):
        assert _git("cat-file", "-e", revision, cwd=shared) == ""
    # the cache must be left clean at the newly published tip after the retry
    assert _git("status", "--porcelain", cwd=cache) == ""
    assert _git("rev-parse", "HEAD", cwd=cache) == _git("rev-parse", "main", cwd=shared)


def test_push_setup_empty_setup_returns_false(tmp_path, caplog):
    shared, _ = _make_repository(tmp_path)
    cache = tmp_path / "cache"
    empty = tmp_path / "empty"
    empty.mkdir()

    with caplog.at_level(logging.WARNING):
        assert not shared_repo.push_setup(
            empty, "empty", shared, cache_dir=cache, author="A", email="a@b", required=True
        )
    assert "empty" in caplog.text

    real = _setup_with(tmp_path / "real", "run.txt", "payload")
    assert shared_repo.push_setup(real, "real", shared, cache_dir=cache, author="A", email="a@b", required=True)


def test_push_setup_uses_requested_branch(tmp_path):
    shared, _ = _make_repository(tmp_path)
    initial_main = _git("rev-parse", "main", cwd=shared)
    _git("branch", "trunk", "main", cwd=shared)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(
        setup, "branch-test", shared, cache_dir=cache, branch="trunk", author="A", email="a@b", required=True
    )

    assert _git("show", "trunk:runs/branch-test/setup/run.txt", cwd=shared) == "payload"
    assert _git("rev-parse", "main", cwd=shared) == initial_main


def test_repository_url_normalisation(tmp_path):
    absolute = tmp_path / "repo.git"
    assert shared_repo._normalise_repository(absolute) == absolute.absolute().as_uri()
    assert shared_repo._normalise_repository(str(absolute)) == absolute.absolute().as_uri()
    assert shared_repo._normalise_repository("file:///x") == "file:///x"
    assert shared_repo._normalise_repository("git@host:repo") == "git@host:repo"


@pytest.mark.parametrize(
    ("repository", "expected"),
    [
        ("https://user:tok@h/r", "https://h/r"),
        ("https://tok@h/r", "https://h/r"),
        ("ssh://user@h/r", "ssh://h/r"),
        ("file:///a", "file:///a"),
        ("file://user@host/a", "file://user@host/a"),
        ("git@h:r", "git@h:r"),
        ("/tmp/repository", "/tmp/repository"),
    ],
)
def test_redact_credentials(repository, expected):
    assert shared_repo.redact_credentials(repository) == expected


def test_cache_path_empty_means_default(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache-home"))
    url = "file:///some/repository"
    default = shared_repo._cache_path(url, None)
    assert shared_repo._cache_path(url, "") == default
    assert shared_repo._cache_path(url, Path("")) == default


def test_cache_cannot_be_reused_for_another_repository(tmp_path):
    shared_a, _ = _make_repository(tmp_path / "a")
    shared_b, _ = _make_repository(tmp_path / "b")
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "one", shared_a, cache_dir=cache, author="A", email="a@b", required=True)
    head = _git("rev-parse", "main", cwd=shared_a)

    with pytest.raises(shared_repo.SharedRepoError, match="tracks"):
        shared_repo.push_setup(setup, "two", shared_b, cache_dir=cache, author="A", email="a@b", required=True)

    assert _git("rev-parse", "main", cwd=shared_a) == head
    assert _git("rev-parse", "HEAD", cwd=cache) == head


def test_cache_dir_pointing_at_normal_checkout_is_untouched(tmp_path):
    shared, _ = _make_repository(tmp_path)
    checkout = tmp_path / "checkout"
    _git("clone", str(shared), str(checkout), cwd=tmp_path)
    (checkout / "local.txt").write_text("local")
    head = _git("rev-parse", "HEAD", cwd=checkout)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")

    with pytest.raises(shared_repo.SharedRepoError, match="local changes"):
        shared_repo.push_setup(setup, "run", shared, cache_dir=checkout, author="A", email="a@b", required=True)

    assert (checkout / "local.txt").read_text() == "local"
    assert _git("rev-parse", "HEAD", cwd=checkout) == head
    assert _git("status", "--porcelain", cwd=checkout) == "?? local.txt"


def test_push_setup_ignores_ambient_git_environment(tmp_path, monkeypatch):
    shared, _ = _make_repository(tmp_path / "shared")
    decoy = tmp_path / "decoy"
    _init_repo(decoy)
    (decoy / "sentinel.txt").write_text("keep")
    _git("add", ".", cwd=decoy)
    _git("commit", "-m", "decoy", cwd=decoy)
    decoy_head = _git("rev-parse", "HEAD", cwd=decoy)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / ".git" / "index"))

    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")
    assert shared_repo.push_setup(
        setup, "env-safe", shared, cache_dir=tmp_path / "cache", author="A", email="a@b", required=True
    )

    assert _git("rev-parse", "HEAD", cwd=decoy) == decoy_head
    assert _git("status", "--porcelain", cwd=decoy) == ""
    assert _git("cat-file", "-e", "main:runs/env-safe/setup/run.txt", cwd=shared) == ""


def test_push_setup_os_error_obeys_required(tmp_path, monkeypatch, caplog):
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")

    def fail(*args, **kwargs):
        raise OSError("simulated failure")

    monkeypatch.setattr(shared_repo, "_publish_locked", fail)

    with caplog.at_level(logging.WARNING):
        assert not shared_repo.push_setup(setup, "uuid", tmp_path / "repository")
    assert "simulated failure" in caplog.text

    with pytest.raises(shared_repo.SharedRepoError, match="simulated failure"):
        shared_repo.push_setup(setup, "uuid", tmp_path / "repository", required=True)


def test_push_setup_rejects_invalid_arguments(tmp_path):
    with pytest.raises(shared_repo.SharedRepoError, match="non-negative"):
        shared_repo.push_setup(tmp_path, "uuid", tmp_path / "repository", retries=-1)
    for run_uuid in ("", ".", "..", "../escape", "a/b", "a b"):
        with pytest.raises(shared_repo.SharedRepoError, match="safe path component"):
            shared_repo.push_setup(tmp_path, run_uuid, tmp_path / "repository")


def test_cache_dir_must_be_empty_or_a_repository(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "run.txt", "payload")

    file_path = tmp_path / "file"
    file_path.write_text("not a directory")
    with pytest.raises(shared_repo.SharedRepoError, match="not a directory"):
        shared_repo.push_setup(setup, "one", shared, cache_dir=file_path, required=True)

    non_repo = tmp_path / "non-repo"
    non_repo.mkdir()
    (non_repo / "junk").write_text("junk")
    with pytest.raises(shared_repo.SharedRepoError, match="not a git repository"):
        shared_repo.push_setup(setup, "two", shared, cache_dir=non_repo, required=True)

    empty = tmp_path / "empty"
    empty.mkdir()
    assert shared_repo.push_setup(setup, "three", shared, cache_dir=empty, author="A", email="a@b", required=True)


def _fake_runner(tmp_path, events):
    fake = MagicMock()
    fake.setup_dir = tmp_path / "setup"
    fake.run_uuid = "deadbeef"
    fake.generate.side_effect = lambda **kwargs: events.append("generate")
    fake.run.side_effect = lambda: events.append("run")
    return fake


def test_picongpu_run_publishes_setup_before_run(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)
    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {
                "archive": {
                    "type": "git",
                    "repository": "/a",
                    "cache": "/c",
                    "branch": "trunk",
                },
                "author": "A",
                "email": "a@b",
            },
        ),
        patch(
            "picongpu.picmi.simulation.shared_repo.push_setup",
            side_effect=lambda *args, **kwargs: events.append("push"),
        ) as push,
    ):
        Simulation.model_construct().picongpu_run()

    assert events == ["generate", "push", "run"]
    push.assert_called_once_with(
        fake.setup_dir,
        "deadbeef",
        "/a",
        cache_dir="/c",
        branch="trunk",
        required=True,
        author="A",
        email="a@b",
        annex_remote="s3",
        annex_jobs=None,
    )


def test_picongpu_run_publishes_setup_to_all_setup_targets_only(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)
    calls = []

    def fake_push(*args, **kwargs):
        calls.append((args, kwargs))
        events.append("push")

    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {
                "archive": [
                    {
                        "name": "setup-a",
                        "type": "git",
                        "content": ["setup"],
                        "repository": "/a",
                        "cache": "/c",
                        "branch": "trunk",
                        "annex_remote": "custom",
                        "annex_jobs": 3,
                    },
                    {
                        "name": "output-only",
                        "type": "git",
                        "content": ["output"],
                        "repository": "/out",
                    },
                    {
                        "name": "setup-b",
                        "type": "git",
                        "content": ["setup", "output"],
                        "repository": "/b",
                        "required": False,
                    },
                ],
                "author": "A",
                "email": "a@b",
            },
        ),
        patch("picongpu.picmi.simulation.shared_repo.push_setup", side_effect=fake_push),
    ):
        Simulation.model_construct().picongpu_run()

    assert events == ["generate", "push", "push", "run"]
    assert [call[0][2] for call in calls] == ["/a", "/b"]
    first_args, first_kwargs = calls[0]
    assert first_args == (fake.setup_dir, "deadbeef", "/a")
    assert first_kwargs == {
        "cache_dir": "/c",
        "branch": "trunk",
        "required": True,
        "author": "A",
        "email": "a@b",
        "annex_remote": "custom",
        "annex_jobs": 3,
    }
    _, second_kwargs = calls[1]
    assert second_kwargs["required"] is False
    assert second_kwargs["branch"] == "main"
    assert second_kwargs["annex_remote"] == "s3"
    assert second_kwargs["annex_jobs"] is None


def test_picongpu_run_setup_required_default_aborts_before_run(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)

    def fail(*args, **kwargs):
        events.append("push")
        raise shared_repo.SharedRepoError("simulated publish failure")

    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {"archive": {"type": "git", "repository": "/a"}},
        ),
        patch("picongpu.picmi.simulation.shared_repo.push_setup", side_effect=fail) as push,
    ):
        with pytest.raises(shared_repo.SharedRepoError, match="simulated publish failure"):
            Simulation.model_construct().picongpu_run()

    assert events == ["generate", "push"]
    assert push.call_args.kwargs["required"] is True


def test_picongpu_run_setup_optional_failure_continues(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)

    def fail(*args, **kwargs):
        events.append("push")
        return False

    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {"archive": {"type": "git", "repository": "/a", "required": False}},
        ),
        patch("picongpu.picmi.simulation.shared_repo.push_setup", side_effect=fail) as push,
    ):
        Simulation.model_construct().picongpu_run()

    assert events == ["generate", "push", "run"]
    assert push.call_args.kwargs["required"] is False


def test_picongpu_run_skips_publishing_without_archive_targets(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)
    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch("picongpu.picmi.simulation.rc_params", {}),
        patch(
            "picongpu.picmi.simulation.shared_repo.push_setup",
            side_effect=AssertionError("must not publish"),
        ) as push,
    ):
        Simulation.model_construct().picongpu_run()

    assert events == ["generate", "run"]
    push.assert_not_called()


def test_picongpu_run_setup_optional_failure_warns_and_continues(tmp_path, caplog):
    events = []
    fake = _fake_runner(tmp_path, events)
    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {"archive": {"type": "git", "repository": "/a", "required": False}, "author": "A", "email": "a@b"},
        ),
        caplog.at_level(logging.WARNING),
    ):
        Simulation.model_construct().picongpu_run()

    assert events == ["generate", "run"]
    assert "could not publish setup" in caplog.text


def test_picongpu_run_rejects_legacy_shared_repo_config(tmp_path):
    events = []
    fake = _fake_runner(tmp_path, events)
    with (
        patch.object(Simulation, "picongpu_get_runner", return_value=fake),
        patch(
            "picongpu.picmi.simulation.rc_params",
            {"shared_repo": "/a", "shared_repo_branch": "trunk"},
        ),
        patch("picongpu.picmi.simulation.shared_repo.push_setup") as push,
    ):
        with pytest.raises(ValueError, match="shared_repo"):
            Simulation.model_construct().picongpu_run()

    assert events == ["generate"]
    push.assert_not_called()


def test_push_directory_publishes_output_target(tmp_path):
    shared, _ = _make_repository(tmp_path)
    output = _setup_with(tmp_path / "output", "simData.h5", "field data")
    cache = tmp_path / "cache"

    assert shared_repo.push_directory(
        output,
        "abc123",
        shared,
        target="output",
        cache_dir=cache,
        author="A",
        email="a@b",
        required=True,
    )

    assert _git("show", "main:runs/abc123/output/simData.h5", cwd=shared) == "field data"
    assert (cache / "runs/abc123/output/simData.h5").read_text() == "field data"
    assert len(_git("rev-list", "--max-parents=0", "main", cwd=shared).splitlines()) == 2
    assert "output" in _git("log", "-1", "--format=%s", "main", cwd=shared)
    assert len(_git("rev-list", "--parents", "-1", "main", cwd=shared).split()) == 3


def test_push_directory_output_target_is_idempotent(tmp_path):
    shared, _ = _make_repository(tmp_path)
    output = _setup_with(tmp_path / "output", "simData.h5", "field data")
    cache = tmp_path / "cache"

    assert shared_repo.push_directory(
        output, "abc123", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
    )
    count = _git("rev-list", "--count", "main", cwd=shared)

    assert not shared_repo.push_directory(
        output, "abc123", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
    )
    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_push_directory_output_target_refuses_different_content(tmp_path):
    shared, _ = _make_repository(tmp_path)
    output = _setup_with(tmp_path / "output", "simData.h5", "field data")
    cache = tmp_path / "cache"

    assert shared_repo.push_directory(
        output, "abc123", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
    )
    count = _git("rev-list", "--count", "main", cwd=shared)
    (output / "simData.h5").write_text("changed")

    with pytest.raises(shared_repo.SharedRepoError, match="different content"):
        shared_repo.push_directory(
            output, "abc123", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
        )
    assert _git("rev-list", "--count", "main", cwd=shared) == count


def test_push_directory_keeps_setup_and_output_of_same_run_separate(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = _setup_with(tmp_path / "setup", "input.txt", "setup")
    output = _setup_with(tmp_path / "output", "simData.h5", "output")
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "same", shared, cache_dir=cache, author="A", email="a@b", required=True)
    assert shared_repo.push_directory(
        output, "same", shared, target="output", cache_dir=cache, author="A", email="a@b", required=True
    )

    assert _git("show", "main:runs/same/setup/input.txt", cwd=shared) == "setup"
    assert _git("show", "main:runs/same/output/simData.h5", cwd=shared) == "output"


def test_push_directory_rejects_unsafe_target(tmp_path):
    for target in ("", ".", "..", "../escape", "a/b", "a b"):
        with pytest.raises(shared_repo.SharedRepoError, match="safe path component"):
            shared_repo.push_directory(tmp_path, "uuid", tmp_path / "repository", target=target)


def test_push_setup_dereferences_symlinks_in_plain_path(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = tmp_path / "setup"
    setup.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("linked setup content\n")
    (setup / "linked.txt").symlink_to(outside)
    cache = tmp_path / "cache"

    assert shared_repo.push_setup(setup, "sym", shared, cache_dir=cache, author="A", email="a@b", required=True)

    assert _git("ls-tree", "main", "runs/sym/setup/linked.txt", cwd=shared).startswith("100644 blob ")
    assert _git("show", "main:runs/sym/setup/linked.txt", cwd=shared) == "linked setup content"


def test_push_setup_refuses_binary_without_annex_and_rejects_secrets(tmp_path):
    shared, _ = _make_repository(tmp_path)
    setup = tmp_path / "setup"
    setup.mkdir()
    (setup / "binary.dat").write_bytes(b"\x00binary")
    cache = tmp_path / "cache"
    before = _git("rev-parse", "main", cwd=shared)

    with pytest.raises(shared_repo.SharedRepoError, match="binary content"):
        shared_repo.push_setup(setup, "bin", shared, cache_dir=cache, author="A", email="a@b", required=True)
    assert _git("rev-parse", "main", cwd=shared) == before

    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "s3.env").write_text("AWS_SECRET_ACCESS_KEY=x\n")
    secret_cache = tmp_path / "secret-cache"
    with pytest.raises(shared_repo.SharedRepoError, match="secret"):
        shared_repo.push_setup(secret, "secret", shared, cache_dir=secret_cache, author="A", email="a@b", required=True)
    assert not secret_cache.exists()


def test_copy_annex_content_uses_jobs_option(tmp_path, monkeypatch):
    calls = []

    def fake_annex(*args, **kwargs):
        calls.append((args, kwargs))
        import subprocess as _subprocess

        return _subprocess.CompletedProcess(["git", "annex", *args], 0, stdout="", stderr="")

    monkeypatch.setattr(shared_repo, "_annex", fake_annex)
    shared_repo._copy_annex_content(tmp_path, "runs/u/output", "s3", 3, {"GIT_INDEX_FILE": str(tmp_path / "idx")})
    args, kwargs = calls[0]
    assert args == ("copy", "--to", "s3", "-J", "3", "--", "runs/u/output")
    assert kwargs["env"] == {"GIT_INDEX_FILE": str(tmp_path / "idx")}

    calls.clear()
    shared_repo._copy_annex_content(tmp_path, "runs/u/output", "s3", None, None)
    assert calls[0][0] == ("copy", "--to", "s3", "--", "runs/u/output")
