"""Events: jsonl is the source of truth; other sinks are fan-out plugins chosen in config."""
import json
import sys

from .state import now_iso, run_dir

KNOWN_SINKS = {"jsonl", "html", "otel", "artifact"}
NOT_YET_IMPLEMENTED = {"otel", "artifact"}


def emit(run_id: str, kind: str, stage: str, data: dict | None = None, sinks=("jsonl",)) -> dict:
    event = {"ts": now_iso(), "run_id": run_id, "stage": stage, "kind": kind, "data": data or {}}
    path = run_dir(run_id) / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        handle.write(json.dumps(event) + "\n")

    for sink in sinks:
        if sink == "jsonl":
            continue
        if sink == "html":
            from .dashboard import render_to_file  # local import: keeps emit cheap when html is off
            render_to_file()
        elif sink in NOT_YET_IMPLEMENTED:
            print(f"factory-event: sink '{sink}' is not implemented yet; event kept in jsonl", file=sys.stderr)
        else:
            print(f"factory-event: unknown sink '{sink}' ignored", file=sys.stderr)
    return event
