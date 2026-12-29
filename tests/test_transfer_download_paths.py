"""The transfer validators absolutize a relative local path.

A relative local path is resolved against the process's working directory before the
transfer, so the transfer target and the sha256 check agree on one file (a Globus
delivery lands against the local endpoint's root, not the CWD). Absolutizing never
resolves a symlink away: the upload guard still sees it.
"""


def test_download_validator_absolutizes_relative_path(tmp_path, monkeypatch):
    from agent.skills.transfer import _validate_local_path_for_download
    monkeypatch.chdir(tmp_path)
    (tmp_path / "some_run").mkdir()          # parent must exist (dest must not)
    p = _validate_local_path_for_download("some_run/out.txt")
    assert p.is_absolute(), f"download dest not absolutized: {p}"
    assert p == (tmp_path / "some_run" / "out.txt").resolve()


def test_upload_validator_absolutizes_relative_path(tmp_path, monkeypatch):
    from agent.skills import transfer
    # a real relative file to upload
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    f = tmp_path / "sub" / "art.txt"
    f.write_text("x")
    p = transfer._validate_local_path_for_upload("sub/art.txt", "globus")
    assert p.is_absolute(), f"upload src not absolutized: {p}"
    assert p == f.resolve()


def test_upload_validator_still_rejects_symlink_after_absolutize(tmp_path, monkeypatch):
    """Absolutizing must NOT resolve symlinks away — the redirect-attack guard
    still has to see the symlink."""
    from agent.skills.transfer import _validate_local_path_for_upload, TransferError
    monkeypatch.chdir(tmp_path)
    real = tmp_path / "real.txt"
    real.write_text("x")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    try:
        _validate_local_path_for_upload("link.txt", "globus")
        assert False, "symlink should have been rejected"
    except TransferError as e:
        assert "symlink" in str(e)
