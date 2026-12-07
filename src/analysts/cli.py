"""The `analysts` command. Each agent role has its own command group, so a host can allow-list exactly one group per agent:

    analyst  : thesis draft|revise|request-counsel|withdraw|shelve|show|list, report save|list|show   (the only write path of the Analyst)
    counsel  : counsel record                                                                          (Counsel's verdict: approve, require_changes, reject)
    operator : operator brief|plan|ideas|present|decide|recheck|stale|expire   (the Operator's Claude Code session, profile `operator`: money-blind briefing, the money plan after the person's go, records his answer;
                                                                                         the person places any order by hand)
    registrar path : filing pending|confirm                                                            (copies the outbox to the Registrar, records receipts)
    person   : settings show|set|capital|capital-clear, waker, radar, filing (never allow-listed for an agent); thesis card, idea card (read-only; money only for the person)
    idea     : idea submit [--pick]|request|show|wait|list|card   (the person's ideas and chosen filter picks, and their "any ideas?" requests, to the hub; no wake profile; the operator profile may, but not with --file or --token-file)
    calls    : calls add|list                                                                          (the person's log of analyst calls; capture only, no wake profile)
    candidate: candidate list|show (analyst, operator, person), review (analyst, person), expire-due (person)  (the radar's idea queue; only code vets)
    radar    : radar run|show|scoreboard|digest|enqueue|intensity-check|earnings|profile ...                                   (sector radar and earnings filter over DataFeeder bars; the person's group, pure code, no wake profile may run it)
    earnings : earnings refresh|wait   (collect both earnings calendars and run the filter in a detached worker; wait only reads; the person and the operator profile, which asks first)
    waker    : waker rules|launcher|lens|pause|resume|scan|audit|status|run|start|stop                  (the person's wake politics and the waker process;
                                                                                                        never allow-listed for an agent)
    levels   : levels SYMBOL --as-of D [--benchmark B]                                                (price anchors over DataFeeder bars; analyst profile, read-only)
    calc     : calc reward-risk|pct-change|expected-value|score-total|atr-multiple                    (pure arithmetic, no network, no database, no judgment; analyst, counsel and operator profiles)
    agents   : mcp                                                                                     (read-only tools, optional extra)

JSON goes in on stdin (or --file) and comes out on stdout; problems go to stderr with exit code 1. Nothing here touches a network,
a token or a broker, and nothing records an order; `mcp` is the only command that does, and it only reads.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from analysts import calc, calls, candidates, earnings_refresh, idea, levels, radar, study, thesis, ticker
from analysts.clock import Clock
from analysts.config import SERVICE_PORTS, get_instance
from analysts.errors import AnalystsError, ThesisError
from analysts.store import JSON_SETTINGS, NUMBER_SETTINGS, SETTINGS, VENDOR_CAP, AnalystStore
from analysts.waker import same_vendor
from analysts.waker_store import PROFILES, TEMPLATES


# A session the waker started has ANALYSTS_WAKE_PROFILE in its environment (the launcher inherits it; the child `analysts` processes too). Then the CLI
# itself refuses everything outside that profile's group, on top of the host's allow-list. No variable (the person, the Operator) = no gate.
# The variable is a label set by the launcher, not authentication: an agent with a free shell could unset it, which is why the host's
# allow-list must also hold (docs/analyst.md section 6).
PROFILE_GROUPS = {
    "analyst": {"thesis": {"draft", "revise", "request-counsel", "withdraw", "shelve", "show", "list"}, "report": {"save", "show", "list"}, "study": {"event-return"},
                "levels": None, "calc": set(calc.SUBCOMMANDS), "mcp": None, "candidate": {"list", "show", "review"}},
    "counsel": {"counsel": {"record"}, "thesis": {"show", "list"}, "calc": set(calc.SUBCOMMANDS), "mcp": None},
    # v2.0 (agent-interface.md item 5): the Operator holds NO `analysts` command; its tools are `finn` and `registrar` (W13, W7). The workspace settings still set
    # ANALYSTS_WAKE_PROFILE=operator so that any `analysts` command run in that session is refused (an empty group fails closed). Lockstep:
    # agents/operator-settings.json is generated from src/finn/roles.py (python -m finn.adapter --write); tests/finn/test_adapter.py ties the three.
    "operator": {},
}


# The v1.4 Operator group, KEPT as legacy: the commands still exist in this repo until the Desk split drops them (CONTINUE_HERE.md, Analysts keep/move/drop), and
# their tests (tests/conftest.py puts this group back for every test except those marked v2_operator) still exercise them. The live profile is `{}` above.
LEGACY_V14_OPERATOR_GROUP = {"operator": {"brief", "plan", "ideas", "present", "decide", "recheck", "stale", "expire"}, "candidate": {"list", "show"}, "idea": {"submit", "request", "show", "wait", "list", "card"},
                 "thesis": {"card", "list", "show"}, "report": {"list", "show"}, "ticker": {"lookup"}, "earnings": {"refresh", "wait"}, "levels": None, "study": None, "calc": None, "mcp": None}


def profile_allows(profile, cmd, sub):
    group = PROFILE_GROUPS.get(profile, {})
    return cmd in group and (group[cmd] is None or sub in group[cmd])


def effective_actor(args):
    """The audit name: `--actor` for the person; a wake profile cannot choose its own name."""
    return None if os.environ.get("ANALYSTS_WAKE_PROFILE") is not None else getattr(args, "actor", None)


def _profile_gate(args):
    profile = os.environ.get("ANALYSTS_WAKE_PROFILE")        # set but empty fails closed (no profile has that name); only an ABSENT variable is "the person"
    if profile is not None and not profile_allows(profile, args.cmd, getattr(args, "sub", None)):
        raise AnalystsError(f"the {profile!r} wake profile may not run `analysts {args.cmd} {getattr(args, 'sub', None) or ''}`".rstrip() + " (its group is fixed)")


def _operator_limits(args):
    """Under the operator profile `operator plan` is the only money path: cards are forced money-blind and `idea submit` cannot read a file or pick a token."""
    if args.cmd in ("thesis", "idea") and getattr(args, "sub", None) == "card":
        if args.risk_pct is not None or args.fx is not None:
            raise AnalystsError("the operator profile cannot ask a card for money (--risk-pct/--fx): use `analysts operator plan ID --broker B --risk-pct P --fx F` after the person's go")
        args.no_money = True
    if args.cmd == "idea" and getattr(args, "sub", None) == "submit":
        for flag, value in (("--file", args.file), ("--token-file", args.token_file)):
            if value is not None:
                raise AnalystsError(f"the operator profile may not use idea submit {flag} (the person runs that himself)")


def _emit(out, data):
    out.write(json.dumps(data, sort_keys=True) + "\n")


def _read_cwd_file(name):
    path = Path(name).expanduser().resolve()      # symlinks resolved: a link inside the folder that points outside is refused too
    try:
        path.relative_to(Path.cwd().resolve())
    except ValueError:
        raise AnalystsError("--file must be inside the current working directory (use stdin for anything else)") from None
    try:
        return path.read_text()
    except OSError as e:
        raise AnalystsError(f"cannot read --file: {e.strerror or e}") from None


def _read_json(args, stdin):
    raw = _read_cwd_file(args.file) if getattr(args, "file", None) else stdin.read()
    try:
        return json.loads(raw)
    except ValueError:
        raise AnalystsError("input is not valid JSON") from None


def _shown(row):
    row = dict(row)
    if "content" in row:
        row["content"] = thesis.label_for_reader(row["content"])
    return row


def run(args, instance, clock, stdin, out, err):
    try:
        _profile_gate(args)
        if args.cmd == "mcp":
            return _mcp(args, instance, err)
        if args.cmd == "study":
            return _study(args, instance, out, err)
        if args.cmd == "levels":
            return _levels(args, instance, clock, out, err)
        if args.cmd == "calc":
            return _calc(args, stdin, out, err)
        if args.cmd == "ticker" and args.sub == "lookup":
            return ticker.run(args, instance, clock or Clock(), out, err)
        if args.cmd == "earnings":
            return earnings_refresh.run(args, instance, clock or Clock(), out, err)
        if os.environ.get("ANALYSTS_WAKE_PROFILE") == "operator":
            _operator_limits(args)
        if args.cmd in ("thesis", "idea") and getattr(args, "sub", None) == "card":
            from analysts import card          # the person's plain-text card (Spanish), read-only
            return card.run(args, instance, clock, out, err)
        if args.cmd == "operator" and args.sub in ("brief", "plan"):
            from analysts import desk          # read-only: the money-blind briefing and the stage-3 money plan
            return desk.run(args, instance, clock, out)
        if args.cmd == "operator" and args.sub == "ideas":
            from analysts import ideas         # read-only, money-free: the vetted ideas for the Operator
            return ideas.run(args, instance, clock, out)
        if args.cmd == "idea":
            return idea.run(args, instance, clock, out, err)
        if args.cmd == "radar":
            return radar.run(args, instance, clock, stdin, out, err)
        store = AnalystStore(instance.db_path, clock)
        try:
            if args.cmd == "calls":
                return calls.run(args, store.db, clock, out)
            if args.cmd == "waker":
                return _waker(args, instance, store, clock, out, err)
            return _dispatch(args, store, stdin, out)
        finally:
            store.close()
    except ThesisError as e:
        for p in e.problems:
            err.write(f"error: {p}\n")
        return 1
    except AnalystsError as e:
        err.write(f"error: {e}\n")
        return 1


def _dispatch(args, store, stdin, out):
    cmd, sub = args.cmd, getattr(args, "sub", None)
    who = effective_actor(args) or cmd
    if cmd == "settings":
        if sub == "show":
            _emit(out, dict(store.settings(), capital=store.capitals()))
            return 0
        if sub == "capital":
            try:
                amount = float(args.amount)
            except ValueError:
                raise AnalystsError("the capital must be a number") from None
            if amount.is_integer():
                amount = int(amount)
            _emit(out, {"changed": store.set_capital(args.broker, amount, args.currency, actor="person")})
            return 0
        if sub == "capital-clear":
            _emit(out, {"changed": store.clear_capital(args.broker, actor="person")})
            return 0
        try:
            value = (json.loads(args.value) if args.name in JSON_SETTINGS else
                     float(args.value) if args.name in NUMBER_SETTINGS else int(args.value))
        except ValueError:
            raise AnalystsError(f"{args.name} must be a " + ("JSON value" if args.name in JSON_SETTINGS else "number" if args.name in NUMBER_SETTINGS else "whole number")) from None
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        _emit(out, {"changed": store.set_setting(args.name, value, actor="person")})
        return 0
    if cmd == "thesis":
        if sub == "draft":
            # inside an Analyst wake the store holds a filter pick's wake to its pick; ANALYSTS_WAKE_ID is the waker's label, like the profile
            wake = os.environ.get("ANALYSTS_WAKE_ID") if os.environ.get("ANALYSTS_WAKE_PROFILE") == "analyst" else None
            _emit(out, store.draft(_read_json(args, stdin), author=who, wake_id=wake))
        elif sub == "revise":
            _emit(out, store.revise(args.id, _read_json(args, stdin), author=who))
        elif sub == "request-counsel":
            _emit(out, store.request_counsel(args.id, actor=who))
        elif sub == "withdraw":
            _emit(out, store.withdraw(args.id, note=args.note, actor=who))
        elif sub == "shelve":
            _emit(out, store.shelve(args.id, note=args.note, actor=who))
        elif sub == "show":
            # the Analyst and Counsel never see the Operator's free-text notes (they may carry the person's money); the person and the Operator do
            _emit(out, _shown(store.get(args.id, args.version, redact_operator=os.environ.get("ANALYSTS_WAKE_PROFILE") in ("analyst", "counsel"))))
        else:
            _emit(out, {"theses": store.list(args.state)})
        return 0
    if cmd == "candidate":
        if sub == "list":
            rows = store.candidates(args.state)
            _emit(out, {"candidates": [candidates.labelled(c) for c in rows], "counts": store.candidate_counts(), "text_trust": candidates.TEXT_TRUST})
        elif sub == "show":
            _emit(out, {**candidates.labelled(store.candidate(args.id)), "history": candidates.labelled_history(store.candidate_history(args.id)), "text_trust": candidates.TEXT_TRUST})
        elif sub == "review":
            _emit(out, candidates.labelled(store.review_candidate(args.id, verdict=args.verdict, reason=args.reason, thesis_id=args.thesis, actor=who)))
        else:
            _emit(out, store.expire_due())
        return 0
    if cmd == "counsel":
        v = _read_json(args, stdin)
        if not isinstance(v, dict):
            raise AnalystsError("the verdict must be a JSON object {verdict, concerns, reasoning, model, vendor}")
        model, vendor = v.get("model"), v.get("vendor")
        if os.environ.get("ANALYSTS_WAKE_PROFILE") == "counsel":
            # a woken Counsel does not name itself: the person declared its model and vendor (and the Analyst's); a verdict from the Analyst's vendor is refused
            model, vendor, analyst_vendor = store.get_config("model.counsel"), store.get_config("vendor.counsel"), store.get_config("vendor.analyst")
            if not (model and vendor and analyst_vendor):
                raise AnalystsError("the person has not declared the Analyst's and Counsel's vendor and Counsel's model (`analysts waker identity set`)")
            if same_vendor(vendor, analyst_vendor):
                raise AnalystsError("Counsel's declared vendor is the Analyst's vendor: Counsel must be a different vendor")
        _emit(out, store.counsel_verdict(args.id, version=args.version, content_hash=args.hash, verdict=v.get("verdict"),
                                         concerns=v.get("concerns", []), reasoning=v.get("reasoning"), model=model,
                                         vendor=vendor, actor=who))
        return 0
    if cmd == "operator":
        if sub == "present":
            _emit(out, _shown(store.present(args.id, actor=who, note=args.note)))
        elif sub == "decide":
            _emit(out, store.decide(args.id, decision=args.decision, actor=who, note=args.note))
        elif sub == "recheck":
            _emit(out, store.recheck(args.id, outcome=args.outcome, note=args.note, actor=who))
        elif sub == "expire":
            _emit(out, store.expire(args.id, actor=who, note=args.note))
        else:
            _emit(out, {"stale": store.stale_plans()})
        return 0
    if cmd == "filing":
        if sub == "pending":
            _emit(out, store.pending_bundle())
        elif args.receipts_file:
            if args.filing_id is not None or args.registrar_ref:
                raise AnalystsError("give either FILING_ID with --registrar-ref, or --receipts-file, not both")
            try:
                data = json.loads(Path(args.receipts_file).read_text())
                receipts = [(r["filing_id"], r["registrar_ref"]) for r in data["receipts"]]
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise AnalystsError(f"unreadable receipts file: {e}")
            if data.get("source") != store.instance_id:
                raise AnalystsError(f"receipts are for source {data.get('source')!r}, this database is {store.instance_id!r}")
            store.confirm_filings(receipts, actor=who)
            _emit(out, {"confirmed": [f for f, _ in receipts]})
        else:
            if args.filing_id is None or not args.registrar_ref:
                raise AnalystsError("give FILING_ID and --registrar-ref, or --receipts-file")
            store.confirm_filing(args.filing_id, registrar_ref=args.registrar_ref, actor=who)
            _emit(out, {"confirmed": args.filing_id})
        return 0
    if cmd == "report":
        if sub == "save":
            _emit(out, store.save_report(kind=args.kind, title=args.title, body=_read_cwd_file(args.file) if args.file else stdin.read(), author=who))
        elif sub == "show":
            r = store.get_report(args.id)
            r["body"] = {"llm_authored": True, "text": r["body"]}
            _emit(out, r)
        else:
            _emit(out, {"reports": store.list_reports()})
        return 0
    raise AnalystsError(f"unknown command {cmd}")


def _study(args, instance, out, err):
    """Read-only event study over DataFeeder bars; an error is JSON on stdout (and a line on stderr) with exit 1."""
    try:
        _emit(out, study.run(instance, symbol=args.symbol, condition=args.condition, threshold=args.threshold, lookback=args.lookback, horizon=args.horizon,
                             benchmark=args.benchmark, condition_on=args.condition_on, start=args.start, end=args.end, gap=args.non_overlap_gap))
        return 0
    except AnalystsError as e:
        _emit(out, {"error": str(e)})
        err.write(f"error: {e}\n")
        return 1


def _calc(args, stdin, out, err):
    """Pure arithmetic (no instance, no database); an error is JSON on stdout (and a line on stderr) with exit 1."""
    try:
        _emit(out, calc.compute(args, stdin))
        return 0
    except AnalystsError as e:
        _emit(out, {"error": str(e)})
        err.write(f"error: {e}\n")
        return 1


def _levels(args, instance, clock, out, err):
    """Read-only price anchors over DataFeeder bars <= as_of (numbers only); an error is JSON on stdout (and a line on stderr) with exit 1."""
    try:
        _emit(out, levels.run(instance, clock or Clock(), symbol=args.symbol, as_of=args.as_of, benchmark=args.benchmark))
        return 0
    except AnalystsError as e:
        _emit(out, {"error": str(e)})
        err.write(f"error: {e}\n")
        return 1


def _waker(args, instance, store, clock, out, err):
    """Everything under `waker` is the person's politics or the waker process; none of it is for an agent profile."""
    from analysts import wakerd
    sub, sub2 = args.sub, getattr(args, "sub2", None)
    who = "person"
    if sub == "rules":
        if sub2 == "add":
            match = {k: getattr(args, k) for k in ("kind", "source", "subject", "topic") if getattr(args, k)}
            _emit(out, {"added": store.add_rule({"match": match, "profile": args.profile, "template": args.template, "note": args.note}, actor=who)})
        elif sub2 == "remove":
            store.remove_rule(args.id, actor=who)
            _emit(out, {"removed": args.id})
        else:
            _emit(out, {"rules": store.rules()})
    elif sub == "launcher":
        key = f"launcher.{args.profile}"
        if sub2 == "set":
            argv = [a for a in args.argv if a != "--"] if args.argv[:1] == ["--"] else list(args.argv)
            if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
                raise AnalystsError("give the launcher command after --, for example: waker launcher set -- /path/to/script arg")
            store.set_config(key, argv, actor=who)
            _emit(out, {"launcher": argv})
        elif sub2 == "clear":
            store.set_config(key, None, actor=who)
            _emit(out, {"launcher": None})
        else:
            _emit(out, {"launcher": store.get_config(key)})
    elif sub == "identity":
        if sub2 == "set":
            # validate EVERY argument first, then write all keys in one transaction: a refused call changes nothing
            vendor, model, pv = args.vendor.strip(), (args.model or "").strip(), (args.prompt_version or "").strip()
            if not vendor or len(vendor) > VENDOR_CAP or thesis.CONTROL_RE.search(vendor):
                raise AnalystsError(f"--vendor is required: plain text of at most {VENDOR_CAP} characters")
            if not model or len(model) > 80 or thesis.CONTROL_RE.search(model):
                raise AnalystsError(f"--model is required for {args.profile} (at most 80 characters): " + ("it is recorded in every verdict" if args.profile == "counsel" else "it is stamped on every frozen version"))
            if args.profile == "counsel":
                if pv:
                    raise AnalystsError("--prompt-version is only recorded for the analyst")
                items = [("model.counsel", model), ("vendor.counsel", vendor)]
            else:
                if len(pv) > 80 or thesis.CONTROL_RE.search(pv):
                    raise AnalystsError("--prompt-version must be plain text of at most 80 characters")
                # a declaration REPLACES the previous one: an omitted prompt version becomes unset, never the old value
                items = [("model.analyst", model), ("prompt_version.analyst", pv or None), ("vendor.analyst", vendor)]
            store.set_configs(items, actor=who)
        _emit(out, _identity(store))
    elif sub == "counsel":
        if sub2 == "requeue":
            store.requeue_round(args.id, actor=who)
            _emit(out, {"requeued": args.id})
        elif sub2 == "revise":
            facts = store.request_revision(args.id, actor=who)
            running = wakerd.read_pid(instance) is not None
            if not running:
                err.write("warning: no waker is running, so the queued revision waits for `analysts waker start`\n")
            _emit(out, {"revision_requested": args.id, **facts, "waker_running": running})
        else:
            _emit(out, {"rounds": store.open_rounds()})
    elif sub == "lens":
        if sub2 == "set":
            path = Path(args.file).expanduser().absolute()
            from analysts.waker import read_lens
            try:
                _, name, version = read_lens(path)
            except (OSError, ValueError, UnicodeError) as e:
                raise AnalystsError(f"cannot use that Lens file: {e}") from None
            store.set_config("lens_file", str(path), actor=who)
            _emit(out, {"lens_file": str(path), "name": name, "version": version})
        elif sub2 == "clear":
            store.set_config("lens_file", None, actor=who)
            _emit(out, {"lens_file": None})
        else:
            path = store.get_config("lens_file")
            _emit(out, {"lens_file": path})
    elif sub in ("pause", "resume"):
        store.set_config("paused", sub == "pause", actor=who)
        _emit(out, {"paused": sub == "pause"})
    elif sub == "scan":
        scan_id, new = store.enqueue_scan()
        running = wakerd.read_pid(instance) is not None
        if not running:
            err.write("warning: no waker is running, so the queued scan waits for `analysts waker start`\n")
        _emit(out, {"scan_id": scan_id, "queued": new, "waker_running": running})
    elif sub == "candidates":
        wake_id, new, waiting = store.enqueue_candidate_wake()
        running = wakerd.read_pid(instance) is not None
        if wake_id is not None and not running:
            err.write("warning: no waker is running, so the queued candidate review waits for `analysts waker start`\n")
        _emit(out, {"candidate_wake_id": wake_id, "queued": new, "waiting": waiting, "waker_running": running,
                    **({} if waiting else {"reason": "no candidates waiting: nothing queued"})})
    elif sub == "audit":
        _emit(out, {"audit": store.audit_rows(args.limit)})
    elif sub == "status":
        pid = wakerd.read_pid(instance)
        _emit(out, {"running": pid is not None, "pid": pid, "paused": bool(store.get_config("paused")),
                    "launcher_set": store.get_config("launcher.analyst") is not None,
                    "launchers": {p: store.get_config(f"launcher.{p}") is not None for p in ("analyst", "counsel")}, "identity": _identity(store),
                    "counsel_rounds": store.open_rounds(), "pending_revisions": [{"thesis_id": t, "version": v} for t, v, _ in store.pending_revisions()], "lens_set": store.get_config("lens_file") is not None,
                    "rules": len(store.rules()), "settings": {k: store.get_setting(k) for k in waker_limits()},
                    "pending_scans": store.pending_scans(), "pending_candidate_wakes": [c for c, _ in store.pending_candidate_wakes()], "candidates": store.candidate_counts(), "last_audit": store.audit_rows(5)})
    else:
        return _waker_process(args, instance, store, clock, out, err)
    return 0


def _identity(store):
    a, c = store.get_config("vendor.analyst"), store.get_config("vendor.counsel")
    return {"analyst": {"vendor": a, "model": store.get_config("model.analyst"), "prompt_version": store.get_config("prompt_version.analyst")} if a else None, "counsel": {"vendor": c, "model": store.get_config("model.counsel")} if c else None}


def waker_limits():
    from analysts.waker import LIMIT_SETTINGS
    return LIMIT_SETTINGS


def _waker_process(args, instance, store, clock, out, err):
    from analysts import wakerd
    say = lambda text: out.write(text + "\n")
    token_file = Path(args.token_file).expanduser() if getattr(args, "token_file", None) else instance.token_file("eventhub")
    if args.sub == "stop":
        return wakerd.stop(instance, say)
    if args.sub == "start":
        return wakerd.start(instance, getattr(args, "token_file", None), say, ["--skip-backlog"] if args.skip_backlog else [])
    if args.sub == "run":
        hub = wakerd.Hub(instance.service_url("eventhub"), wakerd.read_token(token_file))
        return wakerd.run_foreground(instance, store, clock, hub, wakerd.make_out(clock, out), skip_backlog=args.skip_backlog)
    raise AnalystsError(f"unknown waker command {args.sub}")


def _mcp(args, instance, err):
    """Read-only tools on stdio. stdout belongs to the protocol, so messages go to stderr."""
    services = {}
    for name in SERVICE_PORTS:
        url = getattr(args, f"{name}_url") or instance.service_url(name)
        token = getattr(args, f"{name}_token_file")
        services[name] = (url, Path(token).expanduser() if token else instance.token_file(name))
    try:
        from analysts import mcp_server
        return mcp_server.run_stdio(services, db_path=instance.db_path, notes_dir=instance.notes_dir)
    except ImportError:
        err.write("error: the mcp package is not installed; run: pip install -e '.[mcp]'\n")
        return 1
    except SystemExit as e:
        err.write(f"error: {e}\n")
        return 1


def build_parser():
    p = argparse.ArgumentParser(prog="analysts", description=__doc__.split("\n")[0])
    p.add_argument("--home", default=None, help="data home (default: $ANALYSTS_HOME or ~/.analysts)")
    p.add_argument("--instance", default=None, help="instance name (default: default)")
    p.add_argument("--actor", default=None, help="name recorded in the audit (default: the command group)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("settings", help="the person's settings (not for agents)").add_subparsers(dest="sub", required=True)
    s.add_parser("show")
    ss = s.add_parser("set")
    ss.add_argument("name", choices=sorted(SETTINGS))
    ss.add_argument("value")
    sc = s.add_parser("capital", help="capital of one broker: BROKER AMOUNT CURRENCY (names are yours; used by the card's position size)")
    sc.add_argument("broker")
    sc.add_argument("amount")
    sc.add_argument("currency")
    s.add_parser("capital-clear", help="remove one broker's capital").add_argument("broker")

    ia = sub.add_parser("idea", help="the person's ideas: submit to the hub, show the result (no wake profile; the Operator's Claude Code session may, without --file/--token-file)").add_subparsers(dest="sub", required=True)
    isub = ia.add_parser("submit", help="send an idea (text or --file), or a filter pick (--pick SYMBOL), to EventHub; prints the idea ID")
    isub.add_argument("text", nargs="?", default=None)
    isub.add_argument("--pick", default=None, metavar="SYMBOL", help="send a listed pick of the latest earnings run for review (origin earnings_filter, set by code); takes no text, --file or --subject")
    isub.add_argument("--file", default=None, help="read the idea from a file (saved as a note, up to 20000 characters)")
    isub.add_argument("--subject", default=None, help="a ticker or short label")
    isub.add_argument("--token-file", default=None, help="publish-scope token (default: <home>/secrets/eventhub-manual.token)")
    irq = ia.add_parser("request", help="ask the Analyst for fresh ideas (\"any ideas?\"); prints the request ID")
    irq.add_argument("text", nargs="?", default=None, help="your words, if they narrow the search (at most 512 characters)")
    irq.add_argument("--subject", default=None, help="a ticker or short label")
    ia.add_parser("show", help="status, linked theses and Counsel verdicts of one idea or request").add_argument("ref")
    iw = ia.add_parser("wait", help="wait until an idea or request is finished, nothing can happen, or the timeout")
    iw.add_argument("ref")
    iw.add_argument("--timeout", type=int, default=100, help="seconds to wait (0 to 590, default 100)")
    iw.add_argument("--every", type=int, default=5, help="seconds between checks (1 to 60, default 5)")
    ia.add_parser("list", help="ideas known locally").add_argument("--limit", type=int, default=50)
    ic = ia.add_parser("card", help="plain-text card (Spanish) of the idea's latest thesis: verdict, plan, risk/reward, earnings, Counsel")
    ic.add_argument("ref")
    ic.add_argument("--risk-pct", type=float, default=None, help="percent of each broker's capital you risk on THIS idea down to the stop (no default)")
    ic.add_argument("--fx", type=float, default=None, help="capital-currency units per 1 unit of the plan's price currency (if they differ)")
    ic.add_argument("--no-money", action="store_true", dest="no_money", help="never show a position size")

    w = sub.add_parser("waker", help="wake politics and the waker process (the person's; not for agents)").add_subparsers(dest="sub", required=True)
    ru = w.add_parser("rules", help="which events wake which agent profile (no rule = nothing wakes; nothing is shipped)").add_subparsers(dest="sub2", required=True)
    ra = ru.add_parser("add", help="example, not a recommendation: rules add --topic idea --profile analyst --template user_idea")
    for f in ("kind", "source", "subject", "topic"):
        ra.add_argument(f"--{f}", default=None, help=f"match the event's {f} (at least one match field is required)")
    ra.add_argument("--profile", required=True, choices=sorted(PROFILES))
    ra.add_argument("--template", required=True, choices=sorted(TEMPLATES))
    ra.add_argument("--note", default="")
    ru.add_parser("remove").add_argument("id", type=int)
    ru.add_parser("list")
    la = w.add_parser("launcher", help="the command that starts an agent session; the prompt arrives on its stdin (no default)").add_subparsers(dest="sub2", required=True)
    ls = la.add_parser("set", help="example, not a recommendation: launcher set -- opencode run --agent analyst --model PROVIDER/MODEL (Counsel: --profile counsel, --agent counsel)")
    ls.add_argument("argv", nargs=argparse.REMAINDER)
    la.add_parser("show")
    la.add_parser("clear")
    for lp in la.choices.values():
        lp.add_argument("--profile", default="analyst", choices=("analyst", "counsel"), help="which agent's launcher (default analyst; Counsel has its own)")
    ide = w.add_parser("identity", help="the vendor of the Analyst and the vendor and model of Counsel (the person's declaration; Counsel must differ)").add_subparsers(dest="sub2", required=True)
    ids = ide.add_parser("set", help="example: identity set --profile counsel --vendor VENDOR --model MODEL")
    ids.add_argument("--profile", required=True, choices=("analyst", "counsel"))
    ids.add_argument("--vendor", required=True)
    ids.add_argument("--model", default=None, help="required: Counsel's is recorded in each verdict, the analyst's is stamped on every frozen version")
    ids.add_argument("--prompt-version", default=None, help="analyst only, optional: your own label for the prompt/agent version (stamped on every frozen version; omitted = unset)")
    ide.add_parser("show")
    co = w.add_parser("counsel", help="Counsel rounds: frozen versions waiting for a verdict").add_subparsers(dest="sub2", required=True)
    co.add_parser("rounds")
    co.add_parser("requeue", help="wake Counsel again for a round whose wake was skipped, abandoned or ended without a verdict").add_argument("id", type=int)
    co.add_parser("revise", help="wake the Analyst to revise a thesis Counsel disputed (same limits and audit; refused unless disputed and rounds remain)").add_argument("id", type=int)
    le = w.add_parser("lens", help="the person's investment Lens text file, passed in every wake prompt").add_subparsers(dest="sub2", required=True)
    le.add_parser("set").add_argument("file")
    le.add_parser("show")
    le.add_parser("clear")
    w.add_parser("pause", help="kill switch: while paused every wake is skipped and recorded")
    w.add_parser("resume")
    w.add_parser("scan", help="queue today's daily scan (once per UTC day; cron-friendly); the running waker applies the same limits")
    w.add_parser("candidates", help="queue the Analyst's review of the radar's queued candidates (once per UTC day, only while candidates wait; same limits, cost cap, pause and audit)")
    wa = w.add_parser("audit", help="every wake decision, newest last")
    wa.add_argument("--limit", type=int, default=50)
    w.add_parser("status")
    for name in ("run", "start"):
        wp = w.add_parser(name, help="run the waker in the foreground" if name == "run" else "run the waker in the background (pidfile, log)")
        wp.add_argument("--token-file", default=None, help="eventhub consumer token file, scopes read,ack (default <home>/secrets/eventhub.token)")
        wp.add_argument("--skip-backlog", action="store_true", help="on start, move the cursor to the newest event instead of replaying what was missed")
    w.add_parser("stop")

    t = sub.add_parser("thesis", help="the Analyst's write path: draft theses").add_subparsers(dest="sub", required=True)
    for name in ("draft", "revise"):
        d = t.add_parser(name, help=f"{name} a thesis from JSON on stdin or --file")
        if name == "revise":
            d.add_argument("id", type=int)
        d.add_argument("--file", default=None)
    t.add_parser("request-counsel").add_argument("id", type=int)
    for name in ("withdraw", "shelve"):
        w = t.add_parser(name)
        w.add_argument("id", type=int)
        w.add_argument("--note", default="")
    sh = t.add_parser("show")
    sh.add_argument("id", type=int)
    sh.add_argument("--version", type=int, default=None)
    t.add_parser("list").add_argument("--state", default=None, choices=thesis.STATES)
    tc = t.add_parser("card", help="plain-text card (Spanish) for the person: verdict, plan, risk/reward, earnings, Counsel; read-only")
    tc.add_argument("id", type=int)
    tc.add_argument("--version", type=int, default=None)
    tc.add_argument("--risk-pct", type=float, default=None, help="percent of each broker's capital you risk on THIS idea down to the stop (no default)")
    tc.add_argument("--fx", type=float, default=None, help="capital-currency units per 1 unit of the plan's price currency (if they differ)")
    tc.add_argument("--no-money", action="store_true", dest="no_money", help="never show a position size (the duo stage is money-blind; the money plan is `operator plan`)")

    c = sub.add_parser("counsel", help="Counsel's verdict").add_subparsers(dest="sub", required=True)
    r = c.add_parser("record", help="record a verdict (JSON on stdin or --file) for the frozen version and hash")
    r.add_argument("id", type=int)
    r.add_argument("--version", type=int, required=True)
    r.add_argument("--hash", required=True)
    r.add_argument("--file", default=None)

    o = sub.add_parser("operator", help="brief the person (no money), plan his sizing after his go, present Counsel-reviewed theses and record his answer").add_subparsers(dest="sub", required=True)
    pr = o.add_parser("present", help="show a thesis Counsel reviewed as well formed (every Counsel verdict, the plan-age flag); not a recommendation to trade")
    pr.add_argument("id", type=int)
    pr.add_argument("--note", default="")
    de = o.add_parser("decide", help="record what the person said; the person places any order by hand")
    de.add_argument("id", type=int)
    de.add_argument("--decision", required=True, choices=thesis.DECISIONS)
    de.add_argument("--note", default="")
    rc = o.add_parser("recheck", help="after checking the plan against current data: still_valid or no_longer_valid (expires it)")
    rc.add_argument("id", type=int)
    rc.add_argument("--outcome", required=True, choices=thesis.RECHECK_OUTCOMES)
    rc.add_argument("--note", default="")
    ob = o.add_parser("brief", help="money-blind briefing of every live approved/presented/accepted thesis (read-only, no tokens)")
    ob.add_argument("--json", action="store_true", dest="as_json")
    ob.add_argument("--fill-date", action="append", default=[], metavar="ID=YYYY-MM-DD", help="the date of a real entry fill of thesis ID, as read from `registrar order list` (repeatable); the exit-by date counts from it")
    op = o.add_parser("plan", help="stage 3, after the person's go: the money plan for one thesis from his broker capital and the risk percent of THIS idea (never stored)")
    op.add_argument("id", type=int)
    op.add_argument("--broker", default=None)
    op.add_argument("--risk-pct", type=float, default=None, help="percent of that broker's capital risked down to the stop (required, no default)")
    op.add_argument("--fx", type=float, default=None, help="capital-currency units per 1 USD (plan prices are taken as USD); REQUIRED when the broker's capital is not in USD; ask the person, never estimate")
    op.add_argument("--fill-date", action="append", default=[], metavar="ID=YYYY-MM-DD", help="the date of a real entry fill of thesis ID, as read from `registrar order list` (repeatable); the exit-by date counts from it")
    op.add_argument("--json", action="store_true", dest="as_json")
    o.add_parser("stale", help="plans past proposal_ttl_hours that need a recheck")
    oi = o.add_parser("ideas", help="the vetted, unexpired idea candidates (no money, no model): subject, radar facts, the Analyst's call, Counsel, R:R, base rate, earnings, time left")
    oi.add_argument("--json", action="store_true", dest="as_json")
    ex = o.add_parser("expire", help="expire one stale plan")
    ex.add_argument("id", type=int)
    ex.add_argument("--note", default="")

    f = sub.add_parser("filing", help="the audited path that copies the outbox to the Registrar (not for the Analyst)").add_subparsers(dest="sub", required=True)
    f.add_parser("pending")
    fc = f.add_parser("confirm")
    fc.add_argument("filing_id", type=int, nargs="?")
    fc.add_argument("--registrar-ref")
    fc.add_argument("--receipts-file", help="the Registrar's receipts file; all receipts or none")

    cd = sub.add_parser("candidate", help="idea candidates queued by the radar: list|show (read-only), review (the Analyst: drop with a reason, or link a thesis), expire-due (the person's clock)").add_subparsers(dest="sub", required=True)
    cl = cd.add_parser("list")
    cl.add_argument("--state", default=None, choices=candidates.STATES)
    cd.add_parser("show").add_argument("id", type=int)
    cr = cd.add_parser("review", help="drop (with a one-line reason) or link the thesis draft you made for it; only code vets a candidate")
    cr.add_argument("id", type=int)
    cr.add_argument("--verdict", required=True, choices=candidates.VERDICTS)
    cr.add_argument("--reason", default=None)
    cr.add_argument("--thesis", type=int, default=None)
    cd.add_parser("expire-due", help="expire queued candidates past candidate_review_ttl_hours and vetted ideas past vetted_idea_ttl_days (a clock; run it nightly)")

    rp = sub.add_parser("report", help="the Analyst's reports").add_subparsers(dest="sub", required=True)
    sv = rp.add_parser("save", help="body on stdin")
    sv.add_argument("--kind", required=True)
    sv.add_argument("--title", required=True)
    sv.add_argument("--file", help="read the body from this file (inside the current directory) instead of stdin")
    rp.add_parser("list")
    rp.add_parser("show").add_argument("id", type=int)

    st = sub.add_parser("study", help="read-only event studies over DataFeeder bars (numbers only)").add_subparsers(dest="sub", required=True)
    ev = st.add_parser("event-return", help="forward-return base rate after days meeting a condition, against all eligible days; every parameter is required "
                       "(example, not a recommendation: --symbol AAPL --condition near_high --threshold 0.02 --lookback 60 --horizon 10 --benchmark SPY --condition-on symbol)")
    ev.add_argument("--symbol", required=True)
    ev.add_argument("--condition", required=True, choices=study.CONDITIONS)
    ev.add_argument("--threshold", required=True, type=float, help="near_high/near_low: fraction (0.02 = within 2 percent); return_above/below: return fraction; breakout_high: ignored, give 0")
    ev.add_argument("--lookback", required=True, type=int, help="N sessions (1-504)")
    ev.add_argument("--horizon", required=True, type=int, help="H forward sessions (1-252)")
    ev.add_argument("--benchmark", required=True)
    ev.add_argument("--condition-on", required=True, choices=study.CONDITION_ON, dest="condition_on",
                    help="symbol: the condition is evaluated on the symbol's bars; benchmark: on the benchmark's bars (the measured return is still the symbol's)")
    ev.add_argument("--start", default=None, help="YYYY-MM-DD, first bar to read")
    ev.add_argument("--end", default=None, help="YYYY-MM-DD, last bar to read")
    ev.add_argument("--non-overlap-gap", type=int, default=None, help="minimum sessions between kept events (default: the horizon)")

    lv = sub.add_parser("levels", help="read-only price anchors from DataFeeder bars <= as_of (ATR, SMAs, swings, 52w range, gaps, earnings date; numbers only)")
    lv.add_argument("symbol")
    lv.add_argument("--as-of", required=True, dest="as_of", help="YYYY-MM-DD; bars after it are never used; a future date is refused")
    lv.add_argument("--benchmark", default=None, help="optional symbol for 20/60-session excess return (example, not a recommendation: SPY)")

    tk = sub.add_parser("ticker", help="one-time ticker lookup into DataFeeder and NewsFeeder (not subscribed, not maintained)").add_subparsers(dest="sub", required=True)
    tkl = tk.add_parser("lookup", help="fetch daily bars, delayed quote and news once for SYMBOL (operator and person)")
    tkl.add_argument("symbol")

    eg = sub.add_parser("earnings", help="refresh the pre-earnings picks: both calendars, then the filter (operator, after asking, and person)").add_subparsers(dest="sub", required=True)
    eg.add_parser("refresh", help="start a refresh and print its ref (it takes minutes; DataFeeder is stopped and started again; no flags)")
    egw = eg.add_parser("wait", help="read-only: wait until that refresh is over or the timeout")
    egw.add_argument("ref")
    egw.add_argument("--timeout", type=int, default=earnings_refresh.DEFAULT_WAIT_S, help="seconds to wait (0 to 590, default 100)")

    ca = sub.add_parser("calc", help="pure arithmetic for the agents (no network, no database, no judgment; numbers in, JSON out)").add_subparsers(dest="sub", required=True)
    c = ca.add_parser("reward-risk", help="from the middle of the entry zone (one level in both --entry-low and --entry-high): reward_pct, risk_pct, reward_risk")
    for flag in ("entry-low", "entry-high", "stop", "target"):
        c.add_argument(f"--{flag}", required=True, type=float, dest=flag.replace("-", "_"))
    c.add_argument("--direction", choices=calc.DIRECTIONS, default="long", help="long (default): stop below, target above; short: stop above, target below")
    c = ca.add_parser("pct-change", help="(to - from) / |from| * 100")
    c.add_argument("--from", required=True, type=float, dest="a")
    c.add_argument("--to", required=True, type=float, dest="b")
    c = ca.add_parser("expected-value", help="p * reward_pct - (1 - p) * risk_pct, p from 0 to 1")
    c.add_argument("--p", required=True, type=float)
    c.add_argument("--reward-pct", required=True, type=float, dest="reward_pct")
    c.add_argument("--risk-pct", required=True, type=float, dest="risk_pct")
    c = ca.add_parser("score-total", help='components 0/1/2 or N/A rescaled to 0-100: JSON object on stdin or --components \'{"catalyst": 2, "evidence": 1, "valuation": "N/A"}\'')
    c.add_argument("--components", default=None)
    c = ca.add_parser("atr-multiple", help="move_pct / atr_pct")
    c.add_argument("--move-pct", required=True, type=float, dest="move_pct")
    c.add_argument("--atr-pct", required=True, type=float, dest="atr_pct")

    rd = sub.add_parser("radar", help="the sector radar: versioned profile, daily log, scoreboard, digest (pure code, the person's group)").add_subparsers(dest="sub", required=True)
    for nm, hp in (("run", "compute the radar for an as_of date from DataFeeder bars and append it to the log"), ("show", "the logged table (no feeder call)"),
                   ("scoreboard", "forward excess return of the top sector vs all sectors vs a seeded random control, with the edge line"),
                   ("digest", "plain-text summary of the latest logged table and the scoreboard (no wake, no notification)"),
                   ("enqueue", "queue idea candidates from a logged date by the person's candidate_signals rules (no model, no network; unset rules queue nothing)")):
        r = rd.add_parser(nm, help=hp)
        if nm in ("scoreboard", "digest", "enqueue"):
            r.add_argument("--include-retro", action="store_true", dest="include_retro",
                           help="also count rows from runs with an explicit past --as-of (default: excluded, and enqueue refuses such a date; incomplete dates are always excluded)")
        if nm != "scoreboard":
            r.add_argument("--as-of", default=None, dest="as_of", help="YYYY-MM-DD (run: default today UTC, bars after it are never used; show/digest: default the latest logged)")
        r.add_argument("--version", default=None, help="a profile: hash prefix (6+), name:N or a version number (default: the adopted profile)")
    ic = rd.add_parser("intensity-check", help="RETRO pre-check of news intensity: does the top-intensity sector's forward excess return beat all sectors and a random control (never written to the scoreboard)")
    ic.add_argument("--profile", default=None, help="a profile NAME (with --version N: that version; alone: its latest)")
    ic.add_argument("--version", default=None, help="a profile: hash prefix (6+), name:N or a version number (default: the adopted profile)")
    ic.add_argument("--horizons", default=None, help="forward horizons in sessions, like 20,60 (default: the profile's)")
    ic.add_argument("--from", default=None, dest="start", help="YYYY-MM-DD first session to study (default: one year before today)")
    re_ = rd.add_parser("earnings", help="3-stage pre-earnings run-up filter: calendar + market cap, liquidity + batch bar lookup, dual A/B 0-100 scoring")
    re_.add_argument("--as-of", default=None, dest="as_of", help="YYYY-MM-DD (default: today NY)")
    re_.add_argument("--no-lookup", action="store_true", dest="no_lookup", help="skip Stage-2 one-time DataFeeder bar lookups for missing/stale symbols")
    rp2 = rd.add_parser("profile", help="the versioned, hashed radar profile in analysts.db (all numbers are yours; nothing is adopted by default)").add_subparsers(dest="sub2", required=True)
    se = rp2.add_parser("seed-example", help="store AND adopt the labelled example profile (example, not a recommendation); explicit only")
    se.add_argument("--news-intensity-example", action="store_true", dest="news_intensity_example",
                    help="also add the labelled example news_intensity block (B=30, min_baseline=3, min_baseline_days=15, etf_plus_names, relative on, missing_as_zero on): example, not a recommendation")
    ps = rp2.add_parser("set", help="store a profile as a new version (JSON on stdin or --file) and adopt it")
    ps.add_argument("--file", default=None)
    rp2.add_parser("use", help="adopt an existing version").add_argument("version")
    rp2.add_parser("show").add_argument("--version", default=None)
    rp2.add_parser("list")

    calls.add_parser(sub)

    m = sub.add_parser("mcp", help="read-only MCP tool server on stdio (needs the [mcp] extra)")
    for name in SERVICE_PORTS:
        m.add_argument(f"--{name}-url", default=None, help=f"{name} base URL (loopback only; default from its port)")
        m.add_argument(f"--{name}-token-file", default=None, help=f"file with one {name} token (default: <home>/secrets/{name}.token)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        instance = get_instance(args.instance, args.home)
    except AnalystsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return run(args, instance, Clock(), sys.stdin, sys.stdout, sys.stderr)
