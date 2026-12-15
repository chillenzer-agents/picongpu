"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
Authors: chillenzer-agents
License: GPLv3+

Construction, requirement-registration, serialization and rendering coverage
for the class-based predefined particle-to-grid derived fields.
"""

import re
import tomllib
from typing import get_args

import pytest
from pydantic import ValidationError

from picongpu import core, picmi, templates
from picongpu.picmi import diagnostics as diag
from picongpu.picmi.diagnostics.field_dump import (
    _BUILTIN_REQUIRED_ATTRIBUTES,
    _DIRECTIONAL_FIELDS,
    _FIELD_NAMES,
    AverageableDerivedField,
)
from picongpu.picmi.particle_functor import FilteredSpecies, ParticleFilter
from picongpu.pypicongpu.output.openpmd_plugin import BuiltinFieldSolver, FieldDump, OpenPMDPlugin
from picongpu.pypicongpu.rendering import Renderer
from picongpu.pypicongpu.species.attribute.attribute import Attribute
from picongpu.pypicongpu.species.attribute.boundelectrons import BoundElectrons
from picongpu.pypicongpu.species.attribute.momentum import Momentum
from picongpu.pypicongpu.species.attribute.momentum_prev_1 import MomentumPrev1
from picongpu.pypicongpu.species.attribute.position import Position
from picongpu.pypicongpu.species.attribute.registry import ATTRIBUTE_REGISTRY
from picongpu.pypicongpu.species.attribute.weighting import Weighting

# Exact requirements of the public class-per-field diagnostics. Derived
# independently from the C++ RequiredIdentifiers below, so a change in either
# place fails the mapping test.
EXPECTED_REQUIRED_ATTRIBUTES = {
    diag.Counter: {Weighting},
    diag.MacroCounter: set(),
    diag.Density: {Position, Weighting},
    diag.Energy: {Momentum, Position, Weighting},
    diag.EnergyDensity: {Momentum, Position, Weighting},
    diag.LarmorPower: {Momentum, MomentumPrev1, Position, Weighting},
    diag.BoundElectronDensity: {BoundElectrons, Position, Weighting},
}

_DERIVED_ATTRIBUTES = core.path("include") / "picongpu" / "particles" / "particleToGrid" / "derivedAttributes"
_COMBINED_ATTRIBUTES = core.path("include") / "picongpu" / "particles" / "particleToGrid" / "combinedAttributes"

_REQUIRED_IDENTIFIERS = re.compile(r"using\s+RequiredIdentifiers\s*=\s*MakeSeq_t<([^;]*)>;")


def _normalize_cpp_identifier(identifier: str) -> str:
    identifier = identifier.strip()
    # ``position<>`` is the alias spelling used in RequiredIdentifiers; the
    # registry stores the underlying identifier.
    return Position().stored_identifier if identifier == "position<>" else identifier


def _cpp_direct_requirements(field: str) -> frozenset[str]:
    match = _REQUIRED_IDENTIFIERS.search((_DERIVED_ATTRIBUTES / f"{field}.def").read_text())
    if match is None:  # e.g. MacroCounter reads no stored identifier
        return frozenset()
    return frozenset(
        _normalize_cpp_identifier(identifier) for identifier in match.group(1).split(",") if identifier.strip()
    )


def _cpp_combined_requirements(field: str) -> frozenset[str]:
    # CombinedDeriveAttribute<Base, Modifier, ...> requires the union of both
    # components' identifiers; read the two component names from the C++ source.
    match = re.search(
        rf"using\s+{field}\s*=\s*CombinedDeriveAttribute<\s*"
        r"particleToGrid::derivedAttributes::(\w+),\s*"
        r"particleToGrid::derivedAttributes::(\w+),",
        (_COMBINED_ATTRIBUTES / f"{field}.def").read_text().replace("\n", " "),
    )
    assert match, field
    base, modifier = match.groups()
    return _cpp_direct_requirements(base) | _cpp_direct_requirements(modifier)


def _cpp_requirements(field: str) -> frozenset[str]:
    if (_DERIVED_ATTRIBUTES / f"{field}.def").is_file():
        return _cpp_direct_requirements(field)
    return _cpp_combined_requirements(field)


_GET_NAME_LITERAL = re.compile(r'return "([^"]+)";')
_GET_NAME_DIRECTIONAL = re.compile(r'return "([^"/]+)/" \+ componentNames')


def _cpp_native_name(field: str) -> str:
    """Read the exact ``getName()`` suffix from the C++ implementation."""
    for directory in (_DERIVED_ATTRIBUTES, _COMBINED_ATTRIBUTES):
        for suffix in (".def", ".hpp"):
            path = directory / f"{field}{suffix}"
            if not path.is_file():
                continue
            source = path.read_text()
            if match := _GET_NAME_DIRECTIONAL.search(source):
                return match.group(1)
            if match := _GET_NAME_LITERAL.search(source):
                return match.group(1)
    raise AssertionError(f"no getName() literal found for {field}")


ELECTRON_FIELD_CLASSES = tuple(
    field_class for field_class in diag.PREDEFINED_DERIVED_FIELDS if field_class is not diag.BoundElectronDensity
)


@pytest.fixture
def electrons():
    return picmi.Species(
        name="electrons",
        particle_type="electron",
        initial_distribution=picmi.UniformDistribution(density=1e23),
    )


@pytest.fixture
def carbon():
    return picmi.Species(
        name="carbon",
        particle_type="C",
        charge_state=2,
        initial_distribution=picmi.UniformDistribution(density=1e23),
    )


def _grid():
    return picmi.Cartesian3DGrid(
        number_of_cells=[8, 8, 8],
        lower_bound=[0, 0, 0],
        upper_bound=[1e-6, 1e-6, 1e-6],
        lower_boundary_conditions=["periodic", "periodic", "periodic"],
        upper_boundary_conditions=["periodic", "periodic", "periodic"],
    )


def _simulation(diagnostics, species, interactions=()):
    return picmi.Simulation(
        max_steps=4,
        solver=picmi.ElectromagneticSolver(method="Yee", cfl=0.5, grid=_grid()),
        species=species,
        layouts=[picmi.PseudoRandomLayout(n_macroparticles_per_cell=1)] * len(species),
        interactions=list(interactions),
        diagnostics=diagnostics,
    )


def _adk(electrons, ion):
    return picmi.ADK(
        ion_species=ion,
        ionization_electron_species=electrons,
        ADK_variant=picmi.ADKVariant.LinearPolarization,
        ionization_current=None,
    )


class TestConstruction:
    @pytest.mark.parametrize("field_class", diag.PREDEFINED_DERIVED_FIELDS)
    def test_field_metadata(self, electrons, field_class):
        diagnostic = field_class(species=electrons)

        assert diagnostic.field == field_class.__name__
        assert diagnostic.direction is None
        assert diagnostic.filtername is None
        assert diagnostic.fieldname == f"electrons_all_{_FIELD_NAMES[field_class.__name__]}"
        solver = diagnostic.get_builtin_solver()
        assert solver.type == f"deriveField::derivedAttributes::{field_class.__name__}"
        assert not solver.needs_extra_slot
        assert diagnostic.period.specs == diag.TS[:].specs
        assert diagnostic.options == diag.OpenPMDConfig(file="simData")

    @pytest.mark.parametrize("field_class", diag.PREDEFINED_DERIVED_FIELDS)
    def test_exports_and_diagnostic_union(self, field_class):
        assert getattr(diag, field_class.__name__) is field_class
        assert field_class in diag.AnyDiagnostic.__args__
        assert field_class in diag.PREDEFINED_DERIVED_FIELDS

    def test_custom_period_and_options(self, electrons):
        diagnostic = diag.LarmorPower(
            species=electrons,
            period=diag.TS[::5],
            options=diag.OpenPMDConfig(file="custom", ext="h5"),
        )

        assert diagnostic.period.specs == diag.TS[::5].specs
        assert diagnostic.options.file == "custom"
        assert diagnostic.options.ext == "h5"

    def test_filtered_species_metadata(self, electrons):
        filtered = FilteredSpecies(
            species=electrons,
            functor=ParticleFilter(name="moving_forward", functor=lambda p: p.get("momentum")[0] > 0),
        )

        diagnostic = diag.Density(species=filtered)

        assert diagnostic.filtername == "moving_forward"
        assert diagnostic.fieldname == "electrons_moving_forward_density"

    def test_direction_is_rejected(self, electrons):
        with pytest.raises(ValidationError, match="direction is only valid"):
            diag.Density(species=electrons, direction="x")

    def test_field_cannot_be_overridden(self, electrons):
        with pytest.raises(ValidationError):
            diag.Density(species=electrons, field="Energy")

    def test_invalid_species_is_rejected(self):
        with pytest.raises(ValidationError):
            diag.Counter(species="electrons")


class TestRequirements:
    @pytest.mark.parametrize("field_class", diag.PREDEFINED_DERIVED_FIELDS)
    def test_required_attributes_match_native_cpp_requirements(self, electrons, field_class):
        diagnostic = field_class(species=electrons)

        assert {type(attribute) for attribute in diagnostic.get_required_attributes()} == EXPECTED_REQUIRED_ATTRIBUTES[
            field_class
        ]

    def test_builtin_requirement_mapping_matches_cpp_required_identifiers(self):
        # The mapping must cover exactly the fields the generic dump accepts.
        assert set(_BUILTIN_REQUIRED_ATTRIBUTES) == set(_FIELD_NAMES)
        for field, attribute_types in _BUILTIN_REQUIRED_ATTRIBUTES.items():
            actual = {attribute_type().stored_identifier for attribute_type in attribute_types}
            assert actual == _cpp_requirements(field), field

    def test_field_names_match_cpp_get_name(self):
        # Pin the Python field-name table to the C++ implementations instead of
        # duplicating string literals in two places.
        assert set(_FIELD_NAMES) == set(_BUILTIN_REQUIRED_ATTRIBUTES)
        for field, native_name in _FIELD_NAMES.items():
            assert _cpp_native_name(field) == native_name, field

    def test_directional_names_append_cpp_component(self, electrons):
        for field in _DIRECTIONAL_FIELDS:
            base_name = _cpp_native_name(field)
            for direction in ("x", "y", "z"):
                diagnostic = diag.NativeDerivedFieldDump(species=electrons, field=field, direction=direction)
                assert diagnostic.fieldname == f"electrons_all_{base_name}/{direction}"

    def test_average_prefix_matches_cpp_average_get_name(self, electrons):
        # C++ AverageAttributeDescription::getName() returns "Average_" + T::getName().
        average_source = (_COMBINED_ATTRIBUTES / "AverageAttribute.hpp").read_text()
        assert 'return "Average_" + T_DerivedAttribute().getName();' in average_source

        diagnostic = diag.AverageDerivedFieldDump(species=electrons, field="WeightedVelocity", direction="x")
        assert diagnostic.fieldname == f"electrons_all_Average_{_cpp_native_name('WeightedVelocity')}/x"

    def test_average_requirement_mapping_matches_cpp_combined_requirements(self, electrons):
        # C++ AverageAttribute<T> = CombinedDeriveAttribute<T, Density, ...>, so
        # its RequiredIdentifiers are the union of T's and Density's.
        density_requirements = _cpp_requirements("Density")
        for field in get_args(AverageableDerivedField):
            direction = "x" if field in _DIRECTIONAL_FIELDS else None
            diagnostic = diag.AverageDerivedFieldDump(species=electrons, field=field, direction=direction)
            actual = {attribute.stored_identifier for attribute in diagnostic.get_required_attributes()}
            assert actual == _cpp_requirements(field) | density_requirements, field

    def test_builtin_required_attributes_are_registered_types(self):
        registered_types = set(ATTRIBUTE_REGISTRY.values())
        registered_identifiers = {attribute_type().stored_identifier for attribute_type in registered_types}
        for attribute_types in _BUILTIN_REQUIRED_ATTRIBUTES.values():
            for attribute_type in attribute_types:
                assert isinstance(attribute_type(), Attribute)
                assert attribute_type in registered_types, attribute_type
                assert attribute_type().stored_identifier in registered_identifiers, attribute_type

    def test_larmor_power_registers_momentum_prev_1(self, electrons):
        pypicongpu_sim = _simulation([diag.LarmorPower(species=electrons)], [electrons]).get_as_pypicongpu()

        species = next(entry for entry in pypicongpu_sim.species if entry.name == "electrons")
        assert MomentumPrev1() in species.attributes

    def test_generic_native_dump_registers_momentum_prev_1(self, electrons):
        # The requirement registration must also cover the generic escape hatch,
        # which previously had no Python functor to collect requirements from.
        pypicongpu_sim = _simulation(
            [diag.NativeDerivedFieldDump(species=electrons, field="LarmorPower")],
            [electrons],
        ).get_as_pypicongpu()

        species = next(entry for entry in pypicongpu_sim.species if entry.name == "electrons")
        assert MomentumPrev1() in species.attributes

    def test_bound_electron_density_registers_bound_electrons(self):
        # No ADK here: the attribute must come from the diagnostic itself, not
        # from the ionisation model that usually supplies it. Inspect the
        # accumulated species requirements directly, because converting a
        # species with boundElectrons requires an ionisation model.
        ion = picmi.Species(
            name="ions",
            particle_type="C",
            initial_distribution=picmi.UniformDistribution(density=1e23),
        )
        sim = _simulation([diag.BoundElectronDensity(species=ion)], [ion])
        sim._register_functor_requirements()

        attributes = {type(attribute) for attribute in ion._evaluate_species_requirements()["attributes"]}
        assert BoundElectrons in attributes

    def test_builtin_get_required_attributes_are_typed(self, electrons):
        requirements = diag.LarmorPower(species=electrons).get_required_attributes()

        assert requirements
        assert all(isinstance(requirement, Attribute) for requirement in requirements)
        assert any(isinstance(requirement, MomentumPrev1) for requirement in requirements)

    @pytest.mark.parametrize(
        "make_diagnostic",
        [
            lambda filtered: diag.MacroCounter(species=filtered),
            # The generic escape hatch has no functor either and must not drop
            # the filter's requirements just because its own list is empty.
            lambda filtered: diag.NativeDerivedFieldDump(species=filtered, field="MacroCounter"),
        ],
    )
    def test_empty_requirement_dump_still_registers_filter_requirements(self, make_diagnostic):
        # MacroCounter needs no stored identifier itself, so its
        # get_required_attributes() is empty. The filter's requirement must be
        # registered nevertheless, otherwise the generated particle filter is
        # ineligible/does not compile.
        ion = picmi.Species(
            name="ions",
            particle_type="C",
            initial_distribution=picmi.UniformDistribution(density=1e23),
        )
        filtered = FilteredSpecies(
            species=ion,
            functor=ParticleFilter(name="charged", functor=lambda p: p.get("charge state") > 0),
        )
        sim = _simulation([make_diagnostic(filtered)], [ion])
        sim._register_functor_requirements()

        attributes = {type(attribute) for attribute in ion._evaluate_species_requirements()["attributes"]}
        assert BoundElectrons in attributes


def _converted_simulation(electrons, carbon):
    filtered = FilteredSpecies(
        species=electrons,
        functor=ParticleFilter(name="moving_forward", functor=lambda p: p.get("momentum")[0] > 0),
    )
    diagnostics = [field_class(species=electrons) for field_class in ELECTRON_FIELD_CLASSES]
    diagnostics += [
        diag.BoundElectronDensity(species=carbon),
        diag.Density(species=filtered),
    ]
    sim = _simulation(diagnostics, [electrons, carbon], [_adk(electrons, carbon)])
    return sim, sim.get_as_pypicongpu()


class TestSerialization:
    def test_class_dumps_use_builtin_solvers_without_functors(self, electrons, carbon):
        _, pypicongpu_sim = _converted_simulation(electrons, carbon)
        plugin = next(entry for entry in pypicongpu_sim.output if isinstance(entry, OpenPMDPlugin))
        field_dumps = {source[1].name: source[1] for source in plugin.sources if isinstance(source[1], FieldDump)}

        for field_class in ELECTRON_FIELD_CLASSES:
            dump = field_dumps[f"electrons_all_{_FIELD_NAMES[field_class.__name__]}"]
            assert dump.functor is None
            assert dump.builtin_solver is not None
            assert isinstance(dump.builtin_solver, BuiltinFieldSolver)
            assert dump.builtin_solver.type == f"deriveField::derivedAttributes::{field_class.__name__}"
            assert dump.get_solver().attribute_type == dump.builtin_solver.type
            assert dump.species == "species_electrons"
        bound = field_dumps["carbon_all_boundElectronDensity"]
        assert bound.functor is None
        assert bound.builtin_solver.type == "deriveField::derivedAttributes::BoundElectronDensity"

        assert pypicongpu_sim.derived_field_functors == []

    def test_openpmd_toml_lists_native_field_names(self, electrons, carbon, tmp_path):
        _, pypicongpu_sim = _converted_simulation(electrons, carbon)
        plugin = next(entry for entry in pypicongpu_sim.output if isinstance(entry, OpenPMDPlugin))
        (tmp_path / "etc").mkdir()
        plugin.setup_dir = tmp_path
        plugin._generate_config_file()

        config_file = next((tmp_path / "etc").glob("openPMD_config_*.toml"))
        content = tomllib.loads(config_file.read_text())
        period_names = next(iter(content["sink"]["dummy_application_name"]["period"].values()))

        for field_class in diag.PREDEFINED_DERIVED_FIELDS:
            species = "carbon" if field_class is diag.BoundElectronDensity else "electrons"
            assert f"{species}_all_{_FIELD_NAMES[field_class.__name__]}" in period_names
        assert "electrons_moving_forward_density" in period_names

    def test_file_output_renders_native_attributes_without_functor_body(self, electrons, carbon, tmp_path):
        _, pypicongpu_sim = _converted_simulation(electrons, carbon)
        plugin = next(entry for entry in pypicongpu_sim.output if isinstance(entry, OpenPMDPlugin))
        (tmp_path / "etc").mkdir()
        plugin.setup_dir = tmp_path

        context = Renderer.get_context_preprocessed(pypicongpu_sim.get_rendering_context())
        template = (templates.path() / "include/picongpu/param/fileOutput.param.mustache").read_text()
        rendered = Renderer.get_rendered_template(context, template)

        for field_class in diag.PREDEFINED_DERIVED_FIELDS:
            assert f"deriveField::derivedAttributes::{field_class.__name__}" in rendered
        assert "FieldTmpSolverConfig<" in rendered
        assert "deriveField::CreateFieldTmpOperation_t<" in rendered
        assert "pmacc::mp_transform<ValidateFieldTmpSolver_t, FieldTmpSolverConfigs>" in rendered
        assert "species_electrons" in rendered
        assert "species_carbon" in rendered
        assert "picongpu::particles::filter::moving_forward" in rendered
        # No Python functor body is generated for the class-based dumps.
        assert "struct Native_" not in rendered
        assert "IsWeighted<Native_" not in rendered
        assert "functor_expression" not in rendered

    def test_setup_writes_native_config_requirements_and_toml_names(self, electrons, carbon, tmp_path):
        filtered = FilteredSpecies(
            species=electrons,
            functor=ParticleFilter(name="moving_forward", functor=lambda p: p.get("momentum")[0] > 0),
        )
        diagnostics = [field_class(species=electrons) for field_class in ELECTRON_FIELD_CLASSES]
        diagnostics += [
            diag.BoundElectronDensity(species=carbon),
            diag.Density(species=filtered),
        ]
        sim = _simulation(diagnostics, [electrons, carbon], [_adk(electrons, carbon)])

        setup_dir = tmp_path / "setup"
        sim.write_input_file(setup_dir)

        file_output = (setup_dir / "include" / "picongpu" / "param" / "fileOutput.param").read_text()
        species_definition = (setup_dir / "include" / "picongpu" / "param" / "speciesDefinition.param").read_text()
        configs = list((setup_dir / "etc").glob("openPMD_config_*.toml"))

        assert len(configs) == 1
        config = tomllib.loads(configs[0].read_text())

        # Native C++ attributes via the existing FieldTmpSolverConfig template
        # path, with no generated Python functor body.
        for field_class in diag.PREDEFINED_DERIVED_FIELDS:
            assert f"deriveField::derivedAttributes::{field_class.__name__}" in file_output
        assert "FieldTmpSolverConfig<" in file_output
        assert "deriveField::CreateFieldTmpOperation_t<" in file_output
        assert "pmacc::mp_transform<ValidateFieldTmpSolver_t, FieldTmpSolverConfigs>" in file_output
        assert "DINLINE" not in file_output
        assert "IsWeighted<" not in file_output

        # Requirements of solver-backed dumps reach the species definition.
        assert "momentumPrev1" in species_definition
        assert "boundElectrons" in species_definition

        names = config["sink"]["dummy_application_name"]["period"]["0:-1:1"]
        for field_class in diag.PREDEFINED_DERIVED_FIELDS:
            species = carbon if field_class is diag.BoundElectronDensity else electrons
            assert field_class(species=species).fieldname in names
        assert "electrons_moving_forward_density" in names


def test_e2e_reference_functors_translate():
    """Every reference functor of the e2e parity suite must translate to C++.

    The e2e suite constructs these functors at import time but only exercises
    the translation in a compiled simulation. Translating them here turns an
    invalid accessor name (e.g. ``momentumPrev1`` instead of ``previous
    momentum``) into an immediate quick-test failure instead of nine e2e
    setup errors.
    """
    import sys
    from pathlib import Path

    test_root = Path(__file__).resolve().parents[3]
    if str(test_root) not in sys.path:
        sys.path.insert(0, str(test_root))
    from end_to_end.test_predefined_derived_fields import REFERENCE_FUNCTORS

    for field_class, functor in REFERENCE_FUNCTORS.items():
        translated = functor.get_as_pypicongpu(mode="DerivedField")
        assert translated.functor_expression, field_class
