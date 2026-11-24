#!/usr/bin/env python3
"""Run a command with a hard timeout; kill its whole process group on expiry.

usage: with_timeout.py SECONDS [--out FILE] [--err FILE] -- CMD ARG...
stdin is passed through; stdout/stderr go to FILE (default: discarded). Exit: the child's code,
124 on timeout, 127 if the command cannot be run. Never prints the command or its output.
"""
import os
import signal
import subprocess
import sys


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
    try:
        p = subprocess.Popen(cmd, stdin=sys.stdin, stdout=fo, stderr=fe, start_new_session=True)
    except OSError:
        return 127
    try:
        return p.wait(timeout=secs)
    except subprocess.TimeoutExpired:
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
        return 124


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
