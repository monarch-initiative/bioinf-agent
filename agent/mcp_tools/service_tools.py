"""service_tools — service lifecycle + GPU probe.

start_service / stop_service / check_service_health manage the long-running
companions a tool may need while it is tried out in a host conda env (Redis,
Postgres, Spark, web servers). A built pipeline starts no service: a stage that
needs one starts it in its own command.

check_gpu is the read-only NVIDIA probe used by the agent and by freeze() to
decide whether to install GPU deps. Sits here because it's the same "is this
host capable?" family.
"""
from __future__ import annotations

import subprocess

# IMPORT-BINDING: see workflow_tools.py — singletons go through `_ms.X`
# so test monkeypatching on mcp_server reaches us.
from agent import mcp_server as _ms
from agent.mcp_server import mcp  # FastMCP app, never monkeypatched


@mcp.tool()
def check_gpu() -> dict:
    """Check if an NVIDIA GPU is available for GPU-accelerated tools.

    Returns differ by outcome:
      Available:    {available: True, gpus: [{name, driver_version, memory_mb}, ...], cuda_version}
      Unavailable:  {available: False, reason: "<why>", fallback: "Use CPU mode for testing"}

    Use the `available` field to decide whether to install GPU deps and to set
    `runtime_environment.gpu_required` on the spec. If False, fall back to CPU
    mode (most tools expose `--device cpu`)."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,driver_version,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
    except FileNotFoundError:
        return {"available": False, "reason": "nvidia-smi not found", "fallback": "Use CPU mode for testing"}
    if r.returncode != 0:
        return {"available": False, "reason": r.stderr.strip()[:200], "fallback": "Use CPU mode for testing"}

    gpus = []
    for line in r.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            gpus.append({"name": parts[0], "driver_version": parts[1], "memory_mb": parts[2]})

    # Extract CUDA version from nvidia-smi header line
    header = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=10)
    cuda_ver = ""
    for ln in header.stdout.splitlines():
        if "CUDA Version:" in ln:
            cuda_ver = ln.split("CUDA Version:")[-1].strip().split()[0]
            break

    return {"available": bool(gpus), "gpus": gpus, "cuda_version": cuda_ver}


@mcp.tool()
def start_service(
    env_name: str,
    service_name: str,
    start_command: str,
    health_check_command: str,
    health_check_timeout_seconds: int = 30,
    working_dir: str = "",
    env_vars: dict[str, str] = {},
) -> dict:
    """Start a background service (web server, database, Spark, cache, …) inside
    a host conda env. Polls health_check_command until healthy or timeout.

    For trying a service-dependent tool out before its env is frozen. Nothing is
    recorded, and a built pipeline starts no service.

    Returns: {success, pid, log}.
    """
    return _ms._env_mgr.start_service(
        env_name, service_name, start_command, health_check_command,
        health_check_timeout_seconds=health_check_timeout_seconds,
        working_dir=working_dir or None,
        env_vars=env_vars or None,
    )


@mcp.tool()
def stop_service(
    env_name: str,
    service_name: str,
    stop_command: str = "",
) -> dict:
    """Stop a background service started with start_service.
    Prefers stop_command if provided; falls back to killing by PID file."""
    return _ms._env_mgr.stop_service(env_name, service_name, stop_command=stop_command)


@mcp.tool()
def check_service_health(
    env_name: str,
    health_check_command: str,
    working_dir: str = "",
) -> dict:
    """Run a health-check command to verify a background service is responding.
    Returns: healthy (bool), returncode, stdout, stderr."""
    return _ms._env_mgr.check_service_health(env_name, health_check_command, working_dir=working_dir or None)
