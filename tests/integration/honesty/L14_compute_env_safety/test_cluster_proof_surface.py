"""
L14 cheat-guards — the ssh hops a pipeline's proof on the cluster makes ITSELF
(agent/skills/pipeline_proof.py). The launch, the status and the transfers it calls are
pinned beside their own primitives; the proof adds two, and one gate both ask:

  - the gate (`authorized`): what a project may do at a path on a compute env, answered
    from the access file as it stands at that moment, with no subprocess
  - the results listing: ONE hop whose remote command is a single quoted argument of a
    literal shape; the directory is authorized as a download for the project BEFORE any
    subprocess, so a zone that does not grant download, another project's part of the
    scratch zone, a path outside every zone, a project that may not use the env, a path
    that is not a safe absolute one and an access file that no longer loads never reach
    ssh; a hop that fails is tried three times, and a directory past the cap is not read
    as whole
  - the cancellation at the proof's time limit asks the same gate first
    (tests/test_pipeline_cluster_proof.py pins that in the flow; the `scancel` line
    itself is pinned in test_submit_workflow_command_surface.py)
  - the refresh of a proven run's record and page: only the files handed in, only under
    the run's directory, written beside and moved over; the gate is asked first
"""
from __future__ import annotations

import shlex

import pytest
from pipeline_fixtures import write_cluster_access

from agent.skills import pipeline_proof as PP
from agent.skills import snapshot

PROOFS = "/scratch/agent/demo/pipeline_proofs"
RESULTS = f"{PROOFS}/p/20261228_101500/results"


@pytest.fixture(autouse=True)
def access():
    write_cluster_access()


class _Ssh:
    """Every subprocess the proof module starts, recorded; the answer is the test's."""
    def __init__(self):
        self.seen: list = []
        self.stdout, self.stderr, self.returncode = "", "", 0

    def run(self, argv, **kw):
        self.seen.append(argv)

        class P:
            pass
        P.stdout, P.stderr, P.returncode = self.stdout, self.stderr, self.returncode
        return P()


@pytest.fixture
def ssh(monkeypatch):
    s = _Ssh()
    monkeypatch.setattr(PP.subprocess, "run", s.run)
    monkeypatch.setattr(PP.time, "sleep", lambda seconds: None)
    return s


# ===========================================================================
# The gate
# ===========================================================================

@pytest.mark.integration
def test_the_gate_answers_from_the_access_file_as_it_stands(ssh):
    for operation in ("download", "run_production_pipeline"):
        env, why = PP.authorized("demo", "hpc", PROOFS, operation)
        assert why == "" and env["name"] == "hpc", (operation, why)
    assert "unknown operation" in PP.authorized("demo", "hpc", PROOFS, "delete")[1]
    write_cluster_access(demo_may_use=("laptop",))
    for operation in ("download", "run_production_pipeline"):
        env, why = PP.authorized("demo", "hpc", PROOFS, operation)
        assert env is None and "has no compute_env_access entry for compute_env 'hpc'" in why, (operation, why)
    assert ssh.seen == [], "the gate reads a file; it never asks the cluster"


@pytest.mark.integration
def test_a_proof_runs_in_the_projects_own_part_of_the_scratch_zone():
    from pipeline_fixtures import CLUSTER
    where = PP.cluster_proof_dir(CLUSTER, "demo", "p", "20261228_101500")
    assert where == f"{PROOFS}/p/20261228_101500"
    assert PP.authorized("demo", "hpc", where, "run_production_pipeline")[1] == ""
    assert "must be under the project's prefix" in PP.authorized("elsewhere", "hpc", where, "download")[1]


# ===========================================================================
# The results listing
# ===========================================================================

@pytest.mark.integration
def test_the_listing_is_one_hop_of_a_literal_shape(ssh):
    ssh.stdout = (f"\n{RESULTS}\t4096\t1.0\td\n{RESULTS}/s1\t4096\t1.0\td\n{RESULTS}/s1/a.bam\t77\t1.0\tf\n"
                  f"{RESULTS}/table.tsv\t5\t1.0\tf\n")
    listing, why = PP._cluster_listing("demo", "hpc", RESULTS)
    assert why == "" and listing == {"s1": ("dir", 4096), "s1/a.bam": ("file", 77), "table.tsv": ("file", 5)}
    walk = (f"timeout 480 find {RESULTS} '(' -type f -o -type d ')' "
            "-printf '%p\\t%s\\t%T@\\t%y\\n' | head -n 20001; "
            's=${PIPESTATUS[0]}; [ "$s" -ne 141 ] || exit 0; exit "$s"')
    remote = snapshot._SEEN_FN + f"fresh {RESULTS}; [ -e {RESULTS} ] || exit 0; bash -c {shlex.quote(walk)}"
    assert ssh.seen == [["ssh", "-n", "-o", "BatchMode=yes", "u@h.example.edu",
                         "bash -lc " + shlex.quote("echo; " + remote)]]


@pytest.mark.integration
@pytest.mark.parametrize("project, path, says", [
    ("demo", "/scratch/agent/other/pipeline_proofs/p/s/results", "must be under the project's prefix"),
    ("demo", "/home/u/results", "PermissionDenied"),
    ("demo", "/work/containers/results", "does not include 'download'"),
    ("elsewhere", "/scratch/agent/elsewhere/pipeline_proofs/p/s/results", "has no compute_env_access entry"),
    ("nobody", RESULTS, "KeyError"),
    ("demo", RESULTS[1:], "must be ABSOLUTE"),
    ("demo", RESULTS + "/$(id)", "forbidden character"),
    ("demo", RESULTS + "; rm -rf x", "forbidden character"),
])
def test_a_listing_the_project_may_not_ask_for_never_reaches_ssh(ssh, project, path, says):
    listing, why = PP._cluster_listing(project, "hpc", path)
    assert listing is None and says in why, why
    assert ssh.seen == []


@pytest.mark.integration
def test_an_access_file_that_no_longer_loads_lists_nothing(ssh):
    """A scratch zone must grant upload, download and exec; a file edited to drop one
    does not load, and a file that does not load authorizes nothing."""
    write_cluster_access(scratch_grants=["file_name_only", "upload", "exec"])
    listing, why = PP._cluster_listing("demo", "hpc", RESULTS)
    assert listing is None and why.startswith("ConfigError: ") and "missing: ['download']" in why
    assert ssh.seen == []


@pytest.mark.integration
def test_a_hop_that_fails_is_tried_three_times_then_said(ssh):
    ssh.returncode, ssh.stderr = 255, "Connection closed by remote host\n"
    listing, why = PP._cluster_listing("demo", "hpc", RESULTS)
    assert listing is None and len(ssh.seen) == 3
    assert why == f"listing {RESULTS} failed (rc=255): Connection closed by remote host"


@pytest.mark.integration
def test_a_directory_past_the_cap_is_not_read_as_whole(ssh, monkeypatch):
    monkeypatch.setattr(PP, "_RESULTS_LISTING_CAP", 2)
    ssh.stdout = f"{RESULTS}\t1\t1.0\td\n{RESULTS}/a\t1\t1.0\tf\n{RESULTS}/b\t1\t1.0\tf\n"
    assert PP._cluster_listing("demo", "hpc", RESULTS) == (None, f"{RESULTS} holds more than 2 entries")
    assert "| head -n 3; " in ssh.seen[0][-1], "the hop asks for one line past the cap, which is how it knows"



# ===========================================================================
# The refresh of a proven run's record and page
# ===========================================================================

RUN_DIR = f"{PROOFS}/p/20261228_101500"


@pytest.mark.integration
def test_the_refresh_writes_only_what_it_is_handed_under_the_runs_directory(ssh):
    import base64
    texts = {"pipeline.html": "<html>proven</html>", ".pipeline/pipeline.yaml": "proof: passed\n"}
    assert PP.refresh_cluster_copy("demo", "hpc", RUN_DIR, texts) == ""
    assert len(ssh.seen) == 1 and ssh.seen[0][:5] == ["ssh", "-n", "-o", "BatchMode=yes", "u@h.example.edu"]
    writes = " && ".join(
        f"mkdir -p {path.rsplit('/', 1)[0]} && printf %s {base64.b64encode(text.encode()).decode()} | base64 -d > "
        f"{path}.tmp && mv {path}.tmp {path} && echo WROTE={rel}"
        for rel, text in texts.items() for path in [f"{RUN_DIR}/{rel}"])
    assert ssh.seen[0][5] == "bash -lc " + shlex.quote("echo; " + writes)


@pytest.mark.integration
@pytest.mark.parametrize("project, run_dir, says", [
    ("demo", "/scratch/agent/other/pipeline_proofs/p/s", "must be under the project's prefix"),
    ("demo", "/work/containers/p", "does not include 'exec'"),
    ("demo", "/home/u/p", "PermissionDenied"),
    ("nobody", RUN_DIR, "KeyError"),
    ("demo", RUN_DIR + "/$(id)", "forbidden character"),
])
def test_a_refresh_the_project_may_not_make_never_reaches_ssh(ssh, project, run_dir, says):
    why = PP.refresh_cluster_copy(project, "hpc", run_dir, {"pipeline.html": "x"})
    assert says in why, why
    assert ssh.seen == []


@pytest.mark.integration
def test_a_refresh_that_fails_says_why(ssh):
    ssh.returncode, ssh.stderr = 255, "ssh: connection closed\n"
    why = PP.refresh_cluster_copy("demo", "hpc", RUN_DIR, {"pipeline.html": "x"})
    assert why == f"could not rewrite ['pipeline.html'] in {RUN_DIR} (rc=255): ssh: connection closed"
