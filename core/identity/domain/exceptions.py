class IdentityError(Exception):
    """Base class. Messages never contain a token, code or key."""


class AuthenticationFailedError(IdentityError):
    """The credential, code or challenge was not accepted."""


class StepUpRequiredError(IdentityError):
    """The action needs a fresh passkey assertion for exactly this action."""


class PasskeyPolicyError(IdentityError):
    """The change would break a passkey rule (e.g. revoking the last passkey)."""


class FounderNotEnrolledError(IdentityError):
    pass
