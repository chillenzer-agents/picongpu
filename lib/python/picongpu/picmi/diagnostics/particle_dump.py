"""
This file is part of PIConGPU.
Copyright 2025 PIConGPU contributors
Authors: Julian Lenz
License: GPLv3+
"""

from picongpu.picmi.particle_functor.particle_filter import FilteredSpecies
from picongpu.picmi.species import Species

from ._openpmd_diagnostic import OpenPMDDiagnostic
from .timestepspec import TimeStepSpec


class ParticleDump(OpenPMDDiagnostic):
    species: Species | FilteredSpecies
    period: TimeStepSpec = TimeStepSpec[:]("steps")
