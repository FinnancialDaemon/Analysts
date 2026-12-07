class FinnError(Exception):
    """A refusal or failure with a message safe to show (never a token, DSN or URL with credentials)."""
