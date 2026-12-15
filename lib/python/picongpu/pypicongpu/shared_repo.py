"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

import fcntl
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


class SharedRepoError(RuntimeError):
    """Raised when publishing a setup or simulation output to the shared repository fails."""


_SCHEME_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_LIKE = re.compile(r"^(?:[^/@:]+@)?[^/:]+:")
_CREDENTIALS = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s]*@")
_RUN_UUID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_INHERITED_GIT_ENVIRONMENT = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


def _redact_match(match):
    if match.group("scheme").lower() == "file://":
        return match.group(0)
    return match.group("scheme")


def redact_credentials(repository):
    """Strip userinfo from scheme URLs; leave file URLs, scp-like remotes and paths untouched."""
    return _CREDENTIALS.sub(_redact_match, os.fspath(repository))


def _normalise_repository(repository):
    """Turn a filesystem path into a ``file://`` URL, leave remote URLs untouched."""
    text = os.path.expanduser(os.fspath(repository))
    if _SCHEME_URL.match(text) or _SCP_LIKE.match(text):
        return text
    return Path(text).absolute().as_uri()


def _git(*args, cwd=None, env=None):
    environment = {key: value for key, value in os.environ.items() if key not in _INHERITED_GIT_ENVIRONMENT}
    environment["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        environment.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=None if cwd is None else os.fspath(cwd),
        capture_output=True,
        text=True,
        check=False,
        env=environment,
        stdin=subprocess.DEVNULL,
    )


def _checked(*args, cwd=None, env=None, error=None):
    result = _git(*args, cwd=cwd, env=env)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"{error or f'git {args[0]} failed'}: {details}")
    return result.stdout.strip()


def _config_value(key):
    result = _git("config", key)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _identity(author, email):
    name = author or _config_value("user.name") or "PIConGPU"
    address = email or _config_value("user.email") or "picongpu@localhost"
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": address,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": address,
    }


def _is_empty_path(value):
    if value is None:
        return True
    if os.fspath(value) == "":
        return True
    return isinstance(value, Path) and not value.parts


def _cache_path(repository, cache_dir):
    if not _is_empty_path(cache_dir):
        return Path(cache_dir).expanduser().absolute()
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    digest = hashlib.sha256(repository.encode()).hexdigest()[:16]
    return (root / "picongpu" / "shared-repo" / digest).absolute()


def _rev_parse(cache, revision):
    result = _git("rev-parse", "--verify", "--quiet", revision, cwd=cache)
    if result.returncode == 0:
        return result.stdout.strip()
    if result.returncode == 1:
        return None
    details = (result.stderr or result.stdout).strip()
    raise SharedRepoError(f"git rev-parse {revision} failed: {details}")


def _initial_commit_error(branch, details=""):
    message = f"shared repository needs an initial commit on '{branch}'"
    return SharedRepoError(f"{message}: {details}" if details else message)


def _is_true(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _verify_origin(cache, url):
    result = _git("remote", "get-url", "origin", cwd=cache)
    if result.returncode != 0 or not result.stdout.strip():
        raise SharedRepoError(
            f"cache directory {cache} has no readable 'origin' remote; remove it or choose a different cache_dir"
        )
    origin = _normalise_repository(result.stdout.strip())
    if origin != url:
        raise SharedRepoError(
            f"cache directory {cache} tracks {redact_credentials(origin)}, "
            f"not the requested {redact_credentials(url)}; remove it or choose a different cache_dir"
        )


def _ensure_clean(cache):
    status = _git("status", "--porcelain", "--untracked-files=all", cwd=cache)
    if status.returncode != 0:
        details = (status.stderr or status.stdout).strip()
        raise SharedRepoError(f"could not inspect cache directory {cache}: {details}")
    if status.stdout.strip():
        raise SharedRepoError(f"cache directory {cache} has local changes; remove them or choose a different cache_dir")


def _snapshot_directory(cache, source_dir, run_uuid, target, identity, temporary):
    """Create the source snapshot commit in the cache's object store; None if the source is empty."""
    source_env = {
        **identity,
        "GIT_DIR": str(cache / ".git"),
        "GIT_WORK_TREE": str(source_dir),
        "GIT_INDEX_FILE": str(temporary / "source.index"),
    }
    # --sparse is needed because the cache has sparse-checkout enabled; the
    # destination deliberately uses the real index to avoid fetching other runs' blobs.
    _checked("read-tree", "--empty", cwd=source_dir, env=source_env)
    _checked("add", "--sparse", "-A", "-f", "--", ".", cwd=source_dir, env=source_env)
    source_tree = _checked("write-tree", cwd=source_dir, env=source_env)
    if _checked("cat-file", "-s", source_tree, cwd=cache) == "0":
        return None
    source = _checked("commit-tree", source_tree, "-m", f"{target} of run {run_uuid}", cwd=source_dir, env=source_env)
    return source, source_tree


def _check_existing_run(cache, branch, prefix, run_uuid, target, source_tree):
    """Return True if the run is already published identically, False if absent; raise on conflict."""
    existing = _rev_parse(cache, f"origin/{branch}:{prefix}")
    if existing is None:
        return False
    if existing == source_tree:
        return True
    raise SharedRepoError(f"run {run_uuid} {target} already exists in the shared repository with different content")


def _build_graft(cache, branch, prefix, source, identity):
    """Create the two-parent merge commit that adds the source tree at prefix."""
    _checked("reset", "--hard", f"origin/{branch}", cwd=cache)
    _checked("sparse-checkout", "set", "--cone", prefix, cwd=cache)
    _checked("read-tree", f"--prefix={prefix}/", source, cwd=cache)
    merged_tree = _checked("write-tree", cwd=cache)
    head = _checked("rev-parse", "HEAD", cwd=cache)
    return _checked(
        "commit-tree",
        merged_tree,
        "-p",
        head,
        "-p",
        source,
        "-m",
        f"Add '{prefix}/' from commit '{source}'",
        cwd=cache,
        env=identity,
    )


def _fetch_branch(cache, branch):
    fetch = _git("fetch", "--prune", "origin", branch, cwd=cache)
    if fetch.returncode != 0:
        raise _initial_commit_error(branch, fetch.stderr.strip())


def _push_with_retry(cache, branch, prefix, source, source_tree, run_uuid, target, identity, retries):
    published = False
    try:
        for attempt in range(retries + 1):
            if _check_existing_run(cache, branch, prefix, run_uuid, target, source_tree):
                return False
            graft = _build_graft(cache, branch, prefix, source, identity)
            push = _git("push", "origin", f"{graft}:refs/heads/{branch}", cwd=cache)
            if push.returncode == 0:
                _checked("reset", "--hard", graft, cwd=cache)
                published = True
                return True
            if attempt < retries:
                _fetch_branch(cache, branch)
        raise SharedRepoError(f"could not push to the shared repository: {(push.stderr or push.stdout).strip()}")
    finally:
        if not published:
            _git("reset", "--hard", f"origin/{branch}", cwd=cache)


def _publish(cache, source_dir, run_uuid, target, branch, author, email, retries):
    identity = _identity(author, email)
    temporary = Path(tempfile.mkdtemp(prefix="picongpu-shared-repo-"))
    try:
        snapshot = _snapshot_directory(cache, source_dir, run_uuid, target, identity, temporary)
        if snapshot is None:
            logging.warning("%s directory %s is empty; nothing to publish", target, source_dir)
            return False
        source, source_tree = snapshot
        prefix = f"runs/{run_uuid}/{target}"
        return _push_with_retry(cache, branch, prefix, source, source_tree, run_uuid, target, identity, retries)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _clone_cache(cache, url):
    if cache.exists() and not cache.is_dir():
        raise SharedRepoError(f"cache path {cache} is not a directory")
    if cache.is_dir() and any(cache.iterdir()):
        raise SharedRepoError(
            f"cache directory {cache} exists but is not a git repository; remove it or choose a different cache_dir"
        )
    _checked(
        "clone",
        "--filter=blob:none",
        "--sparse",
        url,
        str(cache),
        error="could not clone the shared repository",
    )


def _prepare_cache(cache, url, branch):
    if not (cache / ".git").exists():
        _clone_cache(cache, url)
    _verify_origin(cache, url)
    _ensure_clean(cache)
    _fetch_branch(cache, branch)
    if _rev_parse(cache, f"refs/remotes/origin/{branch}") is None:
        raise _initial_commit_error(branch)


@contextmanager
def _locked(lock_path):
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _publish_locked(source_dir, run_uuid, url, cache_dir, branch, author, email, retries, target="setup"):
    source = Path(source_dir).expanduser().absolute()
    cache = _cache_path(url, cache_dir)
    cache.parent.mkdir(parents=True, exist_ok=True)
    with _locked(Path(f"{cache}.lock")):
        _prepare_cache(cache, url, branch)
        return _publish(cache, source, run_uuid, target, branch, author, email, retries)


def push_directory(
    source_dir: Path | str,
    run_uuid: str,
    repository: Path | str,
    *,
    target: str = "setup",
    cache_dir: Path | str | None = None,
    branch: str = "main",
    author: str | None = None,
    email: str | None = None,
    required: bool = False,
    retries: int = 3,
) -> bool:
    """Publish source_dir as runs/<run_uuid>/<target> on <branch>. Returns True iff a new commit was pushed."""
    if retries < 0:
        raise SharedRepoError(f"retries must be non-negative, got {retries}")
    if not _RUN_UUID.fullmatch(run_uuid) or run_uuid in {".", ".."}:
        raise SharedRepoError(f"run_uuid {run_uuid!r} is not a safe path component")
    if not _RUN_UUID.fullmatch(target) or target in {".", ".."}:
        raise SharedRepoError(f"target {target!r} is not a safe path component")
    required = _is_true(required)
    try:
        url = _normalise_repository(repository)
        return _publish_locked(source_dir, run_uuid, url, cache_dir, branch, author, email, retries, target=target)
    except (SharedRepoError, OSError) as error:
        message = redact_credentials(str(error))
        if required:
            raise SharedRepoError(message) from None
        logging.warning("could not publish %s to the shared repository: %s", target, message)
        return False


def push_setup(
    setup_dir: Path | str,
    run_uuid: str,
    repository: Path | str,
    *,
    cache_dir: Path | str | None = None,
    branch: str = "main",
    author: str | None = None,
    email: str | None = None,
    required: bool = False,
    retries: int = 3,
) -> bool:
    """Publish setup_dir as runs/<run_uuid>/setup on <branch>. Returns True iff a new commit was pushed."""
    return push_directory(
        setup_dir,
        run_uuid,
        repository,
        target="setup",
        cache_dir=cache_dir,
        branch=branch,
        author=author,
        email=email,
        required=required,
        retries=retries,
    )
