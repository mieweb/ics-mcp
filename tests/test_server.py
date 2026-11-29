"""Regression tests use synthetic calendars and never contact real providers."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
import time

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from ics_mcp import server

FEED_URL = "https://calendar.example/private/fixture-secret/feed.ics"
ORIGINAL_CLIENT = httpx.Client
FIXTURE = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//ICS MCP test fixtures//EN
BEGIN:VEVENT
UID:flight
DTSTART;TZID=America/New_York:20261129T090000
DTEND;TZID=America/Los_Angeles:20261129T120000
SUMMARY:Fixture flight
LOCATION:Fixture airport
DESCRIPTION:Confirmation fixture-only
URL:https://example.invalid/trip/fixture
ATTENDEE:mailto:traveler@example.invalid
END:VEVENT
BEGIN:VEVENT
UID:stay
DTSTART;VALUE=DATE:20261130
DTEND;VALUE=DATE:20261202
SUMMARY:Fixture stay
END:VEVENT
BEGIN:VEVENT
UID:recurring
DTSTART;TZID=America/New_York:20261031T090000
DTEND;TZID=America/New_York:20261031T100000
RRULE:FREQ=DAILY;COUNT=4
EXDATE;TZID=America/New_York:20261102T090000
SUMMARY:Fixture recurrence
END:VEVENT
BEGIN:VEVENT
UID:cancelled
DTSTART:20261129T150000Z
DTEND:20261129T160000Z
STATUS:CANCELLED
SUMMARY:Fixture cancelled
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n").encode()


@contextmanager
def calendar_fixture(raw=FIXTURE):
    server._cache.update(fetched_at=0.0, calendar=None, raw_len=0)
    with patch.object(server, "_fetch_raw", return_value=raw) as fetched:
        yield fetched


@contextmanager
def http_fixture(handler, url=FEED_URL):
    transport = httpx.MockTransport(handler)


    def client(**kwargs):
        return ORIGINAL_CLIENT(transport=transport, **kwargs)


    with patch.object(server, "ICS_URL", url), patch.object(server.httpx, "Client", side_effect=client):
        yield


class CalendarTests(unittest.TestCase):


    def setUp(self):
        timezone = patch.object(server, "LOCAL_TZ", ZoneInfo("America/New_York"))
        timezone.start()
        self.addCleanup(timezone.stop)


    def test_query_timezone_descriptions_and_links(self):
        with calendar_fixture():
            result = server.list_events("2026-11-29", "2026-11-29")
            self.assertEqual(result["count"], 1)
            flight = result["events"][0]
            self.assertEqual(flight["start"], "2026-11-29T09:00:00-05:00")
            self.assertEqual(flight["end"], "2026-11-29T15:00:00-05:00")
            self.assertEqual(flight["url"], "https://example.invalid/trip/fixture")
            self.assertNotIn("description", flight)
            detailed = server.list_events("2026-11-29", "2026-11-29", True)
            self.assertEqual(detailed["events"][0]["description"], "Confirmation fixture-only")


    def test_search_description_and_attendee_case_insensitive(self):
        with calendar_fixture():
            for query in ("CONFIRMATION", "TRAVELER@EXAMPLE.INVALID"):
                self.assertEqual(server.search_events(query, "2026-11-29", "2026-11-29")["count"], 1)


    def test_cancelled_detached_occurrence_stays_cancelled(self):
        raw = FIXTURE.replace(b"END:VCALENDAR", b"BEGIN:VEVENT\r\nUID:recurring\r\nRECURRENCE-ID;TZID=America/New_York:20261101T090000\r\nDTSTART;TZID=America/New_York:20261101T090000\r\nSTATUS:CANCELLED\r\nEND:VEVENT\r\nEND:VCALENDAR")
        with calendar_fixture(raw):
            self.assertEqual(server.list_events("2026-11-01", "2026-11-01")["count"], 0)


    def test_recurrence_exdate_and_dst(self):
        with calendar_fixture():
            events = server.list_events("2026-10-31", "2026-11-03")["events"]
            self.assertEqual(len(events), 3)
            self.assertTrue(events[0]["start"].endswith("-04:00"))
            self.assertTrue(events[1]["start"].endswith("-05:00"))


    def test_all_day_overlap_and_exclusive_end(self):
        with calendar_fixture():
            events = server.list_events("2026-12-01", "2026-12-01")["events"]
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0]["all_day"])
            self.assertEqual(events[0]["end"], "2026-12-02T00:00:00-05:00")
            self.assertEqual(server.list_events("2026-12-02", "2026-12-02")["count"], 0)


    def test_midnight_end_is_not_expanded(self):
        end = server._parse_when("2026-11-29T00:00:00-05:00", end=True)
        self.assertEqual(end.hour, 0)
        with calendar_fixture():
            self.assertEqual(server.list_events("2026-11-29T00:00:00-05:00", "2026-11-29T00:00:00-05:00")["count"], 0)


    def test_bare_date_covers_whole_day(self):
        end = server._parse_when("2026-11-29", end=True)
        self.assertEqual((end.hour, end.minute, end.second, end.microsecond), (23, 59, 59, 999999))


    def test_ranges_are_validated_before_fetch(self):
        with patch.object(server, "_get_calendar") as fetched:
            for function, args in ((server.list_events, ("2026-12-02", "2026-11-29")), (server.search_events, ("fixture", "2026-12-02", "2026-11-29")), (server.list_events, ("2025-01-01", "2027-01-01"))):
                with self.assertRaises(ValueError):
                    function(*args)
            fetched.assert_not_called()


    def test_empty_query_rejected(self):
        for query in ("", " "):
            with self.assertRaises(ValueError):
                server.search_events(query)


    def test_invalid_timezone_rejected(self):
        with patch.object(server, "_TZ_NAME", "Invalid/FixtureTimezone"):
            with self.assertRaisesRegex(ValueError, "ICS_TIMEZONE"):
                server._local_tz()


    def test_cache_refresh_and_expired_failure(self):
        with calendar_fixture() as fetched, patch.object(server.time, "monotonic", return_value=1000):
            server.get_calendar_info()
            server.list_events("2026-11-29", "2026-11-29")
            self.assertEqual(fetched.call_count, 1)
            with patch.object(server.time, "monotonic", return_value=1301):
                server.get_calendar_info()
            self.assertEqual(fetched.call_count, 2)
            with patch.object(server.time, "monotonic", return_value=1602), patch.object(server, "_fetch_raw", side_effect=RuntimeError("fixture outage")):
                with self.assertRaisesRegex(RuntimeError, "fixture outage"):
                    server.get_calendar_info()




    def test_empty_calendar(self):
        with calendar_fixture(b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"):
            self.assertEqual(server.get_calendar_info()["master_event_count"], 0)


    def test_recurrence_budget_checked_before_library(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:dense\r\nDTSTART:20200101T000000Z\r\nRRULE:FREQ=SECONDLY\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw), patch.object(server.recurring_ical_events, "of") as expand:
            with self.assertRaisesRegex(ValueError, "safety budget"):
                server.list_events("2026-11-29", "2026-11-29")
            expand.assert_not_called()


    def test_impossible_positions_rejected_before_worker(self):
        for positions in ("2", "-2", "2,-2"):
            raw = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:empty\r\nDTSTART:20261129T120000Z\r\nRRULE:FREQ=MINUTELY;BYSECOND=0;BYSETPOS=" + positions + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode()
            with self.subTest(positions=positions), calendar_fixture(raw), patch.object(server, "_expand_bounded") as expand:
                with self.assertRaisesRegex(ValueError, "safety budget"):
                    server.list_events("2026-11-29T12:00:00Z", "2026-11-29T12:01:00Z")
                expand.assert_not_called()


    def test_impossible_exrule_positions_rejected_before_worker(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:empty-exrule\r\nDTSTART:20261129T120000Z\r\nRRULE:FREQ=MINUTELY;COUNT=2\r\nEXRULE:FREQ=MINUTELY;BYSECOND=0;BYSETPOS=2\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw), patch.object(server, "_expand_bounded") as expand:
            with self.assertRaisesRegex(ValueError, "safety budget"):
                server.list_events("2026-11-29T12:00:00Z", "2026-11-29T12:01:00Z")
            expand.assert_not_called()


    def test_valid_positive_negative_and_mixed_positions(self):
        for positions in ("1", "-1", "1,2"):
            raw = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:valid-position\r\nDTSTART:20261129T120000Z\r\nRRULE:FREQ=MINUTELY;BYSECOND=0;BYSETPOS=" + positions + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode()
            with self.subTest(positions=positions), calendar_fixture(raw):
                self.assertEqual(server.list_events("2026-11-29T12:00:00Z", "2026-11-29T12:02:00Z")["count"], 2)


    def test_other_empty_filter_is_bounded_by_actual_worker_timeout(self):
        # The conservative MONTHLY upper bound cannot prove this ordinal rule
        # empty. The process deadline must still bound its actual iterator work.
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:empty-month\r\nDTSTART:20261101T120000Z\r\nRRULE:FREQ=MONTHLY;BYDAY=1MO;BYSETPOS=2\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw), patch.object(server, "MAX_EXPANSION_SECONDS", 0.5):
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, "time limit"):
                server.list_events("2026-11-01T12:00:00Z", "2026-11-01T12:01:00Z")
            self.assertLess(time.monotonic() - started, 5)


    def test_worker_error_is_sanitized(self):
        result = subprocess.CompletedProcess([], 1, "", "private fixture-secret traceback")
        with calendar_fixture(), patch.object(server.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(ValueError, "worker") as caught:
                server.list_events("2026-11-29", "2026-11-29")
            self.assertNotIn("fixture-secret", str(caught.exception))


    def test_results_are_bounded(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:dense\r\nDTSTART:20261129T120000Z\r\nDURATION:PT1S\r\nRRULE:FREQ=SECONDLY;COUNT=2000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            with self.assertRaisesRegex(ValueError, "1000-event"):
                server.list_events("2026-11-29", "2026-11-29")
        with calendar_fixture(), patch.object(server, "MAX_RESULT_BYTES", 100):
            with self.assertRaisesRegex(ValueError, "2 MiB"):
                server.list_events("2026-11-29", "2026-11-29", True)


    def test_sorting_uses_instants_across_dst_fold(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:early\r\nDTSTART:20261101T053000Z\r\nDTEND:20261101T054500Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:late\r\nDTSTART:20261101T060000Z\r\nDTEND:20261101T061500Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            self.assertEqual([event["uid"] for event in server.list_events("2026-11-01", "2026-11-01")["events"]], ["early", "late"])


    def test_valid_dst_fold_range_uses_instants(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:early\r\nDTSTART:20261101T054500Z\r\nDTEND:20261101T055000Z\r\nSUMMARY:Fixture early\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:late\r\nDTSTART:20261101T060500Z\r\nDTEND:20261101T061000Z\r\nSUMMARY:Fixture late\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            start, end = "2026-11-01T01:30:00-04:00", "2026-11-01T01:15:00-05:00"
            listed = server.list_events(start, end)
            self.assertEqual([event["uid"] for event in listed["events"]], ["early", "late"])
            self.assertEqual(server.search_events("fixture", start, end)["count"], 2)


    def test_reversed_dst_fold_range_rejected_before_fetch(self):
        start, end = "2026-11-01T01:15:00-05:00", "2026-11-01T01:30:00-04:00"
        with patch.object(server, "_get_calendar") as fetched:
            for function, args in ((server.list_events, (start, end)), (server.search_events, ("fixture", start, end))):
                with self.subTest(function=function.__name__), self.assertRaisesRegex(ValueError, "on or after"):
                    function(*args)
            fetched.assert_not_called()


    def test_elapsed_span_over_limit_rejected_before_fetch(self):
        start, end = "2025-11-02T01:30:00-04:00", "2026-11-03T01:00:00-05:00"
        with patch.object(server, "_get_calendar") as fetched:
            with self.assertRaisesRegex(ValueError, "366 days"):
                server.list_events(start, end)
            fetched.assert_not_called()


    def test_elapsed_span_within_limit_is_allowed(self):
        empty = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(empty):
            result = server.list_events("2025-03-09T01:30:00-05:00", "2026-03-10T02:00:00-04:00")
            self.assertEqual(result["count"], 0)


    def test_all_day_dates_across_dst_keep_local_boundaries(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:fold-day\r\nDTSTART;VALUE=DATE:20261101\r\nDTEND;VALUE=DATE:20261102\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:next-day\r\nDTSTART;VALUE=DATE:20261102\r\nDTEND;VALUE=DATE:20261103\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            result = server.list_events("2026-11-01T00:00:00-04:00", "2026-11-02T00:00:00-05:00")
            self.assertEqual([event["uid"] for event in result["events"]], ["fold-day"])
            self.assertTrue(result["events"][0]["all_day"])
            late = server.list_events("2026-11-01T23:30:00-05:00", "2026-11-01T23:45:00-05:00")
            self.assertEqual([event["uid"] for event in late["events"]], ["fold-day"])


    def test_floating_times_use_local_clock_during_fold(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:floating\r\nDTSTART:20261101T014000\r\nDTEND:20261101T015000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            result = server.list_events("2026-11-01T01:30:00-04:00", "2026-11-01T01:15:00-05:00")
            self.assertEqual([event["uid"] for event in result["events"]], ["floating"])
            after_first_fold = server.list_events("2026-11-01T01:30:00-05:00", "2026-11-01T02:00:00-05:00")
            self.assertEqual(after_first_fold["count"], 0)


    def test_dst_padding_does_not_return_outside_timed_events(self):
        raw = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:outside\r\nDTSTART:20261101T063000Z\r\nDTEND:20261101T064000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        with calendar_fixture(raw):
            result = server.list_events("2026-11-01T01:30:00-04:00", "2026-11-01T01:15:00-05:00")
            self.assertEqual(result["count"], 0)


class FetchTests(unittest.TestCase):






    def test_same_host_redirect(self):
        seen = []


        def response(request):
            seen.append(request.url.path)
            return httpx.Response(302, headers={"location": "/final"}) if len(seen) == 1 else httpx.Response(200, content=FIXTURE)


        with http_fixture(response):
            self.assertEqual(server._fetch_raw(), FIXTURE)
        self.assertEqual(seen, ["/private/fixture-secret/feed.ics", "/final"])


    def test_disallowed_redirect_never_contacted(self):
        for destination in ("https://other.example/feed.ics", "http://calendar.example/feed.ics", "file:///tmp/feed.ics", "https://user:password@calendar.example/feed.ics"):
            seen = []


            def response(request):
                seen.append(request.url)
                return httpx.Response(302, headers={"location": destination})


            with self.subTest(destination=destination), http_fixture(response):
                with self.assertRaises(RuntimeError):
                    server._fetch_raw()
                self.assertEqual(len(seen), 1)


    def test_http_upgrade_cannot_downgrade(self):
        seen = []


        def response(request):
            seen.append(str(request.url))
            if len(seen) == 1:
                return httpx.Response(302, headers={"location": "https://127.0.0.1/secure"})
            if len(seen) == 2:
                return httpx.Response(302, headers={"location": "http://127.0.0.1/insecure"})
            return httpx.Response(200, content=FIXTURE)


        with http_fixture(response, url="http://127.0.0.1/feed"):
            with self.assertRaisesRegex(RuntimeError, "not permitted"):
                server._fetch_raw()
        self.assertEqual(seen, ["http://127.0.0.1/feed", "https://127.0.0.1/secure"])


    def test_http_upgrade_can_complete_over_https(self):
        seen = []


        def response(request):
            seen.append(request.url.scheme)
            if len(seen) == 1:
                return httpx.Response(302, headers={"location": "https://127.0.0.1/secure"})
            return httpx.Response(200, content=FIXTURE)


        with http_fixture(response, url="http://127.0.0.1/feed"):
            self.assertEqual(server._fetch_raw(), FIXTURE)
        self.assertEqual(seen, ["http", "https"])


    def test_explicit_redirect_host_allowlist(self):


        def response(request):
            if request.url.host == "calendar.example":
                return httpx.Response(302, headers={"location": "https://cdn.example/feed.ics"})
            return httpx.Response(200, content=FIXTURE)


        with patch.object(server, "EXTRA_FEED_HOSTS", frozenset({"cdn.example"})), http_fixture(response):
            self.assertEqual(server._fetch_raw(), FIXTURE)


    def test_redirect_loop_stops(self):
        with http_fixture(lambda request: httpx.Response(302, headers={"location": "/again"})):
            with self.assertRaisesRegex(RuntimeError, "redirect limit"):
                server._fetch_raw()


    def test_webcal_conversion(self):
        for scheme in ("webcal", "WEBCAL", "WebCal"):
            seen = []


            def response(request):
                seen.append(request.url.scheme)
                return httpx.Response(200, content=FIXTURE)


            with self.subTest(scheme=scheme), http_fixture(response, url=FEED_URL.replace("https://", scheme + "://")):
                self.assertEqual(server._fetch_raw(), FIXTURE)
            self.assertEqual(seen, ["https"])


    def test_idna_same_host_redirect(self):
        for original, destination in (("b\u00fccher.example", "xn--bcher-kva.example"), ("xn--bcher-kva.example", "B\u00dcCHER.EXAMPLE")):
            seen = []


            def response(request):
                seen.append(request.url.raw_host)
                if len(seen) == 1:
                    return httpx.Response(302, headers={"location": ("https://" + destination + "/final.ics").encode("utf-8")})
                return httpx.Response(200, content=FIXTURE)


            with self.subTest(original=original), http_fixture(response, url="https://" + original + "/feed.ics"):
                self.assertEqual(server._fetch_raw(), FIXTURE)
            self.assertEqual(seen, [b"xn--bcher-kva.example"] * 2)


    def test_idna_extra_redirect_host_allowlist(self):
        for allowed, destination in (("b\u00fccher.example", "xn--bcher-kva.example"), ("xn--bcher-kva.example", "b\u00fccher.example")):
            seen = []


            def response(request):
                seen.append(request.url.raw_host)
                if len(seen) == 1:
                    return httpx.Response(302, headers={"location": ("https://" + destination + "/feed.ics").encode("utf-8")})
                return httpx.Response(200, content=FIXTURE)


            with self.subTest(allowed=allowed), patch.object(server, "EXTRA_FEED_HOSTS", frozenset({allowed})), http_fixture(response):
                self.assertEqual(server._fetch_raw(), FIXTURE)
            self.assertEqual(seen, [b"calendar.example", b"xn--bcher-kva.example"])


    def test_idna_disallowed_or_invalid_redirect_never_contacted(self):
        seen = []


        def response(request):
            seen.append(request.url)
            return httpx.Response(302, headers={"location": "https://b\u00fccher.example/feed.ics".encode("utf-8")})


        with http_fixture(response):
            with self.assertRaisesRegex(RuntimeError, "not permitted"):
                server._fetch_raw()
        self.assertEqual(len(seen), 1)
        with self.assertRaisesRegex(RuntimeError, "not permitted"):
            server._validate_url("https://invalid\ud800.example/feed.ics", frozenset({"calendar.example"}))


    def test_remote_plain_http_rejected(self):
        with http_fixture(lambda request: self.fail("Should not issue a request"), url="http://calendar.example/feed.ics"):
            with self.assertRaises(RuntimeError):
                server._fetch_raw()


    def test_feed_byte_limit_for_http_and_files(self):
        with patch.object(server, "MAX_FEED_BYTES", 32), http_fixture(lambda request: httpx.Response(200, content=b"x" * 33)):
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                server._fetch_raw()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.ics"
            path.write_bytes(FIXTURE)
            with patch.object(server, "ICS_URL", path.as_uri()):
                self.assertEqual(server._fetch_raw(), FIXTURE)
                with patch.object(server, "MAX_FEED_BYTES", 32):
                    with self.assertRaisesRegex(RuntimeError, "size limit"):
                        server._fetch_raw()


    def test_invalid_numeric_settings_do_not_echo_values(self):
        for key, value in (("ICS_HTTP_TIMEOUT", "fixture-secret"), ("ICS_HTTP_TIMEOUT", "nan"), ("ICS_CACHE_TTL", "fixture-secret")):
            env = dict(os.environ, **{key: value})
            result = subprocess.run([sys.executable, "-c", "import ics_mcp.server"], env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(value, result.stderr)


class Handler(BaseHTTPRequestHandler):


    def log_message(self, *args):
        pass


    def do_GET(self):
        body = FIXTURE if self.path.endswith("ok") else b""
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):


    async def test_real_stdio_tools_and_annotations(self):
        fixture = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=fixture.serve_forever, daemon=True)
        worker.start()
        try:
            for suffix in ("ok",):
                url = f"http://127.0.0.1:{fixture.server_port}/private/fixture-secret/{suffix}"
                parameters = StdioServerParameters(command=sys.executable, args=["-c", "from ics_mcp.server import main; main()"], env={"ICS_URL": url, "ICS_TIMEZONE": "America/New_York"})
                with tempfile.TemporaryFile(mode="w+") as logs:
                    with anyio.fail_after(20):
                        async with stdio_client(parameters, errlog=logs) as (reader, writer):
                            async with ClientSession(reader, writer) as session:
                                await session.initialize()
                                tools = (await session.list_tools()).tools
                                self.assertEqual(len(tools), 5)
                                self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
                                result = await session.call_tool("get_calendar_info", {})
                                self.assertEqual(bool(result.isError), suffix == "missing")
                                if suffix == "ok":
                                    for name, args in (("list_events", {"start": "2026-11-29", "end": "2026-12-02"}), ("search_events", {"query": "fixture", "start": "2026-11-29", "end": "2026-12-02"}), ("list_today", {}), ("list_upcoming", {})):
                                        self.assertFalse((await session.call_tool(name, args)).isError)
        finally:
            fixture.shutdown()
            fixture.server_close()
            worker.join()


if __name__ == "__main__":
    unittest.main()
