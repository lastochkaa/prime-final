import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

GENERATOR = Path(__file__).parents[1] / "scripts" / "replay_schedule.py"


@pytest.fixture
def scheduler(tmp_path):
    root = tmp_path / "prime project %"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    copied = scripts / GENERATOR.name
    shutil.copyfile(GENERATOR, copied)

    def invoke(*args):
        return subprocess.run(
            [sys.executable, str(copied), *map(str, args), "--uv-path", sys.executable],
            cwd=tmp_path,
            capture_output=True,
            timeout=10,
        )

    return root, invoke


def test_launchd_defaults_to_daily_nine_without_delivery(scheduler):
    root, invoke = scheduler
    result = invoke("macos")
    assert result.returncode == 0, result.stderr
    job = plistlib.loads(result.stdout)
    assert job["Label"] == "ru.prime.replay"
    assert job["StartCalendarInterval"] == {"Hour": 9, "Minute": 0}
    assert "RunAtLoad" not in job
    assert job["WorkingDirectory"] == str(root)
    assert job["ProgramArguments"] == [
        str(Path(sys.executable).resolve()),
        "run",
        "--locked",
        "prime",
        "replay",
    ]
    assert not (root / "logs").exists()


def test_launchd_file_creates_log_directory_and_preserves_existing_file(scheduler):
    root, invoke = scheduler
    output = root / "LaunchAgents" / "ru.prime.replay.plist"
    flags = ["macos", "--at", "07:15", "--send", "--namespace", "production"]
    result = invoke(*flags, "--output", output)
    assert result.returncode == 0, result.stderr
    original = output.read_bytes()
    job = plistlib.loads(original)
    assert job["StartCalendarInterval"] == {"Hour": 7, "Minute": 15}
    assert job["ProgramArguments"][-3:] == ["--send", "--namespace", "production"]
    log_dir = root / "logs" / "scheduler"
    assert Path(job["StandardOutPath"]).parent == log_dir
    assert Path(job["StandardErrorPath"]).parent == log_dir
    assert log_dir.is_dir()
    assert invoke("macos", "--output", output).returncode == 1
    assert output.read_bytes() == original


def test_cron_quotes_paths_and_sets_log_and_offline_mode(scheduler):
    root, invoke = scheduler
    result = invoke("linux", "--at", "08:05", "--offline")
    assert result.returncode == 0, result.stderr
    line = result.stdout.decode("utf-8").strip()
    assert line.startswith("5 8 * * * ")
    assert r"\%" in line
    command = shlex.split(line.split(maxsplit=5)[5].replace(r"\%", "%"))
    assert command[:7] == [
        "cd",
        str(root),
        "&&",
        "/bin/mkdir",
        "-p",
        str(root / "logs" / "scheduler"),
        "&&",
    ]
    assert command[7:] == [
        str(Path(sys.executable).resolve()),
        "run",
        "--locked",
        "prime",
        "replay",
        "--offline",
        ">>",
        str(root / "logs" / "scheduler" / "linux-replay.log"),
        "2>&1",
    ]


@pytest.mark.parametrize("args", [("--at", "24:00"), ("--send", "--offline")])
def test_invalid_schedule_is_rejected(scheduler, args):
    _, invoke = scheduler
    result = invoke("macos", *args)
    assert result.returncode == 2
    assert not result.stdout
