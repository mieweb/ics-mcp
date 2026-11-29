"""Synthetic privacy regressions; no provider or real calendar is contacted."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
import unittest
from unittest.mock import patch

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from ics_mcp import server

PRIVATE_URL = "https://calendar.example/private/fixture-secret/feed.ics"
ORIGINAL_CLIENT = httpx.Client
CALENDAR = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:fixture\r\nDTSTART:20261129T120000Z\r\nDTEND:20261129T130000Z\r\nSUMMARY:Fixture\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"


@contextmanager
def mocked_feed(handler):


    def get(url, **kwargs):
        with ORIGINAL_CLIENT(transport=httpx.MockTransport(handler)) as client:
            return client.get(url, **kwargs)


    def client(**kwargs):
        return ORIGINAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)


    server._cache.update(fetched_at=0, calendar=None, raw_len=0)
    with patch.object(server, "ICS_URL", PRIVATE_URL), patch.object(server.httpx, "get", side_effect=get), patch.object(server.httpx, "Client", side_effect=client):
        yield


class PrivacyTests(unittest.TestCase):


    def assert_private_error(self, exception):
        trace = "".join(traceback.format_exception(exception))
        self.assertNotIn("fixture-secret", trace)
        self.assertNotIn(PRIVATE_URL, trace)


    def test_success_does_not_log_request_url(self):
        output = io.StringIO()
        logger = logging.getLogger()
        old_level = logger.level
        handler = logging.StreamHandler(output)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            with mocked_feed(lambda request: httpx.Response(200, content=CALENDAR)):
                self.assertEqual(server.get_calendar_info()["master_event_count"], 1)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        self.assertNotIn("fixture-secret", output.getvalue())


    def test_http_errors_preserve_status_without_url(self):
        for status in (401, 403, 404, 429, 500):
            with self.subTest(status=status), mocked_feed(lambda request: httpx.Response(status)):
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}") as caught:
                    server.get_calendar_info()
                self.assert_private_error(caught.exception)


    def test_timeout_network_and_invalid_url_errors(self):
        for error_class in (httpx.ConnectTimeout, httpx.ConnectError, httpx.InvalidURL):


            def fail(request):
                raise error_class(PRIVATE_URL)


            with self.subTest(error=error_class), mocked_feed(fail):
                with self.assertRaises(RuntimeError) as caught:
                    server.get_calendar_info()
                self.assert_private_error(caught.exception)


    def test_missing_file_does_not_expose_private_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture-secret" / "missing.ics"
            with patch.object(server, "ICS_URL", path.as_uri()):
                with self.assertRaisesRegex(RuntimeError, "file could not be read") as caught:
                    server._read_feed_safely()
                self.assert_private_error(caught.exception)


    def test_parser_errors_do_not_echo_feed_data(self):
        with mocked_feed(lambda request: httpx.Response(200, content=PRIVATE_URL.encode())):
            with self.assertRaisesRegex(RuntimeError, "valid iCalendar") as caught:
                server.get_calendar_info()
            self.assert_private_error(caught.exception)


    def test_non_calendar_document_is_rejected(self):
        raw = b"BEGIN:VEVENT\r\nUID:fixture\r\nEND:VEVENT\r\n"
        with mocked_feed(lambda request: httpx.Response(200, content=raw)):
            with self.assertRaisesRegex(RuntimeError, "valid iCalendar"):
                server.get_calendar_info()


    def test_file_feed_still_works(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "calendar.ics"
            path.write_bytes(CALENDAR)
            with patch.object(server, "ICS_URL", path.as_uri()):
                self.assertEqual(server._read_feed_safely(), CALENDAR)


class Handler(BaseHTTPRequestHandler):


    def log_message(self, *args):
        pass


    def do_GET(self):
        if self.path.endswith("redirect"):
            self.send_response(302)
            self.send_header("Location", "/private/fixture-secret/ok")
            self.end_headers()
            return
        body = CALENDAR if self.path.endswith("ok") else b""
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ProtocolPrivacyTests(unittest.IsolatedAsyncioTestCase):


    async def test_actual_stdio_success_redirect_and_error(self):
        fixture = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=fixture.serve_forever, daemon=True)
        worker.start()
        try:
            for suffix in ("ok", "redirect", "missing"):
                url = f"http://127.0.0.1:{fixture.server_port}/private/fixture-secret/{suffix}"
                parameters = StdioServerParameters(command=sys.executable, args=["-c", "from ics_mcp.server import main; main()"], env={"ICS_URL": url, "ICS_TIMEZONE": "UTC"})
                with tempfile.TemporaryFile(mode="w+") as logs:
                    with anyio.fail_after(20):
                        async with stdio_client(parameters, errlog=logs) as (reader, writer):
                            async with ClientSession(reader, writer) as session:
                                await session.initialize()
                                self.assertEqual(len((await session.list_tools()).tools), 5)
                                result = await session.call_tool("get_calendar_info", {})
                                self.assertEqual(bool(result.isError), suffix == "missing")
                                self.assertNotIn("fixture-secret", result.model_dump_json())
                    logs.seek(0)
                    self.assertNotIn("fixture-secret", logs.read())
        finally:
            fixture.shutdown()
            fixture.server_close()
            worker.join()


if __name__ == "__main__":
    unittest.main()
