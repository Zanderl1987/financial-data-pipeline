"""
Shared test setup.

run_all.py binds its module-level `log` at import time to a rotating file under
logging_utils.LOG_DIR, and log_pipeline_failure() writes under FAILURE_DIR. Tests
that drive run_all.main() in-process, or start run_all.py as a subprocess,
therefore appended fake run summaries to the real storage/logs/run_all.log (found
2026-12-17: "FAILED: hf_sync -- faked by test recorder" among the real nightly
lines). Pointing FDP_LOG_DIR at a scratch folder here, before any test module
imports run_all, covers both: subprocesses inherit the environment.
"""

import os
import tempfile

# One reused folder rather than a fresh one per run: on Windows the log files are
# still open when atexit would delete them. Rotation keeps it small.
os.environ["FDP_LOG_DIR"] = os.path.join(tempfile.gettempdir(), "fdp_test_logs")
