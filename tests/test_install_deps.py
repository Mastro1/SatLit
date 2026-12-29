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
