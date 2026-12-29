"""One Questrade login, shared by every PC.

A refresh token works once: each login spends it and is given the next. Two PCs can
therefore never hold copies of one token, whichever way the copies are kept in step. So the
token lives on one PC, ``Settings.questrade_host``, in the ``.env`` of its main checkout,
and every other PC asks that PC over SSH (``questrade-task.py session``) for the *access*
token a login gives, which works anywhere for half an hour.

- The host keeps the last session in ``SESSION_FILE`` and hands it out again until
  ``MIN_LEFT_SECONDS`` before it expires, behind a lock, so two PCs asking at once cannot
  both spend the token.
- A token expires after 7 days unused. ``scripts/health.py`` asks for a session on the host
  every half hour, which renews it.
- A token pasted into any PC's ``.env`` is sent along with the request. The host uses it
  only when its own login fails, and the PC that sent it then clears its spent copy.
- With the host out of reach, a PC that has a token of its own logs in with that.

An access token crosses SSH and is printed by the host's command. Nothing logs either.
"""

import contextlib
import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path

from ibkr_trader.advisory.questrade import (
    TOKEN_HELP,
    TOKEN_KEY,
    EnvTokenStore,
    QuestradeClient,
    QuestradeError,
    Session,
)

#: The main checkout, relative to the home an SSH login starts in: the same on every PC.
CHECKOUT = "vs-code/ibkr_trader"
SESSION_FILE = Path(".ibkr-trader") / "questrade-session.json"
#: A session with less than this left is not handed out: a plan must finish on it.
MIN_LEFT_SECONDS = 600
#: Two logins at most happen under the lock, each bounded by the transport's 30 seconds.
LOCK_STALE_SECONDS = 90
ASK_TIMEOUT_SECONDS = 150
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: ``argv, stdin -> (exit code, stdout, stderr)``. Injected so tests never open SSH.
Runner = Callable[[list[str], str], tuple[int, str, str]]


class HostUnreachable(QuestradeError):
    """The host could not be asked, which says nothing about its token."""


def is_host(host: str) -> bool:
    return socket.gethostname().lower() == host.lower()


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold ``path`` as a lock; one left by a killed process is taken over once stale."""
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL))
            break
        except (FileExistsError, PermissionError):
            # Windows answers PermissionError for a file another process is deleting.
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime > LOCK_STALE_SECONDS:
                    path.unlink()
            time.sleep(0.2)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _cached(path: Path, now: float) -> Session | None:
    try:
        session = Session(**json.loads(path.read_text(encoding="utf-8")))
        return session if session.expires_at - now > MIN_LEFT_SECONDS else None
    except (OSError, ValueError, TypeError):
        return None


def _keep(path: Path, session: Session) -> None:
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(vars(session)), encoding="utf-8")
    os.replace(part, path)


def host_session(offered: str = "", home: Path | None = None) -> tuple[Session, bool]:
    """On the host: a session with time left on it, and whether ``offered`` was spent."""
    home = home or Path.home()
    path = home / SESSION_FILE
    store = EnvTokenStore(home / CHECKOUT / ".env")
    with _locked(path.with_name(path.name + ".lock")):
        cached = _cached(path, time.time())
        if cached:
            return cached, False
        own = store.load() or ""
        error = QuestradeError(f"{TOKEN_KEY} is not set on any PC; {TOKEN_HELP}")
        for token in dict.fromkeys(filter(None, (own, offered))):
            try:
                session = QuestradeClient.login(store, token)
            except QuestradeError as exc:
                error = exc
                continue
            _keep(path, session)
            return session, token != own
        raise error


def answer(offered: str) -> str:
    """The one line the host prints for the PC that asked."""
    try:
        session, spent = host_session(offered)
    except (QuestradeError, OSError) as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps({"session": vars(session), "spent": spent})


def _ssh(argv: list[str], stdin: str) -> tuple[int, str, str]:
    """Run ``argv`` with its output in unnamed temporary files, gone once closed.

    Never pipes: Windows' own ssh, started from inside an SSH login, never returns when its
    output is a pipe (2026-12-28), and ``checks/questrade_every_pc.py`` starts it that way.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        done = subprocess.run(
            argv,
            input=stdin.encode(),
            stdout=out,
            stderr=err,
            timeout=ASK_TIMEOUT_SECONDS,
            check=False,
            creationflags=NO_WINDOW,
        )
        said = []
        for stream in (out, err):
            stream.seek(0)
            said.append(stream.read().decode("utf-8", errors="replace"))
    return done.returncode, said[0], said[1]


def _parse(line: str) -> tuple[Session, bool]:
    """The host's answer. The access token is sent wherever ``api_server`` says, so only
    Questrade's own HTTPS servers are taken."""
    said = json.loads(line)
    if "error" in said:
        raise QuestradeError(str(said["error"]))
    session = Session(**said["session"])
    server = urllib.parse.urlsplit(session.api_server)
    if server.scheme != "https" or not (server.hostname or "").endswith(".questrade.com"):
        raise QuestradeError("the answer names a server that is not Questrade's")
    return session, bool(said["spent"])


def ask_host(host: str, offered: str, run: Runner = _ssh) -> tuple[Session, bool]:
    """``host_session`` on ``host``, over SSH. The offered token goes by stdin, where no
    process list shows it."""
    command = f"python {CHECKOUT}/scripts/questrade-task.py session"
    argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, command]
    try:
        code, out, err = run(argv, offered + "\n")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostUnreachable(f"{host} did not answer ({type(exc).__name__})") from None
    lines = out.strip().splitlines()
    try:
        return _parse(lines[-1])
    except (IndexError, ValueError, KeyError, TypeError):
        why = (err.strip().splitlines() or ["no answer"])[-1][:200]
        raise HostUnreachable(f"{host} did not answer (exit {code}: {why})") from None


def obtain(host: str, env_file: Path, run: Runner = _ssh) -> Session:
    """A session for this PC, from ``host``; from this PC's own token when ``host`` is out
    of reach and there is one."""
    store = EnvTokenStore(env_file)
    own = store.load() or ""
    if is_host(host):
        return host_session(own)[0]
    try:
        session, spent = ask_host(host, own, run)
    except HostUnreachable as exc:
        if not own:
            raise QuestradeError(f"{exc}; it holds the Questrade login") from None
        return QuestradeClient.login(store, own)
    if spent:
        store.save("")
    return session
