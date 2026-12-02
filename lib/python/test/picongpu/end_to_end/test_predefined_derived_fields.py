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

Beyond the scalar classes, the same run also covers the other template
instantiations: a directional ``Momentum/x`` pair, an
``AverageDerivedFieldDump(WeightedVelocity, direction="y")`` pair, and one
combined attribute (``RelativisticDensity``) at setup level. The average pair
runs on the counter-shaped species with one macroparticle per cell, so the
weighting-weighted mean over a cell is exactly that particle's velocity and a
plain ``velocity`` functor is the exact reference (no hidden normalisation
constant). The combined attribute has no simple per-particle functor; its
presence and non-trivial values are checked, not cell-wise parity.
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
    AverageDerivedFieldDump,
    BoundElectronDensity,
    Counter,
    Density,
    DerivedFieldDump,
    Energy,
    EnergyDensity,
    LarmorPower,
    MacroCounter,
    NativeDerivedFieldDump,
    PREDEFINED_DERIVED_FIELDS,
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
# Counter/MacroCounter force shapes::Counter, and the average reference below
# is exact when each cell holds exactly one macroparticle.
COUNTER_LAYOUT = PseudoRandomLayout(n_macroparticles_per_cell=1)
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
    # Directional WeightedVelocity/Momentum deposit one vector component.
    "DirectionalMomentum": _reference_functor(
        "directionalMomentum",
        lambda particle: particle.get("momentum")[0],
    ),
    # With one macroparticle per cell and the counter shape, the weighted mean
    # of the y velocity is exactly that particle's y velocity.
    "AverageWeightedVelocity": _reference_functor(
        "averageWeightedVelocity",
        lambda particle: particle.get("velocity")[1],
    ),
}

# The scalar class-per-field diagnostics, derived from the public registry so
# a newly added class cannot silently drop out of the parity suite.
ELECTRON_FIELD_CLASSES = tuple(
    field_class for field_class in PREDEFINED_DERIVED_FIELDS if field_class is not BoundElectronDensity
)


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
    left_half = ParticleFilter(
        name="left_half",
        # A strict spatial subset; the directed velocity is uniform, so a
        # momentum-based filter would select either all or no particles.
        functor=lambda particle: particle.get("position", unit="cell", origin="total")[0] < 8.0,
    )
    filtered_electrons = FilteredSpecies(species=electrons, functor=left_half)
    pairs["FilteredDensity"] = (
        Density(species=filtered_electrons),
        DerivedFieldDump(species=filtered_electrons, functor=REFERENCE_FUNCTORS[Density]),
    )
    return pairs


def make_extra_pairs(electrons, counter_electrons):
    """Directional and average instantiations with a reference partner."""
    return {
        "DirectionalMomentum": (
            NativeDerivedFieldDump(species=electrons, field="Momentum", direction="x"),
            DerivedFieldDump(species=electrons, functor=REFERENCE_FUNCTORS["DirectionalMomentum"]),
        ),
        "AverageWeightedVelocity": (
            AverageDerivedFieldDump(species=counter_electrons, field="WeightedVelocity", direction="y"),
            DerivedFieldDump(species=counter_electrons, functor=REFERENCE_FUNCTORS["AverageWeightedVelocity"]),
        ),
    }


SPECIES = make_species()
PAIRS = make_pairs(*SPECIES)
EXTRA_PAIRS = make_extra_pairs(SPECIES[0], SPECIES[1])
# No simple per-particle functor exists for a combined attribute; this one is
# included at setup level to compile and exercise the combined solver path.
COMBINED_DIAGNOSTIC = NativeDerivedFieldDump(species=SPECIES[0], field="RelativisticDensity")

RUN_DIR = ""


def setup_sim():
    """Generate and run the single parity simulation.

    All outputs are written at step 0 and derive from the same particle state,
    so one simulation is sufficient for every pair.
    """
    electrons, counter_electrons, carbon = SPECIES
    diagnostics = [diagnostic for pair in (*PAIRS.values(), *EXTRA_PAIRS.values()) for diagnostic in pair]
    diagnostics.append(COMBINED_DIAGNOSTIC)
    sim = Simulation(
        max_steps=0,
        solver=ElectromagneticSolver(method="Yee", cfl=1.0, grid=_grid()),
        species=[electrons, counter_electrons, carbon],
        layouts=[LAYOUT, COUNTER_LAYOUT, LAYOUT],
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
    The non-empty/non-zero assertions keep the comparison from passing when
    both meshes are entirely zero or missing.
    """
    actual = np.asarray(actual, dtype=float)
    expected = np.asarray(expected, dtype=float)
    assert actual.shape == expected.shape, f"field shapes differ: {actual.shape} != {expected.shape}"

    np.testing.assert_array_equal(np.isnan(actual), np.isnan(expected), err_msg="NaN masks differ")
    np.testing.assert_array_equal(np.isinf(actual), np.isinf(expected), err_msg="inf masks differ")
    infinite = np.isinf(expected)
    np.testing.assert_array_equal(
        np.sign(actual[infinite]),
        np.sign(expected[infinite]),
        err_msg="infinite signs differ",
    )

    finite = np.isfinite(actual) & np.isfinite(expected)
    assert np.any(finite), "no finite cell to compare"
    scale = float(np.max(np.abs(expected[finite])))
    assert scale > 0.0, "expected field is entirely zero, so the comparison is vacuous"
    assert np.any(finite & (expected != 0.0)), "expected field has no nonzero finite cell"
    atol = 1.0e-8 * max(scale, np.finfo(float).tiny)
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

    def _load(self, diagnostic):
        return load_diagnostic_result(diagnostic, self.result_path)

    def _assert_pair_equal(self, key):
        pairs = PAIRS | EXTRA_PAIRS
        class_based, reference = pairs[key]
        _assert_fields_equal(self._load(class_based), self._load(reference))

    def test_all_pairs_present(self):
        """The scalar pair set is the public class registry plus the filtered case."""
        self.assertEqual(set(PAIRS), set(PREDEFINED_DERIVED_FIELDS) | {"FilteredDensity"})
        for class_based, reference in (*PAIRS.values(), *EXTRA_PAIRS.values()):
            self.assertNotIsInstance(class_based, DerivedFieldDump)
            self.assertIsInstance(reference, DerivedFieldDump)

        class_based = [entry for entry in self.sim.diagnostics if not isinstance(entry, DerivedFieldDump)]
        self.assertEqual(len(class_based), len(PAIRS) + len(EXTRA_PAIRS) + 1)
        self.assertEqual(len(self.sim.diagnostics), 2 * (len(PAIRS) + len(EXTRA_PAIRS)) + 1)
        self.assertIn(COMBINED_DIAGNOSTIC, self.sim.diagnostics)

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

    def test_directional_momentum(self):
        self._assert_pair_equal("DirectionalMomentum")

    def test_average_weighted_velocity(self):
        self._assert_pair_equal("AverageWeightedVelocity")

    def test_combined_relativistic_density_present(self):
        """The combined attribute compiles and deposits a non-trivial field."""
        field = self._load(COMBINED_DIAGNOSTIC)
        finite = np.isfinite(field)
        self.assertTrue(np.any(finite))
        self.assertTrue(np.any(finite & (field != 0.0)))

    def test_counter_counts_every_macroparticle(self):
        """Absolute anchor: Counter sums to the number of macroparticles."""
        counter = self._load(PAIRS[Counter][0])
        # PIConGPU may grow the global grid to fit whole supercells, so derive
        # the cell count from the produced mesh instead of the requested grid.
        expected = float(np.prod(counter.shape) * COUNTER_LAYOUT.n_macroparticles_per_cell)
        np.testing.assert_allclose(float(np.sum(counter)), expected, rtol=1.0e-10)

    def test_counter_and_macro_counter_agree(self):
        """Both counters see the same macroparticles, so their sums must match."""
        counter = self._load(PAIRS[Counter][0])
        macro_counter = self._load(PAIRS[MacroCounter][0])
        np.testing.assert_allclose(float(np.sum(counter)), float(np.sum(macro_counter)), rtol=1.0e-10)

    def test_density_is_nonnegative_and_covers_the_domain(self):
        """Absolute anchor: the deposited density is physical and non-trivial."""
        density = self._load(PAIRS[Density][0])
        finite = np.isfinite(density)
        self.assertTrue(np.all(finite))
        self.assertTrue(np.all(density >= 0.0))
        self.assertGreater(float(np.sum(density)), 0.0)
        # The deposit must cover a substantial part of the domain.
        self.assertGreater(int(np.count_nonzero(density)), density.size // 2)

    def test_filtered_density_is_a_strict_subset(self):
        """Absolute anchor: the momentum filter cannot deposit more than the full species."""
        unfiltered = self._load(PAIRS[Density][0])
        filtered = self._load(PAIRS["FilteredDensity"][0])
        self.assertLess(float(np.sum(filtered)), float(np.sum(unfiltered)))
        self.assertGreater(float(np.sum(filtered)), 0.0)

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
