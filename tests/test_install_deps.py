"""Checks that the installer uses uv and falls back to pip when uv fails. Offline."""
import subprocess

import pytest

import install


@pytest.mark.parametrize("broken", [None, "uv==", "-m uv"])
def test_uv_first_then_pip_fallback(monkeypatch, broken):
    calls = []

    def fake_run(cmd, check):
        line = " ".join(cmd)
        calls.append(line)
        if broken and broken in line:
            raise subprocess.CalledProcessError(2, cmd)

    monkeypatch.setattr(install.subprocess, "run", fake_run)
    install.install_dependencies("py")

    assert calls[-1].endswith(f"-r {install.REQUIREMENTS}")
    assert ("-m uv" in calls[-1]) == (broken is None)


def test_pip_failure_is_reported(monkeypatch):
    def fail(cmd, check):
        raise subprocess.CalledProcessError(3, cmd)

    monkeypatch.setattr(install.subprocess, "run", fail)
    monkeypatch.setattr(install.sys, "argv", ["install.py", "--sync-deps"])
    with pytest.raises(SystemExit) as e:
        install.main()
    assert e.value.code == 3


@pytest.fixture
def fake_venv(monkeypatch, tmp_path):
    venv = tmp_path / ".venv"
    monkeypatch.setattr(install, "VENV_DIR", venv)
    monkeypatch.setattr(install, "INCOMPLETE", venv / ".install-incomplete")
    monkeypatch.setattr(install.sys, "argv", ["install.py"])
    return venv


def test_first_install_is_marked_until_it_succeeds(monkeypatch, fake_venv):
    def fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(install.subprocess, "run", fail)
    with pytest.raises(SystemExit):
        install.main()
    assert install.INCOMPLETE.exists()

    monkeypatch.setattr(install.subprocess, "run", lambda cmd, **kwargs: None)
    install.main()
    assert not install.INCOMPLETE.exists()


def test_existing_install_is_never_marked(monkeypatch, fake_venv):
    # An offline re-run of install.py must not stop a working app from starting.
    fake_venv.mkdir()

    def fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(install.subprocess, "run", fail)
    with pytest.raises(SystemExit):
        install.main()
    assert not install.INCOMPLETE.exists()
