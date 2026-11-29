# Calendar feed hardening

These unreleased changes build on upstream commit `7434b92def69c8a6812c569e137e4ce32ac12e61`. They preserve the five read-only tools and STDIO transport while fixing privacy and correctness issues found in a source audit and synthetic protocol tests. No account-specific URL, calendar contents or deployment configuration belongs in this repository.

## Privacy and transport

Private URL logging and safe fetch/parser errors are addressed by a separate companion PR. This branch does not include that privacy fix; it retains upstream logging/error behavior so the privacy change can be reviewed and merged independently.

Feed downloads stream rather than loading an unlimited response into memory. File reads use the same byte limit. HTTPS and `webcal://` are supported; plain HTTP is restricted to loopback fixtures. Each redirect is checked against the original host plus optional explicit additional hosts, and HTTPS cannot downgrade to HTTP. Embedded credentials and nonstandard HTTPS ports are rejected. Redirect responses do not allow the assistant to choose an arbitrary fetch URL. System proxy environment variables are not used.

URL schemes are case-insensitive, so uppercase and mixed-case `webcal` URLs also convert to HTTPS. Original hosts, redirect destinations and `ICS_ALLOWED_HOSTS` entries use HTTPX's ASCII/IDNA hostname normalization before comparison. Equivalent Unicode and punycode spellings match without granting access to other hosts or permitting a protocol downgrade.

The timeout covers individual network operations. DNS resolution, redirects and multiple network operations can exceed that value in total. There is no claim of a hard wall-clock deadline or automatic retry. Network failures remain visible to the caller through sanitized error categories.

## Dates and returned events

An explicit midnight end timestamp no longer expands to the end of that day. Whole-day expansion applies only to bare ISO dates and the supported relative date words. Reversed ranges are rejected by both list and search, and ranges wider than 366 elapsed days fail before fetching. Bounds are normalized to UTC for ordering and elapsed-span validation. The recurrence library receives fixed-offset local bounds, padded by the offset change across the interval, because its datetime arithmetic can reset the DST fold and UTC-only bounds shift floating/all-day selection. Recurrence work is budgeted over that padded interval; a final UTC overlap filter removes extra occurrences. Event output remains in the configured timezone. An invalid explicit IANA timezone now fails startup instead of silently falling back.

The loopback HTTP exception is permanently disabled as soon as a redirect chain reaches HTTPS. A loopback HTTP-to-HTTPS upgrade is allowed, but a later return to HTTP is rejected before that request is issued.

Cancelled occurrences are filtered after recurrence expansion so that a cancelled detached override does not resurrect its original occurrence. Existing all-day exclusive end dates, EXDATE and DST behavior are retained. Sorting uses absolute instants to order repeated local times correctly at the autumn DST transition. Event `URL` values are preserved when supplied; the connector does not invent booking links.

Tools advertise `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true` and `openWorldHint=true`. Read-only describes the absence of calendar mutation. It does not guarantee a feed stays unchanged between calls.

## Resource limits

The feed and serialized event-data limits are each 2 MiB. A query can return no more than 1,000 events. Limits produce an explicit error rather than a partial result that could be mistaken for a complete itinerary. Event-data accounting includes descriptions before optional omission, so a feed with very large descriptions may hit the limit even when descriptions are not requested. Protocol envelope overhead is additional.

Before calling the recurrence library, the server estimates recurrence periods from DTSTART to the query end and the possible candidate occurrences within the requested overlap window. It accounts for interval, BY-time multiplicity, weekly/monthly/yearly day multiplicity, explicit dates and exclusion rules. Budgets are 100,000 estimated recurrence steps and 10,000 estimated expansion candidates. The estimate is intentionally conservative: filters such as BYSETPOS can reduce actual output but do not increase the allowed budget. Large or old recurring calendars may require a simpler feed even for a narrow range.

Preflight also rejects positional selections that cannot select any candidate within a frequency period, for both RRULE and EXRULE. For example, `FREQ=MINUTELY;BYSECOND=0;BYSETPOS=2` has at most one candidate per minute and cannot select position two. Positive, negative and mixed positions remain supported when at least one can select a candidate. The bound is conservative; it is not an exhaustive recurrence satisfiability solver.

Estimated work cannot bound an iterator that scans empty filtered periods without yielding. Actual expansion therefore runs through the installed package's internal Python worker, using the same interpreter and a five-second subprocess execution timeout. A timeout kills and reaps that owned child rather than leaving its iterator running in the MCP process. Startup and operating-system cleanup can add overhead; this is not an overall HTTP or tool deadline. Each worker reads calendar input and returns bounded results through anonymous pipes, opens no network connection, and requires no writable checkout or dependency downloads. Its environment omits `ICS_URL`, raw stderr is not forwarded, and worker failures return fixed error messages rather than private calendar data or tracebacks.

These limits reduce accidental excessive work. They do not make the Python parser or recurrence library a security sandbox for hostile inputs or impose an operating-system memory quota. Provision trusted personal feeds and retain service-level resource controls where required.

## Dependency and verification record

The MCP SDK requirement is raised to `>=1.30.0,<2` to match the tested v1 interface, with the release verified on PyPI before selection. A committed `uv.lock` records the runtime and transitive resolution; it is not an assertion that every build-system input or target platform has been verified. Package version remains upstream's `0.1.0` until a release is deliberately selected.

This branch has an independent synthetic regression suite exercising calendar behavior, transport policy and all five tools through real MCP subprocesses. The companion privacy PR separately tests URL redaction in stderr and error responses. Linux packaging and gateway integration must be tested separately before deployment. A public upstream PR should include these generic changes and tests, not private infrastructure or live-feed evidence.
