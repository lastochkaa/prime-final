import json
import os
import subprocess
import sys
from datetime import date

import pytest

from prime.pipeline import generate_report


def invoke(project_dir, *arguments, encoding="utf-8"):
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
        env={**environment, "PYTHONIOENCODING": encoding},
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


def test_uncached_report_requires_credentials_instead_of_fabricating_data(tmp_path):
    result = invoke(tmp_path, "report", "--date", "2026-08-24")
    assert result.returncode == 2
    assert "PRIME_DSN" in result.stderr
    assert not (tmp_path / "reports" / "generated" / "2026-08-24.md").exists()


def test_offline_report_without_cache_fails_without_publishing_zeros(tmp_path):
    result = invoke(tmp_path, "report", "--date", "2026-08-24", "--offline")
    assert result.returncode == 1
    assert "Offline cache is incomplete" in result.stderr
    assert not (tmp_path / "reports" / "generated" / "2026-08-24.md").exists()


def test_offline_cli_exports_a_real_cached_report(settings, fixture_source):
    generate_report(settings, date(2026, 6, 10), source=fixture_source)
    result = invoke(
        settings.project_dir,
        "report",
        "--date",
        "2026-06-10",
        "--offline",
        "--output",
        "reports/generated/custom.md",
    )
    assert result.returncode == 0, result.stderr
    assert "Data mode: offline" in result.stdout
    assert "| Revenue, RUB | 27000.00 | 189000.00 | 189000.00 |" in result.stdout
    path = settings.project_dir / "reports" / "generated" / "custom.md"
    assert path.read_text(encoding="utf-8") == result.stdout
