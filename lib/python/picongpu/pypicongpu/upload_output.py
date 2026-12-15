"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Publish the output of a finished simulation run to the shared repository.

The target is the complete organised run directory as
``runs/<run_uuid>/output/`` on the configured shared-repo branch. Text
payloads use the plain git publisher; binary content requires an
annex-enabled target dataset and goes through git-annex. There is no
scheduler polling or watch mode: run this after the simulation has
completed, once the organised run directory (with ``link_results.sh`` and
``input/metadata/pypicongpu_runner.json``) exists.
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from picongpu import rc_params

from .shared_repo import SharedRepoError, push_directory
from .upload_policy import (
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_FILE_SIZE,
    DEFAULT_MAX_TOTAL_SIZE,
    ExcludePatternError,
    OutputLimits,
    PayloadScanError,
    build_output_plan,
    format_inventory,
    format_rejection,
    parse_size,
    validate_exclude_pattern,
)

__all__ = [
    "UploadOptions",
    "UploadOutputError",
    "UploadPolicyError",
    "find_run_uuid",
    "plan_output_upload",
    "resolve_upload_options",
    "upload_output",
]


class UploadOutputError(SharedRepoError):
    """Raised when the run directory or its configuration cannot be used for publication."""


class UploadPolicyError(UploadOutputError):
    """Raised when the upload exceeds the configured output size policy."""


_RUNNER_METADATA_CANDIDATES = (
    Path("input") / "metadata" / "pypicongpu_runner.json",
    Path("metadata") / "pypicongpu_runner.json",
)

_CONFIG_MAX_TOTAL = "shared_repo_output_max_total_size"
_CONFIG_MAX_FILE = "shared_repo_output_max_file_size"
_CONFIG_MAX_FILES = "shared_repo_output_max_files"
_CONFIG_EXCLUDE = "shared_repo_output_exclude"
_CONFIG_ANNEX_REMOTE = "shared_repo_annex_remote"
_CONFIG_ANNEX_JOBS = "shared_repo_annex_jobs"


@dataclass(frozen=True)
class UploadOptions:
    repository: str | None
    branch: str
    cache_dir: object
    limits: OutputLimits
    exclude: tuple[str, ...]
    skip_oversized: bool
    dry_run: bool
    annex_remote: str
    annex_jobs: int | None


def find_run_uuid(run_dir):
    """Return the ``run_uuid`` recorded for the organised run directory *run_dir*.

    The workflow copies the generated setup (including its metadata) into
    ``input/``, so the primary location is
    ``run_dir/input/metadata/pypicongpu_runner.json``; a bare setup directory
    with ``run_dir/metadata/pypicongpu_runner.json`` is also accepted.
    """
    run_dir = Path(run_dir).expanduser()
    if not run_dir.is_dir():
        raise UploadOutputError(f"run directory {run_dir} does not exist or is not a directory")

    looked_at = []
    for relative in _RUNNER_METADATA_CANDIDATES:
        metadata_path = run_dir / relative
        looked_at.append(str(metadata_path))
        if not metadata_path.is_file():
            continue
        try:
            data = json.loads(metadata_path.read_text())
        except (OSError, ValueError) as error:
            raise UploadOutputError(f"could not read run metadata {metadata_path}: {error}") from None
        run_uuid = data.get("run_uuid") if isinstance(data, dict) else None
        if not isinstance(run_uuid, str) or not run_uuid.strip():
            raise UploadOutputError(f"run metadata {metadata_path} has no 'run_uuid'")
        return run_uuid

    raise UploadOutputError(f"could not find run metadata in {run_dir} (looked at: {', '.join(looked_at)})")


def _parse_positive_int(value, description):
    if isinstance(value, bool):
        raise ValueError(f"{description} must be a positive integer, got {value!r}")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().isdigit():
        result = int(value.strip())
    else:
        raise ValueError(f"{description} must be a positive integer, got {value!r}")
    if result <= 0:
        raise ValueError(f"{description} must be positive, got {value!r}")
    return result


def _limit_from_cli(value, flag, parser):
    if value is None:
        return None
    try:
        return parser(value)
    except ValueError as error:
        raise UploadOutputError(f"invalid value for {flag}: {error}") from None


def _config_limit(config, key, parser, default):
    if key not in config or config.get(key) is None:
        return default
    try:
        return parser(config.get(key))
    except ValueError as error:
        raise UploadOutputError(f"invalid configuration value for {key!r}: {error}") from None


def _config_annex_remote(config):
    if _CONFIG_ANNEX_REMOTE not in config or config.get(_CONFIG_ANNEX_REMOTE) is None:
        return "s3"
    value = config.get(_CONFIG_ANNEX_REMOTE)
    if not isinstance(value, str) or not value.strip():
        raise UploadOutputError(
            f"invalid configuration value for {_CONFIG_ANNEX_REMOTE!r}: expected a non-empty string, got {value!r}"
        )
    return value


def _config_annex_jobs(config):
    if _CONFIG_ANNEX_JOBS not in config or config.get(_CONFIG_ANNEX_JOBS) is None:
        return None
    try:
        return _parse_positive_int(config.get(_CONFIG_ANNEX_JOBS), _CONFIG_ANNEX_JOBS)
    except ValueError as error:
        raise UploadOutputError(f"invalid configuration value for {_CONFIG_ANNEX_JOBS!r}: {error}") from None


def _resolve_excludes(config, exclude):
    if exclude is not None:
        try:
            return tuple(validate_exclude_pattern(pattern) for pattern in exclude)
        except ExcludePatternError as error:
            raise UploadOutputError(f"invalid --exclude value: {error}") from None
    if _CONFIG_EXCLUDE not in config or config.get(_CONFIG_EXCLUDE) is None:
        return ()
    value = config.get(_CONFIG_EXCLUDE)
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        raise UploadOutputError(
            f"invalid configuration value for {_CONFIG_EXCLUDE!r}: expected a list of strings, got {value!r}"
        )
    try:
        return tuple(validate_exclude_pattern(pattern) for pattern in value)
    except ExcludePatternError as error:
        raise UploadOutputError(f"invalid configuration value for {_CONFIG_EXCLUDE!r}: {error}") from None


def resolve_upload_options(
    config,
    *,
    repository=None,
    branch=None,
    cache_dir=None,
    max_total_size=None,
    max_file_size=None,
    max_files=None,
    exclude=None,
    skip_oversized=False,
    dry_run=False,
):
    """Resolve output-upload options with precedence CLI > rc_params > defaults."""
    total = _limit_from_cli(max_total_size, "--max-total-size", parse_size)
    if total is None:
        total = _config_limit(config, _CONFIG_MAX_TOTAL, parse_size, DEFAULT_MAX_TOTAL_SIZE)
    file_limit = _limit_from_cli(max_file_size, "--max-file-size", parse_size)
    if file_limit is None:
        file_limit = _config_limit(config, _CONFIG_MAX_FILE, parse_size, DEFAULT_MAX_FILE_SIZE)
    count = _limit_from_cli(max_files, "--max-files", lambda value: _parse_positive_int(value, "max files"))
    if count is None:
        count = _config_limit(
            config, _CONFIG_MAX_FILES, lambda value: _parse_positive_int(value, _CONFIG_MAX_FILES), DEFAULT_MAX_FILES
        )

    if repository is None:
        repository = config.get("shared_repo")
    if branch is None:
        branch = config.get("shared_repo_branch") or "main"
    if cache_dir is None:
        cache_dir = config.get("shared_repo_cache")

    return UploadOptions(
        repository=repository,
        branch=branch,
        cache_dir=cache_dir,
        limits=OutputLimits(max_total_size=total, max_file_size=file_limit, max_files=count),
        exclude=_resolve_excludes(config, exclude),
        skip_oversized=bool(skip_oversized),
        dry_run=bool(dry_run),
        annex_remote=_config_annex_remote(config),
        annex_jobs=_config_annex_jobs(config),
    )


def _prepare_plan(run_dir, options):
    run_dir = Path(run_dir).expanduser()
    run_uuid = find_run_uuid(run_dir)
    try:
        plan = build_output_plan(
            run_dir,
            options.limits,
            exclude_patterns=options.exclude,
            skip_oversized=options.skip_oversized,
        )
    except PayloadScanError as error:
        raise UploadOutputError(str(error)) from None
    return run_uuid, plan


def plan_output_upload(run_dir, *, limits=None, exclude_patterns=(), skip_oversized=False):
    """Scan *run_dir* and return the :class:`OutputPlan` without touching any repository."""
    try:
        return build_output_plan(
            Path(run_dir).expanduser(),
            limits or OutputLimits(),
            exclude_patterns=exclude_patterns,
            skip_oversized=skip_oversized,
        )
    except PayloadScanError as error:
        raise UploadOutputError(str(error)) from None


def upload_output(
    run_dir,
    repository=None,
    branch=None,
    cache_dir=None,
    *,
    max_total_size=None,
    max_file_size=None,
    max_files=None,
    exclude=None,
    skip_oversized=False,
    dry_run=False,
) -> bool:
    """Publish the full organised run directory *run_dir* as runs/<run_uuid>/output/.

    The payload is everything under *run_dir* (excluding patterns from
    ``--exclude`` / ``shared_repo_output_exclude``), with symlinks
    dereferenced to regular content. The size policy rejects oversized
    payloads with :class:`UploadPolicyError` before any repository access.
    ``dry_run`` prints the inventory and returns True when the upload would be
    accepted (raising :class:`UploadPolicyError` if it would be rejected).
    Otherwise returns True iff a new commit was pushed.
    """
    options = resolve_upload_options(
        rc_params,
        repository=repository,
        branch=branch,
        cache_dir=cache_dir,
        max_total_size=max_total_size,
        max_file_size=max_file_size,
        max_files=max_files,
        exclude=exclude,
        skip_oversized=skip_oversized,
        dry_run=dry_run,
    )
    run_uuid, plan = _prepare_plan(run_dir, options)

    if options.dry_run:
        print(format_inventory(plan))
        for warning in plan.warnings:
            logging.warning("upload size warning: %s", warning)
        if plan.rejected:
            raise UploadPolicyError(format_rejection(plan))
        return True

    if plan.rejected:
        raise UploadPolicyError(format_rejection(plan))
    for warning in plan.warnings:
        logging.warning("upload size warning: %s", warning)

    if not options.repository:
        raise UploadOutputError(
            "no shared repository configured: set `shared_repo` in your .picongpurc.toml or pass --repository"
        )

    return push_directory(
        plan.root,
        run_uuid,
        options.repository,
        target="output",
        cache_dir=options.cache_dir,
        branch=options.branch,
        author=rc_params.get("author"),
        email=rc_params.get("email"),
        required=True,
        payload=plan,
        annex_remote=options.annex_remote,
        annex_jobs=options.annex_jobs,
    )
