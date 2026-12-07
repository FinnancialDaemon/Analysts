from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc)


def stamp(dt=None):
    return (dt or now()).strftime("%Y-%m-%dT%H:%M:%SZ")
