"""WebAuthnPort over the `webauthn` library (py_webauthn, BSD-3-Clause).

User verification is required on every ceremony: a passkey assertion stands
for the founder's fresh verification (api-spec §2).
"""

import json
from typing import Any

import webauthn
from webauthn.helpers import base64url_to_bytes, options_to_json
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
    InvalidCBORData,
    InvalidJSONStructure,
    InvalidRegistrationResponse,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from core.identity.domain.entities import Founder, Passkey
from core.identity.domain.exceptions import AuthenticationFailedError

_FAILURES = (
    InvalidAuthenticationResponse,
    InvalidRegistrationResponse,
    InvalidJSONStructure,
    InvalidCBORData,
    ValueError,
    KeyError,
    TypeError,
)


class PyWebAuthnAdapter:
    def __init__(self, rp_id: str, rp_name: str, origins: list[str]) -> None:
        self._rp_id = rp_id
        self._rp_name = rp_name
        self._origins = origins

    def registration_options(
        self, founder: Founder, challenge: bytes, exclude: list[bytes]
    ) -> dict[str, Any]:
        options = webauthn.generate_registration_options(
            rp_id=self._rp_id,
            rp_name=self._rp_name,
            user_name="founder",
            user_id=founder.user_handle,
            user_display_name=founder.display_name,
            challenge=challenge,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=c) for c in exclude],
        )
        return json.loads(options_to_json(options))

    def verify_registration(
        self, credential: dict[str, Any], challenge: bytes
    ) -> tuple[bytes, bytes, int]:
        try:
            verified = webauthn.verify_registration_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=self._rp_id,
                expected_origin=self._origins,
                require_user_verification=True,
            )
        except _FAILURES as exc:
            raise AuthenticationFailedError(
                f"passkey registration rejected: {type(exc).__name__}"
            ) from exc
        return (
            verified.credential_id,
            verified.credential_public_key,
            verified.sign_count,
        )

    def authentication_options(self, challenge: bytes, allow: list[bytes]) -> dict[str, Any]:
        options = webauthn.generate_authentication_options(
            rp_id=self._rp_id,
            challenge=challenge,
            allow_credentials=[PublicKeyCredentialDescriptor(id=c) for c in allow],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return json.loads(options_to_json(options))

    def credential_id_of(self, credential: dict[str, Any]) -> bytes:
        try:
            return base64url_to_bytes(str(credential["rawId"]))
        except _FAILURES as exc:
            raise AuthenticationFailedError("malformed passkey credential") from exc

    def verify_authentication(
        self, credential: dict[str, Any], challenge: bytes, passkey: Passkey
    ) -> int:
        try:
            verified = webauthn.verify_authentication_response(
                credential=credential,
                expected_challenge=challenge,
                expected_rp_id=self._rp_id,
                expected_origin=self._origins,
                credential_public_key=passkey.public_key,
                credential_current_sign_count=passkey.sign_count,
                require_user_verification=True,
            )
        except _FAILURES as exc:
            raise AuthenticationFailedError(
                f"passkey assertion rejected: {type(exc).__name__}"
            ) from exc
        return verified.new_sign_count
