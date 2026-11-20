"""Credentials from a JSON file readable only by the gateway's user.

Format (one file, path in AICOS_CREDENTIALS_FILE):

    {"credentials": [
      {"kind": "github_app", "account": "acme", "owner": "company",
       "scopes": ["repo:acme/site"],
       "secrets": {"app_id": "123", "installation_id": "456",
                   "private_key_file": "github-app.pem"},
       "public": {"api_url": "https://api.github.com"}}
    ]}

A secret named `<field>_file` is read from that file (relative to the JSON
file's directory), so multi-line keys need no escaping. The file and every
referenced file must not be readable by group or others.
"""

import json
import os
import stat
from pathlib import Path

from core.credentials.domain.credentials import Credential, CredentialError, build_credential


def _check_private(path: Path) -> None:
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise CredentialError(f"{path.name} must not be readable by group or others (chmod 600)")


class FileCredentialSource:
    def __init__(self, path: str | os.PathLike) -> None:
        self._path = Path(path)

    def load(self) -> list[Credential]:
        if not self._path.exists():
            return []
        _check_private(self._path)
        try:
            document = json.loads(self._path.read_text())
        except json.JSONDecodeError as exc:
            raise CredentialError(f"{self._path.name} is not valid JSON (line {exc.lineno})") from None
        except OSError as exc:
            # In compose the gateway runs as uid 10001: chown the file to it.
            raise CredentialError(f"{self._path.name} cannot be read by the gateway user: "
                                  f"{type(exc).__name__}") from None
        entries = document.get("credentials") if isinstance(document, dict) else None
        if not isinstance(entries, list):
            raise CredentialError(f"{self._path.name} needs a top-level 'credentials' list")
        return [self._credential(entry) for entry in entries]

    def _credential(self, entry: dict) -> Credential:
        if not isinstance(entry, dict):
            raise CredentialError("each credential is an object")
        secrets: dict[str, str] = {}
        for name, value in (entry.get("secrets") or {}).items():
            if name.endswith("_file"):
                target = (self._path.parent / str(value)).resolve()
                if self._path.parent.resolve() not in target.parents:
                    raise CredentialError(f"'{name}' must stay next to {self._path.name}")
                _check_private(target)
                try:
                    secrets[name.removesuffix("_file")] = target.read_text().strip()
                except OSError as exc:
                    raise CredentialError(f"'{name}' cannot be read: {type(exc).__name__}") from None
            else:
                secrets[name] = str(value)
        return build_credential(
            kind=str(entry.get("kind", "")), account=str(entry.get("account", "")),
            owner=str(entry.get("owner", "")), product=entry.get("product"),
            scopes=list(entry.get("scopes") or []), secrets=secrets,
            public={k: str(v) for k, v in (entry.get("public") or {}).items()},
        )
