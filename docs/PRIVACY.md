# Private calendar feed URLs

Published calendar URLs often contain tokens that grant read access without another login. HTTPX emits request URLs at INFO, and default HTTP exceptions include them in their messages. With FastMCP's normal logging and tool-error handling, these values can reach stderr and MCP clients.

The fetch boundary now suppresses HTTP client request logging and translates HTTP, timeout, network, file and invalid-URL failures into safe errors. HTTP status codes remain available. Parser errors are sanitized separately because malformed documents can echo private feed contents. Original exception chaining is suppressed so formatted tracebacks do not restore the discarded URL or file path.

This change preserves the existing fetch method, redirects, proxy behavior, cache timing, tool schemas and dependency requirements. It adds no calendar writes or new network destinations. It does not change event fields intentionally returned by the tools or protect against explicitly enabling verbose wire logging in a surrounding application.

Run the synthetic unit and actual MCP STDIO regression tests with the project's installed dependencies:

```bash
uv run python -m unittest discover -s tests -v
```

The tests use only dummy URLs, calendar data, HTTP mocks and a loopback server. They inspect success, redirect and error responses plus captured stderr. No real calendar account or provider is contacted.
