Configuring Your Environment
============================

.. sectionauthor:: Julian Lenz

PIConGPU is run in a heterogeneous HPC landscape on a daily basis.
This is enabled by -- among other things --
a clear separation between environment definition and user input.
This section is concerned with the environment configuration
which is typically tailored to a specific machine and user,
sometimes also to a particular project.
This is in contrast to the :ref:`Defining Your Simulation <python_package/foundations/defining_simulation:Defining Your Simulation>` chapter,
which is used to specify the simulations and physical intent
independent of the machine, user, project, ... running this.
We use the name "runtime configuration" for all aspects orthogonal to simulation definition.

At the time of writing, the runtime configuration is used for the following aspects:

  * On a specific machine making the correct compilers, libraries, etc. available.
  * For a specific user configuring the correct metadata to facilitate FAIR workflows.

.. _configuring_env_picongpu_tool:

Recommended: The ``picongpu`` Command-Line Tool
-----------------------------------------------

The ``picongpu`` package ships a single general command, ``picongpu``,
that groups all of its Python-layer tools as subcommands
(the same interface is available as ``python -m picongpu``):

.. literalinclude:: ../snippets/configuring_environment/picongpu_overview.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-OVERVIEW
   :end-before: END-PICONGPU-OVERVIEW

This replaces the former standalone ``picrc-builder`` and ``pic-deps``
console scripts;
the interface is tracked in
`issue #165 <https://github.com/chillenzer-agents/picongpu/issues/165>`__.

If the package is installed (see :ref:`Running Your Simulation <python_package/foundations/running_simulation:Running Your Simulation>`),
you can invoke ``picongpu`` directly.
You can also run it without installing anything
using the `uv <https://docs.astral.sh/uv/>`__ tool;
just substitute the subcommand of your choice for ``config build``:

.. literalinclude:: ../snippets/configuring_environment/picongpu_uv.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-UV
   :end-before: END-PICONGPU-UV

Building a Runtime Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

In order to streamline the onboarding onto a new system,
``picongpu config build`` guides you interactively through writing a runtime
configuration file ``.picongpurc.toml``:
it lets you pick one of the available presets (see `Presets`_ below)
and asks for the required parameters as well as any additional fine-tuning.
Where a preset already pins a required parameter to a concrete, site-provided
default, the prompt is pre-filled with that value,
so you can just press enter to accept it.
This applies only to explicitly registered preset parameters;
currently that is the ``pic_libs`` directory on ``rosi-hzdr``.

.. literalinclude:: ../snippets/configuring_environment/picongpu_config_build.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-CONFIG-BUILD
   :end-before: END-PICONGPU-CONFIG-BUILD

The canonical location for the generated file is
``$XDG_CONFIG_HOME/picongpu/picongpurc.toml``,
which falls back to ``~/.config/picongpu/picongpurc.toml``
when ``XDG_CONFIG_HOME`` is unset or empty
(a relative ``XDG_CONFIG_HOME`` is ignored).
The builder offers this path by default when it asks where to write,
expands a leading ``~`` in a path you type,
and creates missing parent directories,
so you can accept the default and start a simulation right away.
Other valid locations are described in `The .picongpurc.toml File`_ below.

Inspecting the Resulting Configuration
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Once a runtime configuration is in place,
``picongpu config print`` prints the full, resolved ``rc_params`` content as TOML --
exactly the values the package would use when (re)rendering the profile:

.. literalinclude:: ../snippets/configuring_environment/picongpu_config_print.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-CONFIG-PRINT
   :end-before: END-PICONGPU-CONFIG-PRINT

This is a convenient way to check which preset was picked up
and which additional parameters (if any) are still missing.

Entering the Environment
^^^^^^^^^^^^^^^^^^^^^^^^

``picongpu shell`` drops you into an interactive shell
with a generated ``picongpu.profile`` sourced,
so that the compilers, libraries and PIConGPU tools of your configuration
are available without setting anything up by hand.
With ``--from`` you can instead source the profile of an existing setup
directory (``workflow/scripts/picongpu.profile``) or organized run directory
(a ``picongpu.profile`` at its root) --
the same profile the workflow generates.
``shell run <command>`` runs a single command in that environment
instead of opening an interactive shell:

.. literalinclude:: ../snippets/running_simulation/picongpu_shell.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-SHELL
   :end-before: END-PICONGPU-SHELL

Building the Dependencies
^^^^^^^^^^^^^^^^^^^^^^^^^

``picongpu dependencies`` is a best-effort driver over your preset's own
``dependencies_autoinstall.sh``,
building PIConGPU's compile-time dependencies:
``install`` runs the script and ``check`` verifies each dependency directory
it owns.
This is only available for the presets that ship such a script
(the cluster presets that build their toolchain from source);
for presets that rely on system modules it is not needed.

.. literalinclude:: ../snippets/configuring_environment/picongpu_dependencies.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-DEPENDENCIES
   :end-before: END-PICONGPU-DEPENDENCIES

See :ref:`Quick Start <python_package/quickstart:Quick Start>` for where this
step fits into a first run.

.. _configuring_env_toml_file:

The ``.picongpurc.toml`` File
-----------------------------

The runtime configuration is kept in a `TOML <https://toml.io/>`__ file
that will be read when importing the PIConGPU Python package for the first time.
You can create this file by hand;
a minimal configuration just sets the preset to use on this machine (see `Presets`_ below)
and the few parameters that the preset requires:

.. tab-set::

    .. tab-item:: local (bash)

        .. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_bash.toml
           :language: toml

    .. tab-item:: rosi-hzdr

        .. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_rosi.toml
           :language: toml

    .. tab-item:: Jupiter

        .. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_jupiter.toml
           :language: toml

Oftentimes, it is convenient to have one ``.picongpurc.toml`` file
in a central (user-specific) location
such that any run on this specific machine can pick it up
and is automatically configured correctly.
On some occasions, project- or run-specific configurations might be necessary.
The search order described below ensures that more specific configurations take precedence,
if they are closer to the input in the directory tree.

The file is named ``picongpurc.toml``
(and is searched in different locations under slightly different names,
as described below).
The search is performed once, when the PIConGPU Python package is imported:

  1. If the ``PIC_RC`` environment variable is set,
     the file it points to is used.
     If it points to a directory, a file ``picongpurc.toml`` is looked up inside it.
  2. Otherwise, the first file ``.picongpurc.toml``
     (note the leading dot, used to hide the file on Unix systems)
     found in the current directory or any of its parent directories is used.
     Only the dot-prefixed name is found in this search.
  3. Otherwise, ``$XDG_CONFIG_HOME/picongpu/picongpurc.toml``
     is used, which is usually ``~/.config/picongpu/picongpurc.toml``
     (``XDG_CONFIG_HOME`` falls back to ``~/.config`` when unset or empty;
     a relative value is ignored).
     This is the canonical user-specific location.

If none of the above yields a file,
the runtime configuration starts out with its built-in defaults.
Because the search stops at the first match in this order,
a ``.picongpurc.toml`` found closer to the current directory (step 2)
takes precedence over the canonical file in the XDG location (step 3).

.. _configuring_env_rc_params:

The ``rc_params`` Object
------------------------

The PIConGPU Python package's approach to runtime configuration
is inspired by `Matplotlib's rcParams <https://matplotlib.org/stable/users/explain/customizing.html>`__:
The code interacts with the runtime configuration
via a global instance of a ``dict``-like ``RCParams`` class named ``picongpu.rc_params``.
The information available in this instance at the time of querying
is the ground truth for what configuration something is executed with.

You can interact with this instance directly,
e.g. defining or reading content from it:

.. literalinclude:: ../snippets/configuring_environment/rc_params_basic.py
   :language: python
   :start-after: BEGIN-RC-BASIC
   :end-before: END-RC-BASIC

This can be useful to define, e.g., machine-specific aspects of your simulation.
Say, on a specific cluster you want to use a specific `openPMD <https://www.openpmd.org/>`__ configuration::

  OPENPMD_CONFIG = ... if "jupiter" in (rc_params.get("preset") or "") else ...

This will define the ``OPENPMD_CONFIG`` in a particular way
if the string ``"jupiter"`` is found in the name of the preset
(this is a good indicator that you are running on the `JUPITER <https://www.fz-juelich.de/ias/jsc/EN/Expertise/Supercomputers/JUPITER/JUPITER_node.html>`__ supercomputer at JSC).

The ``pic_src_path`` Parameter
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. _configuring_env_pic_src_path:

The ``pic_src_path`` parameter is a special parameter.
You can override it with an explicit value
but its intention is to be automatically deduced
to point to the PIConGPU installation in use.
Although it appears in ``required_information`` together with the
preset's other required parameters, it is always pre-filled from the
installation path, so you normally never have to set it yourself.

Presets
-------

The PIConGPU team has run on a wide variety of the largest supercomputers in the world.
For all systems we have access to, we curate a library of presets
that allow to run PIConGPU on the corresponding system.
Each preset is a ``<system>.profile.example`` file in the package's
``etc/picongpu/<system>/`` directory
that describes how to set up the environment on that system
(compilers, libraries, batch submission, ...).

Using Presets
^^^^^^^^^^^^^

Presets are special keys in ``rc_params``.
Setting them will reset the ``rc_params`` instance
and load default values for various configuration parameters.

The name of a preset is the name of the system directory
when that directory contains its canonical profile example,
e.g. ``bash`` or ``rosi-hzdr``.
If a system directory contains several profile examples
(e.g. different queues or hardware configurations),
the canonical preset name is the system directory
followed by the profile name without the ``_picongpu.profile.example`` suffix,
e.g. ``hemera-hzdr/gpu``.
Full file names such as ``hemera-hzdr/gpu_picongpu.profile.example``
are still accepted.
A bare system name resolves to ``<directory>/<directory>_picongpu.profile.example``
when that file exists, so setting the ambiguous bare name raises an error
listing the valid preset names only when there is no such canonical profile.

The local dependency setup is exposed as three sibling presets:
``bash`` (the default, source-built recipe), ``bash/spack`` and ``bash/conda``.
Bare ``bash`` always selects ``bash/bash_picongpu.profile.example``,
even though the directory now contains the two variant profiles as well.

Besides the profile (see `Manually Configuring Profile Content`_ below),
a preset loads default values for the parameters
that the profile example defines.
The following list is generated from the code
(``picongpu._rc_params.PROFILE_PARAMETERS``) and cannot drift from the implementation:

.. picongpu-preset-defaults::

Many presets additionally require a small number of parameters
to be set explicitly,
e.g. ``author`` and ``email`` (used to record the metadata of your runs).

The parameters a preset requires are available as
``rc_params["required_information"]``.
If one of them is not set,
an exception is raised as soon as the profile is rendered,
i.e. when the input files are generated
(e.g. by ``simulation.run()`` or ``simulation.write_input_file()``);
the message lists the offending parameter and all required parameters.
You can then go ahead and configure those parameters explicitly
(via the ``.picongpurc.toml`` file or via ``rc_params``).

A full list of the presets shipped with the package can be obtained via:

.. literalinclude:: ../snippets/configuring_environment/rc_params_list_presets.py
   :language: python
   :start-after: BEGIN-RC-LIST-PRESETS
   :end-before: END-RC-LIST-PRESETS

Due to their destructive nature setting a preset from within a script
is guarded against by a policy.
You can temporarily or permanently disable this:

.. literalinclude:: ../snippets/configuring_environment/rc_params_preset_guard.py
   :language: python
   :start-after: BEGIN-RC-PRESET-GUARD
   :end-before: END-RC-PRESET-GUARD

The ``dirty_reset_policy`` can take the values ``"raise"`` (the default),
``"warn"`` or ``"ignore"``, or an arbitrary handler to finetune the behaviour.
We generally recommend to do runtime configuration via :ref:`the .picongpurc.toml file <configuring_env_toml_file>` outside of your script.

Installing Dependencies on a Local Machine (``bash`` Preset)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The ``bash`` preset is the module-less path for laptops and workstations.
Its ``pic_libs`` parameter is the writable prefix into which
``picongpu dependencies`` builds the compile-time dependencies
(a C++ compiler, CMake >= 3.28, MPI, Boost, HDF5, ADIOS2, openPMD-api, FFTW,
libpng, c-blosc2 and PNGwriter).
A minimal runtime configuration therefore names the preset and the prefix:

.. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_bash.toml
   :language: toml

Install the dependencies and verify the resulting ``*_ROOT`` directories with:

.. literalinclude:: ../snippets/configuring_environment/pic_deps_install_local.sh
   :language: bash
   :start-after: BEGIN-PIC-DEPS-INSTALL-LOCAL
   :end-before: END-PIC-DEPS-INSTALL-LOCAL

.. literalinclude:: ../snippets/configuring_environment/pic_deps_check_local.sh
   :language: bash
   :start-after: BEGIN-PIC-DEPS-CHECK-LOCAL
   :end-before: END-PIC-DEPS-CHECK-LOCAL

The installation is idempotent and can be resumed after an interruption.
It needs network access and does not use environment modules or ``sudo`` for
the libraries themselves; system packages are only installed for missing
toolchain basics when a distro package manager is available.

If you prefer Spack or Conda, select the matching local preset variant;
the same ``picongpu dependencies install`` command as above then runs that variant's
installer. Both variants are supported local recipes,
not official upstream installation instructions.

.. tab-set::

    .. tab-item:: Spack

        .. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_bash_spack.toml
           :language: toml

    .. tab-item:: Conda

        .. literalinclude:: ../snippets/configuring_environment/rc_params_minimal_bash_conda.toml
           :language: toml

The Spack variant writes the same per-package ``$PIC_LIBS/<package>/<version>``
layout as the default recipe, so it uses a separate ``pic_libs`` prefix
(``$HOME/pic-libs/spack``) to keep the two recipes from accepting each other's
installs in the presence-only ``picongpu dependencies check``. The Conda variant creates one
conda-forge environment at ``$PIC_LIBS/conda``: the seven library roots point at
``$CONDA_PREFIX``, while PNGwriter is built into its own per-package prefix.
conda-forge may not carry the exact pins; they are used as constraints and the
installer (and ``picongpu dependencies check``) reports the resolved versions.
The Conda profile initializes the manager's shell hook
(``micromamba`` preferred, then ``conda``) and activates ``$PIC_LIBS/conda``
whenever that environment exists, so ``PATH``, ``CONDA_PREFIX`` and the
packages' activation hooks come from the environment itself.
The ``*_ROOT`` variables and PNGwriter's search paths are still exported
because ``picongpu dependencies check`` uses them as install guards and CMake's
``find_package`` reads them; PNGwriter is not part of the conda-forge
environment.
If no manager is available or the environment does not exist yet,
the profile falls back to wiring ``$PIC_LIBS/conda`` manually.

Finetuning Presets
^^^^^^^^^^^^^^^^^^

Presets can be thought of as "just setting a bunch of parameters at once".
Consequently, any of these parameters can be given another value.
Alternatively, you can inspect the ``rc_params`` instance directly to see what has been set:

.. literalinclude:: ../snippets/configuring_environment/rc_params_finetune_preset.py
   :language: python
   :start-after: BEGIN-RC-FINETUNE-PRESET
   :end-before: END-RC-FINETUNE-PRESET

The above code applies the ``rosi-hzdr`` preset,
shows all parameters that have been set on the ``rc_params`` instance
(typically by the preset)
and then adjusts the ``tbg_partition`` parameter to have a different value.
The same could have been achieved in the ``.picongpurc.toml`` file directly
because the preset is always applied first
and all other configuration modifies a given preset:

.. literalinclude:: ../snippets/configuring_environment/rc_params_finetune_preset.toml
   :language: toml

Manually Configuring Profile Content
------------------------------------

The main functionality provided by the runtime configuration is
providing a machine-specific environment to run the code in.
Upon execution, PIConGPU's Python frontend generates
self-contained scripts to run all the different steps (compilation, submission, ...)
as well as a general profile that can be sourced to drop into the PIConGPU environment.

Any of the above can be overridden using an ``rc_params`` entry, e.g.:

.. literalinclude:: ../snippets/configuring_environment/rc_params_shebang.toml
   :language: toml

and are given reasonable defaults otherwise.

A manual configuration of the ``profile_content`` can be useful for running on a system
for which we do not provide a preset yet.
The ``profile_content`` is determined by the following cascade of prioritized defaults:

  1. A literal ``profile_content`` value in rc_params
  2. The content of a file referenced by ``profile_path``
  3. A ``profile_template_content`` string rendered as a `mustache <https://mustache.github.io/>`__ template using ``rendering_context``
  4. The content of a file referenced by ``profile_template_path``, rendered as a mustache template
  5. A minimal profile that only adds the PIConGPU tools to ``$PATH`` (insufficient for running)

The following list gives a redundant configuration with strictly decreasing precedence:

.. literalinclude:: ../snippets/configuring_environment/rc_params_profile_precedence.toml
   :language: toml

The above configuration has the following effect:

  * As given above, the ``profile_content`` would be ``echo 'Using profile_content directly'``.
    ``profile_content`` has the highest precedence
    and all other lines are ignored.
  * Removing the first line
    would make it read ``/path/to/my/profile`` and use that as ``profile_content``.
  * Removing the second line as well
    would make it render the given string in ``profile_template_content`` as a mustache template.
    Considering the custom parameter at the top,
    the result would be ``echo Rendering template content directly``.
  * Removing all but the last line would read the content of ``/path/to/my/profile-template``
    and render that content as a mustache template.
  * Without any of the above, the ``profile_content`` would only modify the ``$PATH``
    to make PIConGPU tools available.
    In any but some edge cases, this will be insufficient to run your code
    and will result in interesting errors.

We have seen that we can define and use arbitrary parameters in our templates.
We can define them in our ``.picongpurc.toml`` file (or via ``rc_params[...] = ...``).
If an undefined variable is encountered,
the ``missing_variable_policy`` is called to determine how to proceed.
By default it raises an exception.
The special variable ``pic_src_path`` can be used to refer to
the installation path of PIConGPU itself (see `configuring_env_pic_src_path`_ above).

.. _configuring_env_archive:

Publishing to Archive Targets
-----------------------------

A setup or simulation output can be published to one or more archive targets
under ``runs/<uuid>/setup/`` and ``runs/<uuid>/output/`` respectively.
Each target is a shared git repository (optionally an annex-enabled dataset)
and each publish creates a snapshot commit there whose other parent is the
previous tip of the branch; no history of the payload itself is imported.
Publishing is opt-in and configured through the top-level ``archive`` key of
``rc_params`` (and hence also through ``.picongpurc.toml``).

A single target uses an ``[archive]`` table:

.. literalinclude:: ../snippets/configuring_environment/rc_params_archive.toml
   :language: toml

Multiple targets use repeated ``[[archive]]`` tables; every target then needs
a unique non-empty ``name``:

.. literalinclude:: ../snippets/configuring_environment/rc_params_archive_multi.toml
   :language: toml

All target fields are flat (there is no nested options table) and unknown
fields, unsupported types, invalid sizes/patterns or legacy flat repository
keys are rejected with a configuration error:

* ``type`` is required and currently only ``"git"`` is supported.
* ``repository`` is required and gives the repository to publish to as an
  absolute path, a URL or an scp-like remote such as ``git@host:repo``.
  A filesystem path is normalised to a ``file://`` URL so that git can fetch
  only metadata and not the blobs of other runs.
* ``name`` is optional for a single target; when more than one target is
  configured every target needs a unique non-empty ``name`` (used by
  ``picongpu upload-output --archive NAME``).
* ``content`` selects which publishing operations use the target: a list of
  ``"setup"`` and/or ``"output"`` (default: both). Setup publishing uses all
  targets whose ``content`` includes ``"setup"``; output publishing uses all
  targets whose ``content`` includes ``"output"`` unless narrowed with
  ``--archive NAME``.
* ``required`` defaults to ``true``: a failure raises and aborts the setup run
  or makes ``picongpu upload-output`` exit nonzero. With ``required = false``
  a failure is logged as a warning and execution continues (the exit status
  only becomes nonzero for required targets).
* ``branch`` is the branch to publish to (``main`` by default).
* ``cache`` is the local sparse clone used for publishing the target. It
  defaults to ``$XDG_CACHE_HOME/picongpu/shared-repo/<hash>``
  (``~/.cache/picongpu/shared-repo/<hash>`` if ``XDG_CACHE_HOME`` is unset).
  The cache is verified to point at the target's ``repository`` and must not
  contain local changes.
* ``annex_remote`` is the git-annex special remote to use for binary content
  (default ``s3``).
* ``annex_jobs`` optionally sets the number of parallel jobs
  (``git annex copy -J N``) for annex content uploads (optional positive int).
* ``max_total_size``, ``max_file_size``, ``max_files`` and ``exclude``
  configure the per-target output-upload size policy and exclude patterns
  (defaults: ``"10GB"``, ``"3GB"``, ``20000`` and ``[]``; sizes accept bytes,
  decimal units such as ``"500MB"``, binary units such as ``"4GiB"`` and
  single letters K/M/G/T). CLI flags override them for one invocation as
  described below.

Each target repository must fulfil a few prerequisites:
it needs to be a bare repository (or have
``receive.denyCurrentBranch=updateInstead`` set),
it needs ``uploadpack.allowFilter=true`` for the partial (blob-less) clone,
it needs one initial commit on the published branch,
and ``git`` must be available on ``PATH``.
The publishing code needs at least git 2.25 for cone sparse-checkout and
``git add --sparse``.

Text-only payloads are published through plain git (the two-parent snapshot
graft). Binary content is never committed as a plain git blob: it requires an
annex-enabled target dataset (a ``git-annex`` branch), ``git-annex`` on
``PATH``, the target's configured special remote (``annex_remote``, default
``s3``) recorded in ``git-annex:remote.log``, and---for S3 remotes---S3
credentials in the process environment (for example by sourcing ``s3.env``;
``AWS_*`` variables are passed through to git-annex). ``s3.env`` is never read,
committed or logged, and a secret guard rejects payload entries named
``s3.env`` or ``.git`` on both paths. The annex path stages the selected tree
at its final path, lets ``git annex add`` apply the dataset's own
``annex.largefiles`` rules, copies annex content to the special remote before
pushing any git ref, verifies the remote non-interactively with
``git annex verifyremote <remote>`` (handling its ``--safe <N>`` flow and
older git-annex versions), and creates a single-parent commit on the target
branch. Missing prerequisites or binary content on a non-annex target are
refused without falling back to plain git.
Only the current run's setup is uploaded;
the cache downloads commit and tree metadata but not the blobs of other runs.

Embedding credentials directly in an archive ``repository`` is discouraged;
use a git credential helper instead. The copy of the runtime configuration
recorded in the setup (``metadata/rc_params.json``) has the userinfo stripped
from every archive target's ``repository`` (in both single-table and repeated-table
form), but the live configuration still needs the real URL.

.. _configuring_env_upload_output:

Publishing Simulation Outputs
-----------------------------

Once the simulation has completed, the output of a run can be published to the
configured archive targets under ``runs/<run_uuid>/output/``
(while the setup is published under ``runs/<run_uuid>/setup/``).
This is an explicit, one-shot command -- there is no scheduler polling and no
watch mode; run it after the simulation has finished:

.. literalinclude:: ../snippets/running_simulation/picongpu_upload_output.sh
   :language: bash
   :start-after: BEGIN-PICONGPU-UPLOAD-OUTPUT
   :end-before: END-PICONGPU-UPLOAD-OUTPUT

* By default the output is published to every archive target whose
  ``content`` includes ``"output"``. Repeatable ``--archive NAME`` flags
  restrict the invocation to the named targets; an unknown or disabled name is
  rejected (exit code 2) with the list of selectable target names.
* The run UUID is read from the organised run directory's metadata
  (``<run_dir>/input/metadata/pypicongpu_runner.json``).
* The payload is the complete organised run directory, uploaded under
  ``runs/<run_uuid>/output/``: ``input/``, ``tbg/``,
  ``submission_information.txt``, ``link_results.sh``, ``.cwl_cache/`` and any
  other (including hidden) entries. ``.cwl_cache`` is included by default and
  can be excluded with ``--exclude .cwl_cache``. ``simOutput``/``link_results.sh``
  are no longer resolved to a separate payload root; they are uploaded as part
  of the run directory.
* Symbolic links (internal and escaping) are dereferenced: their target content
  is uploaded as a regular entry at the link's path, and directory links are
  recursed. Dangling links, symlink cycles, unreadable entries and special
  files (FIFO/socket/device) are rejected with a clear error. Hardlinks and
  sparse files count their logical ``st_size`` per included path.
* Each selected target gets its own upload plan from its own ``exclude``,
  ``max_total_size``, ``max_file_size`` and ``max_files`` settings, so
  different targets can select different payload trees and produce different
  manifests. The global CLI flags ``--max-total-size``, ``--max-file-size``,
  ``--max-files`` and repeatable ``--exclude PATTERN`` override those values
  for all selected targets for that invocation (``--exclude`` replaces each
  target's configured list when given). Excludes use fnmatch, are
  case-sensitive, ``*`` crosses ``/``, matching directories are pruned;
  leading ``/`` and ``..`` are rejected. No ``--include`` is provided.
* The size policy defaults are 10 GB total, 3 GB per file and 20,000 entries
  per target (``max_total_size``, ``max_file_size``, ``max_files`` in the
  target or the global CLI flags). A warning is logged at 80% of a limit;
  there are no prompts. All size-policy violations are collected and reported
  with the largest offenders and tuning hints.
* Policy preflight runs for all selected targets before anything is uploaded:
  if any target is rejected, the diagnostics for every rejected target are
  printed, the command exits with code 3, and no cache or repository is
  mutated for any target.
* ``--skip-oversized`` (CLI-only) skips only per-file violations and keeps the
  total and entry-count limits hard, re-checking them including the generated
  manifest.
* When the effective exclude list is non-empty or files are skipped, a
  deterministic ``.picongpu-upload-manifest.json`` is written at each
  target's ``runs/<run_uuid>/output/`` root containing the effective exclude
  patterns, excluded relative paths and skipped
  ``{path, size_bytes, limit_bytes, reason}`` entries; it counts toward the
  limits, and a payload entry with the same name is a collision error. No
  manifest is written when there are no excludes and no skips.
* ``--dry-run`` prints a per-target inventory (selected/excluded/skipped counts
  and bytes, largest files, extension breakdown) without accessing any archive
  repository or cache, and exits with 3 if any selected target would reject.
* Exit codes are 0 when all selected targets are published/already published
  (and for an accepted dry run), 1 for configuration/filesystem/git failures
  or any required target failure, 2 for argparse/usage errors (including an
  unknown or disabled ``--archive`` selection) and 3 for size-policy
  rejection. Policy rejection happens before any cache path, lock, clone,
  fetch or repository mutation. Failed ``required = false`` targets are logged
  as warnings and do not make the command exit nonzero.
* ``repository``, ``branch``, ``cache``, the annex remote/jobs settings and
  the output size policy keys come per target from the ``archive``
  configuration; the cache/lock/retry, origin, clean and credential-redaction
  rules are the same as for setup publishing.
* Text payloads use the plain git publisher; binary payloads use the
  git-annex route and its prerequisites described above (annex-enabled
  dataset, ``git-annex`` on ``PATH``, configured special remote, credentials
  in the environment for S3). Re-uploading identical content is idempotent and
  reports that the output is already published; changed content for the same
  run UUID is refused as a conflict. Errors fail the command with a nonzero
  exit status for required targets.

Setting Up a System Without a Preset
------------------------------------

If you want to run PIConGPU on a system
for which we do not provide a preset yet,
you have to describe its environment yourself.
The two building blocks are
the profile (see `Manually Configuring Profile Content`_ above)
and the submission parameters,
most notably

* ``tbg_submit``:
  the command that sends a job to your scheduler
  (e.g. ``sbatch`` on Slurm systems, ``bsub`` on LSF systems,
  or ``bash`` to simply execute the job on your machine), and
* ``tbg_tpl_file``:
  the template from which the batch script of your job is generated
  (the templates for the systems we ship with are found in
  ``etc/picongpu/<system>/`` of the installation).

In practice, the easiest way to get started is
to take a profile of a system that is similar to yours
(one of the ``*.profile.example`` files in ``etc/picongpu/<system>/`` of the installation)
and to adapt it to your system:

* the ``module``/``spack`` commands that make the right compilers and libraries available,
* ``PIC_BACKEND`` (``pic_backend``): the compute backend to compile for,
  see the profiles of the shipped systems for examples,
* the ``TBG_*`` variables
  (``TBG_SUBMIT``, ``TBG_TPLFILE``, ``TBG_partition``:
  mapped to ``tbg_submit``, ``tbg_tpl_file``, ``tbg_partition``), and
* your user information (``MY_NAME``, ``MY_MAIL``:
  mapped to ``author`` and ``email``).

You can then point the runtime configuration at your adapted profile
and set the submission parameters in your ``.picongpurc.toml`` file::

  preset = "bash"
  profile_path = "/path/to/my/adapted/profile"
  tbg_submit = "sbatch"
  tbg_tpl_file = "etc/picongpu/mysystem/gpu.tpl"
  tbg_partition = "gpu"
  author = "Your Name"
  email = "you@example.org"

(Choosing the ``bash`` preset here is just a convenient base;
it requires a ``pic_libs`` prefix for its dependencies, which can be
overridden like any other parameter;
any other parameters it sets that do not apply to your system
can be overridden the same way.)

We are continuously curating the library of presets,
and we kindly ask you to feed back your configuration files into our library
so that other users can run PIConGPU on your system out of the box.
