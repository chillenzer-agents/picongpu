"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Publish the output of a finished simulation run to the configured archive
targets.

Each publish puts the complete organised run directory at
``runs/<run_uuid>/output/`` on the target's branch. Text payloads use the
plain git publisher; binary content requires an annex-enabled target dataset
and goes through git-annex. There is no scheduler polling or watch mode: run
this after the simulation has completed, once the organised run directory
(with ``link_results.sh`` and ``input/metadata/pypicongpu_runner.json``)
exists.
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from picongpu import rc_params

from . import archive_config

from .shared_repo import SharedRepoError, push_directory
from .upload_policy import (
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
    "TargetUploadResult",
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


@dataclass(frozen=True)
class UploadOptions:
    name: str
    required: bool
    repository: str
    branch: str
    cache_dir: str | None
    limits: OutputLimits
    exclude: tuple[str, ...]
    skip_oversized: bool
    dry_run: bool
    annex_remote: str
    annex_jobs: int | None


@dataclass(frozen=True)
class TargetUploadResult:
    """Outcome of publishing the output to one archive target."""

    name: str
    required: bool
    status: str  # "published", "already-published", "dry-run" or "failed"

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    @property
    def published(self) -> bool:
        return self.status == "published"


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


def _resolve_excludes(target, exclude):
    if exclude is not None:
        try:
            return tuple(validate_exclude_pattern(pattern) for pattern in exclude)
        except ExcludePatternError as error:
            raise UploadOutputError(f"invalid --exclude value: {error}") from None
    return tuple(target.exclude)


def resolve_upload_options(
    target: archive_config.ArchiveTarget,
    *,
    max_total_size=None,
    max_file_size=None,
    max_files=None,
    exclude=None,
    skip_oversized=False,
    dry_run=False,
):
    """Resolve policy/options for *target*, applying CLI overrides on top of its config."""
    total = _limit_from_cli(max_total_size, "--max-total-size", parse_size)
    if total is None:
        total = target.max_total_size
    file_limit = _limit_from_cli(max_file_size, "--max-file-size", parse_size)
    if file_limit is None:
        file_limit = target.max_file_size
    count = _limit_from_cli(max_files, "--max-files", lambda value: _parse_positive_int(value, "max files"))
    if count is None:
        count = target.max_files

    return UploadOptions(
        name=archive_config.archive_target_name(target),
        required=target.required,
        repository=target.repository,
        branch=target.branch,
        cache_dir=target.cache,
        limits=OutputLimits(max_total_size=total, max_file_size=file_limit, max_files=count),
        exclude=_resolve_excludes(target, exclude),
        skip_oversized=bool(skip_oversized),
        dry_run=bool(dry_run),
        annex_remote=target.annex_remote,
        annex_jobs=target.annex_jobs,
    )


def _build_plan(run_dir, options):
    try:
        return build_output_plan(
            run_dir,
            options.limits,
            exclude_patterns=options.exclude,
            skip_oversized=options.skip_oversized,
        )
    except PayloadScanError as error:
        raise UploadOutputError(f"archive target {options.name!r}: {error}") from None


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


def _format_target_inventory(name, plan):
    return f"Archive target {name!r}:\n{format_inventory(plan)}"


def _format_rejections(rejected):
    return "\n".join(f"archive target {options.name!r}: {format_rejection(plan)}" for options, plan in rejected)


def upload_output(
    run_dir,
    *,
    archive_names=None,
    max_total_size=None,
    max_file_size=None,
    max_files=None,
    exclude=None,
    skip_oversized=False,
    dry_run=False,
) -> dict[str, TargetUploadResult]:
    """Publish the full organised run directory *run_dir* as runs/<run_uuid>/output/.

    The payload is everything under *run_dir*, scanned separately for every
    selected archive target with that target's excludes/limits/sizes (CLI
    flags override the target configuration). Policy preflight runs for all
    selected targets before anything is uploaded: any rejected target rejects
    the whole invocation with :class:`UploadPolicyError` and no repository or
    cache is touched. ``archive_names`` selects named targets (default: every
    target whose ``content`` includes ``output``).

    Returns a dict mapping target name -> :class:`TargetUploadResult`.
    Required-target failures raise; ``required = false`` target failures are
    logged as warnings and recorded as status ``failed``. ``dry_run`` prints
    each target's inventory and raises :class:`UploadPolicyError` if any
    target would be rejected.
    """
    run_dir = Path(run_dir).expanduser()
    all_targets = archive_config.parse_archive_targets(rc_params)
    if not all_targets:
        raise UploadOutputError(
            "no archive target configured: add an [archive] table with "
            'type = "git" and repository = ... to your .picongpurc.toml'
        )
    if archive_names is not None and len(archive_names) == 0:
        archive_names = None
    targets = archive_config.filter_archive_targets(all_targets, content="output", names=archive_names)
    if not targets:
        raise UploadOutputError(
            'no archive target configured for output publishing: set content = ["setup", "output"] '
            "on an [archive] target or add an output target"
        )

    options_list = [
        resolve_upload_options(
            target,
            max_total_size=max_total_size,
            max_file_size=max_file_size,
            max_files=max_files,
            exclude=exclude,
            skip_oversized=skip_oversized,
            dry_run=dry_run,
        )
        for target in targets
    ]
    run_uuid = find_run_uuid(run_dir)
    planned = [(options, _build_plan(run_dir, options)) for options in options_list]
    rejected = [(options, plan) for options, plan in planned if plan.rejected]

    if options_list[0].dry_run:
        for options, plan in planned:
            print(_format_target_inventory(options.name, plan))
            for warning in plan.warnings:
                logging.warning("archive target %r: upload size warning: %s", options.name, warning)
        if rejected:
            raise UploadPolicyError(_format_rejections(rejected))
        return {
            options.name: TargetUploadResult(name=options.name, required=options.required, status="dry-run")
            for options, _ in planned
        }

    if rejected:
        raise UploadPolicyError(_format_rejections(rejected))
    for options, plan in planned:
        for warning in plan.warnings:
            logging.warning("archive target %r: upload size warning: %s", options.name, warning)

    results = {}
    for options, plan in planned:
        try:
            published = push_directory(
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
        except (SharedRepoError, OSError) as error:
            message = f"archive target {options.name!r}: {error}"
            if options.required:
                raise UploadOutputError(message) from None
            logging.warning("could not publish output to optional archive target %r: %s", options.name, error)
            results[options.name] = TargetUploadResult(name=options.name, required=options.required, status="failed")
            continue
        status = "published" if published else "already-published"
        results[options.name] = TargetUploadResult(name=options.name, required=options.required, status=status)
    return results
