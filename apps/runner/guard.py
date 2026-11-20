"""The Runner service starts only on an isolated host (architecture §4.2).

PRODUCTION USE IS FORBIDDEN UNTIL THE RUNNER IS DEPLOYED ON ITS OWN HOST.
The checks below catch the obvious mistakes — starting it next to the control
plane, or giving it a secret — but they cannot prove isolation; that is the
deployment's job (separate machine, no route to PostgreSQL, rootless Docker,
no egress by default).
"""

import os
from collections.abc import Mapping

ISOLATION_FLAG = "AICOS_RUNNER_ISOLATED_HOST"

# Variables that would mean the Runner shares the control plane's secrets.
_FORBIDDEN_PREFIXES = ("DB_", "POSTGRES_", "DEEPSEEK_", "VAPID_", "AICOS_CREDENTIALS")
_FORBIDDEN_SUFFIXES = ("_DB_PASSWORD", "_SECRET", "_SIGNING_KEY", "_API_KEY", "_TOKEN")


class RunnerStartRefused(Exception):
    pass


def check_isolated_host(env: Mapping[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    if env.get(ISOLATION_FLAG) != "1":
        raise RunnerStartRefused(
            f"the Runner runs only on its own host; set {ISOLATION_FLAG}=1 there "
            "(architecture §4.2). It must never run on the control-plane host."
        )
    leaked = sorted(k for k in env if k.startswith(_FORBIDDEN_PREFIXES) or k.endswith(_FORBIDDEN_SUFFIXES))
    if leaked:
        raise RunnerStartRefused(f"the Runner must hold no secrets; remove {leaked}")
    if os.path.exists("/var/run/docker.sock") and env.get("AICOS_RUNNER_ROOTFUL_DOCKER") != "1":
        # Rootless Docker keeps its socket under the user's runtime dir.
        raise RunnerStartRefused(
            "rootful Docker socket found; use rootless Docker on the Runner host "
            "(or set AICOS_RUNNER_ROOTFUL_DOCKER=1 to accept the risk explicitly)"
        )
