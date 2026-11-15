class AgentEngineError(Exception):
    """A run cannot continue. Never retried: retrying would not change the outcome."""


class AgentVersionNotFoundError(AgentEngineError):
    pass


class OutputValidationError(AgentEngineError):
    """The model's final output is not a valid record. No record is written."""


class StepLimitExceededError(AgentEngineError):
    pass


class GatewayDeniedError(AgentEngineError):
    """The gateway refused the call (governance, budget or validation)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
