"""The measure behind ``checks/open-universe.toml``: how many tracked stocks nobody typed in.

Usage: python checks/open_universe.py <checkout holding tickers-*.txt>
"""

import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

DB = "ibkr_trader-db-1"
QUERY = """
select i.symbol || case when i.exchange = 'TSX' then '.TO' else '' end
from instruments i
where i.sec_type <> 'CASH'
  and exists (select 1 from price_bars b
              where b.instrument_id = i.id and b.ts > now() - interval '20 days')
  and not exists (select 1 from index_memberships m where m.instrument_id = i.id)
  and not exists (select 1 from ipo_events e where e.instrument_id = i.id)
"""


def database() -> list[str]:
    """Every stock with recent prices that neither feed brought in, in Yahoo's spelling."""
    login = 'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"'
    done = subprocess.run(  # noqa: S603 - fixed argv, no input
        ["docker", "exec", DB, "sh", "-c", login, "sh", QUERY],  # noqa: S607 - docker on PATH
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=300,
    )
    if done.returncode != 0:
        raise SystemExit(f"the database did not answer: {done.stderr.strip()[-300:]}")
    return done.stdout.split()


def typed(checkout: Path) -> set[str]:
    """Every symbol in a hand-kept ticker file."""
    return {
        line.split("#")[0].strip().upper()
        for path in checkout.glob("tickers*.txt")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.split("#")[0].strip()
    }


def judge(tracked: Iterable[str], by_hand: set[str]) -> dict[str, float]:
    found = [symbol for symbol in tracked if symbol.upper() not in by_hand]
    canadian = sum(symbol.endswith(".TO") for symbol in found)
    return {
        "names_nobody_typed": len(found),
        "canadian_percent_of_them": round(100 * canadian / len(found), 1) if found else 0.0,
    }


def main(argv: list[str], read: Callable[[], list[str]] = database) -> int:
    for name, value in judge(read(), typed(Path(argv[0]))).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
