#!/usr/bin/env python3
"""
monitor.py — Scan recent imap_filter log lines for anomalies and print a summary.

Useful as a cron or systemd oneshot: the script writes to stdout, so you can
pipe the output to any notifier you already use. It does not send messages
itself.

Usage:
    python3 monitor.py [--lines N] [--alert-only]
"""

import re
import sys
from pathlib import Path
from datetime import datetime

BASE_DIR = Path(__file__).parent
LOG_FILE = BASE_DIR / "logs" / "imap_filter.log"
LINES_TO_CHECK = 200

PATTERNS = {
    "SMTP erreur":        (r"SMTP erreur",          "SMTP"),
    "FETCH échoué":       (r"FETCH uid=.* échoué",  "FETCH"),
    "erreur":             (r"\[ERROR\]",             "ERROR"),
    "Traceback":          (r"Traceback",             "CRASH"),
    "account3 erreur":    (r"account3 erreur",       "ACCOUNT3"),
}


def check_log(n_lines=LINES_TO_CHECK):
    if not LOG_FILE.exists():
        return [], []

    lines = LOG_FILE.read_text(errors="replace").splitlines()
    recent = lines[-n_lines:]

    problems = []
    stats = {"forwarded": 0, "deleted": 0, "moved": 0}

    for line in recent:
        for name, (pattern, label) in PATTERNS.items():
            if re.search(pattern, line):
                problems.append(f"{label}: {line.strip()}")

        if "→ Forwardé à" in line or "-> Forwardé à" in line:
            stats["forwarded"] += 1
        if "STORE.*Deleted" in line or "EXPUNGE" in line:
            stats["deleted"] += 1
        if "MOVE" in line or "déplacé" in line.lower():
            stats["moved"] += 1

    return problems, stats


def main():
    alert_only = "--alert-only" in sys.argv
    # optional --lines N
    n_lines = LINES_TO_CHECK
    if "--lines" in sys.argv:
        i = sys.argv.index("--lines")
        if i + 1 < len(sys.argv):
            n_lines = int(sys.argv[i + 1])

    problems, stats = check_log(n_lines)

    if problems:
        msg = f"imap-filter — anomalies detected ({datetime.now().strftime('%H:%M')}) :\n"
        msg += "\n".join(problems[:10])
        if len(problems) > 10:
            msg += f"\n... (+{len(problems)-10} more)"
        print(msg)
    elif not alert_only:
        print(
            f"imap-filter OK — {stats['forwarded']} forwarded in the last "
            f"{n_lines} log lines"
        )


if __name__ == "__main__":
    main()
