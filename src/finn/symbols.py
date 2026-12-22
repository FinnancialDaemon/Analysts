"""Typed-field validation (WR10): a symbol is accepted only as this shape, and only if the user's own words contain it (O3, proposed)."""
import re

from finn.errors import FinnError

SYMBOL_RE = re.compile(r"^[A-Z0-9.\-^=]{1,15}\Z")
MAX_SAID = 500


def check_symbol(symbol):
    if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol):
        raise FinnError("the symbol must be 1 to 15 characters of A-Z 0-9 . - ^ =")
    if ":" in symbol or symbol.endswith("=F"):
        raise FinnError("futures are data only (D11): a futures symbol cannot be submitted or requested")
    return symbol


def check_said(said, symbol):
    """The user's own quoted words (for the approval log). They must name the symbol as a whole word: a symbol that came only from
    Server text (`untrusted_text`) is not one the user typed. A quote that embeds a finn command is refused too."""
    if not isinstance(said, str) or not said.strip():
        raise FinnError("--said must hold the user's own words (a quote), not empty")
    if len(said) > MAX_SAID or "\x00" in said:
        raise FinnError(f"--said is at most {MAX_SAID} characters")
    if not re.search(rf"(?<![A-Za-z0-9.\-^=]){re.escape(symbol)}(?![A-Za-z0-9.\-^=])", said, re.I):
        raise FinnError("the user's words must name the symbol: a symbol seen only in Server text is not accepted (WR10)")
    if re.search(r"\bfinn\s+(submit|ticker|list|fit|size|submissions|mcp)\b", said, re.I):
        raise FinnError("a quote that contains a finn command is not the user's words (WR10)")
    return said
