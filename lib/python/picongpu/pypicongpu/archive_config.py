"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Configuration schema for publishing simulation setups and outputs to one or
more archive targets.

The schema lives under the top-level ``archive`` key of the runtime
configuration (``.picongpurc.toml`` / ``rc_params``): a single ``[archive]``
table describes one target, repeated ``[[archive]]`` tables describe several.
"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from .upload_policy import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_FILE_SIZE,
    DEFAULT_MAX_TOTAL_SIZE,
    parse_size,
    validate_exclude_pattern,
)

__all__ = [
    "ArchiveConfigError",
    "ArchiveSelectionError",
    "ArchiveTarget",
    "CONTENTS",
    "SUPPORTED_ARCHIVE_TYPES",
    "archive_target_name",
    "archive_targets_for_content",
    "filter_archive_targets",
    "parse_archive_targets",
    "redact_archive_repositories",
    "select_archive_targets",
]

SUPPORTED_ARCHIVE_TYPES = ("git",)
CONTENTS = ("setup", "output")
_DEFAULT_CONTENT = CONTENTS


class ArchiveConfigError(ValueError):
    """Raised when the ``archive`` configuration is invalid or uses legacy keys."""


class ArchiveSelectionError(ValueError):
    """Raised when ``--archive NAME`` does not select a usable archive target."""


def _positive_int(value, description):
    if isinstance(value, bool):
        raise ValueError(f"{description} must be a positive integer, got {value!r}")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int) or value <= 0:
        raise ValueError(f"{description} must be a positive integer, got {value!r}")
    return value


def _non_empty_string(value, description):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{description} must be a non-empty string, got {value!r}")
    return value


def _path_or_url(value, description):
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{description} must be a non-empty path or URL string, got {value!r}")
    return value


class ArchiveTarget(BaseModel):
    """One validated archive target."""

    model_config = ConfigDict(extra="forbid")

    type: str
    name: str | None = None
    content: tuple[str, ...] = _DEFAULT_CONTENT
    required: bool = True
    repository: str
    branch: str = "main"
    cache: str | None = None
    annex_remote: str = "s3"
    annex_jobs: int | None = None
    max_total_size: int = DEFAULT_MAX_TOTAL_SIZE
    max_file_size: int = DEFAULT_MAX_FILE_SIZE
    max_files: int = DEFAULT_MAX_FILES
    exclude: tuple[str, ...] = ()

    @field_validator("type", mode="before")
    @classmethod
    def _validate_type(cls, value):
        supported = ", ".join(repr(item) for item in SUPPORTED_ARCHIVE_TYPES)
        if value not in SUPPORTED_ARCHIVE_TYPES:
            raise ValueError(f"unsupported archive type {value!r}; supported types: {supported}")
        return value

    @field_validator("required", mode="before")
    @classmethod
    def _validate_required(cls, value):
        if not isinstance(value, bool):
            raise ValueError(f"required must be a boolean, got {value!r}")
        return value

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value):
        if value is None:
            return None
        return _non_empty_string(value, "name")

    @field_validator("content", mode="before")
    @classmethod
    def _validate_content(cls, value):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"content must be a list containing 'setup' and/or 'output', got {value!r}")
        items = []
        for item in value:
            if item not in CONTENTS:
                raise ValueError(f"invalid content entry {item!r}; allowed values: 'setup', 'output'")
            if item in items:
                raise ValueError(f"duplicate content entry {item!r}")
            items.append(item)
        if not items:
            raise ValueError("content must contain at least one of 'setup', 'output'")
        return tuple(items)

    @field_validator("repository", mode="before")
    @classmethod
    def _validate_repository(cls, value):
        return _path_or_url(value, "repository")

    @field_validator("branch", mode="before")
    @classmethod
    def _validate_branch(cls, value):
        return _non_empty_string(value, "branch")

    @field_validator("cache", mode="before")
    @classmethod
    def _validate_cache(cls, value):
        if value is None:
            return None
        return _path_or_url(value, "cache")

    @field_validator("annex_remote", mode="before")
    @classmethod
    def _validate_annex_remote(cls, value):
        return _non_empty_string(value, "annex_remote")

    @field_validator("annex_jobs", mode="before")
    @classmethod
    def _validate_annex_jobs(cls, value):
        if value is None:
            return None
        return _positive_int(value, "annex_jobs")

    @field_validator("max_total_size", "max_file_size", mode="before")
    @classmethod
    def _validate_size(cls, value):
        return parse_size(value)

    @field_validator("max_files", mode="before")
    @classmethod
    def _validate_max_files(cls, value):
        return _positive_int(value, "max_files")

    @field_validator("exclude", mode="before")
    @classmethod
    def _validate_exclude(cls, value):
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"exclude must be a list of strings, got {value!r}")
        return tuple(validate_exclude_pattern(pattern) for pattern in value)


def _config_keys(config):
    if hasattr(config, "keys"):
        return list(config.keys())
    if hasattr(config, "items"):
        return [key for key, _ in config.items()]
    return []


def _check_legacy_keys(config):
    legacy = sorted(key for key in _config_keys(config) if isinstance(key, str) and key.startswith("shared_repo"))
    if legacy:
        keys = ", ".join(repr(key) for key in legacy)
        raise ArchiveConfigError(
            f"legacy configuration key(s) {keys} are no longer supported; "
            "configure archive targets with the top-level 'archive' key instead: "
            "one target uses an [archive] table and multiple targets use repeated [[archive]] tables "
            'with type = "git", repository = ..., plus optional name/content/required/branch/cache/'
            "annex_remote/annex_jobs/max_total_size/max_file_size/max_files/exclude fields"
        )


def _format_target_error(error, index, total):
    details = []
    for item in error.errors():
        location = ".".join(str(part) for part in item.get("loc", ()))
        message = item.get("msg", "invalid value")
        details.append(f"{location}: {message}" if location else message)
    label = "invalid archive target" if total == 1 else f"invalid archive target #{index + 1}"
    return f"{label}: " + "; ".join(details)


def parse_archive_targets(config) -> tuple[ArchiveTarget, ...]:
    """Parse and validate all archive targets from a runtime configuration.

    ``archive`` may be a single table (dict), a list of tables (TOML
    ``[[archive]]``), or missing/empty for no targets. Legacy top-level
    ``shared_repo*`` keys are rejected with a clear configuration error.
    """
    _check_legacy_keys(config)
    raw = config.get("archive") if hasattr(config, "get") else None
    if raw is None:
        return ()
    if isinstance(raw, dict):
        if not raw:
            return ()
        entries = [raw]
    elif isinstance(raw, list):
        if not raw:
            return ()
        if any(not isinstance(entry, dict) for entry in raw):
            raise ArchiveConfigError(
                "invalid 'archive' configuration: expected a table ([archive]) or a list of tables "
                f"([[archive]]), got a list containing {[type(entry).__name__ for entry in raw]!r}"
            )
        entries = raw
    else:
        raise ArchiveConfigError(
            "invalid 'archive' configuration: expected a table ([archive]) or a list of tables "
            f"([[archive]]), got {type(raw).__name__}: {raw!r}"
        )

    targets = []
    for index, entry in enumerate(entries):
        try:
            target = ArchiveTarget.model_validate(entry)
        except ValidationError as error:
            raise ArchiveConfigError(_format_target_error(error, index, len(entries))) from None
        targets.append(target)

    if len(targets) > 1:
        missing = [index for index, target in enumerate(targets) if target.name is None]
        if missing:
            positions = ", ".join(f"#{index + 1}" for index in missing)
            raise ArchiveConfigError(
                f"archive target(s) {positions} need a non-empty 'name' when multiple archive targets are configured"
            )
        seen = set()
        duplicates = []
        for target in targets:
            if target.name in seen and target.name not in duplicates:
                duplicates.append(target.name)
            seen.add(target.name)
        if duplicates:
            names = ", ".join(repr(name) for name in duplicates)
            raise ArchiveConfigError(f"archive target names must be unique; duplicate name(s): {names}")

    return tuple(targets)


def archive_target_name(target: ArchiveTarget) -> str:
    """Return the display/selection name of *target* (``archive`` if unnamed)."""
    return target.name if target.name is not None else "archive"


def archive_targets_for_content(targets, content) -> tuple[ArchiveTarget, ...]:
    """Filter *targets* to those publishing *content* (``setup`` or ``output``)."""
    if content not in CONTENTS:
        raise ValueError(f"unknown archive content {content!r}; expected one of {CONTENTS!r}")
    return tuple(target for target in targets if content in target.content)


def filter_archive_targets(targets, *, content="output", names=None) -> tuple[ArchiveTarget, ...]:
    """Select targets publishing *content*, optionally filtered by *names*."""
    candidates = archive_targets_for_content(targets, content)
    if names is None:
        return candidates
    mapping = {archive_target_name(target): target for target in candidates}
    selectable = ", ".join(repr(name) for name in mapping) or "(none)"
    selected = []
    for name in names:
        if name not in mapping:
            raise ArchiveSelectionError(
                f"archive target {name!r} is not configured for {content} publishing; selectable targets: {selectable}"
            )
        target = mapping[name]
        if target not in selected:
            selected.append(target)
    return tuple(selected)


def select_archive_targets(config, *, content="output", names=None) -> tuple[ArchiveTarget, ...]:
    """Parse *config* and select the targets publishing *content*."""
    return filter_archive_targets(parse_archive_targets(config), content=content, names=names)


def redact_archive_repositories(rc_metadata):
    """Strip userinfo credentials from every archive ``repository`` in *rc_metadata*.

    *rc_metadata* is the recorded ``rc_params`` dict (mutated in place and
    returned); ``archive`` may be in single-table (dict) or repeated-table
    (list) form. The live configuration is not touched.
    """
    from .shared_repo import redact_credentials

    archive = rc_metadata.get("archive") if isinstance(rc_metadata, dict) else None
    if isinstance(archive, dict):
        targets = [archive]
    elif isinstance(archive, list):
        targets = archive
    else:
        targets = []
    for target in targets:
        if isinstance(target, dict) and isinstance(target.get("repository"), (str, Path)):
            target["repository"] = redact_credentials(target["repository"])
    return rc_metadata
