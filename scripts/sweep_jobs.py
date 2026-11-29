#!/usr/bin/env python3
"""Job lifecycle sweeper: expire stale bids and enforce every job timer.

Runs from root cron every 5 minutes (installed by deploy.sh):
  */5 * * * * <venv python> /var/www/theservicesexchange/scripts/sweep_jobs.py

Idempotent and safe to overlap with itself and with live API workers: every
job change happens under the same per-job storage lock the API uses. Prints a
one-line JSON summary. The exchange never moves money; this only records
timers, statuses, and reputation (see docs/job_lifecycle_plan.md).
"""
import json
import logging
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import handlers  # noqa: E402  (needs ROOT on sys.path and config.py)


def main() -> int:
    logging.getLogger().setLevel(logging.WARNING)
    started = time.time()
    summary = handlers.sweep_lifecycle()
    summary['at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    summary['seconds'] = round(time.time() - started, 2)
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 1 if summary.get('errors') else 0


if __name__ == '__main__':
    sys.exit(main())
