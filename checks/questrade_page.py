"""Acceptance check: what the Questrade page says about the owner's real accounts.

Builds a fresh plan and portfolio with the installed checkout, into a work folder so the
owner's last plan is left alone, and prints counts only: never a balance or an account.
"""

import json
import subprocess
import sys
from pathlib import Path

#: The strategy the page offers first.
STRATEGY = "core_satellite"
USD_WORTH_INVESTING_CAD = 5000.0
TIMEOUT = 240
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def build(deployed: Path, *args: str) -> None:
    python = deployed / ".venv" / "Scripts" / "python.exe"
    done = subprocess.run(  # noqa: S603 - fixed arguments
        [str(python), "-m", "ibkr_trader.cli", "questrade", *args],
        cwd=deployed,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT,
        check=False,
        creationflags=NO_WINDOW,
    )
    if done.returncode:
        raise SystemExit(f"questrade {args[0]}: {(done.stderr or done.stdout)[-300:]}")


def judge_plan(plan: dict) -> dict[str, int]:
    accounts = plan["accounts"]
    no_usd_buy = unpaid = already = sells = 0
    for account in accounts:
        buys = [o for o in account["orders"] if o["side"] == "Buy"]
        sells += len(account["orders"]) - len(buys)
        usd_cad = account["available"].get("USD", 0.0) * account["usdcad"]
        if usd_cad >= USD_WORTH_INVESTING_CAD and not any(o["currency"] == "USD" for o in buys):
            no_usd_buy += 1
        for currency in {o["currency"] for o in buys}:
            total = sum(o["notional"] for o in buys if o["currency"] == currency)
            unpaid += total > account["available"].get(currency, 0.0) + 0.01
        working = {o["symbol"] for o in account["open_orders"] if o["side"].startswith("Buy")}
        already += sum(o["symbol"] in working for o in buys)
    return {
        "usd_accounts_without_a_usd_buy": no_usd_buy,
        "most_convert_lines_in_one_account": max(
            (sum("convert" in n.lower() for n in a["notes"]) for a in accounts), default=99
        ),
        "buys_needing_a_conversion": unpaid,
        "sells": sells,
        "buys_already_ordered": already,
    }


def judge_portfolio(portfolio: dict) -> dict[str, int]:
    accounts = portfolio["accounts"]
    incomplete = sum(
        a["equity_cad"] is None or not a["cash"] or len(a["positions"]) != a["position_count"]
        for a in accounts
    )
    return {
        "accounts_incomplete": incomplete if accounts else 99,
        "income_months": len(portfolio["income"]["months"]),
    }


def main(argv: list[str]) -> int:
    deployed, work = Path(argv[0]), Path(argv[1])
    plan_csv, portfolio = work / "plan.csv", work / "portfolio.json"
    build(deployed, "plan", "--strategy", STRATEGY, "--csv", str(plan_csv))
    build(deployed, "portfolio", "--json", str(portfolio))
    said = judge_plan(json.loads(plan_csv.with_suffix(".json").read_text(encoding="utf-8")))
    said |= judge_portfolio(json.loads(portfolio.read_text(encoding="utf-8")))
    source = (deployed / "frontend" / "src" / "App.tsx").read_text(encoding="utf-8")
    said["questrade_tabs"] = source.count("label: 'Questrade'")
    for name, value in said.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
