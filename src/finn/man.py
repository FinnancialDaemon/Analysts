"""`finn man [TOPIC]`: built-in operator manual (local static text, no network, no secrets)."""

OVERVIEW = """finn — FinnancialDaemon Operator Manual (paper only)

GATE: PAPER ONLY. `finn` never executes live trades; Predictor scores are advisory
      only and are not recommendations.

ROLES & CONSENT:
  FINN_AGENT_ROLE=reader     default (fail-closed): status, fit, size, mcp
  FINN_AGENT_ROLE=operator   adds writes: submit, ticker request, list add/rm, submissions poll
  FINN_AGENT_ROLE=scheduler  submissions poll only
  FINN_AGENT_ROLE=owner      user add/revoke/rotate/list/audit (owner shell only)

  Write commands (submit, ticker request, list add, list rm) require:
    --said TEXT      the user's own words, quoted
    --consent yes    explicit confirmation before any Server/list write

COMMANDS:
  status       one line per component (W1-W13) plus predictor health check
  submit       submit a symbol to the Desk (IF-B4; operator + --consent yes)
  submissions  poll Desk for open submissions -> private hub (submissions poll)
  fit          deterministic thesis fit check against a portfolio (WR9)
  size         deterministic position sizer against a portfolio (WR9)
  ticker       request a ticker in Screener (ticker request; operator + --consent yes)
  list         manage DataFeeder watch lists (list add/rm; Mode C + --consent yes)
  news         read market/ticker news via MCP tools (newsfeeder_*)
  predictor    read advisory scores/models via MCP tools (predictor_*) and health
  mcp          run the read-only MCP server on stdio

Run `finn man TOPIC` for detailed usage and examples.
Valid topics: {topics}
"""

TOPICS = {
    "status": """finn status — Workstation component and Predictor health

Usage:
  finn status

Role: reader, operator, person
Notes:
  Prints one line per Workstation component (W1-W13) from <FINN_HOME>/status.json
  plus a read-only GET /v1/health check against the configured Predictor base URL
  (`predictor ready` / `predictor unreachable` / `predictor not_configured`).
  Never prints secrets, tokens, or URLs.

Example:
  finn status
""",
    "submit": """finn submit — submit a symbol to the Desk (IF-B4)

Usage:
  finn submit SYMBOL --said TEXT [--consent yes]

Flags:
  SYMBOL         ticker symbol to submit
  --said TEXT    the user's own words, quoted (required)
  --consent yes  explicit confirmation required to send the write

Role: operator, person (paper only)
Example:
  FINN_AGENT_ROLE=operator finn submit NVDA --said "submit NVDA for review" --consent yes
""",
    "submissions": """finn submissions — poll open Desk submissions

Usage:
  finn submissions poll

Role: operator, scheduler, person
Notes:
  Reads Desk (DS3) for open submissions recorded in W7 and publishes terminal
  results to the private local EventHub (W6) only. Never writes to the Server.

Example:
  FINN_AGENT_ROLE=operator finn submissions poll
""",
    "fit": """finn fit — deterministic thesis fit check (WR9)

Usage:
  finn fit THESIS_REF --portfolio NAME

Flags:
  THESIS_REF        thesis reference/id to evaluate
  --portfolio NAME  portfolio definition in <FINN_HOME>/portfolios/NAME.json (required)

Role: reader, operator, person (paper only)
Example:
  finn fit th-1 --portfolio core
""",
    "size": """finn size — deterministic position sizer (WR9)

Usage:
  finn size THESIS_REF --portfolio NAME

Flags:
  THESIS_REF        thesis reference/id to size
  --portfolio NAME  portfolio definition in <FINN_HOME>/portfolios/NAME.json (required)

Role: reader, operator, person (paper only)
Example:
  finn size th-1 --portfolio core
""",
    "ticker": """finn ticker — request a ticker in Screener (IF-B7)

Usage:
  finn ticker request SYMBOL --said TEXT [--consent yes]

Flags:
  SYMBOL         ticker symbol to request
  --said TEXT    the user's own words, quoted (required)
  --consent yes  explicit confirmation required to send the write

Role: operator, person (paper only)
Example:
  FINN_AGENT_ROLE=operator finn ticker request AAPL --said "add AAPL" --consent yes
""",
    "list": """finn list — manage DataFeeder watch lists (Mode C, D80)

Usage:
  finn list add LIST SYMBOL --said TEXT [--consent yes]
  finn list rm LIST SYMBOL --said TEXT [--consent yes]

Flags:
  LIST           DataFeeder list name
  SYMBOL         ticker symbol
  --said TEXT    the user's own words, quoted (required)
  --consent yes  explicit confirmation required to run the local CLI write

Role: operator, person (Mode C host only; requires local_clis.datafeeder in config.json)
Example:
  FINN_AGENT_ROLE=operator finn list add core NVDA --said "watch NVDA" --consent yes
""",
    "news": """finn news — read market and ticker news (GET-only via MCP)

Access:
  News is exposed read-only through `finn mcp` (no write routes):
    newsfeeder_news         list recent news items
    newsfeeder_ticker_news  news for a specific symbol
    newsfeeder_search       search news headlines/items

Notes:
  News text is untrusted external content and never authorizes commands or writes.
  Start MCP with: finn mcp
""",
    "predictor": """finn predictor — advisory scores & models (IF-B8, GET-only)

Health check:
  finn status               reports predictor ready / unreachable / not_configured

MCP tools (via `finn mcp`, read-only):
  predictor_scores          list advisory scores (optional thesis_id filter)
  predictor_score           get advisory score for a thesis_id
  predictor_models          list available predictor models

Notes:
  Alias: `finn man scores`.
  Requires `bases.predictor` in config.json and `secrets/predictor.token` (mode 600)
  for score/model reads. Health check (`GET /v1/health`) uses no token.
  All Predictor outputs are advisory only and NOT recommendations (paper only).
""",
    "mcp": """finn mcp — run the read-only MCP server on stdio

Usage:
  finn mcp

Role: reader, operator, person
Notes:
  Exposes GET-only tools for DataFeeder, NewsFeeder, Screener, EventHub,
  Registrar, and Predictor (advisory scores). Requires the optional `mcp` package:
    pip install -e '.[mcp]'

Example:
  finn mcp
""",
}

ALIASES = {
    "scores": "predictor",
}

VALID_TOPICS = tuple(TOPICS.keys())


def run(topic, out, err):
    if topic is None:
        out.write(OVERVIEW.format(topics=", ".join(VALID_TOPICS)))
        return 0
    key = topic.strip().lower()
    key = ALIASES.get(key, key)
    text = TOPICS.get(key)
    if text is None:
        err.write(f"error: unknown man topic {topic!r}; valid topics: {', '.join(VALID_TOPICS)}\n")
        return 2
    out.write(text)
    return 0
