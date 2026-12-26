"""Whether the owner has both jobs that open a session with the gateway switched on.

The `owner_switch` of the checks that wait for a session of the gateway probe and one of
`paper` open at once. Each job has its own setting in `.env` (`GATEWAY_WATCH_ENABLED` and
`PAPER_TRADING_ENABLED`), and with either off no two sessions can overlap. Prints which are
on, and `on = 1` where both are, else `on = 0`.

Stdlib only: it runs on the machine's Python, sent over stdin, so it has no `__file__`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

CHECKOUT = Path.home() / "vs-code" / "ibkr_trader"
# With paper trading on, `ib-gateway` is in this profile (docker-compose.yml).
CONFIG = ("docker", "compose", "--profile", "paper-true", "config", "--format", "json")
# What `Settings` reads as true. It is off where the setting is not given.
TRUE = {"1", "on", "t", "true", "y", "yes"}


def switches(config: dict) -> dict[str, bool]:
    """Each job, and whether the stack's own compose config, `.env` included, has it on."""
    services = config["services"]
    given = services["app"]["environment"]
    # Compose keeps the case the name has in `.env`, and `Settings` reads any.
    settings = {name.lower(): str(value) for name, value in given.items()}
    return {
        "gateway": settings.get("gateway_watch_enabled", "").strip().lower() in TRUE,
        "paper": "ib-gateway" in services,
    }


def main() -> int:
    done = subprocess.run(
        CONFIG,
        cwd=CHECKOUT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if done.returncode:
        raise SystemExit(f"{' '.join(CONFIG)}: exit {done.returncode}\n{done.stderr[-2000:]}")
    # The config holds every secret of `.env`: only the two switches are printed.
    found = switches(json.loads(done.stdout))
    for job, on in found.items():
        print(f"the {job} job: {'on' if on else 'off'}")
    print(f"on = {int(all(found.values()))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
