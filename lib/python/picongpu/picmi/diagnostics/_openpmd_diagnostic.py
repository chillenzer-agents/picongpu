"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

from os import PathLike
from pathlib import Path
from typing import ClassVar

from picmistandard import PICMI_Diagnostic
from pydantic import AliasChoices, ConfigDict, Field, field_validator, model_validator

from .backend_config import OpenPMDConfig, RangeSpec

#: openPMD options regular field/particle dumps support.
OPENPMD_FIELDS: frozenset[str] = frozenset(
    {
        "file",
        "ext",
        "infix",
        "backend_config",
        "data_preparation_strategy",
        "particle_io_chunk_size",
    }
)


class OpenPMDDiagnostic(PICMI_Diagnostic):
    """Common openPMD configuration for field and particle dumps.

    ``range`` lives here rather than in :class:`OpenPMDConfig`: it is a regular
    dump option only and not understood by checkpoints, binning or radiation.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    OPENPMD_FIELDS: ClassVar[frozenset[str]] = OPENPMD_FIELDS

    openPMD: OpenPMDConfig | None = Field(
        default_factory=lambda: OpenPMDConfig(file="simData"),
        validation_alias=AliasChoices("openPMD", "options"),
        description=(
            "openPMD output configuration. ``openPMD=`` is the primary spelling; "
            "``options=`` is kept as an alias for backwards compatibility."
        ),
    )
    range: RangeSpec | None = Field(
        default_factory=RangeSpec,
        description=(
            "Cell range to dump (one entry per dimension; ``None`` is the full axis). The default is the full grid."
        ),
    )

    @field_validator("range", mode="before")
    @classmethod
    def _coerce_range(cls, value):
        # Accept the long-standing tuple/list shorthand (one entry per axis).
        if value is None or isinstance(value, RangeSpec):
            return value
        if isinstance(value, dict):
            return RangeSpec(**value)
        if isinstance(value, (list, tuple)) and len(value) == 3:
            return RangeSpec(*value)
        return value

    @field_validator("openPMD", mode="before")
    @classmethod
    def _coerce_openpmd(cls, value):
        if isinstance(value, dict):
            return OpenPMDConfig(**value)
        return value

    @field_validator("openPMD", mode="after")
    @classmethod
    def _validate_openpmd(cls, value):
        if value is not None:
            value.validate_for(cls)
        return value

    @property
    def options(self) -> OpenPMDConfig | None:
        """Deprecated alias for :attr:`openPMD`."""
        return self.openPMD

    def result_path(self, prefix_path: PathLike):
        config = self.openPMD or OpenPMDConfig(file="simData")
        return config.result_path(prefix_path=Path(prefix_path) / "simOutput" / "openPMD")

    @model_validator(mode="before")
    @classmethod
    def _reject_ambiguous_openpmd(cls, data):
        if isinstance(data, dict) and "openPMD" in data and "options" in data:
            raise ValueError("Specify the dump configuration either as 'openPMD=' or 'options=', not both.")
        return data
