"""Run one web upload through the standard audit and report pipeline."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from njit_auditor import web_app
from njit_auditor.desktop_protocol import encode


def main(result_path: Path) -> None:
    job = web_app.JobState(**json.load(sys.stdin))
    web_app._set_job(job)
    web_app._execute_audit_task(job.job_id)
    completed = web_app._get_job(job.job_id)
    if completed is None:
        raise RuntimeError("Missing web audit result")
    result_path.write_text(json.dumps(encode(vars(completed))), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
