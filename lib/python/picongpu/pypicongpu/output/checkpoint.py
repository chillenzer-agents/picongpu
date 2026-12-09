"""
This file is part of PIConGPU.
Copyright 2021-2025 PIConGPU contributors
Authors: Masoud Afshari, Julian Lenz
License: GPLv3+
"""

from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from .openpmd_backend import OpenPMDBackendConfig
from .openpmd_plugin import OpenPMDConfig, backend_config_to_str
from .timestepspec import TimeStepSpec

OPENPMD_FIELDS: frozenset[str] = frozenset(
    {"ext", "infix", "backend_config", "data_preparation_strategy", "particle_io_chunk_size"}
)

#: Model option name -> C++ ``--checkpoint.openPMD.<name>`` option name.
_OPENPMD_CLI_NAMES = {
    "ext": "ext",
    "infix": "infix",
    "backend_config": "backendConfig",
    "data_preparation_strategy": "dataPreparationStrategy",
    "particle_io_chunk_size": "particleIOChunkSize",
}


class Checkpoint(BaseModel):
    period: TimeStepSpec | None
    timePeriod: Annotated[int, Field(..., ge=0)] | None
    directory: Path | None
    file: str | None
    restart: bool | None
    tryRestart: bool | None
    restartStep: Annotated[int, Field(..., ge=0)] | None
    restartDirectory: str | None
    restartFile: str | None
    restartChunkSize: Annotated[int, Field(..., gt=0)] | None
    restartLoop: Annotated[int, Field(..., ge=0)] | None
    openPMD: OpenPMDConfig | None = Field(default=None, exclude=True)
    restart_backend_config: OpenPMDBackendConfig | str | None = Field(default=None, exclude=True)

    type_checkpoint: Literal[True] = True

    OPENPMD_FIELDS: ClassVar[frozenset[str]] = OPENPMD_FIELDS

    @field_validator("restart_backend_config", mode="before")
    @classmethod
    def _normalise_empty_restart_backend_config(cls, value):
        # An explicit-but-empty restart config is equivalent to no configuration.
        if value is None or isinstance(value, str):
            return value
        if isinstance(value, OpenPMDBackendConfig):
            return None if not value.model_dump(mode="json") else value
        if isinstance(value, dict) and not value:
            return None
        return value

    @computed_field
    def openPMD_args(self) -> list[dict[str, str]]:
        """CLI arguments for the checkpoint's openPMD writer.

        Rendered as a flat list so the template never has to look up options that
        may be absent (the old raw-dict rendering raised ``MissingVariable`` when
        only some keys were supplied).
        """
        args: list[dict[str, str]] = []
        if self.openPMD is not None:
            config = self.openPMD.for_consumer(Checkpoint, quiet=True)
            for field_name, cli_name in _OPENPMD_CLI_NAMES.items():
                value = getattr(config, field_name)
                if value is None:
                    continue
                if field_name == "backend_config":
                    value = backend_config_to_str(value)
                args.append({"name": cli_name, "value": str(value)})
        if self.restart_backend_config is not None:
            args.append(
                {
                    "name": "backendConfigRestart",
                    "value": str(backend_config_to_str(self.restart_backend_config)),
                }
            )
        return args

    @model_validator(mode="after")
    def check(self):
        if self.period is None and self.timePeriod is None:
            raise ValueError("At least one of period or timePeriod must be provided")
        return self
