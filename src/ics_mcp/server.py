"""
ics-mcp: a read-only Model Context Protocol server for iCalendar (.ics) feeds.

Point it at any published .ics URL (for example an Outlook / Exchange Online
"publish calendar" link) via the ICS_URL environment variable, and it exposes
read-only tools to query the calendar. Recurring events are expanded correctly.

Configuration (environment variables):
  ICS_URL          (required)  The https URL (or file:// path) of the .ics feed.
  ICS_CALENDAR_NAME (optional) A friendly name reported in tool output.
  ICS_CACHE_TTL    (optional)  Seconds to cache the fetched feed. Default 300.
  ICS_TIMEZONE     (optional)  IANA tz (e.g. America/New_York) used when a query
                               has no explicit tz. Default: system local time.
  ICS_HTTP_TIMEOUT (optional)  Feed fetch timeout in seconds. Default 30.

This server never writes: there are no tools that modify the calendar.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import unquote, urljoin, urlsplit

import httpx
import recurring_ical_events
from dateutil import parser as dateparser
from icalendar import Calendar
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - py<3.9 fallback, unreachable given requires-python
    ZoneInfo = None  # type: ignore


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def _integer_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
        if minimum <= value <= maximum:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")


ICS_URL = os.environ.get("ICS_URL", "").strip()
CALENDAR_NAME = os.environ.get("ICS_CALENDAR_NAME", "Calendar").strip() or "Calendar"
CACHE_TTL = _integer_setting("ICS_CACHE_TTL", 300, 0, 86400)
try:
    HTTP_TIMEOUT = float(os.environ.get("ICS_HTTP_TIMEOUT", "30"))
    if not math.isfinite(HTTP_TIMEOUT) or not 0 < HTTP_TIMEOUT <= 120:
        raise ValueError
except ValueError:
    raise ValueError("ICS_HTTP_TIMEOUT must be greater than zero and at most 120 seconds") from None
_TZ_NAME = os.environ.get("ICS_TIMEZONE", "").strip()
EXTRA_FEED_HOSTS = frozenset(
    value.strip().lower() for value in os.environ.get("ICS_ALLOWED_HOSTS", "").split(",") if value.strip()
)
MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_QUERY_DAYS = 366
MAX_EVENTS = 1000
MAX_EXPANSION_CANDIDATES = 10000
MAX_RECURRENCE_STEPS = 100000
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_EXPANSION_SECONDS = 5
RECURRENCE_PERIOD_SECONDS = {
    "SECONDLY": 1,
    "MINUTELY": 60,
    "HOURLY": 3600,
    "DAILY": 86400,
    "WEEKLY": 604800,
    "MONTHLY": 2419200,
    "YEARLY": 31536000,
}
RECURRENCE_TIME_FIELDS = {
    "MINUTELY": ("BYSECOND",),
    "HOURLY": ("BYMINUTE", "BYSECOND"),
    "DAILY": ("BYHOUR", "BYMINUTE", "BYSECOND"),
    "WEEKLY": ("BYHOUR", "BYMINUTE", "BYSECOND"),
    "MONTHLY": ("BYHOUR", "BYMINUTE", "BYSECOND"),
    "YEARLY": ("BYHOUR", "BYMINUTE", "BYSECOND"),
}

def _local_tz() -> timezone:
    if _TZ_NAME and ZoneInfo is not None:
        try:
            return ZoneInfo(_TZ_NAME)  # type: ignore[return-value]
        except Exception:
            raise ValueError("ICS_TIMEZONE must name an installed IANA timezone") from None
    # Fall back to the system local timezone.
    return datetime.now().astimezone().tzinfo or timezone.utc


LOCAL_TZ = _local_tz()

mcp = FastMCP("ics-mcp")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


# --------------------------------------------------------------------------- #
# Feed fetching + caching
# --------------------------------------------------------------------------- #

_cache: dict[str, Any] = {"fetched_at": 0.0, "calendar": None, "raw_len": 0}


def _normalized_host(value: str) -> str:
    """Compare the same ASCII/IDNA representation that HTTPX will request."""
    return httpx.URL(scheme="https", host=value).raw_host.decode("ascii")


def _validate_url(value: str, allowed_hosts: frozenset[str], *, allow_local_http: bool = False) -> str:
    try:
        parsed = urlsplit(value)
        host = _normalized_host(parsed.hostname or "")
        local_http = allow_local_http and parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}
        if (
            parsed.username is not None
            or parsed.password is not None
            or not host
            or host not in allowed_hosts
            or (parsed.scheme != "https" and not local_http)
            or (parsed.scheme == "https" and parsed.port not in (None, 443))
        ):
            raise ValueError
        return value
    except (ValueError, httpx.InvalidURL):
        raise RuntimeError("Calendar feed URL or redirect is not permitted") from None


def _fetch_raw() -> bytes:
    if not ICS_URL:
        raise RuntimeError(
            "ICS_URL is not set. Configure the environment variable ICS_URL with "
            "your published .ics calendar URL."
        )
    if ICS_URL.startswith("file://"):
        parsed = urlsplit(ICS_URL)
        if parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("Calendar feed file URL must be local")
        with open(unquote(parsed.path), "rb") as fh:
            raw = fh.read(MAX_FEED_BYTES + 1)
        if len(raw) > MAX_FEED_BYTES:
            raise RuntimeError("Calendar feed exceeds the 2 MiB size limit")
        return raw
    url = "https://" + ICS_URL[len("webcal://"):] if ICS_URL[:len("webcal://")].lower() == "webcal://" else ICS_URL
    try:
        host = _normalized_host(urlsplit(url).hostname or "")
        allowed_hosts = frozenset(_normalized_host(value) for value in EXTRA_FEED_HOSTS) | frozenset({host} if host else ())
    except (ValueError, httpx.InvalidURL):
        raise RuntimeError("Calendar feed URL is invalid") from None
    allow_local_http = urlsplit(url).scheme == "http"
    headers = {"User-Agent": "ics-mcp (+https://github.com/mieweb/ics-mcp)"}
    with httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=False, trust_env=False) as client:
        for _ in range(6):
            url = _validate_url(url, allowed_hosts, allow_local_http=allow_local_http)
            if urlsplit(url).scheme == "https":
                allow_local_http = False
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise RuntimeError("Calendar feed redirect has no destination")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(raw) + len(chunk) > MAX_FEED_BYTES:
                        raise RuntimeError("Calendar feed exceeds the 2 MiB size limit")
                    raw.extend(chunk)
                return bytes(raw)
    raise RuntimeError("Calendar feed exceeded the redirect limit")


def _get_calendar(force: bool = False) -> Calendar:
    now = time.monotonic()
    if (
        not force
        and _cache["calendar"] is not None
        and (now - _cache["fetched_at"]) < CACHE_TTL
    ):
        return _cache["calendar"]
    raw = _fetch_raw()
    cal = Calendar.from_ical(raw)
    _cache.update(fetched_at=now, calendar=cal, raw_len=len(raw))
    return cal


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _as_aware(dt: Any) -> Optional[datetime]:
    """Coerce a date/datetime into a tz-aware datetime in LOCAL_TZ."""
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=LOCAL_TZ)
        return dt.astimezone(LOCAL_TZ)
    if isinstance(dt, date):
        return datetime(dt.year, dt.month, dt.day, tzinfo=LOCAL_TZ)
    return None


def _parse_when(value: str, *, end: bool = False) -> datetime:
    """Parse a user-supplied date/datetime string into an aware datetime."""
    value = (value or "").strip()
    if not value:
        raise ValueError("empty date/time value")
    lowered = value.lower()
    today = datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    if lowered == "today":
        base = today
    elif lowered == "tomorrow":
        base = today + timedelta(days=1)
    elif lowered == "yesterday":
        base = today - timedelta(days=1)
    else:
        dt = dateparser.parse(value)
        if dt is None:
            raise ValueError(f"could not parse date/time: {value!r}")
        base = _as_aware(dt)  # type: ignore[assignment]
    if end and (lowered in {"today", "tomorrow", "yesterday"} or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
        # A bare date used as an end bound should cover the whole day.
        base = base + timedelta(days=1) - timedelta(microseconds=1)
    return base


def _event_to_dict(component: Any) -> dict[str, Any]:
    start = _as_aware(getattr(component.get("dtstart"), "dt", None))
    end = _as_aware(getattr(component.get("dtend"), "dt", None))
    all_day = False
    raw_start = getattr(component.get("dtstart"), "dt", None)
    if isinstance(raw_start, date) and not isinstance(raw_start, datetime):
        all_day = True

    def _s(field: str) -> str:
        val = component.get(field)
        return str(val).strip() if val is not None else ""

    organizer = _s("organizer")
    if organizer.upper().startswith("MAILTO:"):
        organizer = organizer[len("MAILTO:"):]

    attendees = []
    raw_att = component.get("attendee")
    if raw_att:
        items = raw_att if isinstance(raw_att, list) else [raw_att]
        for a in items:
            s = str(a).strip()
            if s.upper().startswith("MAILTO:"):
                s = s[len("MAILTO:"):]
            attendees.append(s)

    return {
        "uid": _s("uid"),
        "summary": _s("summary") or "(no title)",
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "all_day": all_day,
        "location": _s("location"),
        "organizer": organizer,
        "attendees": attendees,
        "status": _s("status"),
        "description": _s("description"),
        "url": _s("url"),
    }


def _validate_range(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    # Same-zone datetime comparisons otherwise use wall time across a DST fold.
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    if end < start:
        raise ValueError("end must be on or after start")
    if end - start > timedelta(days=MAX_QUERY_DAYS):
        raise ValueError("Query range must not exceed 366 days")
    return start, end


def _check_expansion_budget(cal: Calendar, start: datetime, end: datetime) -> None:
    """Conservatively bound recurrence work before the library expands a list.

    The dateutil engine can iterate from DTSTART even for a narrow query. Account
    for that history as well as the possible occurrences in the requested window.
    BYSETPOS and filters can reduce actual output; rejecting an expensive upper
    bound is intentional. This is not a sandbox for hostile parser inputs.
    """
    candidates = steps = 0
    for component in cal.walk("VEVENT"):
        first = _as_aware(getattr(component.get("dtstart"), "dt", None))
        last = _as_aware(getattr(component.get("dtend"), "dt", None))
        if first is None:
            raise ValueError("Calendar event is missing a valid start")
        duration = getattr(component.get("duration"), "dt", timedelta())
        length = max(timedelta(), (last.astimezone(timezone.utc) - first.astimezone(timezone.utc)) if last else duration)
        candidates += 1
        for name in ("rdate", "exdate"):
            values = component.get(name, [])
            for dates in values if isinstance(values, list) else [values]:
                candidates += len(dates.dts)
        for name in ("rrule", "exrule"):
            values = component.get(name, [])
            for rule in values if isinstance(values, list) else [values]:
                freq = str(rule.get("FREQ", [""])[0]).upper()
                if freq not in RECURRENCE_PERIOD_SECONDS:
                    raise ValueError("Calendar contains an unsupported recurrence frequency")
                interval = int(rule.get("INTERVAL", [1])[0])
                if interval < 1:
                    raise ValueError("Calendar recurrence interval must be positive")
                multiplier = 1
                for field in RECURRENCE_TIME_FIELDS.get(freq, ()):
                    multiplier *= max(1, len(rule.get(field, [])))
                # A positional selection outside every possible timeset can
                # make dateutil scan empty periods without ever yielding.
                positions = rule.get("BYSETPOS", [])
                period_limit = {"WEEKLY": 7, "MONTHLY": 31, "YEARLY": 366}.get(freq, 1)
                for field in RECURRENCE_TIME_FIELDS.get(freq, ()):
                    period_limit *= max(1, len({int(value) for value in rule.get(field, [])}))
                if positions and not any(0 < abs(int(position)) <= period_limit for position in positions):
                    raise ValueError("Calendar recurrence positions cannot select an occurrence")
                if freq == "WEEKLY":
                    multiplier *= max(1, len(rule.get("BYDAY", [])))
                elif freq == "MONTHLY" and ("BYDAY" in rule or "BYMONTHDAY" in rule):
                    multiplier *= 31
                elif freq == "YEARLY":
                    multiplier *= 366 if any(field in rule for field in ("BYDAY", "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO")) else max(1, len(rule.get("BYMONTH", [])))
                period = RECURRENCE_PERIOD_SECONDS[freq] * interval
                steps += (math.ceil(max(0, (end - first).total_seconds()) / period) + 2) * multiplier
                possible = (math.ceil((end - start + length).total_seconds() / period) + 2) * multiplier
                if "COUNT" in rule:
                    count = int(rule["COUNT"][0])
                    if count < 1:
                        raise ValueError("Calendar recurrence count must be positive")
                    possible = min(possible, count)
                candidates += possible
        if candidates > MAX_EXPANSION_CANDIDATES or steps > MAX_RECURRENCE_STEPS:
            raise ValueError("Calendar recurrence expansion exceeds the safety budget; use a smaller range or a simpler feed")


def _overlaps(event: dict[str, Any], start: datetime, end: datetime) -> bool:
    first = datetime.fromisoformat(event["start"]).astimezone(timezone.utc)
    last = datetime.fromisoformat(event["end"]).astimezone(timezone.utc) if event["end"] else first
    if first == last:
        return first == start if start == end else start <= first < end
    if start == end:
        return first <= start < last
    return first < end and start < last


def _expand_bounded(cal: Calendar, query_start: datetime, query_end: datetime,
                    start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Bound actual iterator work, including rules that never yield a result."""
    request = {
        "calendar": cal.to_ical().decode("utf-8"),
        "query_start": query_start.isoformat(), "query_end": query_end.isoformat(),
        "start": start.isoformat(), "end": end.isoformat(),
        "timezone": getattr(LOCAL_TZ, "key", None),
        "offset_seconds": int((start.astimezone(LOCAL_TZ).utcoffset() or timedelta()).total_seconds()),
        "max_events": MAX_EVENTS, "max_result_bytes": MAX_RESULT_BYTES,
    }
    environment = dict(os.environ)
    environment.pop("ICS_URL", None)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "ics_mcp._expand"],
            input=json.dumps(request), capture_output=True, text=True,
            timeout=MAX_EXPANSION_SECONDS, env=environment,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Calendar recurrence expansion exceeded its time limit; use a simpler feed") from None
    except OSError:
        raise ValueError("Calendar recurrence worker could not be started") from None
    try:
        response = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError):
        raise ValueError("Calendar recurrence worker returned an invalid result") from None
    if result.returncode or not isinstance(response, dict):
        raise ValueError("Calendar recurrence worker failed")
    if response.get("error") == "result_limit":
        raise ValueError("Calendar results exceed the 1000-event or 2 MiB limit; use a smaller range")
    if response.get("error") or not isinstance(response.get("events"), list):
        raise ValueError("Calendar could not be expanded; check the feed or use a simpler one")
    return response["events"]


def _events_between(start: datetime, end: datetime) -> list[dict[str, Any]]:
    start, end = _validate_range(start, end)
    local_start, local_end = start.astimezone(LOCAL_TZ), end.astimezone(LOCAL_TZ)
    start_offset = local_start.utcoffset() or timedelta()
    end_offset = local_end.utcoffset() or timedelta()
    padding = abs(end_offset - start_offset)
    # Fixed offsets prevent the recurrence library's timedelta arithmetic from
    # resetting fold=1. Local clocks preserve floating and all-day semantics;
    # padding plus the UTC overlap filter handles a change of offset in the span.
    query_start = local_start.replace(tzinfo=timezone(start_offset)) - padding
    query_end = local_end.replace(tzinfo=timezone(end_offset)) + padding
    cal = _get_calendar()
    try:
        _check_expansion_budget(cal, query_start.astimezone(timezone.utc), query_end.astimezone(timezone.utc))
    except Exception:
        raise ValueError("Calendar could not be expanded within its safety budget; use a smaller range or check the feed") from None
    return _expand_bounded(cal, query_start, query_end, start, end)


def _summarize(events: list[dict[str, Any]], *, include_description: bool) -> dict[str, Any]:
    if not include_description:
        for e in events:
            e.pop("description", None)
    return {
        "calendar": CALENDAR_NAME,
        "count": len(events),
        "events": events,
    }


# --------------------------------------------------------------------------- #
# Tools (all read-only)
# --------------------------------------------------------------------------- #

@mcp.tool(annotations=READ_ONLY)
def list_events(
    start: str,
    end: str,
    include_description: bool = False,
) -> dict[str, Any]:
    """List calendar events between two dates/times (inclusive).

    Recurring events are expanded into individual occurrences. Accepts natural
    values like "today"/"tomorrow", ISO dates ("2026-01-15"), or full
    timestamps. A bare end date covers the entire day.

    Args:
        start: Range start (e.g. "today", "2026-01-15", "2026-01-15T09:00").
        end: Range end (e.g. "2026-01-22").
        include_description: Include the full event body text. Default False.
    """
    s = _parse_when(start)
    e = _parse_when(end, end=True)
    return _summarize(_events_between(s, e), include_description=include_description)


@mcp.tool(annotations=READ_ONLY)
def list_today(include_description: bool = False) -> dict[str, Any]:
    """List all events occurring today (in the calendar's local timezone)."""
    start = datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1) - timedelta(microseconds=1)
    return _summarize(_events_between(start, end), include_description=include_description)


@mcp.tool(annotations=READ_ONLY)
def list_upcoming(days: int = 7, include_description: bool = False) -> dict[str, Any]:
    """List events from now through the next N days.

    Args:
        days: How many days ahead to include (1-90). Default 7.
        include_description: Include the full event body text. Default False.
    """
    days = max(1, min(int(days), 90))
    start = datetime.now(LOCAL_TZ)
    end = start + timedelta(days=days)
    return _summarize(_events_between(start, end), include_description=include_description)


@mcp.tool(annotations=READ_ONLY)
def search_events(
    query: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    include_description: bool = False,
) -> dict[str, Any]:
    """Search events whose title, location, organizer, or description matches a
    case-insensitive substring.

    Args:
        query: Text to look for.
        start: Optional range start. Defaults to 30 days ago.
        end: Optional range end. Defaults to 180 days ahead.
        include_description: Include full body text in results. Default False.
    """
    q = (query or "").strip().lower()
    if not q:
        raise ValueError("query must not be empty")
    s = _parse_when(start) if start else datetime.now(LOCAL_TZ) - timedelta(days=30)
    e = _parse_when(end, end=True) if end else datetime.now(LOCAL_TZ) + timedelta(days=180)
    matches = []
    for ev in _events_between(s, e):
        haystack = " ".join(
            [
                ev.get("summary", ""),
                ev.get("location", ""),
                ev.get("organizer", ""),
                ev.get("description", ""),
                " ".join(ev.get("attendees", [])),
            ]
        ).lower()
        if q in haystack:
            matches.append(ev)
    return _summarize(matches, include_description=include_description)


@mcp.tool(annotations=READ_ONLY)
def get_calendar_info() -> dict[str, Any]:
    """Report basic information about the configured calendar feed."""
    cal = _get_calendar()
    total = sum(1 for _ in cal.walk("VEVENT"))
    name = str(cal.get("X-WR-CALNAME", CALENDAR_NAME)).strip() or CALENDAR_NAME
    return {
        "calendar": CALENDAR_NAME,
        "feed_name": name,
        "timezone": _TZ_NAME or str(LOCAL_TZ),
        "master_event_count": total,
        "cache_ttl_seconds": CACHE_TTL,
        "note": "Read-only. Recurring events are expanded on query.",
    }


def main() -> None:
    """Console-script entry point: run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
