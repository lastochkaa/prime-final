import json
import logging
import sys
from pathlib import Path

import pytest

from prime.config import ConfigurationError, load_settings
from prime.logging_setup import RedactingFormatter

SETTING_NAMES = (
    "PRIME_DSN",
    "PRIME_SCHEMA",
    "PRIME_TIMEZONE",
    "PRIME_HISTORY_START",
    "PRIME_HISTORY_END",
    "PRIME_REPLAY_START",
    "PRIME_DATA_DIR",
    "PRIME_LOG_DIR",
    "PRIME_DB_PATH",
    "PRIME_ALERT_CANCEL_INCREASE",
    "PRIME_ALERT_FAILURE_INCREASE_BPS",
    "PRIME_ALERT_REVENUE_DROP_PERCENT",
    "PRIME_VOLUME_MIN_RATIO",
    "PRIME_VOLUME_MIN_SAMPLES",
    "PRIME_EXPECTED_LAST_HOUR",
    "PRIME_COVERAGE_MIN_EVENTS",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_defaults_work_without_any_credentials(tmp_path):
    settings = load_settings(tmp_path)
    assert settings.timezone == "UTC"
    assert settings.db_path == tmp_path / "data" / "monitor.sqlite3"
    assert not settings.postgres_dsn
    assert not settings.public_summary()["postgres_configured"]


def test_reads_only_explicit_project_env_not_parent_env(tmp_path):
    (tmp_path / ".env").write_text("PRIME_SCHEMA=parent_secret\n", encoding="utf-8")
    child = tmp_path / "child"
    child.mkdir()
    assert load_settings(child).schema == "prime"


def test_environment_overrides_dotenv_and_paths_are_project_relative(
    tmp_path, monkeypatch
):
    (tmp_path / ".env").write_text(
        "PRIME_SCHEMA=from_file\nPRIME_DB_PATH=runtime/test.sqlite3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PRIME_SCHEMA", "from_environment")
    settings = load_settings(tmp_path)
    assert settings.schema == "from_environment"
    assert settings.db_path == tmp_path / "runtime" / "test.sqlite3"


@pytest.mark.parametrize(
    "line",
    [
        "PRIME_SCHEMA=prime;DROP TABLE clients",
        "PRIME_TIMEZONE=Europe/Moscow",
        "PRIME_REPLAY_START=not-a-date",
        "PRIME_REPLAY_START=2026-09-01",
        "PRIME_HISTORY_START=2026-09-01",
        "PRIME_DSN=mysql://user:secret@example/db",
        "PRIME_VOLUME_MIN_RATIO=nan",
        "PRIME_VOLUME_MIN_SAMPLES=0",
        "PRIME_EXPECTED_LAST_HOUR=24",
        "PRIME_COVERAGE_MIN_EVENTS=zero",
    ],
)
def test_invalid_settings_fail_without_echoing_values(tmp_path, line):
    (tmp_path / ".env").write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ConfigurationError) as caught:
        load_settings(tmp_path)
    assert line.split("=", 1)[1] not in str(caught.value)


def test_settings_repr_and_summary_do_not_contain_secrets(tmp_path):
    dsn = "postgresql+psycopg://student:secret-pass@example/prime"
    token = "123456:example-token"
    (tmp_path / ".env").write_text(
        f"PRIME_DSN={dsn}\nTELEGRAM_BOT_TOKEN={token}\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path)
    summary = json.dumps(settings.public_summary())
    for secret in (dsn, token, "secret-pass"):
        assert secret not in repr(settings)
        assert secret not in summary


def test_formatter_redacts_dsn_token_url_and_traceback():
    formatter = RedactingFormatter(("private-token", "private-password"))
    try:
        raise RuntimeError(
            "postgresql+psycopg://user:private-password@host/db "
            "https://api.telegram.org/botprivate-token/sendMessage "
            "password=private-password"
        )
    except RuntimeError:
        record = logging.LogRecord(
            "prime.test",
            logging.ERROR,
            str(Path(__file__)),
            1,
            "Request failed %s",
            ("private-token",),
            sys.exc_info(),
        )
    output = formatter.format(record)
    assert "private-token" not in output
    assert "private-password" not in output
    assert "user:" not in output
    assert "REDACTED" in output
    assert "RuntimeError" in output
