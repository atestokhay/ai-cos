"""Account credentials in the gateway: loaded once, every use written to the
hash-chained audit log before it happens."""

from core.credentials.application.vault import CredentialVault
from core.credentials.infrastructure.file_source import FileCredentialSource
from core.governance.application.ports import AuditLogPort


class AuditedCredentialUse:
    def __init__(self, audit: AuditLogPort) -> None:
        self._audit = audit

    def credential_used(self, kind: str, account: str, scope: str, purpose: str) -> None:
        self._audit.append("credential.used", "gateway", f"{kind}/{account} scope={scope} for={purpose}")


def build_vault(path: str, audit: AuditLogPort) -> CredentialVault:
    return CredentialVault.from_source(FileCredentialSource(path), AuditedCredentialUse(audit))
