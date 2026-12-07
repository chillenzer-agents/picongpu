"""
This file is part of PIConGPU.
Copyright 2021-2025 PIConGPU contributors
Authors: Masoud Afshari, Julian Lenz
License: GPLv3+
"""

from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, Field, computed_field, model_validator

from .openpmd_plugin import OpenPMDConfig, backend_config_to_str
from .timestepspec import TimeStepSpec

OPENPMD_FIELDS: frozenset[str] = frozenset(
    {"ext", "infix", "backend_config", "backend_config_restart", "data_preparation_strategy", "particle_io_chunk_size"}
)

#: Model option name -> C++ ``--checkpoint.openPMD.<name>`` option name.
_OPENPMD_CLI_NAMES = {
    "ext": "ext",
    "infix": "infix",
    "backend_config": "backendConfig",
    "backend_config_restart": "backendConfigRestart",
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

    type_checkpoint: Literal[True] = True

    OPENPMD_FIELDS: ClassVar[frozenset[str]] = OPENPMD_FIELDS

    @computed_field
    def openPMD_args(self) -> list[dict[str, str]]:
        """CLI arguments for the checkpoint's openPMD writer.

        Rendered as a flat list so the template never has to look up options that
        may be absent (the old raw-dict rendering raised ``MissingVariable`` when
        only some keys were supplied).
        """
        if self.openPMD is None:
            return []
        config = self.openPMD.for_consumer(Checkpoint, quiet=True)
        args: list[dict[str, str]] = []
        for field_name, cli_name in _OPENPMD_CLI_NAMES.items():
            value = getattr(config, field_name)
            if value is None:
                continue
            if field_name in ("backend_config", "backend_config_restart"):
                value = backend_config_to_str(value)
            args.append({"name": cli_name, "value": str(value)})
        return args

    @model_validator(mode="after")
    def check(self):
        if self.period is None and self.timePeriod is None:
            raise ValueError("At least one of period or timePeriod must be provided")
        return self
