"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: chillenzer-agents
License: GPLv3+

End-to-end parity tests for the class-based predefined derived fields.

For every public class in :mod:`picongpu.picmi.diagnostics`
(``Counter``, ``MacroCounter``, ``Density``, ``Energy``, ``EnergyDensity``,
``LarmorPower``, ``BoundElectronDensity``) the simulation contains the
class-based diagnostic *and* a :class:`DerivedFieldDump` whose Python functor
mirrors the exact raw expression of the native C++ attribute. Both write an
openPMD mesh from the same particle state, and the tests compare those meshes
cell by cell (NaN-aware).

The reference functors spell out the internal-unit factors
(``sim.unit.typicalNumParticlesPerMacroParticle()`` and the cell volume) so
that they match the raw values the C++ attribute stores. ``Counter`` and
``MacroCounter`` override the deposition shape to ``shapes::Counter`` on the
C++ side; the reference functor uses the species shape, so those two run on a
dedicated ``particle_shape="other:counter"`` species. All other fields run on
a species with the code default shape (TSC) to also cover the normal
species-shape deposition path.

``BoundElectronDensity`` requires the stored ``boundElectrons`` attribute.
That attribute is supplied by an ADK field-ionization setup. The Python
functor interface exposes the ion charge state (``Z - boundElectrons``), not
the raw stored attribute, so the reference for carbon (``Z == 6``, initial
``charge_state == 2``) uses ``6 - charge_state``.

The parity data is written at the initial step 0 output. There,
``momentumPrev1`` still holds its zero initial value from
``speciesAttributes.param`` because plugins are notified before the first
``runOneStep`` (``SimulationHelper.cpp``); the LarmorPower reference and the
native attribute both read that same stored zero. At later steps
``MomentumBackup`` refreshes ``momentumPrev1`` as the first stage of a step,
again before plugins run. The step-0 comparison is therefore valid.
"""

import logging
from pathlib import Path
from unittest import TestCase

import numpy as np
import openpmd_api as opmd
from sympy import Symbol

from picongpu.picmi import (
    ADK,
    ADKVariant,
    Cartesian3DGrid,
    ElectromagneticSolver,
    PseudoRandomLayout,
    Simulation,
    Species,
    UniformDistribution,
)
from picongpu.picmi.diagnostics import (
    BoundElectronDensity,
    Counter,
    Density,
    DerivedFieldDump,
    Energy,
    EnergyDensity,
    LarmorPower,
    MacroCounter,
)
from picongpu.picmi.particle_functor import FilteredSpecies, MacroParticle, ParticleFilter, ParticleFunctor

from .arbitrary_parameters import gather_results
from .compare_particles import load_diagnostic_result

logging.basicConfig(level=logging.INFO)

NUMBER_OF_CELLS = [16, 16, 16]
# Deliberately anisotropic cells so a volume mix-up cannot cancel out.
UPPER_BOUNDARY = [1.6e-5, 1.7e-5, 1.8e-5]
DENSITY = 1.0e25
LAYOUT = PseudoRandomLayout(n_macroparticles_per_cell=2)
PARTICLE_SHAPE = "other:counter"
ATOMIC_NUMBER = 6  # carbon

# Raw C++ quantities that are not exposed as Python particle attributes.
TYPICAL_WEIGHTING = Symbol("sim.unit.typicalNumParticlesPerMacroParticle()")
CELL_VOLUME = Symbol("sim.pic.getCellSize().productOfComponents()")
DT = Symbol("sim.pic.getDt()")
SPEED_OF_LIGHT = Symbol("sim.pic.getSpeedOfLight()")
EPSILON_0 = Symbol("sim.pic.getEps0()")
PI = Symbol("PI")


def _l2norm2(vector):
    return sum(component * component for component in vector)


def _cross(lhs, rhs):
    return (
        lhs[1] * rhs[2] - lhs[2] * rhs[1],
        lhs[2] * rhs[0] - lhs[0] * rhs[2],
        lhs[0] * rhs[1] - lhs[1] * rhs[0],
    )


def _larmor_power(particle: MacroParticle):
    """Mirror ``derivedAttributes/LarmorPower.hpp`` exactly."""
    momentum = particle.get("momentum")
    previous_momentum = particle.get("previous momentum")
    charge = particle.get("charge")
    mass = particle.get("mass")
    gamma = particle.get("gamma")

    momentum_dt = tuple((current - previous) / DT for current, previous in zip(momentum, previous_momentum))
    c2 = SPEED_OF_LIGHT * SPEED_OF_LIGHT
    gamma2 = gamma * gamma
    el_factor = charge * charge / (6.0 * PI * EPSILON_0 * c2 * SPEED_OF_LIGHT * mass * mass) * gamma2 * gamma2
    momentum_to_beta = 1.0 / (mass * SPEED_OF_LIGHT * gamma)
    return el_factor * (
        _l2norm2(momentum_dt) - momentum_to_beta * momentum_to_beta * _l2norm2(_cross(momentum, momentum_dt))
    )


def _reference_functor(name, expression):
    """Build a reference functor whose name cannot collide with the class field."""
    return ParticleFunctor(name=f"{name}_reference", functor=expression)


REFERENCE_FUNCTORS = {
    Counter: _reference_functor(
        "particleCounter",
        lambda particle: particle.get("weighting") / TYPICAL_WEIGHTING,
    ),
    MacroCounter: _reference_functor("macroParticleCounter", lambda _: 1.0),
    Density: _reference_functor(
        "density",
        lambda particle: particle.get("weighting") / (TYPICAL_WEIGHTING * CELL_VOLUME),
    ),
    Energy: _reference_functor("particleEnergy", lambda particle: particle.get("kinetic energy")),
    EnergyDensity: _reference_functor(
        "energyDensity",
        lambda particle: particle.get("kinetic energy") / CELL_VOLUME,
    ),
    LarmorPower: _reference_functor("larmorPower", _larmor_power),
    BoundElectronDensity: _reference_functor(
        "boundElectronDensity",
        lambda particle: particle.get("weighting")
        * (ATOMIC_NUMBER - particle.get("charge state"))
        / (TYPICAL_WEIGHTING * CELL_VOLUME),
    ),
}

ELECTRON_FIELD_CLASSES = (Counter, MacroCounter, Density, Energy, EnergyDensity, LarmorPower)


def _grid():
    return Cartesian3DGrid(
        number_of_cells=NUMBER_OF_CELLS,
        lower_bound=[0.0, 0.0, 0.0],
        upper_bound=UPPER_BOUNDARY,
        lower_boundary_conditions=["open", "open", "open"],
        upper_boundary_conditions=["open", "open", "open"],
    )


def _species(name, particle_type, particle_shape=None, **kwargs):
    return Species(
        name=name,
        particle_type=particle_type,
        particle_shape=particle_shape,
        initial_distribution=UniformDistribution(
            density=DENSITY,
            directed_velocity=[1.0e7, 2.0e7, 3.0e7],
        ),
        **kwargs,
    )


def make_species():
    electrons = _species("electrons", "electron")
    # Counter/MacroCounter force shapes::Counter in C++; keep them on a
    # counter-shaped species so the species-shape reference matches.
    counter_electrons = _species("counter_electrons", "electron", particle_shape=PARTICLE_SHAPE)
    carbon = _species("carbon", "C", charge_state=2)
    return electrons, counter_electrons, carbon


def make_pairs(electrons, counter_electrons, carbon):
    """All (class-based, custom-functor) parity pairs of this suite."""
    pairs = {}
    for field_class in ELECTRON_FIELD_CLASSES:
        species = counter_electrons if field_class in (Counter, MacroCounter) else electrons
        pairs[field_class] = (
            field_class(species=species),
            DerivedFieldDump(species=species, functor=REFERENCE_FUNCTORS[field_class]),
        )
    pairs[BoundElectronDensity] = (
        BoundElectronDensity(species=carbon),
        DerivedFieldDump(species=carbon, functor=REFERENCE_FUNCTORS[BoundElectronDensity]),
    )
    moving_forward = ParticleFilter(
        name="moving_forward",
        functor=lambda particle: particle.get("momentum")[0] > 0,
    )
    filtered_electrons = FilteredSpecies(species=electrons, functor=moving_forward)
    pairs["FilteredDensity"] = (
        Density(species=filtered_electrons),
        DerivedFieldDump(species=filtered_electrons, functor=REFERENCE_FUNCTORS[Density]),
    )
    return pairs


SPECIES = make_species()
PAIRS = make_pairs(*SPECIES)

RUN_DIR = ""


def setup_sim():
    """Generate and run the single parity simulation.

    All outputs are written at step 0 and derive from the same particle state,
    so one simulation is sufficient for every pair.
    """
    electrons, counter_electrons, carbon = SPECIES
    diagnostics = [diagnostic for pair in PAIRS.values() for diagnostic in pair]
    sim = Simulation(
        max_steps=0,
        solver=ElectromagneticSolver(method="Yee", cfl=1.0, grid=_grid()),
        species=[electrons, counter_electrons, carbon],
        layouts=[LAYOUT, LAYOUT, LAYOUT],
        interactions=[
            ADK(
                ion_species=carbon,
                ionization_electron_species=electrons,
                ADK_variant=ADKVariant.LinearPolarization,
                ionization_current=None,
            )
        ],
        diagnostics=diagnostics,
    )
    if RUN_DIR:
        sim.picongpu_get_runner().run_dir = RUN_DIR
    else:
        sim.step(0)
    return sim


SIM = None


def _assert_fields_equal(actual, expected, rtol=1.0e-4):
    """Compare two raw openPMD meshes, treating coincident NaN/inf as equal.

    The absolute tolerance scales with the field magnitude. A fixed absolute
    tolerance would make the check vacuous for fields whose internal-unit
    values are small (LarmorPower is O(1e-12) here, far below a fixed 1e-10).
    """
    actual = np.asarray(actual, dtype=float)
    expected = np.asarray(expected, dtype=float)
    assert actual.shape == expected.shape, f"field shapes differ: {actual.shape} != {expected.shape}"

    np.testing.assert_array_equal(np.isnan(actual), np.isnan(expected), err_msg="NaN masks differ")
    np.testing.assert_array_equal(np.isinf(actual), np.isinf(expected), err_msg="inf masks differ")
    finite = np.isfinite(actual) & np.isfinite(expected)
    scale = np.max(np.abs(expected[finite])) if np.any(finite) else 0.0
    atol = 1.0e-8 * max(float(scale), np.finfo(float).tiny)
    np.testing.assert_allclose(actual[finite], expected[finite], rtol=rtol, atol=atol)


class TestPredefinedDerivedFields(TestCase):
    _result_path = None

    def setUp(self):
        global SIM
        if SIM is None:
            SIM = setup_sim()
            self.sim = SIM
            gather_results(self.result_path)
        self.sim = SIM

    @property
    def result_path(self):
        if self._result_path is None:
            self._result_path = Path(self.sim.picongpu_get_runner().run_dir)
        return self._result_path

    def _assert_pair_equal(self, key):
        class_based, reference = PAIRS[key]
        _assert_fields_equal(
            load_diagnostic_result(class_based, self.result_path),
            load_diagnostic_result(reference, self.result_path),
        )

    def test_all_pairs_present(self):
        """Every predefined class plus the filtered case has a reference partner."""
        class_based = [entry for entry in self.sim.diagnostics if not isinstance(entry, DerivedFieldDump)]
        self.assertEqual(len(class_based), len(ELECTRON_FIELD_CLASSES) + 2)
        self.assertEqual(len(self.sim.diagnostics), 2 * len(class_based))

    def test_counter(self):
        self._assert_pair_equal(Counter)

    def test_macro_counter(self):
        self._assert_pair_equal(MacroCounter)

    def test_density(self):
        self._assert_pair_equal(Density)

    def test_energy(self):
        self._assert_pair_equal(Energy)

    def test_energy_density(self):
        self._assert_pair_equal(EnergyDensity)

    def test_larmor_power(self):
        self._assert_pair_equal(LarmorPower)

    def test_bound_electron_density(self):
        self._assert_pair_equal(BoundElectronDensity)

    def test_filtered_density(self):
        self._assert_pair_equal("FilteredDensity")

    def test_openpmd_units_match_native_definition(self):
        """Native derived-field units survive into the openPMD mesh metadata."""
        series = opmd.Series(
            str(self.result_path / "simOutput" / "openPMD" / "simData_000000.bp5"),
            opmd.Access.read_only,
        )
        try:
            meshes = series.iterations[0].meshes
            density = meshes["electrons_all_density"]
            # C++ Density::getUnitDimension(): L^-3.
            self.assertEqual(list(density.unit_dimension), [-3.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
            self.assertGreater(density.unit_SI, 0.0)

            energy = meshes["electrons_all_particleEnergy"]
            # C++ Energy::getUnitDimension(): J = L^2 M T^-2.
            self.assertEqual(list(energy.unit_dimension), [2.0, 1.0, -2.0, 0.0, 0.0, 0.0, 0.0])
            self.assertGreater(energy.unit_SI, 0.0)
        finally:
            series.flush()
            series.close()
