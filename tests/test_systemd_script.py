import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "start" / "systemd.sh"


@pytest.fixture
def installation(tmp_path):
    if sys.platform != "linux" or not shutil.which("bash"):
        pytest.skip("The systemd installer requires Linux and Bash")
    root = tmp_path / "project with spaces %n"
    script = root / "start" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit 99\n")
    python.chmod(0o755)
    return script, tmp_path / "config"


def generate(installation, *args):
    script, config = installation
    return subprocess.run(
        ["bash", script, *args],
        cwd=config.parent,
        env={**os.environ, "XDG_CONFIG_HOME": str(config)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("choice", "services"),
    [
        ("mila", {"mila.service": "main.py"}),
        ("observatory", {"mila-observatory.service": "-m Mila_observatory.server"}),
        ("both", {"mila.service": "main.py", "mila-observatory.service": "-m Mila_observatory.server"}),
    ],
)
def test_generates_selected_units(installation, choice, services):
    script, config = installation
    unit_dir = config / "systemd/user"
    project = str(script.parents[1]).replace("%", "%%")
    result = generate(installation, choice)
    assert result.returncode == 0, result.stderr
    assert {unit.name for unit in unit_dir.iterdir()} == services.keys()
    for service, arguments in services.items():
        unit = (unit_dir / service).read_text()
        assert f"WorkingDirectory={project}/\n" in unit
        assert f'ExecStart=":{project}/.venv/bin/python" -u {arguments}\n' in unit
        assert "WantedBy=default.target\n" in unit
    assert f"systemctl --user enable --now {' '.join(services)}\n" in result.stdout


def test_regenerates_only_selected_unit(installation):
    _, config = installation
    assert generate(installation, "both").returncode == 0
    unit_dir = config / "systemd/user"
    mila = unit_dir / "mila.service"
    observatory = unit_dir / "mila-observatory.service"
    mila.write_text("obsolete")
    observatory.write_text("untouched")
    assert generate(installation, "mila").returncode == 0
    assert "main.py" in mila.read_text()
    assert observatory.read_text() == "untouched"


@pytest.mark.parametrize("args", [(), ("invalid",)])
def test_rejects_missing_or_invalid_choice(installation, args):
    _, config = installation
    assert generate(installation, *args).returncode != 0
    assert not config.exists()
