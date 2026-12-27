# ibkr-trader

Cloud-hosted Python service that ingests news, social-media and market data, builds
predictions, backtests them, and trades programmatically through Interactive Brokers (IBKR) —
**paper trading first**.

> Personal project. Not investment advice. Paper-trading only until explicitly changed.

## Status

Work in progress. Structure, config, DB schema, ingestion, feature, training and backtest
pieces are in place; paper-trading execution remains guarded and incomplete.

## Quickstart (dev)

Dependencies are managed with [uv](https://docs.astral.sh/uv/). Install it once
(`curl -LsSf https://astral.sh/uv/install.sh | sh`), then:

```bash
# 1. Python env (creates .venv, installs locked deps + the dev group)
uv sync                    # add --extra ml for the ML training deps

# 2. Config
cp .env.example .env      # fill in keys as you get them

# 3. Database (Postgres on host port 5433 — 5432 was taken on the dev machine)
python scripts/db-major.py init   # once per PC: compose does not create the volume itself
docker compose up -d db
uv run alembic upgrade head

# 4. Sanity
uv run pytest
uv run ibkr-trader --help
```

`uv run <cmd>` runs inside the project venv without activating it; activate the old
way with `. .venv/bin/activate` if you prefer.

## IBKR paper trading

1. Find or activate the separate paper account in Client Portal under
   `Settings → Account Configuration → Paper Trading Account`, then put its `DU...` ID in
   `IBKR_PAPER_ACCOUNT`. Do not use a funded margin/RRSP/TFSA/FHSA account ID here.
2. Either run IB Gateway natively (paper, port 4002) or `docker compose up -d ib-gateway`
   (port 4004, needs `TWS_USERID_PAPER`/`TWS_PASSWORD_PAPER` in `.env`).
3. `ibkr-trader ibkr-check` — connects and prints account + a delayed quote.

## ML training

Install the ML extra with `uv sync --extra ml`, then run `ibkr-trader train run --end
YYYY-MM-DD`. The dataset defaults to `--universe sp500+ipos`: the S&P 500 as it stood on
each date, later-delisted members included, plus every IPO listing the data-lake priced
(failures included) from its first bar, plus the broad ETFs. `--universe sp500` drops the
IPOs; a file or `--symbols` gives a curated, survivor-biased list instead. A name that stops
trading inside its 12-month label window is kept at its last close and flagged
`label_censored`; young listings are training rows from their first month
(`--min-history-days 1`), dated by `instruments.listed_on` where the bars agree with it and by
their first bar otherwise, while the backtest's 252-day floor still decides what may be held.
`backtest oos` takes the same `--universe`. LightGBM capacity selection defaults to deterministic Optuna TPE search with
median pruning (`--search optuna --n-trials 50`). Use `--search grid` to run the original
exhaustive capacity grid. Each artifact's `metadata.json` records the strategy, search space,
trial outcomes, winning fold IC, and elapsed search time; `ibkr-trader train report` displays
the strategy and timing with the existing walk-forward results.

For an optional local comparison UI, install `uv sync --extra ml --extra tracking` and add
`--track-mlflow` to `train run` (`--mlflow-dir mlruns` is the default). Tracking is forced to
an explicit local filesystem store. It logs the artifact's exact `metadata.json` plus derived
comparison columns; `models/ml_lt/<version>/metadata.json` remains authoritative.
The command also sets MLflow's required `MLFLOW_ALLOW_FILE_STORE=true` opt-in for the process.
To browse the runs later, set that variable again and run
`uv run mlflow ui --backend-store-uri mlruns --host 127.0.0.1`.

## Layout

```text
src/ibkr_trader/ the service (ingestion / signals / backtest / execution / db)
migrations/      Alembic migrations
docker-compose.yml  postgres + ib-gateway + app
```
