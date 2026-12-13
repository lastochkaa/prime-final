import json
import os
import subprocess
import sys

import pytest


def invoke(project_dir, *arguments):
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PRIME_")
        and name not in {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "prime.cli",
            "--project-dir",
            str(project_dir),
            *arguments,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**environment, "PYTHONIOENCODING": "utf-8"},
        check=False,
    )


def test_check_creates_only_local_state_without_marking_days_processed(tmp_path):
    result = invoke(tmp_path, "check")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["local_check"] == "ok"
    assert data["network_checked"] is False
    assert data["storage"]["processed_days"] == 0
    assert (tmp_path / "data" / "monitor.sqlite3").exists()
    assert (tmp_path / "logs" / "prime.log").exists()


def test_periods_command_outputs_explicit_utc_without_initializing_database(tmp_path):
    result = invoke(tmp_path, "periods", "--date", "2026-08-24")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["day"]["start_inclusive"] == "2026-08-23T00:00:00+00:00"
    assert not (tmp_path / "data" / "monitor.sqlite3").exists()


def test_status_does_not_fabricate_processed_days(tmp_path):
    result = invoke(tmp_path, "status")
    assert result.returncode == 0
    assert json.loads(result.stdout)["storage_initialized"] is False


@pytest.mark.parametrize("day", ["2026-09-01", "not-a-date"])
def test_invalid_report_date_has_nonzero_exit_code(tmp_path, day):
    result = invoke(tmp_path, "periods", "--date", day)
    assert result.returncode != 0


def test_report_is_not_presented_as_implemented(tmp_path):
    result = invoke(tmp_path, "report", "--date", "2026-08-24")
    assert result.returncode != 0
