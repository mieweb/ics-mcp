"""Internal recurrence worker. Calendar input and bounded output use pipes only."""

from datetime import datetime, timedelta, timezone
import json
import sys
from zoneinfo import ZoneInfo

from icalendar import Calendar
import recurring_ical_events

from . import server


def expand(request):
    zone = request["timezone"]
    server.LOCAL_TZ = ZoneInfo(zone) if zone else timezone(timedelta(seconds=request["offset_seconds"]))
    start, end = (datetime.fromisoformat(request[name]) for name in ("start", "end"))
    query_start, query_end = (datetime.fromisoformat(request[name]) for name in ("query_start", "query_end"))
    calendar = Calendar.from_ical(request["calendar"])
    occurrences = recurring_ical_events.of(calendar).between(query_start, query_end)
    events = []
    result_bytes = 0
    for component in occurrences:
        if str(component.get("status", "")).upper() == "CANCELLED":
            continue
        event = server._event_to_dict(component)
        if not server._overlaps(event, start, end):
            continue
        result_bytes += len(json.dumps(event, ensure_ascii=True).encode("utf-8"))
        if len(events) >= request["max_events"] or result_bytes > request["max_result_bytes"]:
            return {"error": "result_limit"}
        events.append(event)
    events.sort(key=lambda event: (datetime.fromisoformat(event["start"]).timestamp() if event["start"] else float("-inf"), event["summary"]))
    return {"events": events}


def main():
    try:
        response = expand(json.load(sys.stdin))
    except Exception:
        # Never return exception strings, feed contents or raw worker tracebacks.
        response = {"error": "expansion"}
    sys.stdout.write(json.dumps(response))


if __name__ == "__main__":
    main()
