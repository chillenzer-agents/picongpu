"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
License: GPLv3+
"""

from pathlib import Path


def resolve_wildcard_path(path) -> Path:
    """Resolve a predicted ``*``-containing diagnostic result path.

    ``OpenPMDConfig.full_filename()`` uses ``*`` for the extension when no
    explicit extension is configured (the real extension is chosen by
    ``openPMD::getDefaultExtension()`` at runtime).  Before opening such a path
    with openPMD, exactly one on-disk file must match it.
    """
    path = Path(path)
    if "*" not in path.name:
        return path

    matches = sorted(path.parent.glob(path.name))
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise FileNotFoundError(f"No file matches the predicted diagnostic result path {str(path)!r}.")
    raise FileNotFoundError(
        f"Ambiguous diagnostic result path {str(path)!r}: {len(matches)} files match: "
        + ", ".join(str(match) for match in matches)
    )
