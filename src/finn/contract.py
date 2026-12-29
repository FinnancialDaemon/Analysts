"""W13's copy of the Proxy allow-list (docs/proxy.md v0.3 section 4, 42 routes, plus the four Predictor routes of IF-B8) and the tool, or the written reason, for each GET (operator-tools.md section 2).

A test parses the allow-list in Blueprints/docs/proxy.md (when that checkout is next to this repo) and compares it with ALLOW_LIST; another requires a tool or
a NO_TOOL row for every GET and refuses a tool for any route outside the list or for a POST.
"""

ALLOW_LIST = (
    ("GET", "/datafeeder/v1/health"), ("GET", "/datafeeder/v1/symbols"), ("GET", "/datafeeder/v1/bars/{symbol}"), ("GET", "/datafeeder/v1/bars"),
    ("GET", "/datafeeder/v1/quotes/{symbol}"), ("GET", "/datafeeder/v1/adjustments"), ("GET", "/datafeeder/v1/lists/{name}"), ("GET", "/datafeeder/v1/earnings"),
    ("GET", "/datafeeder/v1/earnings/calendar"), ("GET", "/datafeeder/v1/futures"),
    ("GET", "/newsfeeder/v1/health"), ("GET", "/newsfeeder/v1/news"), ("GET", "/newsfeeder/v1/tickers/{symbol}/news"), ("GET", "/newsfeeder/v1/news/search"),
    ("GET", "/newsfeeder/v1/news/{id}"), ("GET", "/newsfeeder/v1/lists/{name}"), ("GET", "/newsfeeder/v1/counts"),
    ("GET", "/screener/v1/health"), ("GET", "/screener/v1/ideas"), ("GET", "/screener/v1/ideas/{idea_id}"), ("GET", "/screener/v1/ideas/{idea_id}/grades"),
    ("GET", "/screener/v1/grades"), ("GET", "/screener/v1/profiles"), ("GET", "/screener/v1/runs"), ("GET", "/screener/v1/ticker-requests"),
    ("POST", "/screener/v1/ticker-requests"),
    ("GET", "/eventhub/v1/health"), ("GET", "/eventhub/v1/events"), ("GET", "/eventhub/v1/events/stream"), ("GET", "/eventhub/v1/cursor"),
    ("POST", "/eventhub/v1/cursor"), ("GET", "/eventhub/v1/kinds"),
    ("GET", "/desk/v1/health"), ("POST", "/desk/v1/submissions"), ("GET", "/desk/v1/submissions/{id}"),
    ("GET", "/registrar/v1/health"), ("GET", "/registrar/v1/theses"), ("GET", "/registrar/v1/theses/{thesis_id}"), ("GET", "/registrar/v1/theses/{thesis_id}/events"),
    ("GET", "/registrar/v1/theses/{thesis_id}/outcome"), ("GET", "/registrar/v1/stats"), ("GET", "/registrar/v1/gate"),
    # IF-B8 (design v2.1): the Predictor, GET only, the user's `pd_` token. proxy.md lists them with its v0.4 revision.
    ("GET", "/predictor/v1/health"), ("GET", "/predictor/v1/scores"), ("GET", "/predictor/v1/scores/{thesis_id}"), ("GET", "/predictor/v1/models"),
)

# tool name -> the GET route it calls (every tool is exactly one route)
TOOL_ROUTES = {
    "datafeeder_symbols": "/datafeeder/v1/symbols", "datafeeder_bars": "/datafeeder/v1/bars/{symbol}", "datafeeder_bars_batch": "/datafeeder/v1/bars",
    "datafeeder_quote": "/datafeeder/v1/quotes/{symbol}", "datafeeder_adjustments": "/datafeeder/v1/adjustments", "datafeeder_list_members": "/datafeeder/v1/lists/{name}",
    "datafeeder_earnings": "/datafeeder/v1/earnings", "datafeeder_earnings_calendar": "/datafeeder/v1/earnings/calendar", "datafeeder_futures": "/datafeeder/v1/futures",
    "newsfeeder_news": "/newsfeeder/v1/news", "newsfeeder_ticker_news": "/newsfeeder/v1/tickers/{symbol}/news", "newsfeeder_search": "/newsfeeder/v1/news/search",
    "newsfeeder_item": "/newsfeeder/v1/news/{id}", "newsfeeder_list_members": "/newsfeeder/v1/lists/{name}", "newsfeeder_counts": "/newsfeeder/v1/counts",
    "screener_ideas": "/screener/v1/ideas", "screener_idea": "/screener/v1/ideas/{idea_id}", "screener_idea_grades": "/screener/v1/ideas/{idea_id}/grades",
    "screener_grades": "/screener/v1/grades", "screener_profiles": "/screener/v1/profiles", "screener_runs": "/screener/v1/runs",
    "ticker_request_status": "/screener/v1/ticker-requests",
    "theses_list": "/registrar/v1/theses", "thesis_get": "/registrar/v1/theses/{thesis_id}", "thesis_events": "/registrar/v1/theses/{thesis_id}/events",
    "thesis_outcome": "/registrar/v1/theses/{thesis_id}/outcome", "thesis_stats": "/registrar/v1/stats", "gate_report": "/registrar/v1/gate",
    "submission_get": "/desk/v1/submissions/{id}",
    "predictor_scores": "/predictor/v1/scores", "predictor_score": "/predictor/v1/scores/{thesis_id}", "predictor_models": "/predictor/v1/models",
    "serverhub_events": "/eventhub/v1/events", "serverhub_kinds": "/eventhub/v1/kinds",
}
# Local tools: no Server route. The private hub is read with its own token; the personal Registrar (W7/W9) is read locally and never sent anywhere.
LOCAL_TOOLS = ("localhub_events", "registrar_portfolios", "registrar_positions", "registrar_pending", "registrar_decisions", "registrar_orders", "datafeeder_ratings", "datafeeder_ratings_symbol")
# GET routes with no tool, and why (the test requires this table to be exhaustive)
NO_TOOL = {
    "/datafeeder/v1/health": "covered by `finn status` (IF-W17)", "/newsfeeder/v1/health": "covered by `finn status` (IF-W17)",
    "/screener/v1/health": "covered by `finn status` (IF-W17)", "/eventhub/v1/health": "covered by `finn status` (IF-W17)",
    "/desk/v1/health": "covered by `finn status` (IF-W17)", "/registrar/v1/health": "covered by `finn status` (IF-W17)",
    "/predictor/v1/health": "covered by `finn status` (IF-W17)",
    "/eventhub/v1/events/stream": "a long-lived SSE stream is the Waker's and W10's, not an agent tool",
    "/eventhub/v1/cursor": "each consumer's own position; an agent never moves or reads a cursor",
}
# Server prefixes `finn mcp` may call, and the lists a list tool may name (P10)
PUBLIC_LISTS = ("universe", "priority", "benchmarks")
# Tools whose reply carries a `label`: a score is advisory only (design 4.6 Predictor rules, IF-B8)
ADVISORY_TOOLS = ("predictor_scores", "predictor_score", "predictor_models")
ADVISORY_LABEL = "ADVISORY ONLY: a score from the Predictor, not a recommendation; it never replaces Counsel's veto, the Validator or the user's decision. Quote the model_version and sample_size beside it."
