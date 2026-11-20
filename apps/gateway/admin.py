"""Gateway console commands.

    python -m apps.gateway.admin vapid-keys
    python -m apps.gateway.admin runner-keys

Prints a new VAPID key pair for Web Push as .env lines. The private key goes
only into the gateway's environment; the public key is served to browsers by
the gateway itself. Replacing the pair invalidates every push subscription.
"""

import argparse

from core.notifications.infrastructure.web_push import generate_vapid_keys
from core.runner_protocol.infrastructure.ed25519 import generate_keys as generate_runner_keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apps.gateway.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("vapid-keys", help="generate a Web Push VAPID key pair")
    sub.add_parser("runner-keys", help="generate the gateway's Runner request-signing key pair")
    args = parser.parse_args(argv)
    if args.command == "runner-keys":
        # Private key: gateway only. Public key: the Runner host only.
        private, public = generate_runner_keys()
        print(f"RUNNER_SIGNING_KEY={private}    # gateway .env")
        print(f"RUNNER_VERIFY_KEY={public}    # Runner host")
        return 0
    private, _public = generate_vapid_keys()
    print(f"VAPID_PRIVATE_KEY={private}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
