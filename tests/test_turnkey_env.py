"""A frozen image runs on a cluster with a BARE command (no manual `export JAVA_HOME`),
and a GPU job can see its GPU. General to any JVM/GDAL/PROJ/R conda tool:

  - freeze bakes conda's activate.d env deltas (JAVA_HOME, GDAL_DATA, …) as ENV in
    the runtime image — the self-activating image otherwise skips activate.d, so
    `apptainer exec` sees no JAVA_HOME and a JVM gateway can't start.
  - the rendered pipeline's slurm profile runs apptainer with `--cleanenv` —
    apptainer passes HOST env vars into the container by default and they OVERRIDE
    the image ENV, so a login-node JAVA_HOME clobbers the baked one. `--cleanenv`
    makes the frozen environment the one that actually runs.
  - a stage that asks for a GPU is allocated one (`--gres`) AND has the driver bound
    in (`--nv`); a CPU stage carries neither.
"""
import pytest


# ---- bake conda activate.d env into the runtime image ----------------------

def test_emit_dockerfile_bakes_activation_env_vars():
    from agent.skills.container_build import emit_dockerfile, PixiEngine
    df = emit_dockerfile(
        "debian:bookworm-slim", engine=PixiEngine("linux/amd64"),
        has_env_layer=True, longtail_steps=[],
        activation_env={
            "JAVA_HOME": "/work/.pixi/envs/default/lib/jvm",
            "GDAL_DATA": "/work/.pixi/envs/default/share/gdal",
        })
    assert 'ENV JAVA_HOME="/work/.pixi/envs/default/lib/jvm"' in df
    assert 'ENV GDAL_DATA="/work/.pixi/envs/default/share/gdal"' in df
    # baked in the RUNTIME stage (after the second FROM), not the builder
    runtime = df.split("FROM ")[-1]
    assert "ENV JAVA_HOME=" in runtime


def test_emit_dockerfile_no_activation_env_is_a_noop():
    from agent.skills.container_build import emit_dockerfile, PixiEngine
    df = emit_dockerfile(
        "debian:bookworm-slim", engine=PixiEngine("linux/amd64"),
        has_env_layer=True, longtail_steps=[], activation_env=None)
    assert "activate.d env deltas" not in df


def test_capture_activation_env_filters_to_prefix_and_path():
    """The capture keeps (a) vars pointing INTO the env prefix and (b) PATH; it
    drops volatile/unrelated host vars. Exercised via a fake exec so no container
    is needed."""
    from agent.skills.container_build import ContainerBuild, PixiEngine
    cb = ContainerBuild.__new__(ContainerBuild)
    cb.engine = PixiEngine("linux/amd64")
    cb.has_env_layer = True
    cb.cid = "fake"
    ep = cb.engine.env_prefix()
    fake_env = "\n".join([
        f"JAVA_HOME={ep}/lib/jvm",          # keep (points into prefix)
        f"GDAL_DATA={ep}/share/gdal",       # keep
        f"PATH={ep}/bin:/usr/bin",          # keep (PATH)
        "HOME=/root",                        # drop (volatile, not in prefix)
        "CONDA_PREFIX=" + ep,               # drop (handled by runtime_lines)
        "PIXI_PROJECT_ROOT=/work",          # drop (PIXI_)
        "LANG=C.UTF-8",                      # drop (not in prefix)
    ])
    cb.exec = lambda *a, **k: {"returncode": 0, "stdout": fake_env, "stderr": ""}
    got = cb.capture_activation_env()
    assert got.get("JAVA_HOME") == f"{ep}/lib/jvm"
    assert got.get("GDAL_DATA") == f"{ep}/share/gdal"
    assert "PATH" in got
    assert "HOME" not in got and "CONDA_PREFIX" not in got
    assert "PIXI_PROJECT_ROOT" not in got and "LANG" not in got


# ---- the rendered slurm profile: --cleanenv, and --gres with --nv ------------

_GPU_ENV = {"name": "hpc", "type": "ssh",
            "slurm": {"account": "acct", "partition": "general",
                      "gpu": {"partition": "gpu", "qos": "gpu_access"}}}


@pytest.mark.parametrize("gpus", [0, 1, 4])
def test_gres_and_nv_agree_about_whether_this_is_a_gpu_stage(gpus):
    """One decision, read twice. If the header allocates a device the container must
    bind it (`--nv`: without it the tool sees /dev/nvidia0 but cannot load the driver,
    so it falls back to CPU or dies in dlopen), and a CPU stage must not carry `--nv`
    (on a node with no NVIDIA driver it is an error, not a no-op). Either way the
    container runs with `--cleanenv`, so the host's environment never overrides the
    image's own."""
    from pipeline_fixtures import rnaseq_record
    from agent.skills.pipeline_render_nextflow import render_nextflow
    sized = {"hisat2": {"cpus": 2, "mem": "8G", "time": "1:00:00",
                        **({"gpus": gpus} if gpus else {})}}
    cfg = render_nextflow(rnaseq_record(sized=sized), env=_GPU_ENV)["nextflow.config"]
    allocates = "--gres=gpu:" in cfg
    binds = "--nv" in cfg
    assert allocates == binds == bool(gpus), (
        f"gpus={gpus}: header allocates={allocates}, container binds={binds}")
    assert "apptainer.runOptions = '--cleanenv'" in cfg
