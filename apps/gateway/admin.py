"""Gateway console commands.

    python -m apps.gateway.admin vapid-keys

Prints a new VAPID key pair for Web Push as .env lines. The private key goes
only into the gateway's environment; the public key is served to browsers by
the gateway itself. Replacing the pair invalidates every push subscription.
"""

import argparse

from core.notifications.infrastructure.web_push import generate_vapid_keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apps.gateway.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("vapid-keys", help="generate a Web Push VAPID key pair")
    parser.parse_args(argv)
    private, _public = generate_vapid_keys()
    print(f"VAPID_PRIVATE_KEY={private}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
