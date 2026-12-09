"""
This file is part of PIConGPU.
Copyright 2025 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

import logging
from os import PathLike
from pathlib import Path
from typing import ClassVar, Literal, NamedTuple

from picmistandard import PICMI_Diagnostic
from pydantic import ConfigDict, Field, computed_field, model_validator

from picongpu.picmi.particle_functor.particle_filter import FilteredSpecies
from picongpu.picmi.species import Species
from picongpu.pypicongpu.output.openpmd_plugin import NATIVE_FIELDS
from picongpu.pypicongpu.species.attribute.attribute import Attribute
from picongpu.pypicongpu.species.attribute.boundelectrons import BoundElectrons
from picongpu.pypicongpu.species.attribute.momentum import Momentum
from picongpu.pypicongpu.species.attribute.momentum_prev_1 import MomentumPrev1
from picongpu.pypicongpu.species.attribute.position import Position
from picongpu.pypicongpu.species.attribute.weighting import Weighting
from .backend_config import BackendConfig, OpenPMDConfig
from .timestepspec import TimeStepSpec
from picongpu.picmi.particle_functor import ParticleFunctor


class _FieldDump(PICMI_Diagnostic):
    period: TimeStepSpec = TimeStepSpec[:]("steps")
    options: BackendConfig = OpenPMDConfig(file="simData")

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def result_path(self, prefix_path: PathLike):
        return self.options.result_path(prefix_path=Path(prefix_path) / "simOutput" / "openPMD")


class NativeFieldDump(_FieldDump):
    fieldname: Literal[*NATIVE_FIELDS]
    filtername: None = None


class DerivedFieldDump(_FieldDump):
    species: Species | FilteredSpecies
    functor: ParticleFunctor

    @computed_field
    def filtername(self) -> None | str:
        return None if isinstance(self.species, Species) else self.species.functor.name

    @computed_field
    def species_name(self) -> str:
        """Compile-time name of the source species, for species-eligibility narrowing."""
        return self.species.name if isinstance(self.species, Species) else self.species.species.name

    @computed_field
    def fieldname(self) -> str:
        return f"{self.species_name}_{self.filtername or 'all'}_{self.functor.name}"


ScalarDerivedField = Literal[
    "Density",
    "BoundElectronDensity",
    "ChargeDensity",
    "Counter",
    "Energy",
    "EnergyDensity",
    "LarmorPower",
    "MacroCounter",
]
DirectionalDerivedField = Literal["MidCurrentDensityComponent", "Momentum", "MomentumDensity", "WeightedVelocity"]
CombinedDerivedField = Literal["RelativisticDensity", "ScreeningInvSquared"]
NativeDerivedField = ScalarDerivedField | DirectionalDerivedField | CombinedDerivedField
AverageableDerivedField = Literal[
    "Density",
    "BoundElectronDensity",
    "ChargeDensity",
    "Counter",
    "Energy",
    "EnergyDensity",
    "LarmorPower",
    "MidCurrentDensityComponent",
    "Momentum",
    "MomentumDensity",
    "WeightedVelocity",
]
Direction = Literal["x", "y", "z"]

_DIRECTION_INDEX = {"x": 0, "y": 1, "z": 2}
_DIRECTIONAL_FIELDS = {"MidCurrentDensityComponent", "Momentum", "MomentumDensity", "WeightedVelocity"}
# C++ combined attributes compute their result through an intermediate FieldTmp.
_COMBINED_FIELDS = {"RelativisticDensity", "ScreeningInvSquared"}
_FIELD_NAMES = {
    "Density": "density",
    "BoundElectronDensity": "boundElectronDensity",
    "ChargeDensity": "chargeDensity",
    "Counter": "particleCounter",
    "Energy": "particleEnergy",
    "EnergyDensity": "energyDensity",
    "LarmorPower": "larmorPower",
    "MacroCounter": "macroParticleCounter",
    "MidCurrentDensityComponent": "midCurrentDensity",
    "Momentum": "particleMomentum",
    "MomentumDensity": "momentumDensity",
    "WeightedVelocity": "weightedVelocity",
    "RelativisticDensity": "relativisticDensity",
    "ScreeningInvSquared": "invSquaredScreenLength",
}


class BuiltinSolver(NamedTuple):
    """The C++ type instantiated for a built-in derived field.

    ``needs_extra_slot`` is carried explicitly instead of being inferred from
    the rendered type string: combined attributes (``AverageAttribute``,
    ``RelativisticDensity``, ``ScreeningInvSquared``) require a second
    ``FieldTmp`` slot.
    """

    type: str
    needs_extra_slot: bool = False


class _BuiltinDerivedFieldDump(_FieldDump):
    species: Species | FilteredSpecies
    direction: Direction | None = None
    field: str

    _average: ClassVar[bool] = False

    @model_validator(mode="after")
    def _validate_direction(self):
        is_directional = self.field in _DIRECTIONAL_FIELDS
        if is_directional and self.direction is None:
            raise ValueError(f"direction is required for directional field {self.field}")
        if not is_directional and self.direction is not None:
            raise ValueError(f"direction is only valid for directional fields, not {self.field}")
        return self

    @computed_field
    def filtername(self) -> None | str:
        return None if isinstance(self.species, Species) else self.species.functor.name

    @property
    def _native_name(self) -> str:
        name = _FIELD_NAMES[self.field]
        return f"{name}/{self.direction}" if self.direction is not None else name

    @computed_field
    def fieldname(self) -> str:
        species_name = self.species.name if isinstance(self.species, Species) else self.species.species.name
        native_name = f"Average_{self._native_name}" if self._average else self._native_name
        return f"{species_name}_{self.filtername or 'all'}_{native_name}"

    def get_required_attributes(self) -> list[Attribute]:
        """Stored species attributes the native C++ attribute reads.

        Registering these on the source species ensures the generated species
        definition carries what the native implementation needs, e.g.
        ``momentumPrev1`` for :class:`LarmorPower` or ``boundElectrons`` for
        :class:`BoundElectronDensity`. The mapping mirrors each C++
        ``SpeciesEligibleForSolver`` specialisation.
        """
        required = _BUILTIN_REQUIRED_ATTRIBUTES[self.field]
        if self._average:
            # C++ AverageAttribute<T> = CombinedDeriveAttribute<T, Density, ...>,
            # so the stored identifiers of Density (weighting, position) are
            # required in addition to those of the averaged attribute itself.
            required = tuple(dict.fromkeys((*required, *_BUILTIN_REQUIRED_ATTRIBUTES["Density"])))
        return [attribute_type() for attribute_type in required]

    def get_builtin_solver(self) -> BuiltinSolver:
        """Compile-time C++ operation and its ``FieldTmp`` slot requirement."""
        direction = f"<{_DIRECTION_INDEX[self.direction]}>" if self.direction is not None else ""
        base_type = f"deriveField::derivedAttributes::{self.field}{direction}"
        solver_type = f"deriveField::combinedAttributes::AverageAttribute<{base_type}>" if self._average else base_type
        if self.field in _COMBINED_FIELDS:
            solver_type = f"deriveField::combinedAttributes::{self.field}"
        # AverageAttribute and the explicit combined attributes are
        # CombinedDeriveAttribute and therefore need one extra FieldTmp slot.
        return BuiltinSolver(solver_type, needs_extra_slot=self._average or self.field in _COMBINED_FIELDS)


class NativeDerivedFieldDump(_BuiltinDerivedFieldDump):
    """Dump a field using a built-in PIConGPU particle-to-grid implementation."""

    field: NativeDerivedField = Field(
        description="Name of a built-in PIConGPU particle-to-grid field, "
        "e.g. 'Density' (scalar) or 'WeightedVelocity' (directional, needs a direction)."
    )


class AverageDerivedFieldDump(_BuiltinDerivedFieldDump):
    """Dump the cell-wise average of a built-in PIConGPU derived field.

    The average is the weighting-weighted mean
    ``sum(w * T) / sum(w)``, matching C++ ``AverageAttribute<T>``: the total
    deposited value is divided by the ``Density`` deposit. This is meaningful
    for per-particle quantities such as ``WeightedVelocity``, ``Momentum``,
    ``Energy``, ``EnergyDensity``, ``ChargeDensity`` or ``BoundElectronDensity``.
    Only ``Density`` and ``Counter`` are degenerate: their average is a
    constant independent of the particle state, so a warning is issued for
    them.
    """

    field: AverageableDerivedField = Field(
        description="Name of the built-in PIConGPU field to average per cell; "
        "use a per-particle quantity such as 'WeightedVelocity' or 'Momentum'."
    )
    _average: ClassVar[bool] = True

    # These two average to a constant (Density -> 1/(w_typ V), Counter ->
    # 1/w_typ) rather than to a particle-state-dependent mean.
    _CONSTANT_AVERAGE_FIELDS = frozenset({"Density", "Counter"})

    @model_validator(mode="after")
    def _warn_non_physical_average(self):
        if self.field in self._CONSTANT_AVERAGE_FIELDS:
            logging.warning(
                "AverageDerivedFieldDump of %s is degenerate: C++ AverageAttribute<%s> "
                "divides the %s deposit by the Density deposit, which is a constant "
                "independent of the particle state. Use AverageableDerivedField on a "
                "per-particle quantity (WeightedVelocity, Momentum, Energy, ...) for a "
                "meaningful average.",
                self.field,
                self.field,
                self.field,
            )
        return self


_BUILTIN_REQUIRED_ATTRIBUTES: dict[str, tuple[type[Attribute], ...]] = {
    "Counter": (Weighting,),
    # MacroCounter counts every macroparticle as 1 and has no required identifiers.
    "MacroCounter": (),
    "Density": (Weighting, Position),
    "Energy": (Weighting, Position, Momentum),
    "EnergyDensity": (Weighting, Position, Momentum),
    "LarmorPower": (Weighting, Position, Momentum, MomentumPrev1),
    "BoundElectronDensity": (Weighting, Position, BoundElectrons),
    "ChargeDensity": (Weighting, Position),
    "MidCurrentDensityComponent": (Weighting, Position, Momentum),
    # The directional momentum fields read no weighting identifier in C++.
    "Momentum": (Position, Momentum),
    "MomentumDensity": (Position, Momentum),
    "WeightedVelocity": (Position, Momentum),
    "RelativisticDensity": (Weighting, Position, Momentum),
    "ScreeningInvSquared": (Weighting, Position, Momentum),
}
"""Species attributes required by each built-in C++ derived attribute."""


class Counter(_BuiltinDerivedFieldDump):
    """Number of real particles per cell (weighting normalised by the typical weighting)."""

    field: Literal["Counter"] = Field(
        "Counter", description="Built-in PIConGPU derived-field name; fixed to 'Counter'."
    )


class MacroCounter(_BuiltinDerivedFieldDump):
    """Number of macroparticles per cell."""

    field: Literal["MacroCounter"] = Field(
        "MacroCounter", description="Built-in PIConGPU derived-field name; fixed to 'MacroCounter'."
    )


class Density(_BuiltinDerivedFieldDump):
    """Particle number density per cell volume."""

    field: Literal["Density"] = Field(
        "Density", description="Built-in PIConGPU derived-field name; fixed to 'Density'."
    )


class Energy(_BuiltinDerivedFieldDump):
    """Kinetic particle energy deposited per cell."""

    field: Literal["Energy"] = Field("Energy", description="Built-in PIConGPU derived-field name; fixed to 'Energy'.")


class EnergyDensity(_BuiltinDerivedFieldDump):
    """Kinetic particle energy per cell volume."""

    field: Literal["EnergyDensity"] = Field(
        "EnergyDensity", description="Built-in PIConGPU derived-field name; fixed to 'EnergyDensity'."
    )


class LarmorPower(_BuiltinDerivedFieldDump):
    """Larmor power from the momentum change since the previous time step.

    This requires the stored ``momentumPrev1`` species attribute, which is
    registered automatically.
    """

    field: Literal["LarmorPower"] = Field(
        "LarmorPower", description="Built-in PIConGPU derived-field name; fixed to 'LarmorPower'."
    )


class BoundElectronDensity(_BuiltinDerivedFieldDump):
    """Density of bound electrons.

    This requires the stored ``boundElectrons`` species attribute and is
    therefore only meaningful for an ionisation-capable ion species (e.g. with
    an ADK interaction); the attribute is registered automatically.
    """

    field: Literal["BoundElectronDensity"] = Field(
        "BoundElectronDensity", description="Built-in PIConGPU derived-field name; fixed to 'BoundElectronDensity'."
    )


PREDEFINED_DERIVED_FIELDS = (
    Counter,
    MacroCounter,
    Density,
    Energy,
    EnergyDensity,
    LarmorPower,
    BoundElectronDensity,
)
"""Concrete class-per-field diagnostics for PIConGPU's predefined derived fields."""
