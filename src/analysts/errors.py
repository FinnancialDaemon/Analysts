"""Error types. Messages are safe to show: they never carry a token, a path to a secret or an exception text from a service."""


class AnalystsError(Exception):
    pass


class ConfigError(AnalystsError):
    pass


class StoreError(AnalystsError):
    pass


class ThesisError(AnalystsError):
    """A thesis that does not meet the format; `problems` lists every reason, not only the first."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))
