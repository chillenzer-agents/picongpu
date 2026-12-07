"""
This file is part of PIConGPU.
Copyright 2021-2025 PIConGPU contributors
Authors: Masoud Afshari, Julian Lenz
License: GPLv3+
"""

from pathlib import Path
from typing import ClassVar

from picmistandard import PICMI_Diagnostic
from pydantic import AliasChoices, Field, field_validator, model_validator

from picongpu.picmi._copy_attributes import default_converts_to

from ...pypicongpu.output.checkpoint import Checkpoint as PyPIConGPUCheckpoint
from ...pypicongpu.output.openpmd_backend import OpenPMDBackendConfig
from ...pypicongpu.output.openpmd_plugin import OpenPMDConfig
from .timestepspec import TimeStepSpec

#: openPMD options the checkpoint consumer supports.
_OPENPMD_FIELDS: frozenset[str] = frozenset(
    {"ext", "infix", "backend_config", "data_preparation_strategy", "particle_io_chunk_size"}
)

#: Legacy raw-dict spellings (the former ``openPMD`` dict) mapped onto the model.
_LEGACY_OPENPMD_KEYS = {
    "json": "backend_config",
    "backendConfig": "backend_config",
    "dataPreparationStrategy": "data_preparation_strategy",
    "particleIOChunkSize": "particle_io_chunk_size",
    "ext": "ext",
    "infix": "infix",
}

#: Legacy keys for the separate restart-side backend configuration.
_RESTART_LEGACY_KEYS = ("jsonRestart", "backendConfigRestart")

#: Legacy keys that checkpoints cannot support; reject them with a clear message.
_UNSUPPORTED_OPENPMD_KEYS = frozenset({"file", "range", "toml", "pluginConfig"})


def _coerce_legacy_openpmd_dict(value: dict) -> OpenPMDConfig:
    mapped: dict = {}
    for key, item in value.items():
        if key in _UNSUPPORTED_OPENPMD_KEYS:
            raise ValueError(
                f"openPMD option {key!r} is not supported for checkpoints; "
                f"supported options are {sorted(_OPENPMD_FIELDS)}."
            )
        if key in _RESTART_LEGACY_KEYS:
            raise ValueError(f"Use the explicit 'restart_backend_config=' argument instead of {key!r}.")
        target = _LEGACY_OPENPMD_KEYS.get(key, key)
        if target in mapped:
            raise ValueError(f"openPMD option {target!r} was supplied more than once (as {key!r}).")
        mapped[target] = item
    return OpenPMDConfig(**mapped)


@default_converts_to(PyPIConGPUCheckpoint)
class Checkpoint(PICMI_Diagnostic):
    """
    Specifies the parameters for creating checkpoints in PIConGPU simulations.

    This plugin saves simulation state snapshots at specified intervals,
    allowing for simulation restarts or analysis.

    Attention: ** At least one of period or timePeriod must be provided.**
    """

    model_config = {"arbitrary_types_allowed": True}

    OPENPMD_FIELDS: ClassVar[frozenset[str]] = _OPENPMD_FIELDS

    period: TimeStepSpec | None = Field(default=None, description="Specify on which time steps to create checkpoints.")
    timePeriod: int | None = Field(
        default=None, ge=0, description="Specify the interval in minutes for creating checkpoints."
    )
    directory: str | Path | None = Field(
        default=None, description="Directory inside simOutput for writing checkpoints."
    )
    file: str | None = Field(default=None, description="Relative or absolute fileset prefix for checkpoint files.")
    restart: bool | None = Field(default=None, description="If True, restart simulation from the latest checkpoint.")
    tryRestart: bool | None = Field(
        default=None, description="If True, restart from the latest checkpoint if available."
    )
    restartStep: int | None = Field(default=None, ge=0, description="Specific checkpoint step to restart from.")
    restartDirectory: str | None = Field(
        default=None, description="Directory inside simOutput containing checkpoints for restart."
    )
    restartFile: str | None = Field(
        default=None, description="Relative or absolute fileset prefix for reading checkpoints."
    )
    restartChunkSize: int | None = Field(
        default=None, gt=0, description="Number of particles processed per kernel call during restart."
    )
    restartLoop: int | None = Field(
        default=None, ge=0, description="Number of times to restart the simulation after it finishes."
    )
    openPMD: OpenPMDConfig | None = Field(
        default=None,
        validation_alias=AliasChoices("openPMD", "backend_config"),
        description=(
            "openPMD-specific write-side settings for checkpoints. ``openPMD=`` is canonical; "
            "``backend_config=`` is accepted as an alias for the whole configuration. "
            "A legacy options dictionary (with keys such as ``json``/``backendConfig``) "
            "is also accepted."
        ),
    )
    restart_backend_config: OpenPMDBackendConfig | str | None = Field(
        default=None,
        description=(
            "Read-side openPMD backend configuration for restarting checkpoints "
            "(``--checkpoint.openPMD.backendConfigRestart``)."
        ),
    )

    @field_validator("openPMD", mode="before")
    @classmethod
    def _coerce_openpmd(cls, value):
        if isinstance(value, dict):
            return _coerce_legacy_openpmd_dict(value)
        return value

    @field_validator("openPMD", mode="after")
    @classmethod
    def _validate_openpmd(cls, value):
        if value is not None:
            value.validate_for(cls)
        return value

    @model_validator(mode="before")
    @classmethod
    def _normalise_openpmd_input(cls, data):
        if not isinstance(data, dict):
            return data
        if "openPMD" in data and "backend_config" in data:
            raise ValueError(
                "Specify the checkpoint openPMD configuration either as 'openPMD=' or 'backend_config=', not both."
            )
        config_key = "openPMD" if "openPMD" in data else ("backend_config" if "backend_config" in data else None)
        if config_key is None or not isinstance(data[config_key], dict):
            return data
        legacy = dict(data[config_key])
        restart_values = [legacy.pop(key) for key in _RESTART_LEGACY_KEYS if key in legacy]
        if not restart_values:
            return data
        if "restart_backend_config" in data:
            raise ValueError(
                "Specify the restart-side backend configuration either explicitly as "
                "'restart_backend_config=' or via the legacy openPMD dictionary, not both."
            )
        if len(restart_values) > 1:
            raise ValueError(
                "The legacy openPMD dictionary supplies the restart-side backend configuration more than once."
            )
        return {**data, "restart_backend_config": restart_values[0], config_key: legacy}

    @model_validator(mode="after")
    def _validate(self):
        if self.period is None and self.timePeriod is None:
            raise ValueError("At least one of period or timePeriod must be provided")
        return self

    def check(self, *args, **kwargs):
        pass
