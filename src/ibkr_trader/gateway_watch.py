"""Tell the owner, on their phone and PC, when the IB Gateway is not logged in.

The paper gateway (the compose ``ib-gateway`` service) logs itself in, but now and then IBKR
asks a human to approve that login in IBKR Mobile. When nobody does, IBC restarts and tries
again (``TWOFA_TIMEOUT_ACTION=restart``) and the gateway sits logged out -- which nothing else
in this app would notice, the same way a stopped database once went unnoticed for six days.

The ``gateway`` job in `serve` probes the API read-only every few minutes. After
``alert_after`` failures in a row it sends one alert through devkit's vendored sender
(``devkit_notify``: the machine's ntfy topic, which reaches the phone and the main PC), repeats
it every ``repeat_hours`` while the gateway stays down, and sends one more when the login is back.
A failed probe also re-raises, so ``job_health`` records it and `ibkr-trader health` goes red.

The push names the cause and only goes out when the owner can act on it. A gateway container
that is not running is never pushed: under ``restart: unless-stopped`` it only stays down when
someone stopped it on purpose, and no phone approval could bring it back. It is still recorded.

Notifications travel through a public ntfy server, so they carry no account ID and no
credentials -- only "not logged in" and the error type.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ibkr_trader import devkit_notify

logger = logging.getLogger(__name__)

#: How long one probe waits for the API handshake. A logged-out gateway behind the image's
#: socat forward accepts the TCP connection and then never answers, so this is the bound on it.
PROBE_TIMEOUT_SECONDS = 15.0


class GatewayDown(RuntimeError):
    """The gateway did not complete a read-only API handshake, or is on the wrong account.

    Each subclass carries what the alert says about it, and whether one is sent at all.
    """

    alert = True
    title = "IB Gateway needs you"
    summary = "Paper gateway unusable"
    advice = ""


class GatewayNotRunning(GatewayDown):
    """Nothing listens at the gateway's address: the container is stopped. Recorded, not pushed."""

    alert = False
    summary = "Paper gateway not running"
    advice = "Start it on the PC: docker compose --profile ibkr up -d ib-gateway."


class GatewayNotLoggedIn(GatewayDown):
    """The gateway accepts the connection but never answers the API handshake."""

    summary = "Paper gateway not logged in"
    advice = (
        "If IBKR Mobile shows a login request, approve it. If not, restart the gateway on the "
        "PC (docker compose --profile ibkr restart ib-gateway) so it logs in again, or look at "
        "it in TigerVNC on the PC (scripts/vnc-viewer.py)."
    )


class GatewayWrongLogin(GatewayDown):
    """The gateway is logged in, but not to a usable paper account."""

    title = "IB Gateway login is wrong"
    summary = "Gateway logged in but unusable"
    advice = "Check which account it is on in TigerVNC on the PC (scripts/vnc-viewer.py)."


#: Errors that mean nothing is listening at all: from the app container a stopped gateway's
#: compose name stops resolving (``gaierror``); from the host its published port refuses.
_NOT_RUNNING_ERRORS = (ConnectionRefusedError, socket.gaierror)


async def _managed_accounts(host: str, port: int, client_id: int, timeout: float) -> list[str]:
    from ib_async import IB
    from ib_async.ib import StartupFetch

    ib = IB()
    # readonly, and no startup fetch: the probe must never be able to touch an order, and it
    # only needs the handshake plus the account list the gateway sends with it.
    await ib.connectAsync(
        host, port, clientId=client_id, timeout=timeout, readonly=True, fetchFields=StartupFetch(0)
    )
    try:
        return list(ib.managedAccounts())
    finally:
        ib.disconnect()


def probe_gateway(
    host: str, port: int, client_id: int, timeout: float = PROBE_TIMEOUT_SECONDS
) -> list[str]:
    """Connect read-only, return the managed account IDs, disconnect. Raises ``GatewayDown``.

    ``asyncio.run`` rather than ib_async's blocking ``connect``: scheduler jobs run on worker
    threads, which have no event loop of their own.
    """
    try:
        return asyncio.run(_managed_accounts(host, port, client_id, timeout))
    except _NOT_RUNNING_ERRORS as exc:
        raise GatewayNotRunning(
            f"nothing listening at {host}:{port}: {type(exc).__name__}"
        ) from exc
    except Exception as exc:
        raise GatewayNotLoggedIn(
            f"no API handshake with {host}:{port}: {type(exc).__name__}"
        ) from exc


def check_accounts(accounts: list[str], environment: str) -> None:
    """Refuse a login that is up but wrong: no accounts, or a non-paper one while paper-only.

    Paper account IDs start with ``DU`` (see ``Settings.ibkr_execution_account``). The message
    names no account ID, because it ends up in a push notification.
    """
    if not accounts:
        raise GatewayWrongLogin("gateway answered but reported no managed accounts")
    if environment == "paper" and not all(a.upper().startswith("DU") for a in accounts):
        raise GatewayWrongLogin(
            "gateway is logged into a NON-paper account while ENVIRONMENT=paper"
        )


@dataclass(frozen=True)
class Notification:
    """One owner alert. ``click`` is a URL the phone opens when it is tapped; ``tags`` are ntfy
    tags, shown as emoji when they name one."""

    title: str
    message: str
    priority: str = "high"
    tags: tuple[str, ...] = ("warning",)
    click: str = ""


def alerts_configured() -> bool:
    """Whether this machine has a devkit alert topic (``DEVKIT_NTFY_TOPIC``) to send to."""
    return bool(devkit_notify.setting(devkit_notify.TOPIC_ENV))


def send_alert(note: Notification) -> bool:
    """Send one alert through devkit's sender. Returns whether it went out; never raises.

    The topic and server are the machine's (``DEVKIT_NTFY_TOPIC`` / ``DEVKIT_NTFY_SERVER``), not
    this app's: see ``devkit_notify``. A failed send is logged there, and the outage it reports
    is still in ``job_health``.
    """
    return devkit_notify.notify(
        note.title,
        note.message,
        priority=note.priority,
        click=note.click or None,
        tags=note.tags,
    )


class GatewayWatch:
    """The stateful ``gateway`` job: probe, count failures, alert on the edges.

    State lives on the instance, so a `serve` restart forgets an alert already sent; the first
    failing probes after a restart alert again, which errs on the side of telling the owner.
    """

    def __init__(
        self,
        probe: Callable[[], list[str]],
        notify: Callable[[str, str], bool],
        *,
        environment: str = "paper",
        alert_after: int = 2,
        repeat_hours: float = 2.0,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.probe = probe
        self.notify = notify
        self.environment = environment
        self.alert_after = max(1, alert_after)
        self.repeat = timedelta(hours=repeat_hours)
        self.now = now
        self.consecutive_failures = 0
        self.down_since: datetime | None = None
        self.last_alert: datetime | None = None

    def __call__(self) -> str:
        try:
            accounts = self.probe()
            check_accounts(accounts, self.environment)
        except GatewayDown as exc:
            self._failed(exc)
            raise
        self._recovered()
        return f"logged in ({len(accounts)} account(s))"

    def _failed(self, exc: GatewayDown) -> None:
        moment = self.now()
        if not exc.alert:
            # A stopped container is no step toward an alert: when it is started again, its
            # first probes race its own login, and must not inherit a count to cut that short.
            # ``last_alert`` stays, so an outage already pushed still gets its "back" notice.
            logger.warning("gateway alert not sent: %s (%s)", exc.summary, exc)
            self.consecutive_failures = 0
            self.down_since = None
            return
        self.consecutive_failures += 1
        if self.down_since is None:
            self.down_since = moment
        if self.consecutive_failures < self.alert_after:
            return
        if self.last_alert is not None and moment - self.last_alert < self.repeat:
            return
        minutes = int((moment - self.down_since).total_seconds() // 60)
        self.notify(exc.title, f"{exc.summary} for ~{minutes} min ({exc}). {exc.advice}")
        self.last_alert = moment

    def _recovered(self) -> None:
        if self.last_alert is not None:
            self.notify("IB Gateway is back", "Paper gateway is logged in again.")
        self.consecutive_failures = 0
        self.down_since = None
        self.last_alert = None


def watch_from_settings(settings) -> GatewayWatch:
    """The ``GatewayWatch`` `serve` registers, wired to ``Settings``."""
    return GatewayWatch(
        probe=lambda: probe_gateway(
            settings.ibkr_host, settings.ibkr_port, settings.gateway_check_client_id
        ),
        notify=lambda title, message: send_alert(Notification(title, message)),
        environment=settings.environment,
        alert_after=settings.gateway_alert_after_failures,
        repeat_hours=settings.gateway_alert_repeat_hours,
    )
