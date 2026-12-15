"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+

Size policy, payload scanning and manifest handling for output uploads.
"""

import fnmatch
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_SIZE",
    "DEFAULT_MAX_TOTAL_SIZE",
    "MANIFEST_NAME",
    "OutputLimits",
    "OutputPlan",
    "PayloadEntry",
    "PayloadScanError",
    "PolicyViolation",
    "SkippedEntry",
    "build_output_plan",
    "evaluate_annex_largefiles",
    "format_inventory",
    "format_rejection",
    "is_safe_text",
    "parse_size",
    "scan_payload",
    "validate_exclude_pattern",
]

DEFAULT_MAX_TOTAL_SIZE = 10_000_000_000
DEFAULT_MAX_FILE_SIZE = 3_000_000_000
DEFAULT_MAX_FILES = 20_000
WARNING_FRACTION = 0.8
MANIFEST_NAME = ".picongpu-upload-manifest.json"
_SECRET_NAMES = frozenset({".git", "s3.env"})
_SIZE_RE = re.compile(r"^(\d+)([A-Za-z]*)$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")
_DECIMAL_SUFFIXES = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
_BINARY_SUFFIXES = {
    "": 1,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}


class PayloadScanError(RuntimeError):
    """Raised when the payload tree cannot be scanned safely."""


class ExcludePatternError(ValueError):
    """Raised when an exclude pattern is invalid."""


def parse_size(value):
    """Parse a positive byte size (bytes, decimal or binary units) into an int."""
    if isinstance(value, bool):
        raise ValueError(f"invalid size {value!r}")
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"size must be positive, got {value}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"invalid size {value!r}")
    match = _SIZE_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"invalid size {value!r}: expected bytes or a suffix such as 500MB, 4GiB, K/M/G/T")
    number = int(match.group(1))
    suffix = match.group(2).upper()
    if suffix in _BINARY_SUFFIXES:
        multiplier = _BINARY_SUFFIXES[suffix]
    elif suffix in _DECIMAL_SUFFIXES:
        multiplier = _DECIMAL_SUFFIXES[suffix]
    else:
        raise ValueError(f"unknown size suffix {match.group(2)!r} in {value!r}")
    result = number * multiplier
    if result <= 0:
        raise ValueError(f"size must be positive, got {value!r}")
    return result


def _parse_annex_size(value):
    match = _SIZE_RE.fullmatch(value.strip())
    if not match:
        return None
    number = int(match.group(1))
    suffix = match.group(2).upper()
    if suffix in _BINARY_SUFFIXES:
        multiplier = _BINARY_SUFFIXES[suffix]
    elif suffix in _DECIMAL_SUFFIXES:
        multiplier = _DECIMAL_SUFFIXES[suffix]
    else:
        return None
    return number * multiplier


def validate_exclude_pattern(pattern):
    """Validate one fnmatch exclude pattern; reject leading '/' and '..' components."""
    if not isinstance(pattern, str):
        raise ExcludePatternError(f"exclude pattern must be a string, got {type(pattern).__name__}")
    if not pattern:
        raise ExcludePatternError("exclude pattern must not be empty")
    if pattern.startswith("/"):
        raise ExcludePatternError(f"exclude pattern {pattern!r} must not start with '/'")
    if ".." in pattern.split("/"):
        raise ExcludePatternError(f"exclude pattern {pattern!r} must not contain '..' path components")
    if "\x00" in pattern:
        raise ExcludePatternError(f"exclude pattern {pattern!r} must not contain NUL bytes")
    return pattern


def _normalise_patterns(patterns):
    patterns = tuple(patterns or ())
    for pattern in patterns:
        validate_exclude_pattern(pattern)
    return patterns


@dataclass(frozen=True)
class OutputLimits:
    max_total_size: int = DEFAULT_MAX_TOTAL_SIZE
    max_file_size: int = DEFAULT_MAX_FILE_SIZE
    max_files: int = DEFAULT_MAX_FILES

    def __post_init__(self):
        for name in ("max_total_size", "max_file_size", "max_files"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer, got {value!r}")


@dataclass(frozen=True)
class PayloadEntry:
    """One file to upload, at its archived POSIX path."""

    path: str
    size: int
    source: Path | None = None
    content: bytes | None = None
    executable: bool = False

    def __post_init__(self):
        if (self.source is None) == (self.content is None):
            raise ValueError(f"payload entry {self.path!r} needs exactly one of source and content")


@dataclass(frozen=True)
class ExcludedEntry:
    path: str
    size: int = 0
    is_directory: bool = False


@dataclass(frozen=True)
class SkippedEntry:
    path: str
    size_bytes: int
    limit_bytes: int
    reason: str = "max-file-size"

    def as_dict(self):
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "limit_bytes": self.limit_bytes,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PolicyViolation:
    kind: str
    message: str


@dataclass(frozen=True)
class ScanResult:
    root: Path
    files: tuple[PayloadEntry, ...] = field(default_factory=tuple)
    excluded: tuple[ExcludedEntry, ...] = field(default_factory=tuple)

    @property
    def entries(self):
        return self.files


@dataclass(frozen=True)
class OutputPlan:
    root: Path
    limits: OutputLimits
    files: tuple[PayloadEntry, ...]
    excluded: tuple[ExcludedEntry, ...]
    skipped: tuple[SkippedEntry, ...]
    exclude_patterns: tuple[str, ...]
    manifest: PayloadEntry | None
    violations: tuple[PolicyViolation, ...]
    warnings: tuple[str, ...]

    @property
    def entries(self):
        return self.files + ((self.manifest,) if self.manifest is not None else ())

    @property
    def rejected(self):
        return bool(self.violations)

    @property
    def selected_count(self):
        return len(self.entries)

    @property
    def selected_bytes(self):
        return sum(entry.size for entry in self.entries)


def _matches_exclude(relative, patterns):
    return any(fnmatch.fnmatchcase(relative, pattern) for pattern in patterns)


def _secret_in_path(entry_name, resolved_path):
    if entry_name in _SECRET_NAMES:
        return True
    if resolved_path.name in _SECRET_NAMES:
        return True
    return ".git" in resolved_path.parts


def _scan_directory(directory, root, prefix, patterns, ancestor_ids, files, excluded):
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as error:
        relative = prefix or "."
        raise PayloadScanError(f"could not read directory {relative}: {error}") from None

    for entry in entries:
        relative = f"{prefix}/{entry.name}" if prefix else entry.name
        if _matches_exclude(relative, patterns):
            size = 0
            is_directory = False
            try:
                status = os.stat(entry.path)
                if stat.S_ISREG(status.st_mode):
                    size = status.st_size
                else:
                    is_directory = stat.S_ISDIR(status.st_mode)
            except OSError:
                pass
            excluded.append(ExcludedEntry(relative, size=size, is_directory=is_directory))
            continue

        if _secret_in_path(entry.name, Path(entry.path)):
            raise PayloadScanError(
                f"refusing to upload secret or repository-internal entry {relative!r} "
                f"(matched {entry.name!r}); remove it or exclude it"
            )

        try:
            status = os.stat(entry.path)
        except FileNotFoundError:
            if entry.is_symlink():
                raise PayloadScanError(f"dangling symlink {relative!r} in the payload") from None
            raise PayloadScanError(f"entry {relative!r} disappeared while scanning") from None
        except OSError as error:
            if getattr(error, "errno", None) == getattr(os, "ELOOP", None):
                raise PayloadScanError(f"symlink cycle at {relative!r} in the payload") from None
            raise PayloadScanError(f"could not stat entry {relative!r}: {error}") from None

        resolved = Path(os.path.realpath(entry.path))
        if _secret_in_path(entry.name, resolved):
            raise PayloadScanError(
                f"refusing to upload secret or repository-internal entry {relative!r} "
                f"(resolves to {os.fspath(resolved)!r})"
            )

        if stat.S_ISDIR(status.st_mode):
            if not os.access(entry.path, os.R_OK | os.X_OK):
                raise PayloadScanError(f"directory {relative!r} is not readable")
            identifier = (status.st_dev, status.st_ino)
            if identifier in ancestor_ids:
                raise PayloadScanError(f"symlink cycle at {relative!r} in the payload")
            _scan_directory(
                entry.path,
                root,
                relative,
                patterns,
                ancestor_ids | {identifier},
                files,
                excluded,
            )
        elif stat.S_ISREG(status.st_mode):
            if not os.access(entry.path, os.R_OK):
                raise PayloadScanError(f"file {relative!r} is not readable")
            files.append(
                PayloadEntry(
                    path=relative,
                    size=status.st_size,
                    source=resolved,
                    executable=bool(status.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)),
                )
            )
        else:
            raise PayloadScanError(
                f"unsupported special file {relative!r} (only regular files, directories and symlinks are allowed)"
            )


def scan_payload(root, exclude_patterns=()):
    """Scan *root* into upload entries, dereferencing symlinks and pruning excludes."""
    root = Path(root).expanduser()
    patterns = _normalise_patterns(exclude_patterns)
    try:
        status = os.stat(root)
    except OSError as error:
        raise PayloadScanError(f"payload root {root} is not accessible: {error}") from None
    if not stat.S_ISDIR(status.st_mode):
        raise PayloadScanError(f"payload root {root} is not a directory")

    files = []
    excluded = []
    _scan_directory(
        root,
        root,
        "",
        patterns,
        {(status.st_dev, status.st_ino)},
        files,
        excluded,
    )
    files.sort(key=lambda entry: entry.path)
    excluded.sort(key=lambda entry: entry.path)
    return ScanResult(root=root, files=tuple(files), excluded=tuple(excluded))


def is_safe_text(path):
    """Return True if *path* is strictly safe text (UTF-8, no NUL or control bytes)."""
    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        with open(path, "rb") as file:
            while True:
                chunk = file.read(1 << 20)
                if not chunk:
                    break
                if b"\x00" in chunk:
                    return False
                text = decoder.decode(chunk)
                if _CONTROL_RE.search(text):
                    return False
        text = decoder.decode(b"", final=True)
        if _CONTROL_RE.search(text):
            return False
    except UnicodeDecodeError:
        return False
    except OSError as error:
        raise PayloadScanError(f"could not read {path} to classify its content: {error}") from None
    return True


def _manifest_bytes(patterns, excluded_paths, skipped):
    data = {
        "exclude_patterns": sorted(set(patterns)),
        "excluded_paths": sorted(excluded_paths),
        "skipped": [entry.as_dict() for entry in sorted(skipped, key=lambda item: item.path)],
    }
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _format_bytes(value):
    return f"{value:,}"


def build_output_plan(root, limits, exclude_patterns=(), skip_oversized=False):
    """Scan *root* and apply the size policy, returning a deterministic upload plan."""
    root = Path(root).expanduser()
    patterns = _normalise_patterns(exclude_patterns)
    scan = scan_payload(root, patterns)
    if not scan.files and not patterns:
        raise PayloadScanError(f"payload root {root} contains no files to upload")

    oversized = []
    kept = []
    skipped = []
    for entry in scan.files:
        if entry.size > limits.max_file_size:
            if skip_oversized:
                skipped.append(
                    SkippedEntry(
                        path=entry.path,
                        size_bytes=entry.size,
                        limit_bytes=limits.max_file_size,
                        reason="max-file-size",
                    )
                )
            else:
                oversized.append(entry)
                kept.append(entry)
        else:
            kept.append(entry)

    manifest_needed = bool(patterns) or bool(skipped)
    manifest = None
    if manifest_needed:
        if os.path.lexists(root / MANIFEST_NAME):
            raise PayloadScanError(
                f"payload root already contains {MANIFEST_NAME!r}; it would collide with the generated manifest"
            )
        content = _manifest_bytes(patterns, [entry.path for entry in scan.excluded], skipped)
        manifest = PayloadEntry(path=MANIFEST_NAME, size=len(content), content=content)

    entries = tuple(kept) + ((manifest,) if manifest is not None else ())
    violations = []
    if oversized:
        ordered = sorted(oversized, key=lambda entry: (-entry.size, entry.path))
        shown = "; ".join(f"{entry.path} ({_format_bytes(entry.size)} bytes)" for entry in ordered[:5])
        more = f"; and {len(ordered) - 5} more" if len(ordered) > 5 else ""
        violations.append(
            PolicyViolation(
                "max-file-size",
                f"{len(ordered)} file(s) exceed the per-file limit of "
                f"{_format_bytes(limits.max_file_size)} bytes: {shown}{more}",
            )
        )
    if not kept:
        violations.append(
            PolicyViolation(
                "empty",
                "no files remain selected for upload (nothing to publish); adjust --exclude or the size limits",
            )
        )
    total = sum(entry.size for entry in entries)
    if total > limits.max_total_size:
        violations.append(
            PolicyViolation(
                "max-total-size",
                f"total selected size {_format_bytes(total)} bytes exceeds the total limit "
                f"of {_format_bytes(limits.max_total_size)} bytes",
            )
        )
    if len(entries) > limits.max_files:
        violations.append(
            PolicyViolation(
                "max-files",
                f"selected entry count {_format_bytes(len(entries))} exceeds the limit "
                f"of {_format_bytes(limits.max_files)} entries",
            )
        )

    warnings = []
    if not oversized:
        largest = max(entries, key=lambda entry: entry.size) if entries else None
        if largest is not None and largest.size < limits.max_file_size:
            if largest.size * 5 >= limits.max_file_size * 4:
                warnings.append(
                    f"largest selected file {largest.path} ({_format_bytes(largest.size)} bytes) "
                    f"is at {largest.size * 100 / limits.max_file_size:.0f}% of the per-file limit"
                )
    if total <= limits.max_total_size and total * 5 >= limits.max_total_size * 4:
        warnings.append(
            f"total upload size {_format_bytes(total)} bytes is at "
            f"{total * 100 / limits.max_total_size:.0f}% of the total limit"
        )
    if len(entries) <= limits.max_files and len(entries) * 5 >= limits.max_files * 4:
        warnings.append(
            f"selected entry count {len(entries)} is at {len(entries) * 100 / limits.max_files:.0f}% of the entry limit"
        )

    return OutputPlan(
        root=root,
        limits=limits,
        files=tuple(kept),
        excluded=scan.excluded,
        skipped=tuple(sorted(skipped, key=lambda entry: entry.path)),
        exclude_patterns=tuple(patterns),
        manifest=manifest,
        violations=tuple(violations),
        warnings=tuple(warnings),
    )


def format_inventory(plan):
    """Render the dry-run inventory for *plan*."""
    entries = plan.entries
    excluded_bytes = sum(entry.size for entry in plan.excluded if not entry.is_directory)
    skipped_bytes = sum(entry.size_bytes for entry in plan.skipped)
    lines = [
        f"Payload: {plan.root}",
        f"Limits: total <= {_format_bytes(plan.limits.max_total_size)} bytes, "
        f"file <= {_format_bytes(plan.limits.max_file_size)} bytes, "
        f"entries <= {_format_bytes(plan.limits.max_files)}",
        f"Selected: {len(entries)} entries, {_format_bytes(plan.selected_bytes)} bytes"
        + (f" (including generated {MANIFEST_NAME})" if plan.manifest is not None else ""),
        f"Excluded: {len(plan.excluded)} entries, {_format_bytes(excluded_bytes)} bytes"
        + (" (pruned directories are not descended)" if any(item.is_directory for item in plan.excluded) else ""),
        f"Skipped: {len(plan.skipped)} entries, {_format_bytes(skipped_bytes)} bytes",
    ]
    if plan.exclude_patterns:
        lines.append("Exclude patterns: " + ", ".join(plan.exclude_patterns))
    ordered = sorted(entries, key=lambda entry: (-entry.size, entry.path))[:5]
    lines.append("Largest selected files:")
    if ordered:
        lines.extend(f"  {_format_bytes(entry.size):>15}  {entry.path}" for entry in ordered)
    else:
        lines.append("  (none)")
    breakdown = {}
    for entry in entries:
        suffix = Path(entry.path).suffix or "(none)"
        count, size = breakdown.get(suffix, (0, 0))
        breakdown[suffix] = (count + 1, size + entry.size)
    lines.append("Extension breakdown:")
    if breakdown:
        for suffix, (count, size) in sorted(breakdown.items(), key=lambda item: (-item[1][1], item[0])):
            lines.append(f"  {suffix}: {count} entries, {_format_bytes(size)} bytes")
    else:
        lines.append("  (none)")
    return "\n".join(lines)


def format_rejection(plan):
    """Render all collected policy violations with suggested tuning options."""
    lines = [f"upload of {plan.root} would be rejected by the output size policy:"]
    lines.extend(f"  - {violation.message}" for violation in plan.violations)
    lines.append(
        "To proceed, tune the limits with --max-total-size, --max-file-size and --max-files, "
        "drop entries with --exclude PATTERN, or skip oversized files with --skip-oversized."
    )
    return "\n".join(lines)


# --- annex.largefiles expression evaluation ---------------------------------


def _tokenize_expression(expression):
    tokens = []
    index = 0
    while index < len(expression):
        char = expression[index]
        if char.isspace():
            index += 1
            continue
        if char in "()":
            tokens.append(char)
            index += 1
            continue
        start = index
        while index < len(expression) and not expression[index].isspace() and expression[index] not in "()":
            index += 1
        word = expression[start:index]
        if word in {"and", "or", "not"}:
            tokens.append(word)
        else:
            tokens.append(("term", word))
    return tokens


def _annex_glob_match(name, pattern):
    return fnmatch.fnmatchcase(name, pattern)


def _evaluate_term(word, path, size, safe_text):
    if word == "anything":
        return True
    if word == "nothing":
        return False
    if "=" not in word:
        return None
    key, value = word.split("=", 1)
    if key == "largerthan":
        limit = _parse_annex_size(value)
        return None if limit is None else size > limit
    if key == "smallerthan":
        limit = _parse_annex_size(value)
        return None if limit is None else size < limit
    if key == "include":
        return _annex_glob_match(path, value)
    if key == "exclude":
        return not _annex_glob_match(path, value)
    if key == "mimeencoding":
        encoding = "text" if safe_text else "binary"
        return _annex_glob_match(encoding, value)
    return None


def evaluate_annex_largefiles(expression, *, path, size, safe_text):
    """Evaluate a git-annex annex.largefiles expression.

    Returns True/False when the expression can be evaluated confidently and
    None when it uses predicates we do not model (callers should then let
    git-annex decide by taking the annex path).
    """
    if expression is None:
        return True
    expression = expression.strip()
    if expression == "nothing":
        return False
    if expression in {"", "unspecified"}:
        return True
    try:
        tokens = _tokenize_expression(expression)
    except Exception:
        return None

    position = [0]

    def peek():
        return tokens[position[0]] if position[0] < len(tokens) else None

    def take():
        token = peek()
        position[0] += 1
        return token

    def tri_not(value):
        return None if value is None else not value

    def tri_and(values):
        if any(value is False for value in values):
            return False
        if any(value is None for value in values):
            return None
        return True

    def tri_or(values):
        if any(value is True for value in values):
            return True
        if any(value is None for value in values):
            return None
        return False

    def parse_or():
        values = [parse_and()]
        while peek() == "or":
            take()
            values.append(parse_and())
        return tri_or(values)

    def parse_and():
        values = [parse_not()]
        while peek() == "and":
            take()
            values.append(parse_not())
        return tri_and(values)

    def parse_not():
        if peek() == "not":
            take()
            return tri_not(parse_not())
        return parse_primary()

    def parse_primary():
        token = take()
        if token == "(":
            value = parse_or()
            if take() != ")":
                raise ValueError("unbalanced")
            return value
        if token is None or token in {")", "and", "or", "not"}:
            raise ValueError("unexpected token")
        return _evaluate_term(token[1] if isinstance(token, tuple) else token, path, size, safe_text)

    try:
        value = parse_or()
        if position[0] != len(tokens):
            return None
        return value
    except Exception:
        return None
