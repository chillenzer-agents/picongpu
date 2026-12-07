"""
This file is part of PIConGPU.
Copyright 2025 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

import json
import warnings
from functools import reduce
from hashlib import sha256
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import tomli_w
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_serializer,
)

from picongpu.pypicongpu.output.openpmd_backend import OpenPMDBackendConfig
from picongpu.pypicongpu.output.timestepspec import TimeStepSpec
from picongpu.pypicongpu.particle_functor.filtered_species import FilteredSpecies
from picongpu.pypicongpu.particle_functor.particle_functor import ParticleFunctor
from picongpu.pypicongpu.species.species import Species
from picongpu.pypicongpu.util import unique

NATIVE_FIELDS = ["E", "B", "J"]


class RangeSpecEntry(BaseModel):
    data: None | int | tuple[int, int] = None

    @model_serializer(mode="plain")
    def _serialize(self) -> str:
        if self.data is None:
            # PMacc skips empty comma-separated slices; ':' retains this axis.
            return ":"
        if isinstance(self.data, int):
            return str(self.data)
        if isinstance(self.data, tuple):
            return ":".join(map(str, self.data))
        raise ValueError(f"Can't serialize RangeSpecEntry with {self.data=}.")


class RangeSpec(BaseModel):
    data: tuple[RangeSpecEntry, RangeSpecEntry, RangeSpecEntry] = (RangeSpecEntry(), RangeSpecEntry(), RangeSpecEntry())

    @model_serializer()
    def _serialize_data(self) -> str:
        return ",".join(map(BaseModel.model_dump, self.data))


def backend_config_to_str(value: OpenPMDBackendConfig | str | None) -> str | None:
    """Serialise a backend configuration the way the C++ CLI options expect it.

    Models become their (unset-stripped) JSON representation; strings are passed
    through verbatim; ``None`` stays ``None`` so callers can omit the option.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value.model_dump(mode="json", exclude_none=True), separators=(",", ":"))


class OpenPMDConfig(BaseModel):
    """Unified openPMD output configuration shared by every writing diagnostic.

    The same model is used by field/particle dumps, checkpoints, binning and the
    radiation plugin.  Each consumer exposes ``OPENPMD_FIELDS`` describing which
    options it supports; use :meth:`validate_for`/:meth:`for_consumer` to verify
    or adapt a configuration for a particular consumer.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str | None = None
    """Canonical string fileset prefix.  ``None`` selects the consumer default."""
    ext: str | None = None
    """Filename extension without a leading dot.  ``None`` omits the option; the
    C++ side then uses ``openPMD::getDefaultExtension()`` (build-dependent)."""
    infix: str = "_%06T"
    backend_config: OpenPMDBackendConfig | str | None = None
    backend_config_restart: OpenPMDBackendConfig | str | None = None
    checkpoint_ext: str | None = None
    """Radiation checkpoint extension; ``None`` falls back to :attr:`ext`."""
    data_preparation_strategy: Literal["mappedMemory", "doubleBuffer"] | None = None
    particle_io_chunk_size: int | None = Field(None, gt=0)

    @field_validator("file", mode="before")
    @classmethod
    def _canonicalise_file(cls, value):
        # ``Path`` and ``str`` denote the same series prefix; normalising here
        # keeps equality-based grouping from splitting them.
        return None if value is None else str(value)

    @field_validator("ext", mode="before")
    @classmethod
    def _strip_leading_dot(cls, value):
        if value is None:
            return None
        return str(value).lstrip(".")

    @field_validator("data_preparation_strategy", mode="before")
    @classmethod
    def _map_legacy_strategy_aliases(cls, value):
        return {"adios": "doubleBuffer", "hdf5": "mappedMemory"}.get(value, value)

    @field_validator("backend_config", "backend_config_restart", mode="before")
    @classmethod
    def _normalise_empty_backend_config(cls, value):
        # An explicit-but-empty backend config is equivalent to no configuration
        # at all, so drop it to keep generated TOML/CLI free of a spurious entry.
        if value is None or isinstance(value, str):
            return value
        if isinstance(value, OpenPMDBackendConfig):
            return None if not value.model_dump(mode="json") else value
        if isinstance(value, dict) and not value:
            return None
        return value

    def _explicit(self) -> set[str]:
        """Fields explicitly supplied with a non-``None`` value."""
        return {name for name in self.model_fields_set if getattr(self, name) is not None}

    def validate_for(self, consumer) -> "OpenPMDConfig":
        """Raise if this config sets any option the ``consumer`` cannot handle."""
        supported = frozenset(consumer.OPENPMD_FIELDS)
        consumer_name = getattr(consumer, "__name__", type(consumer).__name__)
        unsupported = self._explicit() - supported
        if unsupported:
            raise ValueError(
                f"{sorted(unsupported)} is/are not supported by {consumer_name}; "
                f"supported openPMD options are {sorted(supported)}."
            )
        return self

    def for_consumer(self, consumer, *, quiet: bool = False) -> "OpenPMDConfig":
        """Adapt this configuration to a consumer, dropping unsupported options.

        Supported values (including their defaults, e.g. ``infix``) are
        materialised so the result is self-contained.  Unless ``quiet`` is set, a
        warning is emitted for every explicitly-set option that had to be
        dropped.
        """
        supported = frozenset(consumer.OPENPMD_FIELDS)
        consumer_name = getattr(consumer, "__name__", type(consumer).__name__)
        dropped = self._explicit() - supported
        if dropped and not quiet:
            warnings.warn(
                f"Dropping openPMD options not supported by {consumer_name}: {sorted(dropped)}.",
                UserWarning,
                stacklevel=2,
            )
        values = {name: getattr(self, name) for name in supported if getattr(self, name) is not None}
        return type(self)(**values)

    def checkpoint_extension(self) -> str | None:
        """The radiation checkpoint extension, falling back to :attr:`ext`."""
        return self.checkpoint_ext if self.checkpoint_ext is not None else self.ext

    def full_filename(self):
        file = self.file if self.file is not None else "simData"
        if self.ext is None:
            # The real extension is only known once the C++ backend is selected;
            # use a wildcard for path prediction.
            return f"{file}{self.infix}.*"
        return f"{file}{self.infix}.{self.ext}"

    def result_path(self, prefix_path: PathLike = Path()):
        file = self.file if self.file is not None else "simData"
        if Path(file).is_absolute():
            return self.full_filename()
        return (Path(prefix_path) / self.full_filename()).absolute()


def to_string(timestepspec: TimeStepSpec):
    return ",".join(
        map(
            lambda x: "{start}:{stop}:{step}".format(**x),
            timestepspec.get_rendering_context()["specs"],
        )
    )


class FieldDump(BaseModel):
    name: str
    functor: ParticleFunctor | None = None
    filtername: None | str
    species_name: str | None = None
    """Compile-time name of the source species this derived field is defined for.

    For native field dumps (E/B/J) this is ``None`` and no species-eligibility
    narrowing is generated. For derived fields it carries the species name so
    that the ``SpeciesEligibleForSolver`` trait can be specialised on the
    species' compile-time name, restricting the derived field to only the
    species(es) it is actually used for."""

    def get_rendering_context(self) -> dict:
        return self.model_dump(mode="json")


class OpenPMDPlugin(BaseModel):
    sources: list[tuple[TimeStepSpec, Species | FieldDump | FilteredSpecies]]
    config: OpenPMDConfig = OpenPMDConfig(file="simData")
    range: RangeSpec | None = Field(default_factory=RangeSpec)
    """Cell range written for all sources of this plugin (one range per plugin).

    Moved out of :class:`OpenPMDConfig` so that it stays specific to the regular
    dump consumers; checkpoints, binning and radiation do not support it."""

    type_openPMD: Literal[True] = True
    _setup_dir: Path | None = PrivateAttr(None)
    # We're using a negation here because now `False` and `None` (evaluating to `False`)
    # both mean that we can't rely on `setup_dir` being anything permanent:
    _setup_dir_is_not_temporary: bool | None = PrivateAttr(None)

    def config_filename(self, content, context: Literal["runtime", "setup"]):
        filename = f"openPMD_config_{sha256(tomli_w.dumps(content).encode()).hexdigest()}.toml"
        if not self._setup_dir_is_not_temporary or context == "setup":
            return self.setup_dir / "etc" / filename
        if context == "runtime":
            return Path("..") / "input" / "etc" / filename
        raise ValueError(f"Unknown {context=} upon requesting the openPMD config filename.")

    @property
    def setup_dir(self):
        if self._setup_dir_is_not_temporary is None:
            self._setup_dir_is_not_temporary = self._setup_dir is not None

        if self._setup_dir is None:
            self._setup_dir = Path(TemporaryDirectory(delete=False).name).absolute()

        return self._setup_dir

    @setup_dir.setter
    def setup_dir(self, other):
        self._setup_dir = Path(other)

    def _generate_config_file(self):
        # There's some strange interaction with the custom hashing of TimeStepSpec
        # that's implemented on RenderedObject
        # hindering the storage of this data structure.
        # As a workaround, we're computing this on the fly.
        # Shouldn't be performance critical but it would be more elegant to normalise early on.
        sources = reduce(
            lambda dictionary, key_val: (
                dictionary.setdefault(to_string(key_val[0]), []).append(key_val[1].get_rendering_context()["name"])
                or dictionary
            ),
            self.sources,
            {},
        )
        config = self.config
        content: dict[str, Any] = {}
        if config.file is not None:
            content["file"] = config.file
        if config.ext is not None:
            content["ext"] = config.ext
        content["infix"] = config.infix
        if config.backend_config is not None:
            content["backend_config"] = (
                config.backend_config
                if isinstance(config.backend_config, str)
                else config.backend_config.model_dump(mode="json", exclude_none=True)
            )
        if config.data_preparation_strategy is not None:
            content["data_preparation_strategy"] = config.data_preparation_strategy
        if self.range is not None:
            content["range"] = self.range.model_dump(mode="json")
        if config.particle_io_chunk_size is not None:
            content["particleIOChunkSize"] = config.particle_io_chunk_size
        content["sink"] = {"dummy_application_name": {"period": sources}}
        with self.config_filename(content, context="setup").open("wb") as file:
            tomli_w.dump(content, file)
        return content

    @model_serializer(mode="plain")
    def _get_serialized(self) -> dict[str, Any] | None:
        content = self._generate_config_file()
        return {
            "type_openPMD": True,
            "config_filename": str(self.config_filename(content, context="runtime")),
            "derived_fields": unique(
                source[1].model_dump(mode="json")
                for source in self.sources
                if isinstance(source[1], FieldDump) and source[1].functor is not None
            ),
        }

    model_config = ConfigDict(arbitrary_types_allowed=True)
