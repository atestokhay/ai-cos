"""CredentialVault: the gateway's only access path to account credentials."""

import logging
from collections.abc import Callable, Iterable
from typing import Protocol, TypeVar

from core.credentials.domain.credentials import Credential, CredentialError, Secret

_log = logging.getLogger(__name__)

T = TypeVar("T")


class CredentialSourcePort(Protocol):
    def load(self) -> list[Credential]: ...


class CredentialUseAuditPort(Protocol):
    def credential_used(self, kind: str, account: str, scope: str, purpose: str) -> None: ...


class CredentialVault:
    def __init__(self, credentials: Iterable[Credential],
                 audit: CredentialUseAuditPort | None = None) -> None:
        self._by_key: dict[tuple[str, str], Credential] = {}
        for credential in credentials:
            if credential.key in self._by_key:
                raise CredentialError(f"duplicate credential {credential.kind}/{credential.account}")
            self._by_key[credential.key] = credential
        self._audit = audit

    @classmethod
    def from_source(cls, source: CredentialSourcePort,
                    audit: CredentialUseAuditPort | None = None) -> "CredentialVault":
        return cls(source.load(), audit)

    def describe(self) -> list[dict]:
        return [c.describe() for c in sorted(self._by_key.values(), key=lambda c: c.key)]

    def has(self, kind: str, account: str) -> bool:
        return (kind, account) in self._by_key

    def use(self, kind: str, account: str, scope: str, purpose: str,
            operation: Callable[[dict[str, Secret], dict[str, str]], T]) -> T:
        """Run `operation` with the credential's secrets for one scope. The
        secrets stay inside the call; the result must not contain them."""
        credential = self._by_key.get((kind, account))
        if credential is None:
            raise CredentialError(f"no {kind} credential for account '{account}'")
        if not credential.allows(scope):
            raise CredentialError(f"{kind}/{account} is not permitted for scope '{scope}'")
        if self._audit is not None:
            # Recorded before the use: an attempt is visible even if it fails.
            self._audit.credential_used(kind, account, scope, purpose)
        _log.info("credentials.used kind=%s account=%s scope=%s purpose=%s",
                  kind, account, scope, purpose)
        return operation(dict(credential.secrets), dict(credential.public))
