"""mcp_tools — submodules that register MCP tools on the bioinf-agent FastMCP app.

Each submodule imports `mcp`, `config`, and the skill singletons from
`agent.mcp_server` and registers its `@mcp.tool()`-decorated functions as a
side effect of being imported.

The split is by THEME (see CLAUDE.md), not arbitrary. The themes:

  env_tools           — search_package, resolve_tool, create_conda_env, the install
                        primitives (one per ecosystem), synth_fetch / synth_build,
                        run_install_command
  run_tools           — run_in_env / verify_installation (a command in a host conda
                        env, before the freeze)
  freeze_tools        — freeze, freeze_from_image, build_env_from_authors_recipe,
                        inspect_image, verify_env_recipe
                        (the frozen environment)
  workflow_tools      — the install draft (start/show/patch/discard) +
                        fetch_r_package_deps + list_installed_pipelines
  intent_tools        — interpret_request (the typed front door)
  data_tools          — add_core_*, add_phenopacket, phenopacket_to_vcf,
                        list_available_resources, download_reference_database,
                        acquire_reference_via_recipe, install_pipeline_brief
                        (test-data + reference-data acquisition)
  service_tools       — start_service / stop_service / check_service_health / check_gpu
                        (service lifecycle + GPU probe)
  jobs_tools          — run_in_background / check_job / cancel_job / list_jobs
                        (JobManager surface for long tool calls)
  observability_tools — agent_status + snapshot_project
                        (pure-read snapshot surfaces — "where am I?" + cluster)
  pipeline_tools      — run_command (one command line in a frozen environment) +
                        build_pipeline (a written description → a Nextflow directory,
                        proven by one run over its example rows)
  bridge_tools        — upload / download (the transfer surface) +
                        stage_apptainer_image / run_production_pipeline /
                        cluster_* / globus_task_status
                        (the HPC bridge actuators — sibling to observability;
                        same permission gate, same ControlMaster pattern, bytes
                        move both directions with sha256 round-trip)

ALL helpers, types (StrList/OptStrList), and skill singletons live in
`agent.mcp_server` — submodules import what they need from there. This keeps
the re-export surface (tests / the detached job_runner, which resolves a
backgrounded tool with `getattr(agent.mcp_server, name)`) trivially
preserved: `from agent.mcp_server import freeze` still resolves because the
tool functions are re-exported there after `from . import mcp_tools` fires.

The circular import is safe — by the time `mcp_server.py` triggers this
package import (at the BOTTOM of the file), every name a submodule needs from
mcp_server (mcp, config, singletons, helpers) is already bound. Python's
partial-module handling gives the submodules the bound names. Adding a new
submodule is one line below.
"""
from __future__ import annotations

# Submodule imports register `@mcp.tool()` decorators as a side effect.
# Adding a submodule: one line here + its re-export at the bottom of mcp_server.py.
from . import bridge_tools         # noqa: F401  (upload, download, stage_apptainer_image, run_production_pipeline, cluster_job_status, cluster_module_avail, cluster_partitions, globus_task_status)
from . import data_tools           # noqa: F401  (download_reference_database, acquire_reference_via_recipe, list_available_resources, add_core_test_data, add_core_pod5_data, add_phenopacket, phenopacket_to_vcf, install_pipeline_brief)
from . import env_tools            # noqa: F401  (search_package, resolve_tool, create_conda_env, install_conda_packages, install_git_repo, synth_fetch, synth_build, install_release_binary, install_perl_package, install_cargo_tool, install_go_tool, install_jar_tool, install_r_package, install_pip_package, run_install_command)
from . import freeze_tools         # noqa: F401  (freeze, freeze_from_image, build_env_from_authors_recipe, inspect_image, verify_env_recipe)
from . import intent_tools         # noqa: F401  (interpret_request)
from . import jobs_tools           # noqa: F401  (run_in_background, check_job, cancel_job, list_jobs)
from . import observability_tools  # noqa: F401  (agent_status, snapshot_project)
from . import pipeline_tools       # noqa: F401  (run_command, build_pipeline)
from . import run_tools            # noqa: F401  (verify_installation, run_in_env)
from . import service_tools        # noqa: F401  (check_gpu, start_service, stop_service, check_service_health)
from . import workflow_tools       # noqa: F401  (list_installed_pipelines, fetch_r_package_deps, start_pipeline, discard_pipeline_draft, show_pipeline_draft, patch_pipeline)


# Every tool is registered by now, so the routing notes can be composed onto the ones
# that need them. LAST LINE ON PURPOSE — a guardrail appended before its tool exists
# reaches nothing, and reaching nothing is silent. See agent/skills/tool_surface.py for
# why the notes are generated from data rather than written into 11 docstrings.
from agent.mcp_server import mcp as _mcp  # noqa: E402
from agent.skills import tool_surface as _tool_surface  # noqa: E402

_tool_surface.apply_to(_mcp)
