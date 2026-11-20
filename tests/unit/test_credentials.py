"""Scoped account credentials (architecture §4.3): validated when loaded,
used only for their scopes, never shown."""

import json
import os
from pathlib import Path

import pytest

from apps.gateway.execution.credentials import AuditedCredentialUse, build_vault
from core.credentials.application.vault import CredentialVault
from core.credentials.domain.credentials import CredentialError, Secret, build_credential
from core.credentials.infrastructure.file_source import FileCredentialSource

PEM = "-----BEGIN PRIVATE KEY-----\nTESTONLY\n-----END PRIVATE KEY-----"  # secret-scan: allow (fake)


def _github(**overrides):
    values = dict(kind="github_app", account="acme", owner="company", product=None,
                  scopes=["repo:acme/site"],
                  secrets={"app_id": "1", "installation_id": "2", "private_key": PEM})
    values.update(overrides)
    return build_credential(**values)


class TestValidation:
    @pytest.mark.parametrize("overrides", [
        {"kind": "bank_account"},
        {"owner": "personal"},
        {"owner": "founder"},
        {"owner": "product", "product": None},
        {"owner": "company", "product": "shop"},
        {"scopes": []},
        {"scopes": ["everything"]},
        {"secrets": {"app_id": "1", "installation_id": "2"}},
        {"secrets": {"app_id": "1", "installation_id": "2", "private_key": ""}},
        {"account": "Bad Name"},
    ])
    def test_invalid_credentials_fail_on_load(self, overrides):
        with pytest.raises(CredentialError):
            _github(**overrides)

    def test_personal_accounts_are_refused_with_a_reason(self):
        with pytest.raises(CredentialError, match="personal accounts are never stored"):
            _github(owner="personal")

    def test_other_kinds_share_the_mechanism(self):
        mail = build_credential(kind="email_sender", account="acme-mail", owner="product", product="shop",
                                scopes=["domain:shop.example"], secrets={"api_key": "k"})
        host = build_credential(kind="hosting_api", account="acme-host", owner="company", product=None,
                                scopes=["site:landing"], secrets={"api_token": "t"})
        vault = CredentialVault([mail, host, _github()])
        assert [d["kind"] for d in vault.describe()] == ["email_sender", "github_app", "hosting_api"]


class TestUse:
    def test_used_only_for_its_scopes_and_audited_first(self):
        used = []

        class Audit:
            def credential_used(self, *args):
                used.append(args)

        vault = CredentialVault([_github()], Audit())
        token = vault.use("github_app", "acme", "repo:acme/site", "open_pr",
                          lambda secrets, public: f"token-for-{secrets['app_id'].reveal()}")
        assert token == "token-for-1"
        with pytest.raises(CredentialError, match="not permitted"):
            vault.use("github_app", "acme", "repo:acme/other", "open_pr", lambda s, p: None)
        with pytest.raises(CredentialError, match="no github_app"):
            vault.use("github_app", "nobody", "repo:x/y", "open_pr", lambda s, p: None)
        assert used == [("github_app", "acme", "repo:acme/site", "open_pr")]

    def test_secrets_never_print(self):
        credential = _github()
        everything = repr(credential) + str(credential.secrets) + json.dumps(credential.describe())
        assert "TESTONLY" not in everything and "Secret('***')" in str(credential.secrets)
        assert credential.describe()["fields"] == ["app_id", "installation_id", "private_key"]
        assert repr(Secret("x")) == "Secret('***')"

    def test_duplicates_are_refused(self):
        with pytest.raises(CredentialError, match="duplicate"):
            CredentialVault([_github(), _github()])


class TestFileSource:
    def _write(self, tmp_path: Path, document, mode=0o600) -> Path:
        path = tmp_path / "credentials.json"
        path.write_text(json.dumps(document))
        os.chmod(path, mode)
        return path

    def test_missing_file_means_no_accounts(self, tmp_path):
        assert FileCredentialSource(tmp_path / "absent.json").load() == []

    def test_loads_and_reads_key_files(self, tmp_path):
        key = tmp_path / "github-app.pem"
        key.write_text(PEM + "\n")
        os.chmod(key, 0o600)
        path = self._write(tmp_path, {"credentials": [{
            "kind": "github_app", "account": "acme", "owner": "company", "scopes": ["repo:acme/site"],
            "secrets": {"app_id": "1", "installation_id": "2", "private_key_file": "github-app.pem"},
            "public": {"api_url": "https://api.github.com"}}]})
        [credential] = FileCredentialSource(path).load()
        assert credential.secrets["private_key"].reveal() == PEM
        assert credential.public == {"api_url": "https://api.github.com"}

    def test_readable_by_others_is_refused(self, tmp_path):
        path = self._write(tmp_path, {"credentials": []}, mode=0o644)
        with pytest.raises(CredentialError, match="chmod 600"):
            FileCredentialSource(path).load()

    def test_key_file_must_stay_beside_the_json(self, tmp_path):
        path = self._write(tmp_path, {"credentials": [{
            "kind": "hosting_api", "account": "a", "owner": "company", "scopes": ["site:x"],
            "secrets": {"api_token_file": "../../etc/passwd"}}]})
        with pytest.raises(CredentialError, match="must stay next to"):
            FileCredentialSource(path).load()

    @pytest.mark.parametrize("document", ["[]", "{not json", '{"credentials": {}}'])
    def test_malformed_files_fail_without_echoing(self, tmp_path, document):
        path = tmp_path / "credentials.json"
        path.write_text(document)
        os.chmod(path, 0o600)
        with pytest.raises(CredentialError):
            FileCredentialSource(path).load()


def test_gateway_vault_writes_the_audit_log(tmp_path):
    class Audit:
        def __init__(self):
            self.rows = []

        def append(self, event, actor, subject):
            self.rows.append((event, actor, subject))

    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"credentials": [{
        "kind": "email_sender", "account": "mail", "owner": "company", "scopes": ["domain:acme.example"],
        "secrets": {"api_key": "sk-test"}}]}))
    os.chmod(path, 0o600)
    audit = Audit()
    vault = build_vault(str(path), audit)
    vault.use("email_sender", "mail", "domain:acme.example", "send_release_note", lambda s, p: None)
    assert audit.rows == [("credential.used", "gateway",
                           "email_sender/mail scope=domain:acme.example for=send_release_note")]
    assert isinstance(AuditedCredentialUse(audit), AuditedCredentialUse)
