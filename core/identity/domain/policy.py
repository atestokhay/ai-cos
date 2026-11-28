"""Session and passkey rules (api-spec §2). Starting values; tune with use."""

from datetime import timedelta

# Short sessions.
SESSION_TTL = timedelta(hours=8)
# A setup or recovery session exists only to register a passkey.
RECOVERY_SESSION_TTL = timedelta(minutes=15)
# api-spec §2: at least two passkeys (phone plus a second device or key).
MIN_PASSKEYS = 2
