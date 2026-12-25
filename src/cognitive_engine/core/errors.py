"""Exception taxonomy separating retryable transient failures from fatal conditions."""


class EngineError(Exception):
    """Base class for all domain-specific engine errors."""


class ConfigError(EngineError):
    """Invalid or missing configuration."""


class RetryableError(EngineError):
    """Transient external failure (network timeout, HTTP 429/5xx, temporary I/O)."""


class FatalError(EngineError):
    """Unrecoverable error (bad credentials, model not found, invalid invariant)."""


class ModelRefusalError(FatalError):
    """The model answered with a policy/safety refusal instead of the requested payload.

    This is separated from schema/parse failures: retrying the same primary model with a
    format correction cannot fix an intentional refusal, so callers should fall back to a
    different configured model immediately (without consuming retry attempts).
    """


class BudgetExceededError(EngineError):
    """A token, cost, call-count, or resource budget limit would be exceeded."""

    def __init__(self, message: str, *, stage: str | None = None) -> None:
        super().__init__(message)
        # Only a call-clock (not token/cost/total) failure carries the fine-grained stage,
        # so optional enrichment stages can stop prefetching without swallowing hard caps.
        self.stage = stage


class SchemaValidationError(EngineError):
    """Payload failed Pydantic or JSON Schema validation."""


class StateTransitionError(EngineError):
    """Attempted an illegal RunState or StageState status transition."""


class PrivacyViolationError(EngineError):
    """Private state would be written inside the public repository or leaked to logs."""


class LockAcquisitionError(EngineError):
    """Could not acquire an exclusive file lock."""


class CommandExecutionError(EngineError):
    """External subprocess command failed (carries only redacted output)."""

    def __init__(self, message: str, returncode: int, redacted_stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.redacted_stderr = redacted_stderr


class EmbeddingIndexMismatchError(EngineError):
    """Persisted FAISS/SQLite index model or dimension differs from configured provider."""
