"""Checks that the installer uses uv and falls back to pip when uv fails. Offline."""
import subprocess

import pytest

import install


@pytest.mark.parametrize("broken", [None, "uv==", "-m uv"])
def test_uv_first_then_pip_fallback(monkeypatch, broken):
    calls = []

    def fake_run(cmd, total=0):
        line = " ".join(cmd)
        calls.append(line)
        if broken and broken in line:
            raise subprocess.CalledProcessError(2, cmd)

    monkeypatch.setattr(install, "run_quietly", fake_run)
    install.install_dependencies("py")

    assert calls[-1].endswith(f"-r {install.REQUIREMENTS}")
    assert ("-m uv" in calls[-1]) == (broken is None)


def test_pip_failure_is_reported(monkeypatch):
    def fail(cmd, total=0):
        raise subprocess.CalledProcessError(3, cmd)

    monkeypatch.setattr(install, "run_quietly", fail)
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
    def fail(cmd, total=0):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(install, "run_quietly", fail)
    with pytest.raises(SystemExit):
        install.main()
    assert install.INCOMPLETE.exists()

    monkeypatch.setattr(install, "run_quietly", lambda cmd, total=0: None)
    install.main()
    assert not install.INCOMPLETE.exists()


def test_existing_install_is_never_marked(monkeypatch, fake_venv):
    # An offline re-run of install.py must not stop a working app from starting.
    fake_venv.mkdir()

    def fail(cmd, total=0):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(install, "run_quietly", fail)
    with pytest.raises(SystemExit):
        install.main()
    assert not install.INCOMPLETE.exists()


def test_progress_follows_uv_output():
    lines = ["Resolved 4 packages in 1ms\n"]
    assert install.progress(lines, 0, 4, 0) == (0, "Preparing")
    lines += ["Downloading numpy (30.0MiB)\n", "Downloading pandas (10.0MiB)\n"]
    assert install.progress(lines, 0, 4, 0) == (0, "Downloading 40 MB")
    # Nothing finished yet: the estimate moves, but never reaches the install phase.
    assert 0 < install.progress(lines, 0, 4, 5)[0] < install.progress(lines, 0, 4, 9999)[0] <= 0.75
    lines += [" Downloaded numpy\n"]
    assert install.progress(lines, 0, 4, 0)[0] == pytest.approx(0.6)
    lines += [" Downloaded pandas\n", "Prepared 4 packages in 1s\n"]
    assert install.progress(lines, 0, 4, 9999)[0] == pytest.approx(0.8)
    assert install.progress(lines, 4, 4, 9999)[0] == pytest.approx(1)


def test_output_is_hidden_unless_the_command_fails(capfd):
    code = "import sys; print('details'); print('more', file=sys.stderr); sys.exit(int(sys.argv[1]))"
    install.run_quietly([install.sys.executable, "-c", code, "0"])
    assert capfd.readouterr() == ("", "")
    with pytest.raises(subprocess.CalledProcessError):
        install.run_quietly([install.sys.executable, "-c", code, "2"])
    shown = capfd.readouterr().err
    assert "details" in shown and "more" in shown
