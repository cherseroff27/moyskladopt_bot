"""Small, non-critical status records for the two local background loops."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

RUNTIME_DIR = Path(__file__).resolve().parents[2] / "logs" / "local_services"
COUNTERS = ("catalog_count", "selected_count", "downloaded", "empty", "unchanged", "uploaded", "errors", "published", "publish_errors")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_cycle(runtime: Path, name: str, payload: dict) -> bool:
    # Monitoring must not prevent synchronisation (including Windows file locks).
    target = runtime / f"{name}_cycle.json"
    temp = target.with_name(f"{target.name}.{os.getpid()}.{time.time_ns()}.partial")
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        for attempt in range(3):
            try:
                temp.replace(target)
                return True
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(.05 * (attempt + 1))
    except OSError:
        return False
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


class CycleReporter:
    """Only fixed states and numeric totals; do not write exception text or URLs."""
    def __init__(self, name: str, interval_minutes: int, runtime: Path = RUNTIME_DIR):
        if name not in ("stock", "images"):
            raise ValueError("Unknown cycle")
        self.name, self.runtime = name, runtime
        self.data = {"pid": os.getpid(), "interval_minutes": interval_minutes,
                     "started_at": utc_stamp(), "cycle_started_at": None,
                     "last_finished_at": None, "last_success_at": None,
                     "last_result": None, "counts": {}, "phase": "waiting"}
        self.publish()

    def publish(self):
        write_cycle(self.runtime, self.name, dict(self.data, updated_at=utc_stamp()))

    def begin(self):
        self.data.update(phase="running", cycle_started_at=utc_stamp())
        self.publish()

    def finish(self, result: str, counts: dict | None = None):
        if result not in ("ok", "partial", "error"):
            raise ValueError("Unknown result")
        self.data.update(phase="waiting", last_finished_at=utc_stamp(), last_result=result, counts={
            key: value for key, value in (counts or {}).items()
            if key in COUNTERS and type(value) is int and value >= 0
        })
        if result == "ok":
            self.data["last_success_at"] = self.data["last_finished_at"]
        self.publish()
