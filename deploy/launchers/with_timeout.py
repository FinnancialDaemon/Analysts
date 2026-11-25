#!/usr/bin/env python3
"""Run a command with a hard timeout; kill its whole process group on expiry, or when this wrapper is told to stop.

usage: with_timeout.py SECONDS [--out FILE] [--err FILE] -- CMD ARG...
stdin is passed through; stdout/stderr go to FILE (default: discarded). Exit: the child's code,
124 on timeout, 128+N when stopped by signal N, 127 if the command cannot be run. Never prints the command or its output.
"""
import os
import signal
import subprocess
import sys


class Stopped(Exception):
    pass


starting = False        # while the child is being started a signal is only noted, so the child is never orphaned
pending = None


def _stopped(signum, frame):
    global pending
    if starting:
        pending = signum
        return
    raise Stopped(signum)


def end_group(p):
    """The command runs in its own session, so nobody else's group signal reaches it: end it here."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            break
        try:
            p.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            continue


def main(argv):
    if len(argv) < 4 or "--" not in argv:
        print("usage: with_timeout.py SECONDS [--out F] [--err F] -- CMD ARG...", file=sys.stderr)
        return 2
    secs = float(argv[0])
    i = argv.index("--")
    opts, cmd = argv[1:i], argv[i + 1:]
    out = err = None
    j = 0
    while j < len(opts):
        if opts[j] == "--out":
            out = opts[j + 1]
        elif opts[j] == "--err":
            err = opts[j + 1]
        j += 2
    fo = open(out, "wb") if out else subprocess.DEVNULL
    fe = open(err, "wb") if err else subprocess.DEVNULL
    stop_signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    p = None
    try:
        for sig in stop_signals:
            signal.signal(sig, _stopped)
        global starting
        try:
            starting = True
            p = subprocess.Popen(cmd, stdin=sys.stdin, stdout=fo, stderr=fe, start_new_session=True)
        except OSError:
            return 127
        finally:
            starting = False
        if pending is not None:
            raise Stopped(pending)
        try:
            return p.wait(timeout=secs)
        except subprocess.TimeoutExpired:
            end_group(p)
            return 124
    except Stopped as e:
        for sig in stop_signals:
            signal.signal(sig, signal.SIG_IGN)       # a second signal must not cut the cleanup short
        if p is not None:
            end_group(p)
        return 128 + e.args[0]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
