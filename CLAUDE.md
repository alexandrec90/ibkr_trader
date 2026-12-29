# CLAUDE.md

Personal algo-trading service: ingest news/social/market data → features → predictions →
backtest → trade via IBKR **paper account**. Owner is in Québec, Canada.

Naming: the repo folder is `ibkr_trader`; the Python package is `ibkr_trader`.

## Hard rules

1. **Never enable or suggest enabling live trading.** `ENVIRONMENT=paper` is the ceiling until
   the owner explicitly says otherwise. The gate is `Settings.assert_trading_allowed()` in
   [src/ibkr_trader/config.py](src/ibkr_trader/config.py) — never weaken or bypass it, and keep
   `RiskChecker.check()` in every order path.
2. **Secrets stay in `.env`** (gitignored). Never hardcode keys, never print them, never commit
   `.env`. New config goes through `Settings` + `.env.example`.
3. **Don't invent IBKR API facts.** If the answer is not already encoded in the code/tests,
   research official IBKR sources before changing IBKR behavior.
4. Legal context (Québec): be careful before touching execution, data-retention, or anything
   social-media-privacy adjacent. Social authors are stored **hashed only**.
5. IBKR pacing limits are real: any new historical-data code must throttle
   according to current official IBKR pacing rules.

## Commands

Dependencies are managed with **uv** (lockfile: `uv.lock`, Python pinned in `.python-version`).

The `data-lake` package must be checked out **beside** this repo (`../data-lake`) — it is an
editable path dependency, so `uv sync` fails without it:
`git clone https://github.com/alexandrec90/data-lake.git ../data-lake`.

**In a worktree, `../data-lake` resolves inside the worktree tier** —
`.claude/worktrees/data-lake` from a `claude --worktree` tree, `.worktrees/data-lake` from
a box. devkit's global `post-checkout` hook (`worktree_env.link_path_sources`) cuts that
path once per tier as a **detached** data-lake worktree at the commit the PR gate's
data-lake `ref:` pins (`.github/workflows/pr-gate.yml`), before its `uv sync`, so a
fresh worktree builds against what the gate builds against -- **not** data-lake's
`origin/HEAD`, which only the nightly checks out. Every worktree of the tier shares that
one tree, and each new worktree fetches data-lake and moves it to the pin its own
checkout reads -- unless it holds a branch or a tracked change, which the hook names and
leaves. **Bumping the pin therefore moves the tree only when told to:** edit the `ref:`,
then run `python "$DEVKIT_DIR/scripts/worktree.py" provision .` from the worktree, which
re-reads the pin and moves the shared tree before its `uv sync`; `uv lock` then sees the
new data-lake. To reproduce a nightly's drift, pin `ref:` to data-lake's `origin/main`
SHA first, the bump the nightly asks for anyway. If it
is missing anyway (`Distribution not found at:
file:///…/data-lake`), cut it by hand from inside the worktree —
`git -C ../../../../data-lake worktree add --detach "$PWD/../data-lake" origin/main` for a
`claude --worktree` tree.

A task that **edits** data-lake does it on a data-lake branch in data-lake's own
worktree, as its own session and PR:
`python "$DEVKIT_DIR/scripts/agent-worktree.py" new --pick data-lake:main --slug <slug>`.
A `claude --worktree` session here cannot write outside its own tree. **Never repoint
`../data-lake` at that branch:** the path is the tier's one shared tree, so a junction
or symlink there moves every sibling worktree onto your branch. To test this worktree
against the branch, install it into **this worktree's** `.venv` only, and stop `uv run`
from syncing it back to the shared tree:

```bash
uv pip install --python .venv -e <the data-lake branch worktree>
export UV_NO_SYNC=1    # every `uv run` keeps it (same as `uv run --no-sync`)
unset UV_NO_SYNC && uv sync   # when done: back on the shared tree
```

Once the data-lake PR merges, move the gate's `ref:` and run `uv lock` (below).

```bash
uv sync                        # setup: create .venv, install locked deps + dev group
uv sync --extra ml             # + ML training extras (lightgbm/scikit-learn)
uv add <pkg>                   # add a runtime dep (updates pyproject.toml + uv.lock)
uv lock                        # re-resolve after editing pyproject.toml by hand
python scripts/db-major.py init   # once on a new PC: the db volume, which compose never creates
docker compose up -d db        # postgres (see "What each container is for" below)
docker compose --profile ibkr up -d   # + IB Gateway (needs TWS_USERID/PASSWORD in .env)
docker compose stop            # stop this project's containers (keeps data; `start` to resume)
uv run pytest                  # tests
uv run python -m pytest scripts/hooks/tests/   # the vendored harness suite (own PR-gate job)
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src
uv run alembic upgrade head    # apply migrations
uv run alembic revision --autogenerate -m "msg"
uv run ibkr-trader --help      # CLI: ingest / backtest / ibkr-check / serve / health
python scripts/ui-task.py      # local UI: builds frontend/ if stale, starts db if DATABASE_URL is local, serves 127.0.0.1:8001
npm --prefix frontend run test:run    # frontend tests (vitest); `run typecheck`, `run build`
npm --prefix frontend run dev  # hot-reload dev server, proxies /api to a running `ibkr-trader ui`
```

The initial schema migration exists and is applied to the dev DB (host port **5433**; 5432 is
occupied by another local Postgres). After changing `db/models.py`, autogenerate a new revision
and review it before upgrading.

### What each container is for

- **The standard gate needs none of them.** `uv run pytest`, `ruff`, and `mypy` all run natively —
  the whole test suite uses in-memory SQLite (no `conftest.py`, no testcontainers; see
  [.claude/rules/testing.md](.claude/rules/testing.md)). Never start Docker to run tests.
  The one exception is the `ci_e2e` marker, which `addopts` deselects with `local`:
  `scripts/e2e.py --ci` runs those against a real TimescaleDB, which the `PR Gate`'s `E2E`
  job provides as a service container on each default-branch commit
  (`.claude/rules/local-e2e.md`). No test is `local`, so `.devkit.toml`'s
  `[delivery] e2e = "ci"` leaves the PC's nightly job nothing to run here; a test that
  needs a live IB Gateway or login would be the first `local` one.
- **`db`** — needed for `alembic upgrade head` / `--autogenerate`, a by-hand
  `python scripts/e2e.py --ci` (it migrates a scratch database there and drops it), and any
  `ibkr-trader ingest|backtest|serve|ui` run against the real Postgres dataset.
- **`ib-gateway`** (the `ibkr` profile) — live IBKR API calls (`ibkr-check`, `serve` against the
  gateway).
- **`app`** (the `app` profile) — the `ibkr-trader serve --migrate` scheduler. Rebuild with
  `--build` after a code change or the container keeps running the old image. `--migrate` is
  what carries a merged migration to the database: devkit's collector redeploy is only
  `compose up -d --build`, so the container runs `alembic upgrade head` itself on start.

Prefer `stop` over `down` so the `pgdata18` volume and its schema survive. It holds one
Postgres major; `external volume "ibkr_trader_pgdata18" not found` means this PC still needs
`python scripts/db-major.py migrate` (or `init`):
[docs/operations/remote-archive.md](docs/operations/remote-archive.md#backing-up--rebuilding-the-db-volume).

## Architecture

- **Ingestion and the archive are no longer in this repo.** They live in the private
  [`data-lake`](https://github.com/alexandrec90/data-lake) package (checked out as a sibling
  directory, wired in as an editable path dependency), so a second project can reuse them:
  - `data_lake.ingestion` — one connector per source (news/, social/, market/), all implement
    `base.Connector`, all upsert into Postgres keyed on (source, external_id).
  - `data_lake.archive` — cold-data offload to object storage as Parquet (intraday bars,
    scored raw payloads) with verify-before-delete, plus the catalog and the DuckDB lens.
    Needs the `[archive]` extra. See [docs/operations/remote-archive.md](docs/operations/remote-archive.md).

  The package owns no config and no engine: `src/ibkr_trader/lake.py` hands it ours via
  `data_lake.configure(...)`, called from the CLI's root callback and `build_scheduler()`.
  Changing a connector means editing `../data-lake` and committing **there** — the editable
  install means the change is live here immediately, with no reinstall and no lockfile bump.
  **CI and the deployed collector are different:** both take data-lake at the commit pinned
  by `ref:` in `.github/workflows/pr-gate.yml`, because `uv.lock` records data-lake's
  pyproject. So a connector fix merged there runs in production only once a commit here
  moves that `ref:` and runs `uv lock`; a red nightly sync is the other prompt to do so.
- `src/ibkr_trader/scheduler.py` — the APScheduler wiring behind `serve`. **A split
  candidate, deliberately not split yet** — read this before proposing to move it:
  - Fifteen of its eighteen ingestion jobs are pure data-lake ingestion (`social_poll`,
    `finnhub_news_poll`, `newsapi_poll`, `finnhub_backfill`, `trends_poll`, `prices_poll`,
    `index_membership_poll`, `index_prices_poll`, `ipo_calendar_poll`, `ipo_filings_poll`,
    `ipo_prices_poll`, `fundamentals_poll`, `earnings_calendar_poll`, `macro_poll`,
    `buybacks_poll`), each importing straight from `data_lake.ingestion.*`. Those are the
    movable part.
  - Three are **not** and are what block a wholesale move: `sentiment_score` calls
    `ibkr_trader.signals.sentiment.score_pending`, `prune_raw` calls
    `ibkr_trader.maintenance.prune_scored_raw`, and `listings_poll` calls
    `ibkr_trader.listings` (finds stocks in Canada and the US that nobody typed in).
    Moving the file as-is would make `data_lake` import this package, which is the one thing it must never do —
    `tests/test_lake_seam.py::test_package_never_imports_a_consumer` over there fails on
    it by filename. **The split, not the move, is the work.** The `gateway` job
    (`ibkr_trader.gateway_watch`: read-only IB Gateway login probe → owner alert), the
    `ipo_alerts` job (`ibkr_trader.ipo_watch`: major-IPO alert over `ipo_events`) and
    the `paper` job (`ibkr_trader.paper`: the paper-trading loop, reading the
    `PaperTradingSettings` fields) and the `snapshot` job (`backtest.snapshot`: the monthly
    forward-shadow snapshot, checked every 6 h, taken once per month) are trading-side too
    and stay here in any split.
  - The real cost is config, not code: `build_scheduler()` and its jobs read forty-two
    fields off `Settings` (`poll_*`, `listings_*`, `newsapi_*`, `finnhub_backfill_*`, `prune_raw_*`,
    `score_sentiment_minutes`, `news_universe_file`, `trends_*`, `fx_pairs`,
    `scheduler_health_file`, `tiingo_*`, `index_*`, `ipo_universe_since`,
    `ipo_prices_max_yahoo`, `fundamentals_rotation_days`, `earnings_calendar_days_ahead`,
    `fred_series`, `fred_release_ids`), and **none of them but the `tiingo_api_key` and
    `sec_user_agent` credentials are in
    `data_lake.settings.LakeSettings`**,
    which covers provider credentials and archive location only. A scheduler over there
    needs a `SchedulerSettings` Protocol first — see that repo's `CLAUDE.md` for how to
    extend the seam.
  - **A guarded job's failure is invisible unless it is recorded.** `_guard` swallows the
    exception so one dead source cannot stop the rest, and APScheduler then logs the run as
    "executed successfully" — which hid a six-day outage (a stopped database) in July 2026.
    Every run therefore records to `job_health`, which writes `logs/scheduler-health.json`;
    `ibkr-trader health` reads it and exits non-zero on a failing, stale or never-run job;
    one not yet due long enough to judge is `pending` and passes.
    **Anything added to `_guard` must keep that artifact written on the failure path too.**
  - **The same trap one level down:** the polls catch per-symbol errors so one dead ticker
    cannot abort a run, which means a *systemic* failure reads as an empty result. A database
    outage made all 190 Finnhub symbols fail their write and logged "upserted 0 articles
    across 190 symbols" — indistinguishable from a quiet news day, and it stayed that way for
    two weeks. `_fail_if_every_item_failed` re-raises when nothing at all succeeded. Any new
    per-item loop needs the same call, or it will hide the next outage the same way.
  - data-lake also carries no scheduler machinery at all today: no apscheduler
    dependency, no `_guard`-equivalent. The `archive` and `research` extras are the
    pattern to copy for adding one.
- `src/ibkr_trader/web/` + `frontend/` — the local UI (`ibkr-trader ui`, `[ui]` extra):
  backtest/model comparison, the Questrade accounts (positions, cash, income, growth,
  order recommendations), forward-shadow and IBKR paper
  decisions. `web/views.py` is DB-in/JSON-out and fastapi-free; `web/app.py` routes to it
  and serves the built `frontend/dist` (Vite + React, devkit's `[frontend]` tier, which
  vendors `frontend/src/worktreePort.ts`). Loopback only and foreground like the MLflow
  viewer: the resident Streamlit dashboard was retired for RAM. `POST /api/plan` goes
  through `advisory.service`; the Tasks page (`web/tasks.py`) runs the entries of a fixed
  `CATALOG` — the `scripts/*-task.py` scripts, CLI commands, and any `serve` job once via
  `ibkr-trader run-job` — one at a time, as argument lists with validated values. Neither
  transmits an order: the catalog leaves the paper-trading loop out
  (`tests/test_web_tasks.py` holds that). **Every `scripts/*.py` and every `ibkr-trader`
  command is runnable from there**: the same test fails on one that has neither a catalog
  entry nor a line in its `SCRIPTS_NOT_IN_CATALOG` / `COMMANDS_NOT_IN_CATALOG` saying why
  (agent tooling, the paper loop, covered by another entry). Empty states link to the task
  that fills them (`#/tasks?task=<id>`), not to a shell command.
- `src/ibkr_trader/backtest/` — engine (costs are first-class, no look-ahead) + metrics.
  DB only, no network.
- `src/ibkr_trader/execution/` — `Broker` ABC → `IbkrBroker` (ib_async), `risk.py` pre-trade
  checks, `ledger.py`/`reconcile.py` (the `orders`/`executions` trail and its sync).
  `src/ibkr_trader/paper.py` is the monthly paper loop over them — **US listings only**:
  IBKR Canada bars API orders on Canadian-marketplace products, so `RiskChecker` refuses
  non-USD orders. Runbook: [docs/operations/paper-trading.md](docs/operations/paper-trading.md).
- `src/ibkr_trader/db/` — `trading_models.py` (orders, executions, predictions, backtests,
  strategy state — **never** leave this repo) declared against the *package's* `Base`, so one
  `Base.metadata` still covers the whole database. `models.py` re-exports both halves; import
  it, never `data_lake.db.models` directly, or Alembic autogenerate stops seeing the trading
  tables and proposes dropping them. Migrations stay here (`migrations/`).
- Postgres is the single source of truth; models/backtests never call external APIs.

## The vendored devkit harness

Shared agent tooling comes from [devkit](https://github.com/alexandrec90/devkit) and is
**vendored, not submoduled** — cloning this repo alone gets everything. `DEVKIT_VERSION`
records the upstream commit; `DEVKIT_FILES.json` is the path→hash receipt of what the last
pull managed.

- **Never hand-edit a vendored file.** Everything in `sync-devkit.py`'s `MANIFEST`
  (`scripts/hooks/*`, `scripts/ship.py`, `scripts/task_branch.py`, `scripts/sync-*.py`,
  `.claude/hooks/`, `.claude/rules/engineering.md`, `.claude/rules/authoring.md`,
  `.claude/skills/ship/`) is byte-compared against the pinned devkit rev by the
  `devkit-drift` pre-commit hook and the `pr-gate` workflow. A local fix there is reverted
  by the next pull and reads as CI drift in the meantime — change it in devkit and pull.
- **`.devkit.toml` is the seam** and is deliberately *not* in the MANIFEST: it is where this
  repo's shape (paths, env prefix, which tiers are on) is declared, and editing it is correct.
  Only the tables `scripts/hooks/harness_config.py` consumes are legal — an unknown one is
  silently ignored by the loader, so the `devkit-manifest` hook is what makes it visible.
- **Upgrading** is one operation, never folded into another change:
  `python scripts/sync-devkit.py --pull --src ../devkit` moves the files, the
  `DEVKIT_VERSION` stamp, the `rev:` in `.pre-commit-config.yaml`, and the `ref:` in
  `.github/workflows/pr-gate.yml` together. It refuses a dirty or untagged source, because
  the pins can only name a tag. Adopting a release in an existing project takes **two**
  `--pull` runs — the first installs the new `sync-devkit.py`, the second applies the
  manifest it brought.
- **The vendored tests do not run under `uv run pytest`** (pyproject's `testpaths` is
  `["tests"]`). They are their own PR-gate job: `python -m pytest scripts/hooks/tests/`.
  Run that after any change to `.devkit.toml`, `.claude/rules/`, `.claude/skills/`, or to
  `scripts/lint-all.py` / `scripts/run-tests.py` — `test_repo_contract.py` asserts the Stop
  hook's dispatch targets and remediation flags actually exist here.
- General engineering and instruction-authoring policy is vendored, not restated:
  [.claude/rules/engineering.md](.claude/rules/engineering.md) and
  [.claude/rules/authoring.md](.claude/rules/authoring.md) are the authority.

## Conventions

- **IBKR-specific testing policy:** safety-gate coverage, layer-specific test strategy, and what
  to run locally live in [.claude/rules/testing.md](.claude/rules/testing.md).
  It is this repo's own rule and layers *on top of* the vendored engineering policy above.
- SQLAlchemy 2.0 typed style (`Mapped[...]`), UTC timestamps everywhere.
- Skeleton stubs raise `NotImplementedError` with a `TODO(skeleton)` comment describing the
  intended implementation — replace stub-by-stub, keep the comments' intent.
- Use `ib_async` (maintained fork), never `ib_insync`/raw `ibapi` directly.
- The DuckDB archive lens is research-only; `signals/`, `backtest/`, and `execution/` never
  import it (enforced in `tests/test_db_models_split.py`). Restore archived data to Postgres
  before it feeds the real pipeline.
- New heavy dataframe work may use Polars; never rewrite working pandas code merely to adopt it.
- Line length 100 (ruff). Python ≥ 3.11.
