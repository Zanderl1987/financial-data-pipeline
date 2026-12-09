"""
Daily reminder to renew the Schwab login before it lapses.

Schwab refresh tokens last 7 days from whenever the last re-auth happened, so a fixed weekly
alarm drifts away from the real expiry. This runs daily (ClaudeAuto-SchwabReauthReminder, under
pythonw: no console) and stays silent until the token is within REMIND_WITHIN of expiring, or
already unusable. Then it shows a dialog; "Yes" opens a terminal running scripts/schwab_reauth.py.

Usage:
    pythonw scripts\\schwab_reauth_reminder.py           # the scheduled check
    python  scripts\\schwab_reauth_reminder.py --dry-run # print the decision, show nothing
    python  scripts\\schwab_reauth_reminder.py --force   # show the dialog now (to try it)
"""

import argparse
import ctypes
import datetime
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import schwab_auth  # noqa: E402

# Two daily checks before expiry, so a day with the PC off still leaves one warning.
REMIND_WITHIN = datetime.timedelta(hours=48)
PYTHON = r"C:\ProgramData\anaconda3\python.exe"

MB_YESNO, MB_ICONWARNING, MB_TOPMOST, MB_SETFOREGROUND, IDYES = 0x4, 0x30, 0x40000, 0x10000, 6


def reminder_text(status: dict, now: datetime.datetime) -> str | None:
    """The dialog text, or None when no reminder is due."""
    if status["state"] == "ok" and status["expires"] - now > REMIND_WITHIN:
        return None
    if status["state"] == "ok":
        local = status["expires"].astimezone()
        head = f"The Schwab login expires {local:%a %b %d at %I:%M %p}."
    else:
        head = f"The Schwab login needs renewing now. {status['detail']}"
    return (
        f"{head}\n\nWithout it, the Schwab pipelines (quotes, options, intraday, movers, prices) "
        "fail every run.\n\nOpen a terminal and run scripts\\schwab_reauth.py now?\n"
        "(In Firefox: Advanced, then Accept the Risk, within about 30 seconds of logging in.)"
    )


def open_reauth_terminal() -> None:
    subprocess.Popen(
        ["powershell.exe", "-NoExit", "-Command", f"& '{PYTHON}' scripts\\schwab_reauth.py"],
        cwd=REPO,
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--dry-run", action="store_true", help="print the decision; show no dialog")
    ap.add_argument("--force", action="store_true", help="show the dialog even if not due")
    args = ap.parse_args()

    os.chdir(REPO)  # tokens.db is relative to the repo
    status = schwab_auth.check_refresh_token()
    now = datetime.datetime.now(datetime.timezone.utc)
    text = reminder_text(status, now)
    if text is None and args.force:  # only reachable when state is "ok", so expires is set
        text = reminder_text({**status, "expires": now + REMIND_WITHIN / 2}, now)

    if args.dry_run:
        print(status["detail"])
        print("REMIND" if text else "quiet")
        return 0
    if text is None:
        return 0

    answer = ctypes.windll.user32.MessageBoxW(
        None, text, "Renew the Schwab login", MB_YESNO | MB_ICONWARNING | MB_TOPMOST | MB_SETFOREGROUND
    )
    if answer == IDYES:
        open_reauth_terminal()
    return 0


if __name__ == "__main__":
    sys.exit(main())
