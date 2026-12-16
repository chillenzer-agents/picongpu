"""
This file is part of PIConGPU.
Copyright 2025 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

from typing import Literal

from pydantic import computed_field

from picongpu.picmi.particle_functor.particle_filter import FilteredSpecies
from picongpu.picmi.species import Species
from picongpu.pypicongpu.output.openpmd_plugin import NATIVE_FIELDS
from ._openpmd_diagnostic import OpenPMDDiagnostic
from .timestepspec import TimeStepSpec
from picongpu.picmi.particle_functor import ParticleFunctor


class _FieldDump(OpenPMDDiagnostic):
    period: TimeStepSpec = TimeStepSpec[:]("steps")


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
