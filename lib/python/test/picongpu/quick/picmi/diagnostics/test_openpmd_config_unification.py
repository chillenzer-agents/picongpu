"""
This file is part of PIConGPU.
Copyright 2026 PIConGPU contributors
License: GPLv3+
"""

import importlib.util
import json
import re
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from picongpu import templates
from picongpu.picmi.diagnostics.backend_config import OpenPMDBackendConfig, RangeSpec
from picongpu.picmi.diagnostics.binning import Binning, BinningAxis, BinSpec
from picongpu.picmi.diagnostics.checkpoint import Checkpoint
from picongpu.picmi.diagnostics.field_dump import NativeFieldDump
from picongpu.picmi.diagnostics.radiation import Radiation, RadiationObserverConfiguration
from picongpu.picmi.diagnostics.timestepspec import TimeStepSpec
from picongpu.picmi.particle_functor import ParticleFunctor
from picongpu.picmi.simulation import Simulation
from picongpu.picmi.species import Species
from picongpu.pypicongpu.output.binning import Binning as PyBinning
from picongpu.pypicongpu.output.openpmd_plugin import FieldDump, OpenPMDConfig, OpenPMDPlugin
from picongpu.pypicongpu.output.radiation import RadiationPlugin
from picongpu.pypicongpu.output.timestepspec import Spec, TimeStepSpec as PyTimeStepSpec
from picongpu.pypicongpu.rendering.renderer import Renderer as RealRenderer
from picongpu.pypicongpu.runner import _check_output_collisions


# The wildcard resolver is import-light; load it directly from the end-to-end
# helper module so the quick suite can exercise it without the e2e package
# context (which has no ``__init__`` at the ``test`` level).
_RESOLVER_PATH = Path(__file__).resolve().parents[3] / "end_to_end" / "wildcard_resolution.py"
_RESOLVER_SPEC = importlib.util.spec_from_file_location("wildcard_resolution", _RESOLVER_PATH)
_RESOLVER = importlib.util.module_from_spec(_RESOLVER_SPEC)
_RESOLVER_SPEC.loader.exec_module(_RESOLVER)
resolve_wildcard_path = _RESOLVER.resolve_wildcard_path


# --------------------------------------------------------------------------- #
# Model defaults / validation
# --------------------------------------------------------------------------- #
def test_model_defaults():
    config = OpenPMDConfig()
    assert config.file is None
    assert config.ext is None
    assert config.infix == "_%06T"
    assert config.backend_config is None
    assert config.data_preparation_strategy is None
    assert config.particle_io_chunk_size is None
    assert config._explicit() == set()


def test_ext_strips_leading_dot_and_file_is_canonical_str():
    config = OpenPMDConfig(file=Path("some/file"), ext=".bp5")
    assert config.ext == "bp5"
    assert config.file == "some/file"
    assert isinstance(config.file, str)
    assert OpenPMDConfig(file=Path("x")) == OpenPMDConfig(file="x")


def test_model_is_frozen_and_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        OpenPMDConfig(does_not_exist=True)
    config = OpenPMDConfig()
    with pytest.raises(ValidationError):
        config.infix = "other"


@pytest.mark.parametrize(
    "legacy, expected",
    [("adios", "doubleBuffer"), ("hdf5", "mappedMemory"), ("doubleBuffer", "doubleBuffer")],
)
def test_data_preparation_strategy_aliases(legacy, expected):
    assert OpenPMDConfig(data_preparation_strategy=legacy).data_preparation_strategy == expected


def test_particle_io_chunk_size_must_be_positive():
    with pytest.raises(ValidationError):
        OpenPMDConfig(particle_io_chunk_size=0)
    assert OpenPMDConfig(particle_io_chunk_size=4).particle_io_chunk_size == 4


def test_backend_config_accepts_model_dict_and_string():
    model = OpenPMDBackendConfig(backend="hdf5")
    assert OpenPMDConfig(backend_config=model).backend_config == model
    assert OpenPMDConfig(backend_config={"backend": "hdf5"}).backend_config == model
    assert OpenPMDConfig(backend_config='{"backend":"hdf5"}').backend_config == '{"backend":"hdf5"}'
    # An explicitly empty configuration is indistinguishable from "unset".
    assert OpenPMDConfig(backend_config={}).backend_config is None
    assert OpenPMDConfig(backend_config=OpenPMDBackendConfig()).backend_config is None


# --------------------------------------------------------------------------- #
# validate_for / for_consumer
# --------------------------------------------------------------------------- #
def test_validate_for_rejects_unsupported_explicit_fields():
    config = OpenPMDConfig(file="x")
    with pytest.raises(ValueError, match="not supported by Checkpoint"):
        config.validate_for(Checkpoint)
    # Defaults that a consumer does not support are not "explicit" and pass.
    assert OpenPMDConfig(ext="h5").validate_for(Checkpoint) is not None


def test_removed_consumer_specific_fields_are_rejected():
    with pytest.raises(ValidationError):
        OpenPMDConfig(backend_config_restart={"backend": "hdf5"})
    with pytest.raises(ValidationError):
        OpenPMDConfig(checkpoint_ext="h5")


def test_for_consumer_drops_and_warns_and_materialises_supported_defaults():
    config = OpenPMDConfig(file="x", ext="bp5", backend_config={"backend": "hdf5"})
    with pytest.warns(UserWarning, match="Dropping openPMD options"):
        adapted = config.for_consumer(Checkpoint)
    assert adapted.file is None
    assert adapted.ext == "bp5"
    assert adapted.backend_config == OpenPMDBackendConfig(backend="hdf5")
    # infix is materialised even though it was only a default
    assert adapted.infix == "_%06T"
    assert "infix" in adapted.model_fields_set


def test_for_consumer_quiet_does_not_warn():
    config = OpenPMDConfig(file="x")
    adapted = config.for_consumer(Checkpoint, quiet=True)
    assert adapted.file is None


# --------------------------------------------------------------------------- #
# Checkpoint: legacy dict coercion and serialisation/rendering
# --------------------------------------------------------------------------- #
def test_checkpoint_legacy_openpmd_dict_is_coerced():
    checkpoint = Checkpoint(
        period=TimeStepSpec[:],
        openPMD={
            "json": {"backend": "hdf5"},
            "jsonRestart": '{"backend":"adios2"}',
            "dataPreparationStrategy": "adios",
            "particleIOChunkSize": 7,
            "ext": ".bp5",
            "infix": "_%T",
        },
    )
    config = checkpoint.openPMD
    assert config.ext == "bp5"
    assert config.infix == "_%T"
    assert config.backend_config == OpenPMDBackendConfig(backend="hdf5")
    assert config.data_preparation_strategy == "doubleBuffer"
    assert config.particle_io_chunk_size == 7
    assert checkpoint.restart_backend_config == '{"backend":"adios2"}'


@pytest.mark.parametrize("key", ["file", "range", "toml", "pluginConfig"])
def test_checkpoint_legacy_unsupported_keys_raise(key):
    with pytest.raises(ValueError, match="not supported for checkpoints"):
        Checkpoint(period=TimeStepSpec[:], openPMD={key: "whatever"})


def test_checkpoint_backend_config_alias_for_whole_config():
    canonical = Checkpoint(period=TimeStepSpec[:], openPMD=OpenPMDConfig(ext="bp5"))
    aliased = Checkpoint(period=TimeStepSpec[:], backend_config=OpenPMDConfig(ext="bp5"))
    assert canonical.openPMD == aliased.openPMD
    assert Checkpoint(period=TimeStepSpec[:], backend_config={"ext": "bp5"}).openPMD.ext == "bp5"
    with pytest.raises(ValueError, match="not both"):
        Checkpoint(period=TimeStepSpec[:], openPMD={"ext": "bp5"}, backend_config={"ext": "h5"})


def test_checkpoint_cli_arg_mapping():
    checkpoint = Checkpoint(
        period=TimeStepSpec[:],
        openPMD=OpenPMDConfig(
            ext="bp5",
            backend_config={"backend": "hdf5"},
            data_preparation_strategy="doubleBuffer",
            particle_io_chunk_size=11,
        ),
        restart_backend_config='{"backend":"adios2"}',
    ).get_as_pypicongpu(time_step_size=1.0, num_steps=10)
    args = {entry["name"]: entry["value"] for entry in checkpoint.openPMD_args}
    assert args["ext"] == "bp5"
    assert args["infix"] == "_%06T"
    assert json.loads(args["backendConfig"]) == {"backend": "hdf5"}
    assert args["backendConfigRestart"] == '{"backend":"adios2"}'
    assert args["dataPreparationStrategy"] == "doubleBuffer"
    assert args["particleIOChunkSize"] == "11"
    # checkpoint-only config never emits json/toml/pluginConfig
    assert not {"json", "toml", "pluginConfig"} & set(args)


def test_checkpoint_template_renders_openpmd_dict_without_missing_variable():
    """Regression: ``Checkpoint(openPMD={"ext": "bp5"})`` used to raise
    ``MissingVariable: openPMD.json`` while rendering ``N.cfg``."""
    checkpoint = Checkpoint(period=TimeStepSpec[:], openPMD={"ext": "bp5"}).get_as_pypicongpu(
        time_step_size=1.0, num_steps=10
    )
    template = (templates.path() / "etc" / "picongpu" / "N.cfg.mustache").read_text()
    block = re.search(r"{{#type_checkpoint}}.*?{{/type_checkpoint}}", template, re.S).group(0)
    context = {"output": [checkpoint.model_dump(mode="json")]}
    RealRenderer.check_rendering_context(context)
    rendered = RealRenderer.get_rendered_template(
        RealRenderer.get_context_preprocessed(context), "{{#output}}" + block + "{{/output}}"
    )
    assert "--checkpoint.openPMD.ext bp5" in rendered
    assert "--checkpoint.openPMD.infix _%06T" in rendered
    assert "openPMD.json" not in rendered


# --------------------------------------------------------------------------- #
# Dump serialisation and grouping
# --------------------------------------------------------------------------- #
def _dump_plugin(config, cell_range, tmp_path):
    (tmp_path / "etc").mkdir(exist_ok=True)
    plugin = OpenPMDPlugin(
        sources=[
            (
                PyTimeStepSpec(specs=[Spec(start=0, stop=-1, step=1)]),
                FieldDump(name="E", functor=None, filtername=None, species_name=None),
            )
        ],
        config=config,
        range=cell_range,
    )
    plugin.setup_dir = tmp_path
    return plugin._generate_config_file()


def test_dump_toml_serialisation(tmp_path):
    config = OpenPMDConfig(
        file="simData",
        ext="h5",
        backend_config={"backend": "hdf5"},
        data_preparation_strategy="mappedMemory",
        particle_io_chunk_size=3,
    )
    content = _dump_plugin(config, RangeSpec((1, 2), None, None), tmp_path)
    assert content["file"] == "simData"
    assert content["ext"] == "h5"
    assert content["infix"] == "_%06T"
    assert content["backend_config"] == {"backend": "hdf5"}
    assert content["data_preparation_strategy"] == "mappedMemory"
    assert content["particleIOChunkSize"] == 3
    assert content["range"] == "1:2,:,:"


def test_dump_toml_omits_unset_ext_and_backend_config(tmp_path):
    dump = NativeFieldDump(fieldname="E")
    content = _dump_plugin(dump.openPMD, dump.range, tmp_path)
    assert "ext" not in content
    assert "backend_config" not in content
    assert content["infix"] == "_%06T"
    assert dump.openPMD.file == "simData"


def test_openpmd_dump_alias_and_range_location():
    dump = NativeFieldDump(fieldname="E", options=OpenPMDConfig(file="x"), range=(1, None, None))
    assert dump.openPMD.file == "x"
    assert dump.options is dump.openPMD
    assert dump.range.data[0].data == 1
    with pytest.raises(ValueError, match="not both"):
        NativeFieldDump(fieldname="E", openPMD=OpenPMDConfig(), options=OpenPMDConfig())


def test_equal_dumps_share_one_plugin_and_path_str_normalise():
    diags = [
        NativeFieldDump(fieldname="E", period=TimeStepSpec[:]),
        NativeFieldDump(fieldname="B", period=TimeStepSpec[:]),
    ]
    holder = types.SimpleNamespace(time_step_size=1.0)
    plugins = Simulation._generate_openpmd_plugins(holder, diags, num_steps=10)
    assert len(plugins) == 1
    assert len(plugins[0].sources) == 2

    same_path = [
        NativeFieldDump(fieldname="E", openPMD=OpenPMDConfig(file=Path("same")), period=TimeStepSpec[:]),
        NativeFieldDump(fieldname="B", openPMD=OpenPMDConfig(file="same"), period=TimeStepSpec[:]),
    ]
    plugins = Simulation._generate_openpmd_plugins(holder, same_path, num_steps=10)
    assert len(plugins) == 1
    assert len(plugins[0].sources) == 2


# --------------------------------------------------------------------------- #
# Binning adapter
# --------------------------------------------------------------------------- #
def _binning(**kwargs):
    electron = Species(particle_type="electron")
    return Binning(
        name="electron_density",
        deposition_functor=ParticleFunctor(
            name="weighting", functor=lambda p: p.get("weighting"), return_type="double"
        ),
        axes=[
            BinningAxis(
                functor=ParticleFunctor(name="position0", functor=lambda p: 0.0, return_type="double"),
                bin_spec=BinSpec(kind="linear", start=0, stop=1, nsteps=2),
            )
        ],
        species=electron,
        period=TimeStepSpec[:],
        **kwargs,
    )


def test_binning_openpmd_adapter():
    binning = _binning(openPMD=OpenPMDConfig(ext="h5", infix="_%06T", backend_config={"backend": "hdf5"}))
    backend = binning.get_as_pypicongpu(time_step_size=1.0, num_steps=1)
    assert backend.openPMDExtension == "h5"
    assert backend.openPMDInfix == "_%06T."
    assert json.loads(backend.model_dump()["openPMDBackendConfig"]) == {"backend": "hdf5"}


def test_binning_rejects_mixed_openpmd_forms():
    with pytest.raises(ValueError, match="not both"):
        _binning(openPMD=OpenPMDConfig(ext="h5"), openPMDExt="h5")


def test_binning_legacy_fields_still_work():
    backend = _binning(openPMDExt="h5", openPMDInfix="_%06T").get_as_pypicongpu(time_step_size=1.0, num_steps=1)
    assert backend.openPMDExtension == "h5"
    assert backend.openPMDInfix == "_%06T"


# --------------------------------------------------------------------------- #
# Radiation adapter / CLI mapping
# --------------------------------------------------------------------------- #
def _radiation(**kwargs):
    return Radiation(
        species=[Species(particle_type="electron")],
        period=TimeStepSpec[2:],
        observer=RadiationObserverConfiguration(N_observer=1, index_to_direction=lambda _: [1, 0, 0]),
        **kwargs,
    )


def _radiation_outputs(radiation):
    return {
        "suffix": radiation.openPMDSuffix,
        "infix": radiation.openPMDInfix,
        "ext": radiation.openPMDExtension,
        "config": radiation.openPMDConfig,
        "checkpoint_ext": radiation.openPMDCheckpointExtension,
        "checkpoint_config": radiation.openPMDCheckpointConfig,
    }


def test_radiation_defaults_use_unified_config():
    assert _radiation_outputs(_radiation()) == {
        "suffix": None,
        "infix": "_%06T_0_0_0",
        "ext": None,
        "config": None,
        "checkpoint_ext": None,
        "checkpoint_config": None,
    }


def test_radiation_explicit_empty_config_uses_unified_defaults():
    assert _radiation_outputs(_radiation(openPMD=OpenPMDConfig())) == {
        "suffix": None,
        "infix": "_%06T_0_0_0",
        "ext": None,
        "config": None,
        "checkpoint_ext": None,
        "checkpoint_config": None,
    }


def test_radiation_explicit_infix_and_ext():
    outputs = _radiation_outputs(_radiation(openPMD=OpenPMDConfig(infix="_%T", ext="bp5")))
    assert outputs["suffix"] is None
    assert outputs["infix"] == "_%T_0_0_0"
    assert outputs["ext"] == "bp5"
    assert outputs["config"] is None


def test_radiation_legacy_suffix_still_wins():
    outputs = _radiation_outputs(_radiation(open_pmd_suffix="_%T_0_0_0.h5"))
    assert outputs["suffix"] == "_%T_0_0_0.h5"
    # infix/extension still reflect the unified defaults; the C++ side lets the
    # explicit suffix override win.
    assert outputs["infix"] == "_%06T_0_0_0"
    assert outputs["ext"] is None


def test_radiation_cli_mapping():
    radiation = _radiation(
        openPMD=OpenPMDConfig(
            ext="bp5",
            infix="_%06T",
            backend_config={"backend": "adios2"},
        ),
        checkpoint_extension="h5",
        checkpoint_backend_config={"backend": "hdf5"},
    )
    assert radiation.openPMDSuffix is None
    assert radiation.openPMDInfix == "_%06T_0_0_0"
    assert radiation.openPMDExtension == "bp5"
    assert radiation.openPMDCheckpointExtension == "h5"
    assert json.loads(radiation.openPMDConfig) == {"backend": "adios2"}
    assert json.loads(radiation.openPMDCheckpointConfig) == {"backend": "hdf5"}
    assert radiation.openPMD is not None


def test_radiation_checkpoint_extensions_default_to_omit():
    radiation = _radiation(openPMD=OpenPMDConfig(ext="h5"))
    assert radiation.openPMDCheckpointExtension is None
    assert radiation.openPMDCheckpointConfig is None


def test_radiation_deprecated_checkpoint_aliases_still_work():
    radiation = _radiation(
        open_pmd_checkpoint_extension="bp5",
        open_pmd_checkpoint_config='{"backend":"adios2"}',
    )
    assert radiation.openPMDCheckpointExtension == "bp5"
    assert radiation.openPMDCheckpointConfig == '{"backend":"adios2"}'


def test_radiation_rejects_mixed_openpmd_forms():
    with pytest.raises(ValueError, match="not both"):
        _radiation(openPMD=OpenPMDConfig(ext="h5"), open_pmd_suffix="_%T_0_0_0.h5")
    with pytest.raises(ValueError, match="not both"):
        _radiation(checkpoint_extension="h5", open_pmd_checkpoint_extension="h5")
    with pytest.raises(ValueError, match="not both"):
        _radiation(checkpoint_backend_config={"backend": "hdf5"}, open_pmd_checkpoint_config="{}")


# --------------------------------------------------------------------------- #
# Collision guard
# --------------------------------------------------------------------------- #
def _plugin(file, ext=None, infix="_%06T", **config_kwargs):
    return OpenPMDPlugin(
        sources=[(PyTimeStepSpec([]), FieldDump(name="E", functor=None, filtername=None, species_name=None))],
        config=OpenPMDConfig(file=file, ext=ext, infix=infix, **config_kwargs),
    )


def test_collision_guard_same_file_different_config_errors():
    left = _plugin("simData", ext="bp5", data_preparation_strategy="doubleBuffer")
    right = _plugin("simData", ext="bp5", data_preparation_strategy="mappedMemory")
    with pytest.raises(ValueError, match="Output collision"):
        _check_output_collisions([left, right])


def test_collision_guard_wildcard_extension_errors():
    with pytest.raises(ValueError, match="Output collision"):
        _check_output_collisions([_plugin("simData", ext="bp5"), _plugin("simData", ext=None)])


def test_collision_guard_different_files_ok():
    assert _check_output_collisions([_plugin("a", ext="bp5"), _plugin("b", ext="bp5")]) is None


def test_collision_guard_rejects_duplicate_binner_names():
    def binner(name):
        return PyBinning.model_construct(binner_name=name, openPMDInfix="_%06T.", openPMDExtension=None)

    with pytest.raises(ValueError, match="Duplicate binner name"):
        _check_output_collisions([binner("same"), binner("same")])


def test_collision_guard_rejects_two_radiation_plugins_for_one_species():
    config = _radiation().get_as_pypicongpu(time_step_size=1.0, num_steps=10).config
    species = SimpleNamespace(name="electron")
    first = RadiationPlugin.model_construct(config=config, species=[species], period=PyTimeStepSpec([]))
    second = RadiationPlugin.model_construct(config=config, species=[species], period=PyTimeStepSpec([]))
    with pytest.raises(ValueError, match="Two radiation plugins"):
        _check_output_collisions([first, second])


def test_collision_guard_sees_radiation_default_infix():
    config = _radiation().get_as_pypicongpu(time_step_size=1.0, num_steps=10).config
    assert config.openPMDSuffix is None
    assert config.openPMDInfix == "_%06T_0_0_0"
    plugin = RadiationPlugin.model_construct(
        config=config, species=[SimpleNamespace(name="electron")], period=PyTimeStepSpec([])
    )
    assert _check_output_collisions([plugin]) is None


# --------------------------------------------------------------------------- #
# Wildcard result-path resolution
# --------------------------------------------------------------------------- #
def test_wildcard_result_path_resolves_single_match(tmp_path):
    dump = NativeFieldDump(fieldname="E")
    predicted = Path(str(dump.result_path(tmp_path)).replace("%06T", "000000"))
    assert predicted.name.endswith(".*")
    target = predicted.parent / predicted.name.replace("*", "bp5")
    target.parent.mkdir(parents=True)
    target.write_text("")
    assert resolve_wildcard_path(predicted) == target


def test_wildcard_result_path_requires_exactly_one_match(tmp_path):
    predicted = tmp_path / "series_000000.*"
    with pytest.raises(FileNotFoundError, match="No file matches"):
        resolve_wildcard_path(predicted)

    (tmp_path / "series_000000.bp5").write_text("")
    (tmp_path / "series_000000.h5").write_text("")
    with pytest.raises(FileNotFoundError, match="Ambiguous"):
        resolve_wildcard_path(predicted)


def test_binning_result_path_uses_wildcard_without_extension(tmp_path):
    assert Path(str(_binning().result_path(tmp_path))).name.endswith("_%06T.*")
    assert Path(str(_binning(openPMDExt="h5").result_path(tmp_path))).name.endswith("_%06T.h5")
