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

from .upload_policy import (
    PayloadScanError,
    evaluate_annex_largefiles,
    is_safe_text,
    scan_payload,
)


class SharedRepoError(RuntimeError):
    """Raised when publishing a setup or simulation output to the shared repository fails."""


_SCHEME_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_LIKE = re.compile(r"^(?:[^/@:]+@)?[^/:]+:")
_CREDENTIALS = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s]*@")
_RUN_UUID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SAFE_ID = re.compile(r"--safe\s+(\d+)")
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


def _git(*args, cwd=None, env=None, input_text=None):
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
        input=input_text,
        stdin=subprocess.DEVNULL if input_text is None else None,
    )


def _checked(*args, cwd=None, env=None, error=None, input_text=None):
    result = _git(*args, cwd=cwd, env=env, input_text=input_text)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"{error or f'git {args[0]} failed'}: {details}")
    return result.stdout.strip()


def _annex(*args, cwd=None, env=None, input_text=None):
    return _git("annex", *args, cwd=cwd, env=env, input_text=input_text)


def _annex_checked(*args, cwd=None, env=None, error=None, input_text=None):
    result = _annex(*args, cwd=cwd, env=env, input_text=input_text)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"{error or f'git annex {args[0]} failed'}: {details}")
    return result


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


def _hash_payload_entries(cache, entries, temporary):
    """Hash all selected payload entries into the cache object store, returning their blob ids."""
    hashes = []
    batch = []
    for index, entry in enumerate(entries):
        if entry.content is not None:
            generated = temporary / f"generated-{index}"
            generated.write_bytes(entry.content)
            source = generated
        else:
            source = Path(entry.source)
        if "\n" in os.fspath(source):
            hashes.append((entry, _checked("hash-object", "-w", "--no-filters", os.fspath(source), cwd=cache)))
        else:
            batch.append((entry, source))
    if batch:
        input_text = "".join(f"{os.fspath(source)}\n" for _, source in batch)
        output = _checked(
            "hash-object",
            "-w",
            "--no-filters",
            "--stdin-paths",
            cwd=cache,
            input_text=input_text,
            error="could not hash payload files",
        )
        lines = output.splitlines()
        if len(lines) != len(batch):
            raise SharedRepoError("git hash-object returned an unexpected number of object ids")
        hashes.extend(zip((entry for entry, _ in batch), lines))
    return hashes


def _snapshot_payload(cache, entries, run_uuid, target, identity, temporary):
    """Create the source snapshot commit for *entries* in the cache; None if it is empty."""
    if not entries:
        return None
    index_file = temporary / "source.index"
    index_env = {"GIT_INDEX_FILE": os.fspath(index_file)}
    hashed = _hash_payload_entries(cache, entries, temporary)
    index_lines = []
    for entry, blob in hashed:
        mode = "100755" if entry.executable else "100644"
        index_lines.append(f"{mode} blob {blob}\t{entry.path}\0")
    _checked(
        "update-index",
        "-z",
        "--index-info",
        cwd=cache,
        env=index_env,
        input_text="".join(index_lines),
        error="could not stage the payload",
    )
    source_tree = _checked("write-tree", cwd=cache, env=index_env, error="could not write the payload tree")
    if _checked("cat-file", "-s", source_tree, cwd=cache) == "0":
        return None
    source = _checked(
        "commit-tree",
        source_tree,
        "-m",
        f"{target} of run {run_uuid}",
        cwd=cache,
        env=identity,
        error="could not create the payload commit",
    )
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


def _origin_has_annex_branch(cache):
    result = _git("ls-remote", "--heads", "origin", "refs/heads/git-annex", cwd=cache)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"could not inspect the shared repository: {details}")
    return bool(result.stdout.strip())


def _fetch_annex_branch(cache):
    fetch = _git("fetch", "--prune", "origin", "refs/heads/git-annex:refs/remotes/origin/git-annex", cwd=cache)
    if fetch.returncode != 0:
        details = (fetch.stderr or fetch.stdout).strip()
        raise SharedRepoError(f"could not fetch the git-annex branch: {details}")


def _check_annex_attributes(cache, branch, entries, prefix):
    paths = [f"{prefix}/{entry.path}" for entry in entries]
    input_text = "".join(f"{path}\0" for path in paths)
    result = _git(
        "check-attr",
        f"--source=origin/{branch}",
        "-z",
        "--stdin",
        "annex.largefiles",
        cwd=cache,
        input_text=input_text,
    )
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"could not evaluate the target's annex.largefiles rules: {details}")
    fields = result.stdout.split("\0")
    attributes = {}
    for index in range(0, len(fields) - 2, 3):
        path, attribute, value = fields[index : index + 3]
        if attribute == "annex.largefiles":
            attributes[path] = value
    if len(attributes) != len(paths):
        raise SharedRepoError("could not evaluate annex.largefiles rules for every payload path")
    return attributes


def _entry_safe_text(entry):
    if entry.content is not None:
        try:
            entry.content.decode("utf-8")
            return b"\0" not in entry.content and _is_safe_text_bytes(entry.content)
        except UnicodeDecodeError:
            return False
    try:
        return is_safe_text(entry.source)
    except PayloadScanError as error:
        raise SharedRepoError(str(error)) from None


def _is_safe_text_bytes(content):
    return not any(byte < 0x20 and byte not in (9, 10, 12, 13) or byte == 0x7F for byte in content)


def _detect_publish_mode(cache, branch, entries, prefix):
    safe_text = {}
    for entry in entries:
        safe_text[entry.path] = _entry_safe_text(entry)

    attributes = _check_annex_attributes(cache, branch, entries, prefix)
    annex_enabled = _origin_has_annex_branch(cache)
    decisions = {}
    for entry in entries:
        path = f"{prefix}/{entry.path}"
        value = attributes.get(path, "unspecified")
        if not annex_enabled and value == "unspecified":
            # A plain repository without explicit annex rules uses the plain path.
            decisions[entry.path] = False
            continue
        decisions[entry.path] = evaluate_annex_largefiles(
            value,
            path=path,
            size=entry.size,
            safe_text=safe_text[entry.path],
        )

    binary = sorted(path for path, ok in safe_text.items() if not ok)
    if not annex_enabled:
        if binary:
            raise SharedRepoError(
                "payload contains binary content ("
                + ", ".join(binary[:5])
                + (", ..." if len(binary) > 5 else "")
                + ") but the shared repository branch is not an annex-enabled dataset (no 'git-annex' branch); "
                "refusing to commit binaries as plain git blobs"
            )
        annexing = sorted(path for path, decision in decisions.items() if decision is not False)
        if annexing:
            raise SharedRepoError(
                "the target's annex.largefiles rules would annex "
                + ", ".join(annexing[:5])
                + (", ..." if len(annexing) > 5 else "")
                + " but the shared repository branch is not an annex-enabled dataset (no 'git-annex' branch); "
                "refusing to publish without git-annex"
            )
        return "plain"

    unannexed_binary = sorted(path for path in binary if decisions.get(path) is False)
    if unannexed_binary:
        raise SharedRepoError(
            "payload contains binary content ("
            + ", ".join(unannexed_binary[:5])
            + (", ..." if len(unannexed_binary) > 5 else "")
            + ") that the dataset's annex.largefiles rules do not annex; refusing to commit it as a git blob"
        )
    uncertain_binary = sorted(path for path in binary if decisions.get(path) is None)
    if uncertain_binary:
        raise SharedRepoError(
            "cannot determine whether the dataset's annex.largefiles rules annex binary content ("
            + ", ".join(uncertain_binary[:5])
            + (", ..." if len(uncertain_binary) > 5 else "")
            + "); refusing to risk committing it as a git blob"
        )
    would_annex = any(decision is not False for decision in decisions.values())
    if not would_annex:
        return "plain"
    if shutil.which("git-annex") is None:
        raise SharedRepoError(
            "the shared repository is an annex-enabled dataset and the payload requires git-annex, "
            "but 'git-annex' was not found on PATH"
        )
    return "annex"


def _annex_remote_config(cache, remote):
    result = _git("show", "refs/remotes/origin/git-annex:remote.log", cwd=cache)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"could not read the git-annex remote configuration: {details}")
    for line in result.stdout.splitlines():
        tokens = line.split()
        if len(tokens) < 2:
            continue
        config = {}
        for token in tokens[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                config[key] = value
        if config.get("name") == remote:
            return config
    raise SharedRepoError(f"annex special remote {remote!r} is not configured in git-annex:remote.log")


def _check_annex_prerequisites(cache, remote):
    if shutil.which("git-annex") is None:
        raise SharedRepoError("'git-annex' was not found on PATH; it is required for annex-enabled targets")
    config = _annex_remote_config(cache, remote)
    remote_type = config.get("type", "").lower()
    if remote_type == "s3":
        missing = [name for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY") if not os.environ.get(name)]
        if missing:
            raise SharedRepoError(
                f"annex remote {remote!r} is an S3 remote but credentials are missing from the environment "
                f"({', '.join(missing)}); source s3.env before uploading"
            )


def _configure_annex_cache(cache, branch, remote):
    if shutil.which("git-annex") is None:
        raise SharedRepoError("'git-annex' was not found on PATH; it is required for annex-enabled targets")
    _fetch_annex_branch(cache)
    _check_annex_prerequisites(cache, remote)
    _checked("config", "remote.origin.annex-ignore", "true", cwd=cache)
    _annex_checked("init", cwd=cache, error="git annex init failed")
    _checked("reset", "--hard", f"origin/{branch}", cwd=cache)
    _checked("sparse-checkout", "set", "--cone", cwd=cache)
    _annex_checked("merge", cwd=cache, error="git annex merge failed")


def _materialize_staging(staging, entries):
    if staging.exists() or staging.is_symlink():
        if staging.is_dir() and not staging.is_symlink():
            shutil.rmtree(staging)
        else:
            staging.unlink()
    staging.mkdir(parents=True)
    for entry in entries:
        destination = staging / Path(entry.path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if entry.content is not None:
            destination.write_bytes(entry.content)
        else:
            shutil.copyfile(entry.source, destination)
            os.chmod(destination, 0o755 if entry.executable else 0o644)


def _verify_annex_remote(cache, remote):
    result = _annex("verifyremote", remote, cwd=cache)
    combined = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        lowered = combined.lower()
        if "verifyremote" in lowered and ("unknown command" in lowered or "not a git-annex command" in lowered):
            return
        details = combined.strip()
        raise SharedRepoError(f"git annex verifyremote {remote} failed: {details}")
    match = _SAFE_ID.search(combined)
    if match:
        confirmation = _annex("verifyremote", remote, "--safe", match.group(1), cwd=cache)
        if confirmation.returncode != 0:
            details = ((confirmation.stderr or "") + (confirmation.stdout or "")).strip()
            lowered = details.lower()
            if "verifyremote" in lowered and ("unknown command" in lowered or "not a git-annex command" in lowered):
                return
            raise SharedRepoError(f"git annex verifyremote {remote} --safe failed: {details}")


def _copy_annex_content(cache, prefix, remote, annex_jobs, index_env):
    args = ["copy", "--to", remote]
    if annex_jobs is not None:
        args.extend(["-J", str(annex_jobs)])
    args.extend(["--", prefix])
    result = _annex(*args, cwd=cache, env=index_env)
    if result.returncode != 0:
        details = (result.stderr or result.stdout).strip()
        raise SharedRepoError(f"git annex copy --to {remote} failed: {details}")


def _push_annex_branch(cache):
    local = _rev_parse(cache, "refs/heads/git-annex")
    if local is None:
        return True
    remote_tip = _rev_parse(cache, "refs/remotes/origin/git-annex")
    if remote_tip == local:
        return True
    push = _git("push", "origin", "refs/heads/git-annex:refs/heads/git-annex", cwd=cache)
    if push.returncode == 0:
        _git("update-ref", "refs/remotes/origin/git-annex", local, cwd=cache)
        return True
    return False


def _build_annex_commit(cache, branch, prefix, subtree, temporary, identity, run_uuid, target, attempt):
    commit_env = {"GIT_INDEX_FILE": os.fspath(temporary / f"commit-{attempt}.index")}
    _checked("read-tree", f"origin/{branch}", cwd=cache, env=commit_env)
    _checked("read-tree", f"--prefix={prefix}/", subtree, cwd=cache, env=commit_env)
    tree = _checked("write-tree", cwd=cache, env=commit_env)
    return _checked(
        "commit-tree",
        tree,
        "-p",
        f"origin/{branch}",
        "-m",
        f"Add '{prefix}/' from run {run_uuid}",
        cwd=cache,
        env=identity,
    )


def _push_annex_commit(cache, branch, prefix, subtree, run_uuid, target, identity, temporary, retries):
    for attempt in range(retries + 1):
        existing = _rev_parse(cache, f"origin/{branch}:{prefix}")
        if existing == subtree:
            return None
        if existing is not None:
            raise SharedRepoError(
                f"run {run_uuid} {target} already exists in the shared repository with different content"
            )
        if not _push_annex_branch(cache):
            _fetch_annex_branch(cache)
            _annex_checked("merge", cwd=cache, error="git annex merge failed")
            if not _push_annex_branch(cache):
                if attempt >= retries:
                    raise SharedRepoError("could not push the git-annex branch to the shared repository")
                _fetch_branch(cache, branch)
                continue
        commit = _build_annex_commit(cache, branch, prefix, subtree, temporary, identity, run_uuid, target, attempt)
        push = _git("push", "origin", f"{commit}:refs/heads/{branch}", cwd=cache)
        if push.returncode == 0:
            return commit
        if attempt < retries:
            _fetch_branch(cache, branch)
            _fetch_annex_branch(cache)
            _annex_checked("merge", cwd=cache, error="git annex merge failed")
    details = (push.stderr or push.stdout).strip()
    raise SharedRepoError(f"could not push to the shared repository: {details}")


def _reset_cache(cache, revision, prefix=None, cone_root=False):
    if cone_root:
        _git("sparse-checkout", "set", "--cone", cwd=cache)
    elif prefix:
        _git("sparse-checkout", "set", "--cone", prefix, cwd=cache)
    _git("reset", "--hard", revision, cwd=cache)


def _publish_annex(cache, entries, run_uuid, target, prefix, branch, identity, retries, temporary, remote, jobs):
    staging = cache / prefix
    succeeded = False
    try:
        _configure_annex_cache(cache, branch, remote)
        _materialize_staging(staging, entries)
        index_env = {"GIT_INDEX_FILE": os.fspath(temporary / "annex.index")}
        _annex_checked(
            "add",
            "--no-check-gitignore",
            "--",
            prefix,
            cwd=cache,
            env=index_env,
            error="git annex add failed",
        )
        root_tree = _checked("write-tree", cwd=cache, env=index_env, error="could not write the annex payload tree")
        subtree = _checked(
            "rev-parse", f"{root_tree}:{prefix}", cwd=cache, error="could not resolve the payload subtree"
        )
        existing = _rev_parse(cache, f"origin/{branch}:{prefix}")
        if existing is not None:
            if existing == subtree:
                shutil.rmtree(staging, ignore_errors=True)
                _reset_cache(cache, f"origin/{branch}", prefix=prefix)
                succeeded = True
                return False
            raise SharedRepoError(
                f"run {run_uuid} {target} already exists in the shared repository with different content"
            )
        _verify_annex_remote(cache, remote)
        _copy_annex_content(cache, prefix, remote, jobs, index_env)
        commit = _push_annex_commit(cache, branch, prefix, subtree, run_uuid, target, identity, temporary, retries)
        if commit is None:
            shutil.rmtree(staging, ignore_errors=True)
            _reset_cache(cache, f"origin/{branch}", prefix=prefix)
            succeeded = True
            return False
        shutil.rmtree(staging, ignore_errors=True)
        _reset_cache(cache, commit, prefix=prefix)
        succeeded = True
        return True
    finally:
        if not succeeded:
            if staging.exists() or staging.is_symlink():
                shutil.rmtree(staging, ignore_errors=True)
            _reset_cache(cache, f"origin/{branch}", cone_root=True)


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


def _publish_plain(cache, entries, run_uuid, target, prefix, branch, identity, retries, temporary):
    snapshot = _snapshot_payload(cache, entries, run_uuid, target, identity, temporary)
    if snapshot is None:
        return None
    source, source_tree = snapshot
    return _push_with_retry(cache, branch, prefix, source, source_tree, run_uuid, target, identity, retries)


def _publish(cache, source_dir, entries, run_uuid, target, branch, author, email, retries, remote, jobs):
    if not entries:
        logging.warning("%s directory %s is empty; nothing to publish", target, source_dir)
        return False
    identity = _identity(author, email)
    prefix = f"runs/{run_uuid}/{target}"
    temporary = Path(tempfile.mkdtemp(prefix="picongpu-shared-repo-"))
    try:
        mode = _detect_publish_mode(cache, branch, entries, prefix)
        if mode == "plain":
            result = _publish_plain(cache, entries, run_uuid, target, prefix, branch, identity, retries, temporary)
            if result is None:
                logging.warning("%s directory %s is empty; nothing to publish", target, source_dir)
                return False
            return result
        return _publish_annex(
            cache,
            entries,
            run_uuid,
            target,
            prefix,
            branch,
            identity,
            retries,
            temporary,
            remote,
            jobs,
        )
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


def _publish_locked(
    source_dir,
    entries,
    run_uuid,
    url,
    cache_dir,
    branch,
    author,
    email,
    retries,
    target="setup",
    remote="s3",
    jobs=None,
):
    source = Path(source_dir).expanduser().absolute()
    cache = _cache_path(url, cache_dir)
    cache.parent.mkdir(parents=True, exist_ok=True)
    with _locked(Path(f"{cache}.lock")):
        _prepare_cache(cache, url, branch)
        return _publish(cache, source, entries, run_uuid, target, branch, author, email, retries, remote, jobs)


def _validate_annex_options(remote, jobs):
    if not isinstance(remote, str) or not remote.strip():
        raise SharedRepoError(f"annex remote must be a non-empty string, got {remote!r}")
    if jobs is not None and (isinstance(jobs, bool) or not isinstance(jobs, int) or jobs <= 0):
        raise SharedRepoError(f"annex jobs must be a positive integer, got {jobs!r}")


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
    payload=None,
    annex_remote: str = "s3",
    annex_jobs: int | None = None,
) -> bool:
    """Publish source_dir as runs/<run_uuid>/<target> on <branch>. Returns True iff a new commit was pushed."""
    if retries < 0:
        raise SharedRepoError(f"retries must be non-negative, got {retries}")
    if not _RUN_UUID.fullmatch(run_uuid) or run_uuid in {".", ".."}:
        raise SharedRepoError(f"run_uuid {run_uuid!r} is not a safe path component")
    if not _RUN_UUID.fullmatch(target) or target in {".", ".."}:
        raise SharedRepoError(f"target {target!r} is not a safe path component")
    required = _is_true(required)
    source = Path(source_dir).expanduser().absolute()
    try:
        _validate_annex_options(annex_remote, annex_jobs)
        if payload is None:
            try:
                payload = scan_payload(source)
            except PayloadScanError as error:
                raise SharedRepoError(str(error)) from None
        entries = tuple(payload.entries) if hasattr(payload, "entries") else tuple(payload)
        url = _normalise_repository(repository)
        return _publish_locked(
            source,
            entries,
            run_uuid,
            url,
            cache_dir,
            branch,
            author,
            email,
            retries,
            target=target,
            remote=annex_remote,
            jobs=annex_jobs,
        )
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
    annex_remote: str = "s3",
    annex_jobs: int | None = None,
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
        annex_remote=annex_remote,
        annex_jobs=annex_jobs,
    )
