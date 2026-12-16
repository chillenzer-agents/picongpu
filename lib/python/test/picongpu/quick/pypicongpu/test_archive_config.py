"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Tests for the ``archive`` configuration schema
(lib/python/picongpu/pypicongpu/archive_config.py).
"""

from pathlib import Path

import pytest

from picongpu._rc_params import RCParams
from picongpu.pypicongpu import archive_config


def test_single_table_defaults():
    targets = archive_config.parse_archive_targets({"archive": {"type": "git", "repository": "/path/to/shared.git"}})
    assert len(targets) == 1
    target = targets[0]
    assert target.type == "git"
    assert target.name is None
    assert target.repository == "/path/to/shared.git"
    assert target.content == ("setup", "output")
    assert target.required is True
    assert target.branch == "main"
    assert target.cache is None
    assert target.annex_remote == "s3"
    assert target.annex_jobs is None
    assert target.max_total_size == 10_000_000_000
    assert target.max_file_size == 3_000_000_000
    assert target.max_files == 20_000
    assert target.exclude == ()
    assert archive_config.archive_target_name(target) == "archive"


def test_list_of_tables_and_all_fields():
    config = {
        "archive": [
            {
                "name": "primary",
                "type": "git",
                "content": ["output"],
                "required": False,
                "repository": "https://example.org/repo.git",
                "branch": "trunk",
                "cache": "/path/to/cache",
                "annex_remote": "custom",
                "annex_jobs": 4,
                "max_total_size": "2GB",
                "max_file_size": "1GiB",
                "max_files": 123,
                "exclude": [".cwl_cache", "*.tmp"],
            },
            {
                "name": "setup-copy",
                "type": "git",
                "content": ["setup"],
                "repository": "/path/to/second.git",
            },
        ]
    }
    targets = archive_config.parse_archive_targets(config)
    assert [target.name for target in targets] == ["primary", "setup-copy"]
    primary = targets[0]
    assert primary.content == ("output",)
    assert primary.required is False
    assert primary.repository == "https://example.org/repo.git"
    assert primary.branch == "trunk"
    assert primary.cache == "/path/to/cache"
    assert primary.annex_remote == "custom"
    assert primary.annex_jobs == 4
    assert primary.max_total_size == 2_000_000_000
    assert primary.max_file_size == 1024**3
    assert primary.max_files == 123
    assert primary.exclude == (".cwl_cache", "*.tmp")
    assert targets[1].required is True
    assert targets[1].content == ("setup",)


def test_path_values_are_accepted():
    targets = archive_config.parse_archive_targets(
        {"archive": {"type": "git", "repository": Path("/repo"), "cache": Path("/cache")}}
    )
    assert targets[0].repository == "/repo"
    assert targets[0].cache == "/cache"


@pytest.mark.parametrize("archive", [None, {}, []])
def test_missing_or_empty_archive_means_no_targets(archive):
    config = {} if archive is None else {"archive": archive}
    assert archive_config.parse_archive_targets(config) == ()


@pytest.mark.parametrize("archive", ["/repo", 42, ["/repo"], [{"type": "git", "repository": "/r"}, "bad"]])
def test_invalid_archive_shape_is_rejected(archive):
    with pytest.raises(archive_config.ArchiveConfigError, match="archive"):
        archive_config.parse_archive_targets({"archive": archive})


def test_unsupported_type_lists_supported_types():
    with pytest.raises(archive_config.ArchiveConfigError, match="supported types: 'git'"):
        archive_config.parse_archive_targets({"archive": {"type": "rsync", "repository": "/repo"}})


def test_missing_type_and_repository_are_reported():
    with pytest.raises(archive_config.ArchiveConfigError, match="type"):
        archive_config.parse_archive_targets({"archive": {"repository": "/repo"}})
    with pytest.raises(archive_config.ArchiveConfigError, match="repository"):
        archive_config.parse_archive_targets({"archive": {"type": "git"}})


def test_unknown_keys_are_rejected():
    with pytest.raises(archive_config.ArchiveConfigError, match="Extra inputs are not permitted") as error:
        archive_config.parse_archive_targets({"archive": {"type": "git", "repository": "/repo", "mystery": True}})
    assert "mystery" in str(error.value)


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("output", "content must be a list"),
        (["setup", "other"], "invalid content entry"),
        (["setup", "setup"], "duplicate content entry"),
        ([], "at least one"),
    ],
)
def test_invalid_content(content, match):
    with pytest.raises(archive_config.ArchiveConfigError, match=match):
        archive_config.parse_archive_targets({"archive": {"type": "git", "repository": "/r", "content": content}})


def test_multiple_targets_require_unique_non_empty_names():
    base = {"type": "git", "repository": "/r"}
    with pytest.raises(archive_config.ArchiveConfigError, match="name"):
        archive_config.parse_archive_targets({"archive": [base, {**base, "name": "b"}]})
    with pytest.raises(archive_config.ArchiveConfigError, match="unique"):
        archive_config.parse_archive_targets({"archive": [{**base, "name": "a"}, {**base, "name": "a"}]})
    with pytest.raises(archive_config.ArchiveConfigError, match="non-empty"):
        archive_config.parse_archive_targets({"archive": {**base, "name": ""}})


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("required", "true", "required must be a boolean"),
        ("branch", "", "branch"),
        ("annex_remote", "", "annex_remote"),
        ("annex_jobs", 0, "annex_jobs"),
        ("annex_jobs", True, "annex_jobs"),
        ("max_total_size", "nope", "invalid size"),
        ("max_file_size", 0, "positive"),
        ("max_files", "many", "max_files"),
        ("exclude", "not-a-list", "exclude"),
        ("exclude", ["/abs"], "exclude"),
        ("exclude", ["../escape"], "exclude"),
    ],
)
def test_invalid_target_fields(field, value, match):
    with pytest.raises(archive_config.ArchiveConfigError, match=match):
        archive_config.parse_archive_targets({"archive": {"type": "git", "repository": "/r", field: value}})


@pytest.mark.parametrize(
    "legacy_key",
    [
        "shared_repo",
        "shared_repo_branch",
        "shared_repo_cache",
        "shared_repo_required",
        "shared_repo_output_max_files",
        "shared_repo_annex_remote",
    ],
)
def test_legacy_shared_repo_keys_are_rejected(legacy_key):
    with pytest.raises(archive_config.ArchiveConfigError, match="archive") as error:
        archive_config.parse_archive_targets({legacy_key: "value"})
    assert legacy_key in str(error.value)


def test_selection_by_content_and_name():
    config = {
        "archive": [
            {"name": "setup-only", "type": "git", "content": ["setup"], "repository": "/setup"},
            {"name": "out-a", "type": "git", "content": ["output"], "repository": "/a"},
            {"name": "out-b", "type": "git", "content": ["setup", "output"], "repository": "/b"},
        ]
    }
    targets = archive_config.parse_archive_targets(config)
    assert [t.name for t in archive_config.archive_targets_for_content(targets, "setup")] == [
        "setup-only",
        "out-b",
    ]
    assert [t.name for t in archive_config.archive_targets_for_content(targets, "output")] == ["out-a", "out-b"]
    assert [t.name for t in archive_config.select_archive_targets(config, content="output")] == ["out-a", "out-b"]
    assert [t.name for t in archive_config.select_archive_targets(config, content="output", names=["out-b"])] == [
        "out-b"
    ]
    assert [
        t.name for t in archive_config.select_archive_targets(config, content="output", names=["out-b", "out-a"])
    ] == ["out-b", "out-a"]

    with pytest.raises(archive_config.ArchiveSelectionError, match="selectable targets") as error:
        archive_config.select_archive_targets(config, content="output", names=["setup-only"])
    assert "out-a" in str(error.value) and "out-b" in str(error.value)
    with pytest.raises(archive_config.ArchiveSelectionError, match="nope"):
        archive_config.select_archive_targets(config, content="output", names=["nope"])


def test_redact_archive_repositories_dict_and_list_form():
    metadata = {"archive": {"type": "git", "repository": "https://user:tok@example.org/repo.git"}}
    archive_config.redact_archive_repositories(metadata)
    assert metadata["archive"]["repository"] == "https://example.org/repo.git"

    metadata = {
        "archive": [
            {"name": "a", "type": "git", "repository": "https://user:tok@example.org/a.git"},
            {"name": "b", "type": "git", "repository": "ssh://user@example.org/b.git"},
            {"name": "c", "type": "git", "repository": "git@example.org:c.git"},
            {"name": "d", "type": "git", "repository": "/local/path"},
        ]
    }
    archive_config.redact_archive_repositories(metadata)
    assert [target["repository"] for target in metadata["archive"]] == [
        "https://example.org/a.git",
        "ssh://example.org/b.git",
        "git@example.org:c.git",
        "/local/path",
    ]


def test_parse_from_rc_params_object_and_legacy_guard():
    config = RCParams(archive={"type": "git", "repository": "/repo"})
    targets = archive_config.parse_archive_targets(config)
    assert len(targets) == 1
    assert targets[0].repository == "/repo"

    legacy = RCParams(shared_repo="/repo")
    with pytest.raises(archive_config.ArchiveConfigError, match="archive") as error:
        archive_config.parse_archive_targets(legacy)
    assert "shared_repo" in str(error.value)
