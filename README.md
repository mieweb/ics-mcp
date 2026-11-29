# ics-mcp

A tiny, **read-only** [Model Context Protocol](https://modelcontextprotocol.io)
(MCP) server that exposes an iCalendar (`.ics`) feed as calendar-query tools.

It is designed for **published calendar URLs** — for example an Outlook /
Exchange Online calendar shared via *Publish calendar → ICS link*, or any other
`webcal`/`https` `.ics` feed. Because it consumes an anonymous published feed,
it needs **no OAuth, no app registration, and no admin consent** — which makes
it a practical way to give an AI assistant read access to a Microsoft 365
calendar when Microsoft Graph admin consent is not available.

Recurring events are expanded into individual occurrences on query.

> **Read-only by design.** There are no tools that create, modify, or delete
> events. The server only ever performs HTTP GETs against the feed URL.

## Tools

| Tool | Description |
| --- | --- |
| `list_events(start, end, include_description=False)` | Events between two dates/times. Accepts `today`/`tomorrow`, ISO dates, or full timestamps. |
| `list_today(include_description=False)` | Everything happening today. |
| `list_upcoming(days=7, include_description=False)` | Events from now through the next N days (1–90). |
| `search_events(query, start=None, end=None, include_description=False)` | Case-insensitive substring match over title, location, organizer, attendees, and description. |
| `get_calendar_info()` | Feed name, timezone, master event count, cache TTL. |

## Configuration

All configuration is via environment variables:

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `ICS_URL` | **yes** | — | `https://…/calendar.ics` feed URL (or a `file://` path). |
| `ICS_CALENDAR_NAME` | no | `Calendar` | Friendly name reported in tool output. |
| `ICS_TIMEZONE` | no | system local | IANA timezone for queries and returned times; invalid explicit names fail startup. |
| `ICS_CACHE_TTL` | no | `300` | Cache lifetime in seconds, from 0 to 86400; zero disables caching. |
| `ICS_HTTP_TIMEOUT` | no | `30` | Per-network-operation timeout, greater than zero and at most 120 seconds. |
| `ICS_ALLOWED_HOSTS` | no | empty | Comma-separated additional HTTPS redirect hostnames; the original feed host is always allowed. |

## Limits and event handling

A bare ISO end date includes the whole day; an explicit timestamp, including midnight, is used as supplied. Ordering and elapsed query spans are validated by UTC instant across DST transitions. Event selection preserves local all-day and floating-time behavior, and returned times use `ICS_TIMEZONE`. Cancelled occurrences are excluded after recurrence expansion, all-day end dates remain exclusive, and results are sorted by absolute time. Event `URL` fields are returned when supplied. All five tools carry read-only MCP annotations.

Feeds are limited to 2 MiB of decoded content. Query spans cannot exceed 366 days, and results are limited to 1,000 events and approximately 2 MiB of event data. Conservative recurrence budgets and provably impossible positional rules are checked before expansion. Remaining expansion runs in a separate Python worker with a five-second execution timeout, including rules whose empty periods never yield a result. Expensive calendars may be rejected even when filters would yield fewer events; results are rejected rather than silently truncated. Worker startup and cleanup add overhead, and HTTP timeouts still apply separately. See [the hardening notes](docs/HARDENING.md) for tradeoffs and compatibility changes.

HTTPS and `webcal://` are supported, including uppercase and mixed-case schemes. Plain HTTP is restricted to loopback fixtures. Redirects are limited to five and checked before each request; after any HTTPS hop, later HTTP redirects are rejected, including chains that started on loopback HTTP. Host comparisons normalize Unicode and punycode spellings to the same IDNA representation; additional redirect hosts require `ICS_ALLOWED_HOSTS`. Inherited proxy environment variables are not used. The cache uses a monotonic clock and a failed refresh remains an error rather than silently serving expired data.

## Usage

### Run with `uvx` (no install)

```bash
ICS_URL="https://outlook.office365.com/owa/calendar/<id>/calendar.ics" \
  uvx --from git+https://github.com/mieweb/ics-mcp ics-mcp
```

### opencode / Claude Desktop MCP config

```jsonc
{
  "mcp": {
    "ics_calendar": {
      "type": "local",
      "command": [
        "uvx",
        "--from",
        "git+https://github.com/mieweb/ics-mcp",
        "ics-mcp"
      ],
      "environment": {
        "ICS_URL": "https://outlook.office365.com/owa/calendar/<id>/calendar.ics",
        "ICS_CALENDAR_NAME": "My Calendar",
        "ICS_TIMEZONE": "America/New_York"
      }
    }
  }
}
```

(Claude Desktop uses the same shape under `mcpServers` with `command` +
`args` split out.)

## Getting a published ICS URL from Outlook / Microsoft 365

1. Open **Outlook on the web** → **Settings** → **Calendar** → **Shared
   calendars**.
2. Under **Publish a calendar**, pick the calendar and a permission level
   (*Can view all details* for full event info).
3. Click **Publish**, then copy the **ICS** link (not the HTML link).
4. Use that URL as `ICS_URL`.

Anyone with the published ICS link can read the calendar, so treat the URL as a
secret and keep it out of source control (pass it via `environment`, as above).

## Development

```bash
git clone https://github.com/mieweb/ics-mcp
cd ics-mcp
ICS_URL="file:///path/to/calendar.ics" uv run ics-mcp
```

Install the locked dependencies and run the regression tests:

```bash
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
```

Tests use synthetic calendars, HTTP mocks and a loopback-only fixture for real MCP STDIO sessions. No real calendar provider is contacted. Provision a reviewed, locked environment before launching this server as a service; copying a macOS virtual environment to Linux is not supported.

## License

MIT © Medical Informatics Engineering
