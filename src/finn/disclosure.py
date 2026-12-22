"""What the Server will learn, shown before either Server write (WR8; design section 6 disclosure table; wording proposed, content fixed by the blueprint, O2)."""
VERSION = "d1-2026-12-04"
TEXT = {
    "submit": ("The Server will learn: the symbol, your token name (`<user>.desk`), the time, and the result. It will not learn: positions, capital, "
               "whether you trade it, or anything else. An approved idea becomes a public thesis with no name or token. A discard or rejection is "
               "visible only to you. There is no free-text field."),
    "ticker request": ("The Server will learn: the symbol and the date first requested, as an anonymous counter. It will not learn who asked."),
    "list add": ("The DataFeeder on this host will learn: the symbol, the named list it was added to, and the time "
                 "(audited as user:cli in the feeder's settings). It is a local change on your own Mode C box plus "
                 "your approval log; no network call is made and nothing leaves the machine."),
    "list rm": ("The DataFeeder on this host will learn: the symbol, the named list it was removed from, and the "
                "time (audited as user:cli). Local change only; no network call, nothing leaves the machine."),
}
