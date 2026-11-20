"""Server-console administration for the API's identity tables.

    python -m apps.api.admin setup-code "Founder Name"

Prints a one-time setup code (valid 15 minutes) that the PWA exchanges for a
session in which a passkey can be registered. Used for the first enrolment and
as the documented break-glass recovery when every passkey and recovery code
is lost (api-spec §2). Running it requires shell access to the core server.
"""

import argparse
import sys

from core.foundation.config import DatabaseSettings, WebAuthnSettings
from core.foundation.database import create_database_engine
from core.identity.application.use_cases import Recovery, Sessions
from core.identity.infrastructure.sql_identity import SqlIdentityStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apps.api.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("setup-code", help="issue a one-time passkey setup code")
    setup.add_argument("display_name", nargs="?", default="Founder")
    args = parser.parse_args(argv)

    engine = create_database_engine(DatabaseSettings())
    try:
        store = SqlIdentityStore(engine)
        code = Recovery(store, Sessions(store)).issue_setup_token(args.display_name)
    finally:
        engine.dispose()
    print("Setup code (valid for 15 minutes, single session):", file=sys.stderr)
    print(code)
    try:
        origins = WebAuthnSettings().origins
    except ValueError:
        origins = []
    if origins:
        # Passkeys work only on this origin; any other address will fail.
        print(f"Open {origins[0]} and enter the code.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
