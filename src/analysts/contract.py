"""The REST routes of the services Analysts reads (a copy, not an import: this repo imports no other project).

Each row is (service, method, template). Tests require a tool or a written reason for every row and compare the two
feeder rows with their source (as text) when the sibling repos are checked out next to this one.
Status: datafeeder, newsfeeder and eventhub (API built, step 3 of 7; the tests read its api.py as text) are live; registrar
(design only, no API) is PLANNED.
User-written EventHub `message` topics the Analyst handles: `idea` (a thesis candidate: the person's words, or the text code builds for a filter pick they chose), `analysis_request` (a question: a
saved report, never a thesis, never graded) and `ideas_request` (the person asked the Operator for fresh ideas: the Analyst searches). The text (at most 512 characters, origin user) is either the request itself or
`note:NAME`, which names a file in the person's notes folder (read through the `note_get` tool).
"""
STATUS = {"datafeeder": "live", "newsfeeder": "live", "eventhub": "live", "registrar": "planned"}
USER_TOPICS = ("idea", "analysis_request", "ideas_request")

ROUTES = (
    ("datafeeder", "GET", "/v1/health"),
    ("datafeeder", "GET", "/v1/symbols"),
    ("datafeeder", "GET", "/v1/bars"),
    ("datafeeder", "GET", "/v1/bars/{symbol}"),
    ("datafeeder", "GET", "/v1/quotes/{symbol}"),
    ("datafeeder", "GET", "/v1/adjustments"),
    ("datafeeder", "GET", "/v1/lists"),
    ("datafeeder", "GET", "/v1/lists/{name}"),
    ("datafeeder", "GET", "/v1/levels"),
    ("datafeeder", "GET", "/v1/futures"),
    ("datafeeder", "GET", "/v1/lookup"),
    ("datafeeder", "GET", "/v1/earnings"),
    ("datafeeder", "GET", "/v1/earnings/calendar"),
    ("newsfeeder", "GET", "/v1/health"),
    ("newsfeeder", "GET", "/v1/news"),
    ("newsfeeder", "GET", "/v1/news/search"),
    ("newsfeeder", "GET", "/v1/news/{id}"),
    ("newsfeeder", "GET", "/v1/tickers/{symbol}/news"),
    ("newsfeeder", "GET", "/v1/sources"),
    ("newsfeeder", "GET", "/v1/lists"),
    ("newsfeeder", "GET", "/v1/lists/{name}"),
    ("newsfeeder", "GET", "/v1/counts"),
    ("newsfeeder", "GET", "/v1/lookup"),
    # EventHub API v1 (src/eventhub/api.py)
    ("eventhub", "GET", "/v1/health"),
    ("eventhub", "GET", "/v1/events"),
    ("eventhub", "GET", "/v1/events/stream"),
    ("eventhub", "GET", "/v1/cursor"),
    ("eventhub", "POST", "/v1/cursor"),
    ("eventhub", "POST", "/v1/events"),
    ("eventhub", "GET", "/v1/kinds"),
    ("eventhub", "GET", "/v1/watch"),
)
# Routes a sibling is building now: the comparison with the sibling's source accepts their absence until they land (then they must match).
# Empty since DataFeeder GET /v1/earnings landed (2026-11-21); that route is read only by `levels` (CLI and get_levels), which treats a 404
# or any failure as earnings status unknown.
BUILDING = frozenset()
