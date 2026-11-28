"""Scoped credentials for company and product accounts (architecture §4.3).

A credential belongs to one account of the company or of one product, names
the kind of service it opens, and lists the scopes it may be used for (a
repository, a sending domain, a site). It is never handed to a caller: an
adapter in the gateway borrows it for one operation on one scope.

The founder's personal accounts are never stored (§4.3; business-rules §9.2
puts controlling personal accounts at L4).
"""

import re
from dataclasses import dataclass, field
from enum import StrEnum


class Owner(StrEnum):
    COMPANY = "company"
    PRODUCT = "product"


@dataclass(frozen=True)
class KindSpec:
    """What a kind of account needs, so a misconfigured credential fails when
    loaded, not in the middle of an action."""

    required: frozenset[str]
    description: str


# New account kinds are added here with the fields their adapter needs.
KINDS: dict[str, KindSpec] = {
    "github_app": KindSpec(frozenset({"app_id", "installation_id", "private_key"}),
                           "GitHub App installation (short-lived tokens are minted from it)"),
    "email_sender": KindSpec(frozenset({"api_key"}), "Transactional e-mail service"),
    "hosting_api": KindSpec(frozenset({"api_token"}), "Hosting or deployment provider API"),
}

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
# repo:<owner>/<name>, domain:<host>, site:<id>, project:<id> ... or the account itself.
_SCOPE = re.compile(r"^[a-z_]+:[A-Za-z0-9._/@-]{1,200}$|^\*$")


class CredentialError(ValueError):
    """Invalid credential configuration, or a use outside its scopes. The
    message never contains a secret value."""


class Secret:
    """A value that does not print itself."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:  # pragma: no cover - identity only
        return self is other

    __hash__ = object.__hash__


@dataclass(frozen=True)
class Credential:
    kind: str
    account: str
    owner: Owner
    product: str | None
    scopes: frozenset[str]
    secrets: dict[str, Secret] = field(repr=False)
    public: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.account)

    def allows(self, scope: str) -> bool:
        return "*" in self.scopes or scope in self.scopes

    def describe(self) -> dict:
        """Safe to show the founder: no secret values, only which are present."""
        return {"kind": self.kind, "account": self.account, "owner": self.owner.value,
                "product": self.product, "scopes": sorted(self.scopes),
                "fields": sorted(self.secrets), "public": dict(self.public)}


def build_credential(
    *, kind: str, account: str, owner: str, product: str | None, scopes: list[str],
    secrets: dict[str, str], public: dict[str, str] | None = None,
) -> Credential:
    spec = KINDS.get(kind)
    if spec is None:
        raise CredentialError(f"unknown credential kind '{kind}'")
    if not _NAME.match(account or ""):
        raise CredentialError(f"invalid account name '{account}'")
    try:
        owner_value = Owner(owner)
    except ValueError as exc:
        raise CredentialError(
            f"credential '{kind}/{account}': owner must be 'company' or 'product'; "
            "personal accounts are never stored"
        ) from exc
    if owner_value is Owner.PRODUCT and not (product and _NAME.match(product)):
        raise CredentialError(f"credential '{kind}/{account}': a product credential names its product")
    if owner_value is Owner.COMPANY and product:
        raise CredentialError(f"credential '{kind}/{account}': a company credential has no product")
    if not scopes or any(not _SCOPE.match(s) for s in scopes):
        raise CredentialError(f"credential '{kind}/{account}': scopes must be like 'repo:owner/name'")
    missing = spec.required - {k for k, v in secrets.items() if v}
    if missing:
        raise CredentialError(f"credential '{kind}/{account}' is missing {sorted(missing)}")
    return Credential(
        kind=kind, account=account, owner=owner_value, product=product,
        scopes=frozenset(scopes), secrets={k: Secret(v) for k, v in secrets.items()},
        public=dict(public or {}),
    )
