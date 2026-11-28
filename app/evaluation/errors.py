"""Failures that must stop an evaluation write. They never change the trading system."""


class EvaluationError(RuntimeError):
    """The evaluation command cannot continue."""


class VerificationError(EvaluationError):
    """A required fact is missing, stale, or contradicts the running system."""


class ConflictError(EvaluationError):
    """Another writer changed the evaluation file. Reload it and try again."""
