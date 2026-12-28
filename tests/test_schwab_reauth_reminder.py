"""scripts/schwab_reauth_reminder.py: when the daily check asks Zander to renew the Schwab login."""

import datetime
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "schwab_reauth_reminder.py"
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 15, 15, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def reminder():
    spec = importlib.util.spec_from_file_location("schwab_reauth_reminder", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _status(state, hours_left=None):
    expires = NOW + datetime.timedelta(hours=hours_left) if hours_left is not None else None
    return {"state": state, "expires": expires, "detail": f"{state} detail"}


def test_quiet_while_plenty_of_time_left(reminder):
    assert reminder.reminder_text(_status("ok", hours_left=72), NOW) is None


def test_reminds_inside_the_window(reminder):
    text = reminder.reminder_text(_status("ok", hours_left=reminder.REMIND_WITHIN.total_seconds() / 3600 - 1), NOW)
    assert text and "expires" in text


@pytest.mark.parametrize("state", ["expiring", "expired", "missing", "unreadable"])
def test_reminds_on_every_state_a_pipeline_cannot_run_with(reminder, state):
    text = reminder.reminder_text(_status(state, hours_left=None), NOW)
    assert text and f"{state} detail" in text


def test_window_covers_two_daily_checks(reminder):
    # A daily check must get two chances before expiry, so one missed day (PC off) still warns.
    assert reminder.REMIND_WITHIN >= datetime.timedelta(hours=48)


def test_text_names_the_reauth_script(reminder):
    assert "schwab_reauth.py" in reminder.reminder_text(_status("expired"), NOW)
