"""Re-extracts caller details for calls whose post-call analysis failed.

Reads the saved call records, runs the extraction again and writes a CSV.
It sends nothing to Zapier, email or the database, and leaves the records
unchanged. The transcripts do go to OpenAI, as they would after any call.

Run from the app folder:
    venv/bin/python scripts/recover_leads.py --dry-run
    venv/bin/python scripts/recover_leads.py
"""

import argparse
import asyncio
import csv
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import OPENAI, POST_CALL  # noqa: E402
from services.post_call import analyze  # noqa: E402
from utils.dates import FIRM_TZ, spoken_date  # noqa: E402

COLUMNS = (
    "call_time", "case_type", "test_call", "caller_id", "first_name", "last_name",
    "phone_given", "email", "preferred_contact", "city", "summary", "details",
    "duration_seconds", "call_id", "error",
)

_IN_COLUMNS = {"user_fname", "user_lname", "user_phone", "user_email", "preferred_contact", "incident_city"}


def failed_calls(records_dir: Path, since: datetime) -> list[dict]:
    """Calls that reached a practice area and have a transcript but no analysis."""
    found = []
    for path in sorted(records_dir.glob("*.json")):
        try:
            call = json.loads(path.read_text(encoding="utf-8"))["call"]
            started = datetime.fromtimestamp(call["start_timestamp"] / 1000, FIRM_TZ)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"skipped unreadable record {path.name}: {error}", file=sys.stderr)
            continue
        analysis = call.get("call_analysis") or {}
        if (
            started >= since
            and call.get("case_type")
            and call.get("transcript")
            and not analysis.get("custom_analysis_data")
            and not analysis.get("call_summary")
        ):
            found.append(call)
    return found


def _cell(value: object) -> str:
    """Stops a spreadsheet from running caller-supplied text as a formula."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


async def recover(call: dict) -> dict:
    started_at = call["start_timestamp"] / 1000
    row = {
        "call_time": datetime.fromtimestamp(started_at, FIRM_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "case_type": call["case_type"],
        "test_call": "yes" if call.get("is_test_call") else "",
        "caller_id": call.get("from_number"),
        "duration_seconds": (call.get("duration_ms") or 0) // 1000,
        "call_id": call.get("call_id"),
    }
    try:
        custom, summary = await analyze(call["case_type"], call["transcript"], spoken_date(started_at))
    except Exception as error:
        row["error"] = f"{type(error).__name__}: {error}"
        return row
    row.update(
        first_name=custom.get("user_fname"),
        last_name=custom.get("user_lname"),
        phone_given=custom.get("user_phone") or custom.get("user_phone_unverified"),
        email=custom.get("user_email"),
        preferred_contact=custom.get("preferred_contact"),
        city=custom.get("incident_city"),
        summary=summary.get("call_summary"),
        details="; ".join(f"{k}: {v}" for k, v in custom.items() if k not in _IN_COLUMNS),
    )
    return row


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default="2026-12-01", help="first call date, YYYY-MM-DD")
    parser.add_argument("--records", type=Path, default=POST_CALL.records_dir)
    parser.add_argument("--out", type=Path, default=Path("recovered_leads.csv"))
    parser.add_argument("--dry-run", action="store_true", help="count the calls without extracting")
    args = parser.parse_args()

    since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=FIRM_TZ)
    calls = failed_calls(args.records, since)
    print(f"{len(calls)} calls since {args.since} have a transcript but no details")
    if calls:
        times = [datetime.fromtimestamp(c["start_timestamp"] / 1000, FIRM_TZ) for c in calls]
        print(f"first {min(times):%Y-%m-%d %H:%M}, last {max(times):%Y-%m-%d %H:%M}")
    if args.dry_run or not calls:
        return

    print(f"extracting with {OPENAI.post_call_model} ...")
    # The file holds client details: readable by its owner only.
    handle = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    failures = 0
    with open(handle, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, COLUMNS)
        writer.writeheader()
        for number, call in enumerate(calls, 1):
            row = await recover(call)
            failures += "error" in row
            writer.writerow({key: _cell(value) for key, value in row.items()})
            file.flush()
            print(f"{number}/{len(calls)} {'FAILED' if 'error' in row else 'ok'}")
    print(f"written to {args.out.resolve()} ({failures} failed)")


if __name__ == "__main__":
    asyncio.run(main())
