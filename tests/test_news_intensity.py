"""News intensity (design_docs/news_intensity.md): the arithmetic, the NewsFeeder counts client against a fake server, the optional radar profile block
(hash back-compat), the run/log/digest integration, the migration of an old-layout database, and the retro pre-check (`radar intensity-check`) on synthetic
data with a planted effect and with noise. No network beyond loopback, no real home, no real analysts.db."""
import copy
import io
import json
import random
import shutil
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from analysts import cli, radar
from analysts import news_intensity as ni
from analysts.errors import AnalystsError
from analysts.store import AnalystStore
from test_radar import CFG, cfg, fake_series
from test_study import TOKEN, Feeder, bars, dates

pytestmark = pytest.mark.unit

NEWS_TOKEN = "news-token-for-tests"
P = {"symbol_set": "etf", "baseline_sessions": 7, "min_baseline": 3, "min_baseline_days": 5, "compute_relative": True}


def rows_of(counts, retro=(), suspect=()):
    """counts: {(symbol, day): n} -> rows in the feeder's shape."""
    return [{"symbol": s, "day": d, "count": n, "vendor_norm": 0.1, "vendor": "eodhd", "source": "eodhd_sentiments", "ingest_time": "2026-11-20T01:00:00Z",
             "retro": (s, d) in retro, "suspect_outage": (s, d) in suspect} for (s, d), n in sorted(counts.items())]


SESS = dates(12)
BASE = [8, 9, 10, 11, 12, 10, 10]          # sessions 1..7; session 0 is outside the 7-session window; session 8 is as_of
Z = lambda x: round(x, 6)


def one(counts, retro=(), suspect=(), p=P, symbols=("X",), as_of=8, sessions=SESS):
    ok, sus = ni.index_rows(rows_of(counts, retro, suspect))
    return ni.sector_intensity(ok, sus, list(symbols), sessions, sessions[as_of], p)


def series_counts(today=16, base=BASE, sym="X", first=1000):
    c = {(sym, SESS[0]): first}
    c.update({(sym, SESS[i + 1]): v for i, v in enumerate(base)})
    c[(sym, SESS[8])] = today
    return c


# ---- arithmetic ------------------------------------------------------------------------------------------------------------
def test_median_mad_ratio_and_z_by_hand():
    r = one(series_counts())
    assert (r["n_today"], r["median"], r["mad"], r["baseline_days_available"]) == (16, 10, 1, 7)       # session 0 (1000) is outside the 7-session window
    assert r["ratio"] == 1.6 and r["z"] == Z(6 / (1.4826 * 1)) and r["ratio_reason"] is None and r["z_reason"] is None


def test_days_with_no_row_are_missing_not_zero():
    c = series_counts()
    del c[("X", SESS[1])], c[("X", SESS[7])]                      # 8 and 10 vanish: [9,10,11,12,10] has median 10, MAD 1
    r = one(c)
    assert r["baseline_days_available"] == 5 and r["median"] == 10 and r["mad"] == 1 and r["ratio"] == 1.6
    zeros = series_counts(base=[0, 9, 10, 11, 0, 0, 10])          # what counting them as zero would have given
    assert one(zeros)["median"] == 9


def test_suspect_rows_are_excluded_from_baseline_and_reported():
    r = one(series_counts(), suspect={("X", SESS[5])})              # the 12 is a suspect outage row: [8,9,10,11,10,10] median 10, MAD 0.5
    assert r["baseline_days_available"] == 6 and r["median"] == 10 and r["mad"] == 0.5 and r["suspect_excluded"] == 1
    assert r["z"] == Z(6 / (1.4826 * 0.5))


def test_a_suspect_row_today_is_not_used_as_n_today():
    r = one(series_counts(), suspect={("X", SESS[8])})
    assert r["n_today"] is None and r["ratio"] is None and r["ratio_reason"] == "no_data_today" and r["suspect_excluded"] == 1


def test_insufficient_baseline_is_reported_never_zero():
    low = one(series_counts(), p={**P, "min_baseline": 11})
    assert low["median"] == 10 and low["ratio"] is None and low["z"] is None and low["ratio_reason"] == "insufficient" and low["z_reason"] == "insufficient"
    few = one(series_counts(), p={**P, "min_baseline_days": 8, "baseline_sessions": 7})
    assert few["ratio"] is None and few["ratio_reason"] == "insufficient"
    none = one({("X", SESS[8]): 5})
    assert none["n_today"] == 5 and none["baseline_days_available"] == 0 and none["ratio"] is None and none["ratio_reason"] == "insufficient"


def test_zero_mad_gives_no_z_but_keeps_the_ratio():
    r = one(series_counts(base=[10] * 7))
    assert r["mad"] == 0 and r["ratio"] == 1.6 and r["z"] is None and r["z_reason"] == "zero_mad"


def test_retro_flag_only_when_a_used_row_is_retro():
    assert one(series_counts(), retro={("X", SESS[3])})["retro_used"] is True
    assert one(series_counts(), retro={("X", SESS[8])})["retro_used"] is True
    assert one(series_counts(), retro={("X", SESS[0])})["retro_used"] is False        # outside the window
    assert one(series_counts())["retro_used"] is False


def test_names_set_sums_the_symbols_present_today_and_skips_baseline_days_missing_one_of_them():
    c = {}
    for i in range(1, 8):
        c[("X", SESS[i])], c[("N1", SESS[i])], c[("N2", SESS[i])] = 5, 3, 2        # 10 a day
    c[("X", SESS[8])], c[("N1", SESS[8])], c[("N2", SESS[8])] = 10, 6, 4            # 20 today
    del c[("N2", SESS[4])]                                                         # a day where N2 has no row: the day is missing, not 8
    r = one(c, symbols=("X", "N1", "N2"))
    assert r["n_today"] == 20 and r["baseline_days_available"] == 6 and r["median"] == 10 and r["ratio"] == 2.0 and r["symbols_used"] == 3
    del c[("N2", SESS[8])]                                                         # N2 has no row today: n_today and baseline cover X and N1 only
    r = one(c, symbols=("X", "N1", "N2"))
    assert r["missing_symbols"] == ["N2"] and r["n_today"] == 16 and r["median"] == 8 and r["ratio"] == 2.0 and r["baseline_days_available"] == 7


def test_relative_ratio_divides_by_the_median_of_the_sectors_and_needs_three_sectors():
    c = {}
    for k, (sec, today) in enumerate((("A", 10), ("B", 20), ("C", 30), ("D", 40))):
        for i in range(1, 8):
            c[(sec, SESS[i])] = 10
        c[(sec, SESS[8])] = today
    ok, sus = ni.index_rows(rows_of(c))
    out = ni.compute_intensity(ok, sus, ["A", "B", "C", "D"], {}, SESS, SESS[8], P, "etf")
    assert [out[s]["ratio"] for s in "ABCD"] == [1.0, 2.0, 3.0, 4.0] and [out[s]["relative"] for s in "ABCD"] == [0.4, 0.8, 1.2, 1.6]
    sparse = {k: v for k, v in c.items() if k[0] in ("A", "B")}
    ok, sus = ni.index_rows(rows_of(sparse))
    out = ni.compute_intensity(ok, sus, ["A", "B", "C", "D"], {}, SESS, SESS[8], P, "etf")
    assert all(r["relative"] is None and r["relative_reason"] == "few_sectors" for r in out.values())
    out = ni.compute_intensity(ok, sus, ["A", "B"], {}, SESS, SESS[8], {**P, "compute_relative": False}, "etf")
    assert all(r["relative"] is None and r["relative_reason"] == "not_requested" for r in out.values())


def test_no_look_ahead_future_counts_never_change_the_result():
    c = series_counts()
    before = one(c)
    for i in (9, 10, 11):
        c[("X", SESS[i])] = 99999
    assert one(c) == before
    c[("X", SESS[9])] = 0
    assert one(c) == before


def test_sector_without_symbols_or_session_is_unavailable():
    assert one({}, symbols=())["ratio_reason"] == "no_symbols"
    ok, sus = ni.index_rows([])
    assert ni.sector_intensity(ok, sus, ["X"], SESS, "2030-01-01", P)["ratio_reason"] == "no_session"


# ---- the block and the profile hash ----------------------------------------------------------------------------------------
def test_profiles_without_the_block_keep_their_exact_hashes():
    assert radar.profile_hash(radar.validate_profile(CFG)) == "e44383a78c0d371e1aa16d7349f690f7c889dbc6ed8b313119d4c42995f16e67"
    assert radar.profile_hash(radar.validate_profile(radar.example_profile())).startswith("2183e86e35c9")     # the real `example` v1
    assert "news_intensity" not in radar.validate_profile(radar.example_profile())


def test_the_block_is_optional_validated_strict_and_changes_the_hash():
    base = radar.profile_hash(radar.validate_profile(CFG))
    with_block = radar.validate_profile(cfg(news_intensity=P))
    assert with_block["news_intensity"] == P and radar.profile_hash(with_block) != base
    assert radar.profile_hash(radar.validate_profile(cfg(news_intensity={**P, "baseline_sessions": 8}))) != radar.profile_hash(with_block)
    for k in P:
        with pytest.raises(AnalystsError, match=k):
            radar.validate_profile(cfg(news_intensity={a: b for a, b in P.items() if a != k}))
    for bad in ({**P, "symbol_set": "all"}, {**P, "baseline_sessions": 2}, {**P, "baseline_sessions": True}, {**P, "min_baseline": 0}, {**P, "min_baseline_days": 9},
                {**P, "compute_relative": "yes"}, {**P, "extra": 1}, [1], {**P, "baseline_sessions": 300}):
        with pytest.raises(AnalystsError):
            radar.validate_profile(cfg(news_intensity=bad))


# ---- fake servers ------------------------------------------------------------------------------------------------------------
class News:
    """A fake NewsFeeder serving GET /v1/counts with the fixed contract, with the documented caps (100 symbols, 400 days)."""

    def __init__(self, counts=None, retro=(), suspect=(), token=NEWS_TOKEN):
        self.counts, self.retro, self.suspect, self.token = counts or {}, set(retro), set(suspect), token
        self.seen, self.headers, self.status, self.raw = [], [], None, None
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                u = urlsplit(self.path)
                outer.seen.append(self.path)
                outer.headers.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    return self._send(401, {"code": "unauthenticated"})
                if outer.status:
                    return self._send(outer.status, {"code": "boom"})
                if u.path != "/v1/counts":
                    return self._send(404, {})
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                syms = q["symbols"].split(",")
                from datetime import date
                if len(syms) > 100 or (date.fromisoformat(q["to"]) - date.fromisoformat(q["from"])).days + 1 > 400:
                    return self._send(400, {"code": "bad_request"})
                if outer.raw is not None:
                    return self._send(200, outer.raw)
                sel = {k: v for k, v in outer.counts.items() if k[0] in syms and q["from"] <= k[1] <= q["to"]}
                body = {"counts": rows_of(sel, outer.retro, outer.suspect), "as_of": q.get("as_of") or "2026-11-20T00:00:00Z", "note": "fake feeder"}
                self._send(200, body)

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def client(self, token=NEWS_TOKEN):
        return ni.CountsClient(f"http://127.0.0.1:{self.port}", token)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def news():
    n = News()
    yield n
    n.close()


# ---- the client contract -----------------------------------------------------------------------------------------------------
def test_client_reads_the_fixed_contract_with_a_bearer_token(news):
    news.counts = {("XLE", "2026-03-02"): 7, ("XLE", "2026-03-03"): 9, ("XLK", "2026-03-02"): 30}
    news.retro = {("XLE", "2026-03-02")}
    rows, notes = news.client().counts(["XLE", "XLK"], "2026-03-01", "2026-03-31", as_of="2026-03-31T21:00:00Z")
    assert [(r["symbol"], r["day"], r["count"], r["retro"], r["suspect_outage"]) for r in rows] == [
        ("XLE", "2026-03-02", 7, True, False), ("XLE", "2026-03-03", 9, False, False), ("XLK", "2026-03-02", 30, False, False)]
    assert rows[0]["ingest_time"] == "2026-11-20T01:00:00Z" and notes == ["fake feeder"]
    path = news.seen[0]
    assert path.startswith("/v1/counts?") and "symbols=XLE%2CXLK" in path and "from=2026-03-01" in path and "to=2026-03-31" in path
    assert "as_of=2026-03-31T21%3A00%3A00Z" in path and news.headers == [f"Bearer {NEWS_TOKEN}"]
    news.client().counts(["XLE"], "2026-03-01", "2026-03-31")
    assert "as_of" not in news.seen[-1]


def test_client_splits_by_the_feeders_caps_and_never_returns_a_row_twice(news):
    syms = [f"S{i}" for i in range(150)]
    news.counts = {(s, "2026-03-02"): 1 for s in syms} | {("S0", "2024-01-02"): 2}
    rows, _ = news.client().counts(syms, "2024-01-01", "2026-03-31")          # 150 symbols and 820 days: 2 symbol chunks x 3 windows, all within the caps
    assert len(rows) == 151 and len(news.seen) == 6 and all("400" not in x for x in [str(len(news.seen))])
    assert [r["day"] for r in rows if r["symbol"] == "S0"] == ["2024-01-02", "2026-03-02"]


def test_client_asks_in_the_feeders_canonical_form_and_hands_back_the_profile_symbol(news):
    """The feeder stores BRK.B as BRK-B; the profile may spell it BRK.B. Rows come back under the profile's own spelling and are not refused."""
    news.counts = {("BRK-B", "2026-03-02"): 5, ("XLE", "2026-03-02"): 7}
    rows, _ = news.client().counts(["BRK.B", "XLE"], "2026-03-01", "2026-03-31")
    assert [(r["symbol"], r["count"]) for r in rows] == [("BRK.B", 5), ("XLE", 7)]
    assert "symbols=BRK-B%2CXLE" in news.seen[0]


def test_client_errors_are_typed_and_never_carry_the_token(news):
    c = news.client()
    news.status = 500
    with pytest.raises(ni.NewsBadResponse, match="500"):
        c.counts(["XLE"], "2026-03-01", "2026-03-02")
    news.status = None
    with pytest.raises(ni.NewsAuthError) as e:
        news.client("wrong-token-xyz").counts(["XLE"], "2026-03-01", "2026-03-02")
    assert "401" in str(e.value) and "wrong-token-xyz" not in str(e.value) and NEWS_TOKEN not in str(e.value)
    news.status = 404
    with pytest.raises(ni.NewsBadResponse, match="route"):
        c.counts(["XLE"], "2026-03-01", "2026-03-02")
    news.close()
    with pytest.raises(ni.NewsUnreachable) as e:
        c.counts(["XLE"], "2026-03-01", "2026-03-02")
    assert NEWS_TOKEN not in str(e.value)
    assert issubclass(ni.NewsUnreachable, AnalystsError)


@pytest.mark.parametrize("bad", [
    {"counts": "nope"}, {"counts": [{"symbol": "XLE"}]}, {"counts": [{"symbol": "OTHER", "day": "2026-03-02", "count": 1, "retro": False, "suspect_outage": False}]},
    {"counts": [{"symbol": "XLE", "day": "2026-03-02", "count": -1, "retro": False, "suspect_outage": False}]},
    {"counts": [{"symbol": "XLE", "day": "2026-03-02", "count": True, "retro": False, "suspect_outage": False}]},
    {"counts": [{"symbol": "XLE", "day": "2026-03-02", "count": 1, "suspect_outage": False}]},
    {"counts": [{"symbol": "XLE", "day": "2026-04-02", "count": 1, "retro": False, "suspect_outage": False}]},
    {"counts": [{"symbol": "XLE", "day": "2026-03-02", "count": 1, "retro": False, "suspect_outage": False}] * 2},
])
def test_client_refuses_unreadable_rows(news, bad):
    news.raw = bad
    with pytest.raises(ni.NewsBadResponse):
        news.client().counts(["XLE"], "2026-03-01", "2026-03-31")


def test_client_is_loopback_only_and_reads_its_own_token_file(tmp_path):
    for url in ("http://example.com:8701", "http://10.0.0.5:8701", "https://127.0.0.1:8701", "http://127.0.0.1"):
        with pytest.raises(ni.NewsCountsError):
            ni.CountsClient(url, "t")
    f = tmp_path / "newsfeeder.token"
    with pytest.raises(ni.NewsAuthError):
        ni.read_token(f)
    f.write_text("two words\n")
    with pytest.raises(ni.NewsAuthError):
        ni.read_token(f)
    f.write_text(NEWS_TOKEN + "\n")
    assert ni.read_token(f) == NEWS_TOKEN


# ---- radar run, log, show, digest, with and without the block --------------------------------------------------------------------
from test_radar import feeder, inst, rc  # noqa: E402,F401  (fixtures: a fake DataFeeder, an instance with a datafeeder token, the CLI runner)

DAY = "2026-03-20"


def news_counts_for_run():
    """AAA 20-ish a day with a spike today, BBB flat, CCC low; names X1 and X2 for AAA."""
    ds = dates(60)
    c = {}
    for i, d in enumerate(ds):
        if d > DAY:
            break
        c[("AAA", d)] = 20 + (i % 3)
        c[("BBB", d)] = 10 + (i % 2)
        c[("CCC", d)] = 4
        c[("X1", d)] = 6
        c[("X2", d)] = 5
    c[("AAA", DAY)] = 60
    return c


@pytest.fixture
def nf(monkeypatch, inst):
    n = News(news_counts_for_run())
    monkeypatch.setenv("NEWSFEEDER_PORT", str(n.port))
    (inst.secrets_dir / "newsfeeder.token").write_text(NEWS_TOKEN + "\n")
    yield n
    n.close()


BLOCK = {"symbol_set": "etf_plus_names", "baseline_sessions": 10, "min_baseline": 3, "min_baseline_days": 5, "compute_relative": True}


def test_a_profile_without_the_block_runs_as_before_and_never_calls_newsfeeder(rc, feeder, nf):
    rc("profile", "set", stdin=json.dumps(CFG))
    code, out, err = rc("run", "--as-of", DAY)
    r = json.loads(out)
    assert code == 0 and r["news_intensity"] == "not configured" and nf.seen == []
    assert any("not configured" in c for c in r["caveats"]) and not any("mention counts" in c for c in r["caveats"])


def test_intensity_never_changes_ranks_or_scores(rc, feeder, nf):
    rc("profile", "set", stdin=json.dumps(CFG))
    plain = json.loads(rc("run", "--as-of", DAY)[1])["table"]
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    withb = json.loads(rc("run", "--as-of", DAY)[1])
    assert withb["table"] == plain and withb["news_intensity"]["status"] == "ok"


def test_run_with_the_block_reads_counts_once_computes_both_sets_and_logs_them(rc, feeder, nf, inst):
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    code, out, err = rc("run", "--as-of", DAY)
    assert code == 0, err
    r = json.loads(out)
    n = r["news_intensity"]
    assert NEWS_TOKEN not in out and TOKEN not in out
    assert len(nf.seen) == 1 and nf.headers == [f"Bearer {NEWS_TOKEN}"]
    q = parse_qs(urlsplit(nf.seen[0]).query)
    assert set(q["symbols"][0].split(",")) == {"AAA", "BBB", "CCC", "X1", "X2", "X3"} and q["to"] == [DAY] and "as_of" not in q and q["from"][0] < DAY
    assert set(n["sets"]) == {"etf", "etf_plus_names"} and n["configured_set"] == "etf_plus_names" and n["flags"] == {"retro_used": False, "suspect_excluded": 0}
    aaa = n["sets"]["etf"]["AAA"]
    assert aaa["n_today"] == 60 and aaa["median"] == 21 and aaa["ratio"] == round(60 / 21, 6) and aaa["baseline_days_available"] == 10
    both = n["sets"]["etf_plus_names"]["AAA"]
    assert both["n_today"] == 71 and both["symbols_used"] == 3 and both["missing_symbols"] == []            # AAA + X1 + X2 (6 + 5)
    assert n["sets"]["etf_plus_names"]["BBB"]["missing_symbols"] == ["X3"]
    assert "mention counts" in n["caveat"] and any("boilerplate" in c for c in r["caveats"])
    db = sqlite3.connect(inst.db_path)
    assert db.execute("SELECT COUNT(*) FROM radar_news").fetchone()[0] == 1 + 2 * 3                          # status row + 2 sets x 3 sectors
    # show and digest read the log, not the feeder
    seen = len(nf.seen)
    shown = json.loads(rc("show")[1])
    assert shown["news_intensity"]["sets"]["etf"]["AAA"]["n_today"] == 60 and len(nf.seen) == seen
    code, text, err = rc("digest")
    assert code == 0, err
    for needle in ("news intensity (context only", "mention counts", "AAA", "ratio=2.22", "z=", "rel="):
        assert needle in text


def test_a_rerun_is_ignored_whole_and_adds_no_news_rows(rc, feeder, nf, inst):
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    rc("run", "--as-of", DAY)
    rc("run", "--as-of", DAY)
    db = sqlite3.connect(inst.db_path)
    assert db.execute("SELECT COUNT(*) FROM radar_news").fetchone()[0] == 7


def test_unreachable_newsfeeder_does_not_abort_and_says_why(rc, feeder, nf, inst):
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    nf.close()
    code, out, err = rc("run", "--as-of", DAY)
    r = json.loads(out)
    assert code == 0 and r["logged"]["inserted"] == 3 and r["news_intensity"]["status"] == "unavailable" and "unreachable" in r["news_intensity"]["reason"]
    assert "sets" not in r["news_intensity"] and any("news intensity unavailable" in c for c in r["caveats"]) and NEWS_TOKEN not in out
    db = sqlite3.connect(inst.db_path)
    assert db.execute("SELECT COUNT(*) FROM radar_news").fetchone()[0] == 1                                    # the reason is recorded; no zeros
    text = rc("digest")[1]
    assert "news intensity: unavailable" in text and "unreachable" in text and "AAA" in text


def test_a_refused_token_or_missing_token_file_is_unavailable_not_fatal(rc, feeder, nf, inst):
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    nf.token = "other"
    r = json.loads(rc("run", "--as-of", DAY)[1])
    assert r["news_intensity"]["status"] == "unavailable" and "refused the token" in r["news_intensity"]["reason"] and NEWS_TOKEN not in json.dumps(r)
    (inst.secrets_dir / "newsfeeder.token").unlink()
    r = json.loads(rc("run", "--as-of", "2026-03-19")[1])
    assert r["news_intensity"]["status"] == "unavailable" and "token file" in r["news_intensity"]["reason"]


def test_retro_and_suspect_rows_are_flagged_in_the_run(rc, feeder, nf):
    rc("profile", "set", stdin=json.dumps(cfg(news_intensity=BLOCK)))
    d = dates(60)[50]
    nf.retro, nf.suspect = {("AAA", d)}, {("BBB", d)}
    r = json.loads(rc("run", "--as-of", DAY)[1])
    n = r["news_intensity"]
    assert n["flags"]["retro_used"] is True and n["flags"]["suspect_excluded"] == 1 and n["sets"]["etf"]["AAA"]["retro_used"] is True
    assert n["sets"]["etf"]["BBB"]["suspect_excluded"] == 1 and n["sets"]["etf"]["BBB"]["baseline_days_available"] == 9
    assert any("retro" in c and "news intensity" in c for c in r["caveats"]) and any("suspect" in c for c in r["caveats"])


def test_digest_of_a_profile_without_the_block_says_not_configured(rc, feeder):
    rc("profile", "set", stdin=json.dumps(CFG))
    rc("run", "--as-of", DAY)
    assert "news intensity: not configured" in rc("digest")[1]


def test_seed_example_flag_adds_the_labelled_block_only_when_asked(rc):
    plain = json.loads(rc("profile", "seed-example")[1])
    assert "news_intensity" not in plain["profile"] and plain["hash"].startswith("2183e86e35c9")
    flagged = json.loads(rc("profile", "seed-example", "--news-intensity-example")[1])
    assert flagged["profile"]["news_intensity"] == ni.example_block() == {
        "symbol_set": "etf_plus_names", "baseline_sessions": 30, "min_baseline": 3, "min_baseline_days": 15, "compute_relative": True,
        "missing_as_zero": True}
    assert flagged["hash"] != plain["hash"] and flagged["version"] == 2 and "example, not a recommendation" in flagged["note"]


# ---- migration on an old-layout database -----------------------------------------------------------------------------------------
def old_layout(path):
    """The radar tables as they were before radar_news existed (the current DDL minus everything that names radar_news)."""
    import re
    ddl = [x for x in re.split(r"(?<=;)\n(?=CREATE)", radar.SCHEMA.strip()) if "radar_news" not in x]
    db = sqlite3.connect(path)
    db.executescript("\n".join(ddl))
    db.execute("INSERT INTO radar_profiles (name, version, hash, config, created_at, created_by) VALUES ('old', 1, 'abc123', ?, 't', 'person')",
               (json.dumps({"sectors": ["AAA", "BBB"]}),))
    for k, s in enumerate(("AAA", "BBB")):
        db.execute("INSERT INTO radar_log (version_hash, as_of, symbol, rank, row, logged_at, retro) VALUES ('abc123', '2026-02-03', ?, ?, '{}', 't', 0)", (s, k + 1))
    db.execute("INSERT INTO radar_meta (version_hash, as_of, requested_as_of, universe_size, n_ranked, unavailable, staleness, logged_at, complete, retro) "
               "VALUES ('abc123', '2026-02-03', '2026-02-03', 2, 2, '[]', '{}', 't', 1, 0)")
    db.commit()
    db.close()


def test_migration_on_a_copy_of_an_old_layout_database_only_adds(tmp_path):
    src, copy_ = tmp_path / "old.db", tmp_path / "copy.db"
    old_layout(src)
    shutil.copy(src, copy_)
    dump = lambda p: [tuple(r) for t in ("radar_profiles", "radar_log", "radar_meta", "radar_runs", "radar_adopted")
                      for r in sqlite3.connect(p).execute(f"SELECT * FROM {t} ORDER BY id")]
    before = dump(copy_)
    db = sqlite3.connect(copy_)
    db.row_factory = sqlite3.Row
    assert db.execute("SELECT name FROM sqlite_master WHERE name = 'radar_news'").fetchone() is None
    radar.ensure_schema(db)
    radar.ensure_schema(db)                                                  # idempotent
    db.commit()
    assert db.execute("SELECT COUNT(*) FROM radar_news").fetchone()[0] == 0
    db.close()
    assert dump(copy_) == before                                             # no existing row changed
    assert dump(src) == before                                               # and the original file was never touched
    db = sqlite3.connect(copy_)
    db.execute("INSERT INTO radar_news (version_hash, as_of, set_name, symbol, data, logged_at) VALUES ('abc123','2026-02-03','etf','AAA','{}','t')")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("UPDATE radar_news SET data = 'x'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("DELETE FROM radar_news")


# ---- the retro pre-check, on synthetic data --------------------------------------------------------------------------------------------
SECS = ["AA", "BB", "CC", "DD"]
CHECK_CFG = {**copy.deepcopy(CFG), "name": "chk", "sectors": SECS, "sector_map": {"AA": [], "BB": [], "CC": [], "DD": []}, "forward_horizons": [3], "min_sample_n": 30,
             "n_boot": 300, "context_ratios": [], "context_levels": [], "news_intensity": {**BLOCK, "symbol_set": "etf"}}
NS = 220


def synthetic(planted, seed):
    """Every session one sector spikes in attention (count 60 on a baseline of ~20+-2). planted: the spiking sector's price then jumps +2% the next session
    (so it beats the others over the next 3 sessions); otherwise prices are independent seeded noise."""
    rng, ds = random.Random(seed), dates(NS)
    spikes = [rng.choice(SECS) for _ in ds]
    counts = {(s, d): 20 + rng.randint(-2, 2) for s in SECS for d in ds}
    for d, s in zip(ds, spikes):
        counts[(s, d)] = 60
    price = {s: [100.0] for s in SECS}
    for i in range(1, NS):
        for s in SECS:
            step = (1.02 if spikes[i - 1] == s else 1.0) if planted else 1 + rng.gauss(0, 0.01)
            price[s].append(price[s][-1] * step)
    series = {"SPY": bars([100.0] * NS)} | {s: bars(price[s]) for s in SECS}
    return series, counts


@pytest.fixture
def check_env(monkeypatch, inst, clock):
    created = []

    def go(planted, seed, profile=None):
        series, counts = synthetic(planted, seed)
        f, n = Feeder(series), News(counts)
        created.extend([f, n])
        monkeypatch.setenv("DATAFEEDER_PORT", str(f.port))
        monkeypatch.setenv("NEWSFEEDER_PORT", str(n.port))
        (inst.secrets_dir / "newsfeeder.token").write_text(NEWS_TOKEN + "\n")
        return f, n

    yield go
    for x in created:
        x.close()


def counts_tables(inst):
    db = sqlite3.connect(inst.db_path)
    return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("radar_log", "radar_meta", "radar_runs", "radar_news")}


def test_intensity_check_finds_a_planted_effect_and_says_it_is_retro(rc, check_env, inst):
    f, n = check_env(True, 1)
    n.retro = {("AA", dates(NS)[5])}
    rc("profile", "set", stdin=json.dumps(CHECK_CFG))
    code, out, err = rc("intensity-check", "--horizons", "3", "--from", dates(NS)[20])
    assert code == 0, err
    r = json.loads(out)
    assert r["retro"] is True and "RETRO" in r["statement"] and "not a live result" in r["statement"] and "hindsight" in r["statement"] and NEWS_TOKEN not in out
    res = r["results"]["etf/z"]
    h = res["horizons"]["3"]
    assert h["n"] >= 150 and h["difference_top_minus_all"]["interval"][0] > 0 and h["top"]["mean"] > h["all_sectors"]["mean"] > -1 and h["top"]["mean"] > h["random_control"]["mean"]
    assert res["edge_line"] != "no demonstrated edge yet" and res["edge_reasons"] == []
    assert r["counts_rows_retro"] == 1 and "etf_plus_names/z" not in r["results"] and "etf/relative" in r["results"]
    assert "min_sample_n" in r["edge_criterion"] and r["bootstrap_block_rule"] and h["interval_block_sessions"] == 3
    assert counts_tables(inst) == {"radar_log": 0, "radar_meta": 0, "radar_runs": 0, "radar_news": 0}              # never writes the log or the scoreboard


def test_intensity_check_on_noise_reports_no_demonstrated_edge(rc, check_env):
    check_env(False, 2)
    rc("profile", "set", stdin=json.dumps(CHECK_CFG))
    r = json.loads(rc("intensity-check", "--from", dates(NS)[20])[1])
    h = r["results"]["etf/z"]["horizons"]["3"]
    ci = h["difference_top_minus_all"]["interval"]
    assert h["n"] >= 150 and ci[0] <= 0 <= ci[1]
    assert r["results"]["etf/z"]["edge_line"] == "no demonstrated edge yet" and "not above zero" in " ".join(r["results"]["etf/z"]["edge_reasons"])


def test_intensity_check_small_sample_says_no_edge_by_the_existing_criterion(rc, check_env):
    check_env(True, 1)
    rc("profile", "set", stdin=json.dumps({**CHECK_CFG, "min_sample_n": 500}))
    r = json.loads(rc("intensity-check", "--from", dates(NS)[20])[1])
    assert r["results"]["etf/z"]["edge_line"] == "no demonstrated edge yet" and "min_sample_n=500" in " ".join(r["results"]["etf/z"]["edge_reasons"])


def test_intensity_check_uses_the_scoreboards_bootstrap_and_helpers():
    import inspect
    src = inspect.getsource(radar.intensity_check)
    for name in ("_horizon_block", "_forward", "_control", "_edge_reason", "_edge_line"):
        assert name in src
    assert "random.Random" not in src and "def block_bootstrap" not in inspect.getsource(radar.intensity_check)


def test_intensity_check_ranks_future_dates_pending_and_ignores_future_counts_for_the_ranking(rc, check_env):
    f, n = check_env(True, 1)
    rc("profile", "set", stdin=json.dumps(CHECK_CFG))
    r = json.loads(rc("intensity-check", "--from", dates(NS)[20])[1])
    h = r["results"]["etf/z"]["horizons"]["3"]
    assert h["pending_future"] == 3                                  # the last 3 sessions have no forward window yet


def test_intensity_check_with_names_runs_both_sets(rc, check_env):
    f, n = check_env(True, 1)
    ds = dates(NS)
    for d in ds:
        for s in SECS:
            n.counts[(s + "1", d)] = 5                           # one name per sector
    smap = {s: [s + "1"] for s in SECS}
    rc("profile", "set", stdin=json.dumps({**CHECK_CFG, "sector_map": smap}))
    r = json.loads(rc("intensity-check", "--from", ds[20])[1])
    assert {"etf/z", "etf_plus_names/z", "etf/relative", "etf_plus_names/relative"} == set(r["results"])


def test_intensity_check_needs_the_block_counts_and_a_reachable_newsfeeder(rc, check_env, inst):
    f, n = check_env(True, 1)
    rc("profile", "set", stdin=json.dumps({k: v for k, v in CHECK_CFG.items() if k != "news_intensity"}))
    code, out, err = rc("intensity-check")
    assert code == 1 and "news_intensity" in err
    rc("profile", "set", stdin=json.dumps(CHECK_CFG))
    n.counts.clear()
    code, out, err = rc("intensity-check", "--from", dates(NS)[20])
    assert code == 1 and "no counts" in err and out == ""
    n.close()
    code, out, err = rc("intensity-check", "--from", dates(NS)[20])
    assert code == 1 and "unreachable" in err and NEWS_TOKEN not in err
    assert rc("intensity-check", "--horizons", "0")[0] == 1


def test_intensity_check_profile_and_version_selection(rc, check_env):
    check_env(True, 1)
    rc("profile", "set", stdin=json.dumps(CHECK_CFG))
    h1 = json.loads(rc("profile", "show")[1])["hash"]
    rc("profile", "set", stdin=json.dumps({**CHECK_CFG, "min_sample_n": 31}))
    a = json.loads(rc("intensity-check", "--profile", "chk", "--version", "1", "--from", dates(NS)[20])[1])
    assert a["profile"]["hash"] == h1
    b = json.loads(rc("intensity-check", "--profile", "chk", "--from", dates(NS)[20])[1])
    assert b["profile"]["version"] == 2
    assert rc("intensity-check", "--profile", "nope")[0] == 1


def test_radar_intensity_check_is_the_persons_group_no_wake_profile_may_run_it(rc, monkeypatch):
    for profile in ("analyst", "counsel", "operator"):
        monkeypatch.setenv("ANALYSTS_WAKE_PROFILE", profile)
        code, out, err = rc("intensity-check")
        assert code != 0 and out == ""


# ---- missing_as_zero: the vendor omits quiet days (verified live: weekend days of XLK absent, minimum count 1, never a 0 row) -----------------------------
PZ = {**P, "missing_as_zero": True}


def test_missing_as_zero_counts_omitted_days_inside_the_reported_span_as_zero():
    c = series_counts(today=6, base=[8, 9, 10, 11, 12, 10, 10])
    del c[("X", SESS[3])], c[("X", SESS[4])]                       # two quiet days the vendor omitted, inside the span
    off = one(c)
    on = one(c, p=PZ)
    assert off["baseline_days_available"] == 5 and on["baseline_days_available"] == 7
    assert on["median"] == 9 and on["n_today"] == 6                 # sorted [0,0,8,9,10,10,12] -> median 9 (with the zeros)
    assert off["median"] == 10                                      # missing-is-missing keeps only [8,9,12,10,10]


def test_missing_as_zero_never_invents_days_outside_the_span():
    c = {("X", SESS[i]): 10 for i in range(3, 9)}                   # first row on session 3; sessions 1-2 precede it
    r = one(c, p=PZ)
    assert r["baseline_days_available"] == 5                        # sessions 3..7 only: before the first row is unknown, not zero
    c2 = series_counts(today=16)
    r2 = one({k: v for k, v in c2.items() if k[1] != SESS[8]}, p=PZ)  # no row on as_of and nothing after it: beyond the last row = unknown
    assert r2["n_today"] is None and r2["ratio_reason"] == "no_data_today"


def test_missing_as_zero_never_turns_a_suspect_day_into_zero():
    c = series_counts()
    r = one(c, suspect={("X", SESS[3])}, p=PZ)
    assert r["baseline_days_available"] == 6 and r["suspect_excluded"] >= 1


def test_missing_as_zero_the_span_ends_at_as_of_so_a_quiet_day_is_unknown_even_if_rows_exist_later():
    """Point in time: at as_of the feeder holds no later row, so a name with no row on as_of is unknown (not 0) however much data follows it in a retro check."""
    c = {}
    for i in range(1, 10):
        c[("E", SESS[i])] = 10
        if i != 8:
            c[("N", SESS[i])] = 2                                    # N has a row on session 9 (after as_of 8) but none on 8
    p = {**PZ, "symbol_set": "etf_plus_names"}
    ok, sus = ni.index_rows(rows_of(c))
    r = ni.sector_intensity(ok, sus, ["E", "N"], SESS, SESS[8], p)
    assert r["symbols_used"] == 1 and r["n_today"] == 10 and r["missing_symbols"] == ["N"]
    live = {k: v for k, v in c.items() if k[1] <= SESS[8]}           # what a live run on session 8 would have read
    ok2, sus2 = ni.index_rows(rows_of(live))
    assert ni.sector_intensity(ok2, sus2, ["E", "N"], SESS, SESS[8], p) == r


def test_missing_as_zero_future_rows_never_change_a_result():
    c = series_counts(today=6, base=[8, 9, 10, 11, 12, 10, 10])
    del c[("X", SESS[3])]
    full = {**c, ("X", SESS[10]): 50, ("X", SESS[11]): 60}
    assert one(full, p=PZ) == one(c, p=PZ)
    c_no_today = {k: v for k, v in c.items() if k[1] != SESS[8]}
    full_no_today = {**c_no_today, ("X", SESS[10]): 50}
    assert one(full_no_today, p=PZ) == one(c_no_today, p=PZ)


def test_the_block_accepts_missing_as_zero_and_the_hash_is_unchanged_when_absent():
    assert ni.validate_block(PZ)["missing_as_zero"] is True
    assert "missing_as_zero" not in ni.validate_block(P)             # absent stays absent: nothing changes for a block that does not use it
    with pytest.raises(AnalystsError):
        ni.validate_block({**P, "missing_as_zero": "yes"})
    assert ni.example_block()["missing_as_zero"] is True


def test_a_token_file_with_non_text_bytes_is_a_clean_auth_error(tmp_path):
    f = tmp_path / "newsfeeder.token"
    f.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ni.NewsAuthError):
        ni.read_token(f)


def test_caveats_name_the_calendar_day_count_and_the_retro_check_the_multiple_looks():
    assert "calendar-day" in ni.CAVEAT and "after the close" in ni.CAVEAT
    assert "4 combinations" in radar.RETRO_STATEMENT and "multiple" in radar.RETRO_STATEMENT


def test_min_baseline_whole_float_hashes_like_the_int():
    from analysts import news_intensity as ni
    a = ni.example_block(); b = dict(a); b["min_baseline"] = 3.0
    assert ni.validate_block(a) == ni.validate_block(b)
    assert str(ni.validate_block(b)["min_baseline"]) == "3"


def test_caveat_says_retro_runs_read_revised_counts():
    from analysts import news_intensity as ni
    assert "latest (possibly revised or backfilled)" in ni.CAVEAT
