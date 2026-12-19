import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts"
POWERSHELL = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(
    os.name != "nt" or not POWERSHELL, reason="Windows PowerShell integration"
)


def invoke(script, *args, cwd=None):
    return subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPTS / script),
            *map(str, args),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        timeout=30,
    )


@pytest.fixture
def fake_project(tmp_path):
    root = tmp_path / "project with spaces"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='fixture'\n")
    uv = root / "fake uv.cmd"
    uv.write_text("@echo off\necho args=%*\necho cwd=%CD%\nexit /b 7\n")
    return root, uv


def test_preview_neither_executes_nor_creates_logs(fake_project):
    root, uv = fake_project
    result = invoke("run-replay.ps1", "-ProjectDir", root, "-UvPath", uv, "-Preview")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["arguments"] == ["run", "--locked", "prime", "replay"]
    assert data["telegram_send"] is False
    assert data["executed"] is False
    assert not (root / "logs").exists()


def test_preview_defaults_to_script_project_even_from_other_directory(
    fake_project, tmp_path
):
    _, uv = fake_project
    result = invoke("run-replay.ps1", "-UvPath", uv, "-Preview", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert Path(json.loads(result.stdout)["project_dir"]) == SCRIPTS.parent


def test_send_is_explicit_and_namespace_is_preserved(fake_project):
    root, uv = fake_project
    result = invoke(
        "run-replay.ps1",
        "-ProjectDir",
        root,
        "-UvPath",
        uv,
        "-Send",
        "-Namespace",
        "production",
        "-Preview",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["arguments"][-3:] == [
        "--send",
        "--namespace",
        "production",
    ]


def test_wrapper_uses_correct_directory_logs_and_preserves_exit_code(
    fake_project, tmp_path
):
    root, uv = fake_project
    result = invoke(
        "run-replay.ps1", "-ProjectDir", root, "-UvPath", uv, "-Offline", cwd=tmp_path
    )
    assert result.returncode == 7, result.stdout + result.stderr
    logs = list((root / "logs/scheduler").glob("*.log"))
    assert len(logs) == 1
    content = logs[0].read_text(encoding="utf-8-sig")
    assert "run --locked prime replay --offline" in content
    assert "exit_code=7" in content
    assert "cwd=" in content
    assert "project with spaces" in content
    assert not (tmp_path / "logs").exists()


def test_offline_send_rejected_without_executing(fake_project):
    root, uv = fake_project
    result = invoke(
        "run-replay.ps1", "-ProjectDir", root, "-UvPath", uv, "-Offline", "-Send"
    )
    assert result.returncode == 1
    assert not (root / "logs").exists()


def test_registration_whatif_does_not_register_any_task(fake_project):
    _, uv = fake_project
    result = invoke(
        "register-replay-task.ps1",
        "-UvPath",
        uv,
        "-Send",
        "-Namespace",
        "test",
        "-AtTime",
        "09:00",
        "-WhatIf",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Telegram=True" in result.stdout


def test_registration_rejects_invalid_time_before_any_action(fake_project):
    _, uv = fake_project
    result = invoke(
        "register-replay-task.ps1", "-UvPath", uv, "-AtTime", "25:00", "-WhatIf"
    )
    assert result.returncode != 0


@pytest.mark.parametrize("exit_code", [0, 1, 2])
def test_native_stderr_is_logged_without_losing_exit_code(fake_project, exit_code):
    root, uv = fake_project
    uv.write_text(
        "@echo off\necho fixture error 1>&2\necho fixture result\n"
        f"exit /b {exit_code}\n"
    )
    result = invoke("run-replay.ps1", "-ProjectDir", root, "-UvPath", uv)
    assert result.returncode == exit_code, result.stdout + result.stderr
    content = next((root / "logs/scheduler").glob("*.log")).read_text(
        encoding="utf-8-sig"
    )
    assert "fixture error" in content
    assert "fixture result" in content


def test_registration_rejects_offline_delivery_even_with_whatif(fake_project):
    _, uv = fake_project
    result = invoke(
        "register-replay-task.ps1", "-UvPath", uv, "-Send", "-Offline", "-WhatIf"
    )
    assert result.returncode != 0
