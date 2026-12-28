# CLAUDE.md — financial-data-pipeline

Free/public-source financial data pipelines → partitioned Parquet → DuckDB query layer →
analytics/factor signals → event backtesting. Owner: Zander (GitHub `Zanderl1987`, public,
default branch `master`).

**A few pipelines run in GitHub Actions, not on this PC** (`cloud_jobs.py`, since 2026-12-10).
Their files arrive through the `cloud_landing` pipeline from the HF dataset
`ZanderL1337/fdp-cloud-landing`. Don't add them back to the PC's job lists, and never run
`scripts/cloud_collect.py` in this checkout. See docs/AUTOMATION.md "cloud-collect".

**148 PASS / 80 NO DATA CATALOG tables, 466 tests passing** as of 2026-07-26. Verify with the
commands below rather than trusting this line if it looks stale.


## Session notes and task list live in a separate repo

Session notes and the task list for this project are NOT in this repo. They live in the
private `work-notes` repo, cloned as a sibling, at `work-notes/financial-data-pipeline/`:

    C:\Users\zande\PycharmProjects\work-notes\financial-data-pipeline\

When Zander asks to update session notes or the task list, edit the files there, not here.
This repo keeps only durable documentation (this file, `docs/`), so it can be public
without a visitor scrolling through a working log. See `work-notes/CLAUDE.md` for the
convention.

## Environment

- Python: `C:\ProgramData\anaconda3\python.exe` — ALWAYS use this full path. Bare `python`
  on this machine is a broken MS Store stub.
- Run everything from the repo root (`C:\Users\zande\PycharmProjects\financial-data-pipeline`).
- Secrets in `.env` at repo root (gitignored). Never commit it, never print key values.
  `anthropic` installed (user site) 2026-07-06 — only `fed_sentiment_pipeline.py` still
  needs ANTHROPIC_API_KEY (news sentiment is local VADER, no key).
- (The old warning about `C:\Users\zande` being an accidental git repo is resolved —
  the vestigial empty `.git` was removed 2026-07-11.)
- **This repo gets worked on from multiple sessions/devices.** `git status` only shows
  "behind" once you've fetched — run `git fetch origin` at the start of any session before
  trusting ahead/behind counts, or you can push into a rejection (or worse, stay unaware
  origin has moved). Happened 2026-07-30: a session pushed 2 commits (ETF holdings
  pipeline) while this clone was mid-session; the next session's `git status` looked like
  a clean "ahead 1" until `git push` was rejected. Merged fine (no file overlap) once
  caught — see work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-30.md.

## Commands

```
C:\ProgramData\anaconda3\python.exe -m pytest tests/ -v      # test suite
C:\ProgramData\anaconda3\python.exe run_all.py --dry-run     # show pipeline plan
C:\ProgramData\anaconda3\python.exe run_all.py               # run all (3 dependency stages)
C:\ProgramData\anaconda3\python.exe validate.py              # data health check
C:\ProgramData\anaconda3\python.exe curated.py               # rebuild deduped snapshots
C:\ProgramData\anaconda3\python.exe evaluate.py --adapter sentiment   # unified eval framework (see docs/EVALUATION.md)
C:\ProgramData\anaconda3\python.exe generate_eval_report.py --latest <name>   # HTML report from eval artifacts
```

## Architecture

```
*_pipeline.py (root, one per source)
  └─ storage_utils.write_partitioned() → storage/raw/<category>/year=YYYY/month=MM/*.parquet
       └─ curated.py dedup → storage/curated/<table>/<table>.parquet
            └─ query.py  (DuckDB CATALOG; q.load()/q.sql(); PREFERS curated)
                 └─ analytics/  (features.py PIT panel, signals.py z-scored factors, technical.py TA + tv_rating)
                      └─ backtest.py (quantile portfolios) / event_backtest.py (event studies)
                           └─ evaluation/ + evaluate.py (unified eval framework: 3-tier significance battery, append-only registry — docs/EVALUATION.md)
                           └─ signal_monitor.py (maintained signal-health table, DEGRADED flags)
```

`run_all.py` auto-rebuilds curated after each run. **If you run a pipeline directly, run
`curated.py` afterward** or analytics reads stale data.

**Compaction is memory-capped and writes atomically (2026-12-15).** An uncapped DuckDB
dedup of `prices` committed 52 GB on this 31 GB PC and froze it. `curated._duckdb_connect`
caps memory (8GB), dedups `schwab_options` one day at a time (0.9 GB peak at 26M rows), caps spill (25GB) and writes `<table>.parquet.partial`
then renames, so a kill or shutdown mid-write leaves the old snapshot. The process runs
2-5 GB above the cap; measure peak memory before raising one. **Raw `cfpb/complaints` keeps
one snapshot** (2026-12-16): it held ~106 full copies (57 GB) and their dedup failed nightly
from 2026-09-08. After a complete download, `prune_old_snapshots()` saves complaints CFPB has
dropped (`cfpb_complaints_removed_*.parquet`) and narratives (frozen table
`cfpb_complaint_narratives`; CFPB stopped publishing them 2026-08-14), then deletes the older
snapshots. Raw is local only (HF gets curated), so pruned history is gone: never delete
`removed_*` or `cfpb/narratives/`. Mostly-duplicate tables use a two-pass dedup
(`_TWO_PASS_TABLES`); low-duplicate tables run out of memory that way. The pandas path
(tables not in `_LARGE_TABLES`) has no cap: a table re-downloaded whole every run grows
daily and belongs in `_LARGE_TABLES` (policy_rates passed 16 GB through pandas at 48.6M raw
rows). A failing table no longer ends `compact_all`; it prints ERROR and the rest continue.

## Logging (`logging_utils.py`, added 2026-07-26)

`get_logger(name)` returns a logger writing to console AND a rotating file at
`storage/logs/<name>.log` (5MB x 5 backups, gitignored) — idempotent, safe to call at
module import time. `run_all.py` uses it: every pipeline subprocess's stdout+stderr is
captured, printed (buffered per-pipeline rather than streamed live — a deliberate
tradeoff to guarantee a persisted log even for silent/hung runs), and on FAIL/timeout
written to `storage/logs/failures/<name>_<timestamp>.log`, with that path appended to
the `RunResult.note` so the console summary tells you exactly where to look instead of
just "exit 1". Individual pipeline `*.py` files have NOT been retrofitted to use this
(still use `print()`/their own `logging.basicConfig()`) — this covers the orchestrator
level first; adopt it in a pipeline directly if you want persisted logs from a manual
(non-`run_all.py`) run. Tests: `tests/test_logging.py`.

**run_all timeouts count awake time only.** `subprocess.run(timeout=)` is a timed wait, and on
Windows 8+ those leave out sleep and Modern Standby: on 2026-12-18 yahoo_options showed 169 min
(wall) but was killed after ~58 awake min, with 112 min in standby. The summary's durations
are wall time. yahoo_options has an in-pipeline `--time-budget` on the same clock
(`awake_seconds()`, QueryUnbiasedInterruptTime) that saves partial work before the timeout,
and `scripts/yahoo_options_watch.py` raises `YAHOO_OPTIONS_WATCH.txt` when it gets close (see
docs/AUTOMATION.md). A timeout kill loses whatever a pipeline had not yet written.

**Scheduled-job failures:** check `SCHEDULED_TASK_FAIL.txt` at the repo root first. The
hourly `ClaudeAuto-TaskWatchdog` writes it from each task's last result code, so it also
catches runs that were killed before their own `*_FAIL.txt` could be written. See
docs/AUTOMATION.md.

## Iceberg tables (`constituents/`, `shipping/`) — local, regenerable state

`storage/iceberg/` holds a few tables (fund_holdings, etf_holdings, securities,
index_members, identifier_map, shipping_gscpi, shipping_freight_ppi) via a local
PyIceberg SQL catalog (`storage/iceberg/constituents_catalog.db`, SQLite). As of
2026-07-31, the metadata (`**/metadata/*.json`, `*.avro`) AND the catalog DB itself
are gitignored, same as the parquet data — **the whole Iceberg warehouse is local,
regenerable state, not git-synced**, matching `storage/raw/`.

**Why**: a table's `location` is baked into its metadata at creation time as an
absolute path. This machine has two clones of this repo (`PycharmProjects\
financial-data-pipeline`, canonical, and a stale `C:\Users\zande\financial-data-
pipeline`, see docs/PROJECT_NOTES.md). `etf_holdings` was first created/populated from
the other clone, then its small metadata files got git-committed and merged into
this one — but the actual parquet data (gitignored, same as any raw table) never
followed. The result: this clone's catalog *looked* fully populated (readable
snapshot history, no errors) but every query against it silently returned zero
rows, because the metadata pointed at a directory that only exists on the other
machine/clone. Discovered + fixed 2026-07-31 (migrated the real 7,723-row dataset
into this clone, recreated the table here, then gitignored metadata everywhere so
this failure mode can't recur). If you ever see an Iceberg table with real-looking
snapshot history but `query.py`/`validate.py` reads zero rows, check
`table.location()` via pyiceberg against the clone you're actually in before
assuming the data is gone — see `work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-30.md` session 2 for the
full diagnostic trail.

**Practical implications:**
- A fresh clone (or the other machine's clone) starts with NO Iceberg data.
  Table-creation scripts (`create_securities_table.py`, `create_shipping_tables.py`)
  plus a real pipeline run are required to repopulate locally.
- When writing to one of these tables per-partition in a loop (e.g. per
  `fund_ticker`), batch all `overwrite()`/`append()` calls into a single
  `with table.transaction() as txn:` block. One `table.overwrite()` per item
  in a loop creates one new `metadata.json` snapshot version PER ITEM per run —
  `fund_holdings` hit 467 metadata files this way after only a handful of runs
  before being fixed. See `fund_holdings_pipeline.py`/`etf_holdings_pipeline.py`'s
  `write_to_iceberg()` and `iceberg_utils.expire_old_snapshots()` (called after
  every write, retains `iceberg_utils.RETAIN_DAYS` = 1 day of snapshot history — trims
  the logical snapshot log, though pyiceberg 0.11.1's Python client has no on-disk
  orphan-file GC yet, so it doesn't reclaim old data/manifest files already written).
  **Keep retention short.** pyiceberg deep-copies the whole metadata, every snapshot
  included, dozens of times per staged overwrite, so writes slow in step with the
  snapshot count. fund_holdings gains ~400 snapshots a night; at 30-day retention it
  reached 7,537 and one fund took 26 s to stage, so nport_series_holdings and
  schwab_holdings timed out nightly from 2026-11-21 (fixed 2026-12-09: 1.4 s at 378).
  Pass no `retain_days` from a pipeline (guard: `tests/test_iceberg_utils.py`).
- **Retired data files ARE the history.** query.py/curated glob every parquet under
  `data/`, not the live snapshot. fund_holdings overwrites a fund's whole partition each
  run, so its live snapshot holds ~2% of the rows (567k of 23.4M, 2026-11-14); reading
  "live files only" would drop the rest. The catch: an overwrite whose filter matches
  only PART of a file makes Iceberg copy the rest into a new file with the same
  `fetched_at`, and the glob reads both copies. Write one file per unit you will later
  overwrite (uso_10q: one overwrite per quarter), and curated `_keep_latest_batch`
  keeps each fetch from a single file as a backstop.
- The Bash tool's working directory persists across tool calls in a session. A
  stray `cd` into the other clone (e.g. to check its git log) will silently
  redirect every subsequent *relative*-path command to the wrong repo. Use
  absolute paths for any command touching Iceberg state if there's been a `cd`
  earlier in the session, or re-run `pwd` before trusting a "this repo" result.

## Iceberg pilot tables (`pilot/`) — DuckDB-readable mirrors (2026-08-04)

`prices`, `macro`, `fundamentals_annual`, `fundamentals_quarterly` are mirrored
into `storage/iceberg/pilot/` (catalog `storage/iceberg/pilot_catalog.db`) so
`query.py` reads them via **real `iceberg_scan`** — the only tables that do.
`query.py` prefers `iceberg_scan(<latest metadata.json>)` for these 4, falls
back to curated parquet when the mirror is absent.

**The Windows URI gotcha that blocks every other Iceberg table here:** pyiceberg's
default `PyArrowFileIO` writes two-slash `file://C:/...` URIs into table
`location` + manifest paths, which DuckDB's `iceberg_scan` cannot open on
Windows ("Cannot open file"). The FIX is to load the catalog with
`py-io-impl=pyiceberg.io.fsspec.FsspecFileIO` AND a **three-slash** warehouse
(`file:///C:/...`); then pyiceberg writes URIs BOTH tools read. Existing
`constituents.*`/`shipping.*` tables predate this and still scan-fail in DuckDB
(they're read via parquet globs in query.py instead). Don't create new Iceberg
tables with the 2-slash pattern.

Tooling: `iceberg_pilot.py` (catalog loader + `latest_metadata()` +
`replace_from_parquet()` full-replace sync) and `migrate_pilot.py` — run the
latter after `curated.py` to refresh the mirrors (manual by design):
`C:\ProgramData\anaconda3\python.exe migrate_pilot.py` (or `--only prices,...`).
All 10 tables take ~6 min, nearly all of it `prices`.

**A stale mirror is skipped, not served** (since 2026-09-29). `query._mirror_is_current()`
uses the mirror only if its metadata file is at least as new as the curated parquet;
otherwise the view reads curated. Before that, the mirror always won, and on 2026-09-29
all ten pilot tables were found weeks stale through `query.py` (prices at 2026-08-28,
macro/fundamentals frozen since early August) while curated was current. So any
analytics or backtest run between early August and 2026-09-29 read the old data.
Test: `test_stale_iceberg_mirror_loses_to_newer_curated`.

## Licensed data — CRSP / Compustat / IBES via WRDS (added 2026-10-03)

**This repo's charter is free/public sources only. WRDS data is the one licensed
exception, and it is fenced off deliberately.**

`wrds_client.py` pulls CRSP and Compustat tables into **`storage/licensed/`**,
never `storage/curated/`. Three independent reasons that separation is load-bearing:

1. **Licence.** CRSP, Compustat and IBES all prohibit redistribution.
2. **The publisher.** `upload_huggingface.py` globs `storage/curated/**/*.parquet`
   and publishes all of it to a **PUBLIC** HF dataset under a single `CC BY 4.0`
   README that asserts "data sourced from public APIs and government databases".
   A licensed table in that tree is both a licence breach and a false licence
   statement. `--private` does **not** fix it: a private dataset repo is still
   redistribution to a third-party host, and this repo has already shipped a real
   upload publicly by accident (the `create_repo(exist_ok=True)` / `--private`
   no-op). `upload_huggingface.LICENSED_PREFIXES` + `restricted_reason()` is the
   backstop and it **aborts before `login()`**; tests: `tests/test_hf_license_guard.py`.
3. **`curated.py` + `query.py` CATALOG.** Licensed tables are deliberately NOT wired
   into either. They are not public-pipeline tables and must not become
   `EXPECTED_TABLES` entries. The strategy catalog reads them through a *second*
   root, not this one.

`storage/licensed/` is gitignored twice over — `storage/**/*.parquet` already covers
the data, plus an explicit entry so the intent is not incidental.

**Why this exists:** the strategy catalog's binding constraint is data, not ideas.
336 of 341 records are ineligible, and the largest block is survivorship —
`yfinance_universe_prices` holds only firms that survived to the present. A sibling
session measured an 83-point coverage gap on 2000-03-01 and established that a
delisting-inclusive panel is **not buildable from free sources**. CRSP supplies
`dlret` and a never-recycled `permno`, which is the whole fix.

**Point-in-time is not optional here.** `comp.fundamentals_quarterly` is a
RESTATED panel. Use `compustat_pit.pit_snapshot()`. Never filter on `latest == 1` —
that flag selects the *final* restatement and hands it to every historical
cross-section, which is a look-ahead. `compustat_pit.latest_flag_snapshot()`
reproduces that mistake so the guard can be tested against a real leak.

```
pip install wrds                          # not preinstalled
# .env (gitignored):  WRDS_USER=...  WRDS_PASS=...
python wrds_client.py manifest            # target list, no credentials needed
python wrds_client.py probe               # entitlement + row cap. RUN THIS FIRST
python wrds_client.py pull --all          # resumable, chunked, per-chunk cached
```

Credentials come from `.env` only — never argv, which lands in shell history and in
`ps` output. Entitlement is **per-product**: expect CRSP+Compustat and possibly not
IBES, so `probe()` before building a pipeline, per `data-source-vetting` §2.

## Adding a new pipeline — wiring checklist

1. Standalone `<name>_pipeline.py` at repo root. Free/public sources only.
2. Docstring header (Outputs + Usage), argparse CLI with `--backfill`, rate-limiter +
   retry/backoff on 429.
3. Lowercase snake_case columns + `fetched_at` ISO timestamp; write via
   `storage_utils.write_partitioned()` (snappy).
4. Wire ALL of: `query.py` CATALOG (use filename-prefix globs, e.g.
   `dir/**/name_*.parquet`, to avoid glob collisions — guard test exists),
   `validate.py` SCHEMAS, `run_all.py` PipelineSpec (stage, requires_env, timeout),
   `curated.py` KEYS (natural dedup key; for a whole-snapshot table with no per-row
   key, e.g. fund_holdings, `_BATCH_KEYS` keeps each newest fetch whole instead),
   `tests/test_catalog.py` EXPECTED_TABLES,
   `tests/test_pipelines.py` PIPELINE_MODULES. Create the storage dir.
5. Verify live with an incremental sample run, then `validate.py`, then full test suite.

## Hard-won gotchas (violating these has caused real data corruption)

- **A scraper that silently falls back is worse than one that crashes.** The DJIA-30
  constituent list lived in seven copy-pasted `get_dji_symbols()` functions
  (`alpha_vantage_fundamentals`, `finnhub`, `fundamentals`, `options_chain`,
  `price_history`, `sec_edgar`, plus an inline list in `synthetic_options`). All seven
  scraped `pd.read_html(".../wiki/Dow_Jones_Industrial_Average")` and looked for a
  Symbol/Ticker column -- but that table had **moved** to
  `List of Dow Jones Industrial Average companies`. So the loop never matched, every
  copy raised internally, and every pipeline silently used its hardcoded fallback on
  every run. The `print("Scraped N symbols")` branch was dead code, and a stale answer
  is indistinguishable from a fresh one to the caller. That fallback had also gone
  stale in both directions: it still carried **VZ** (Alphabet replaced Verizon
  2026-06-29) and omitted **GOOGL** -- both invisible to a count check, since the list
  was still exactly 30 names. Fixed 2026-10-05 by consolidating into `dji_symbols.py`
  (MediaWiki action API + wikitext `{{NYSE link|X}}` regex; `read_html` does not
  resolve those templates, the same trap `sp500_membership_pipeline.py` hit).
  **Rules that came out of it:** fetch index membership from ONE shared module, never
  a per-pipeline copy; assert the expected count so a wrong-table parse raises instead
  of returning a bogus universe; and make the fallback path announce itself. Guard
  tests live in `tests/test_pipelines.py::TestDJISymbols`, including
  `test_no_module_defines_its_own_get_dji_symbols`.
- **DOW (Dow Inc.) is NOT a DJIA constituent** and must stay out of any DJIA universe.
  Sherwin-Williams replaced it 2024-11-08 (alongside Nvidia for Intel). It IS an S&P 500
  and Russell 3000 member, and it has full coverage in `prices`/`tiingo_prices`/
  `yfinance_universe_prices`/`fundamentals_*`/`securities` (CIK 1751788) -- those are
  driven by `symbol_universe.csv`, not index membership. Don't "fix" it back in.
  `securities.is_dji30` is `<NA>` for DOW, which agrees.
- **Finviz silently doubled the first letter of every ticker since 2026-08-02** (found
  2026-10-05 while checking whether DOW was tracked). It was NOT missing -- it was stored
  as `DDOW`. Finviz changed its Ticker cell to nest a logo `<img>` plus a one-letter
  exchange hint inside a `company-ticker` element, with the real ticker in a sibling
  `tab-link` anchor; `pd.read_html` concatenates all descendant text in a cell, so
  "A" + "AAPL" = "AAAPL". **Every** row of `finviz_screener`/`financials`/`movers`/
  `insider` written since 2026-08-02 was affected (~88k rows, all 49 daily snapshots).
  The strings are valid, so nothing crashed and no count check would notice -- they just
  failed to join on `ticker` against prices/fundamentals/securities. Join rate was 7.2%
  (screener) / 1.5% (movers) / 2.4% (insider); after the repair, 98.4% / 95.9% / 98.2%.
  Fixed by `_strip_ticker_logo_anchors()` stripping the logo element before `read_html`
  -- note the screener/movers pages use `<a class="company-ticker">` while the insider
  page uses `<span>`, so the strip regex must match both. Historical rows were repaired
  in place by `scripts\repair_finviz_tickers.py`, which only rewrites X -> X[1:] when X is
  not itself a known symbol AND X[1:] is, so a wrong guess can't be written; the ~50
  tickers absent from every in-repo symbol reference are reported and left alone.
  **Rules:** after any Finviz markup change, check parsed tickers against
  `symbol_universe.csv` (`_assert_tickers_plausible`) rather than trusting row counts;
  and a table that looks like it "lost" a company may just have a mangled key --
  check for a doubled prefix before concluding a coverage gap.
- **Finviz tables are rolling-snapshot pages, so their history is NOT re-fetchable.**
  `insider-trading.ashx` shows the most recent Form 4s and `screener.ashx?t=111` shows
  today's movers; there is no way to ask Finviz for "2026-08-05's insider filings".
  Deleting and re-running loses that day permanently -- repair in place instead. Related:
  `finviz_insider` raw is **75.9% duplicate rows** (97,733 raw vs 11,925 real filings)
  because each daily fetch re-reads the same filings, so its curated snapshot is doing
  real work and must not be deleted to "force a clean read" -- `curated.py` KEYS gained
  an explicit `finviz_insider` entry (restored 2026-10-05; the key reproduces the
  historical 11,925-row snapshot exactly, so it is verified rather than guessed).
- **Adjusted prices can't simply be appended.** A new dividend or split changes `adj_close`
  for every earlier date (AAPL 2026-09-11: 332.27 when stored, 332.02 after the 11-12
  dividend), so rows fetched before and after an ex-date disagree and the seam reads as a
  return. `yfinance_universe_backfill.py --incremental` compares the window it fetches with
  the stored rows and re-fetches the full history of any symbol that no longer matches
  (`full_refetch_reason()`); curated keeps the newest fetch per (symbol, date). A re-fetch
  that starts later than the stored history is not written: for delisted or reused tickers
  Yahoo's "full history" is a stub (AES 1 row; BBBY from 2026-07-17, another company).
- **Never name a DataFrame column `year` or `month`.** Hive partitioning exposes these as
  virtual columns and silently overwrites your data with the *fetch* date. Use `obs_year`
  or bake a `date` column. (Corrupted fhfa_hpi and fao_* before being caught.)
- **ASCII-only CLI output.** Windows cp1252 terminal crashes on ═ ▶ ✓ etc. Use `= >> + ! X`.
- **Raw store ≠ deduped.** Incremental pipelines re-fetch overlapping windows; raw globs
  were once 42% duplicate rows. Always analyze via `query.py` (curated), never raw globs.
- **Schwab**: `schwabdev` 3.0.4 uses `tokens_db=` (SQLite `tokens.db`), not `tokens_file=`.
  OAuth re-auth: use `scripts\schwab_reauth.py` — it binds an HTTPS listener on the
  callback URL (127.0.0.1:8182), captures the browser redirect in-process well inside the
  ~30s code window, so Zander just logs in (no paste), then proves the stored refresh
  token actually advanced and spends one live quote call confirming it works. Persistent
   cert under `%LOCALAPPDATA%\schwab_reauth\` is already trusted in CurrentUser\Root, so no
   TLS warning; if the script reports it regenerated the cert (they expire), re-run the
   `certutil -addstore` line it prints or the warning comes back mid-window. CAVEAT
   (cost two failed attempts on 2026-08-20): default browser is FIREFOX, which ignores
   CurrentUser\Root entirely — its "Potential Security Risk Ahead" page must be clicked
   through (Advanced -> Accept the Risk) or the redirect never reaches the listener and
   the pasted code dies in the ~30s window. Also: kill any waiting reauth process before
   a `--callback-url` exchange — schwabdev holds tokens.db locked while awaiting the
   redirect, and a second process just hits `database is locked`. Since the bash
  tool kills child trees on timeout, launch via Task Scheduler (`schtasks /create` +
  `/run`, wrapper .bat captures logs) — see work-notes/financial-data-pipeline/SESSION_NOTES_2026-08-11.md. Fallbacks:
  `--paste` (prompt) and `--callback-url "<url>"` (non-interactive, for agent sessions
  where a stdin prompt hits EOF). Tests: `tests/test_schwab_reauth.py`.
  **Pipelines never log in themselves** (2026-10-17): every `schwabdev.Client(...)` in a
  pipeline must call `schwab_auth.preflight()` first AND pass
  `call_on_auth=schwab_auth.refuse_interactive_auth`, or a lapsed token pops one useless
  login tab per pipeline per run (redirect has no listener, no stdin) and hangs 10 min
  holding tokens.db locked. Guard: `test_every_pipeline_client_refuses_interactive_auth`.
  App has Market Data API only; Trader API (positions/transactions) 401s until enabled at
  developer.schwab.com. Schwab has NO historical options — chains are snapshot-only.
- **`validate.py` printed row counts** (fixed 2026-07-26) now spot-check the
  mtime-latest raw file via `_latest_file()`. If counts ever look wrong right after a
  backfill again, check for a regression here before distrusting `curated.py` counts.
- **event_backtest.load_close()** keeps the LONGEST series across price tables so shallow
  watchlist pulls don't shadow deep history — preserve that invariant.
- Alpha Vantage: 25 req/day/key. BLS: daily quota. SEC EDGAR: ≤10 req/s + EDGAR_USER_AGENT.
- **Open-Meteo archive API's 429 is IP-level and stateful across process restarts** — confirmed
  2026-08-03 during the `open_meteo_pipeline.py --backfill` rewrite: after a request-volume spike
  (a duplicate process racing the original, then a too-fast retry pace), a freshly-restarted
  process hit 429 on its very first request even with a conservative pause and zero prior
  requests of its own. Restarting the client does NOT reset the window. If you see 429s
  immediately on a cold start, stop and wait for real idle time (duration unknown, budget 15-20min+)
  rather than tuning the pause further or restarting again — you're adding requests to an
  already-tripped window, not helping. `_date_chunks()` backfill mode has resume-skip logic
  (checks if a chunk's output file exists before re-fetching) specifically so a paused/interrupted
  backfill doesn't lose completed work — just re-run the same command later.

- **`upload_huggingface.py` ignores `HF_DATASET_REPO`.** It builds
  `repo_id = f"ZanderL1337/{repo_name}"` from `--repo-name` (default
  `financial-data-pipeline`). `.env`'s `HF_DATASET_REPO` points at
  `ZanderL1337/financial-fundamentals` — a *different, older* dataset that
  `fundamentals_pipeline.py` reads from. Don't assume the env var is the publish target.
- **`--private` is load-bearing in BOTH directions.** Since the 2026-08-10 fix the script
  enforces the requested visibility via `update_repo_settings` *before* uploading. That
  closed the "silently stayed public" hole but opened its mirror: running with no flag
  against a currently-private repo will **make it public**. Confirm the repo's actual
  current visibility before running, not just the flag you meant to pass. (As of
  2026-08-28 every pipeline dataset is public; only `trading-strategies-data` is private.)
  The per-table regression guard is what makes a publish safe when another machine may
  have written the dataset more recently — never `--force` past it.
- **`prices` contains impossible values** (found 2026-08-28): 536 symbols with
  `close <= 0` (32,436 rows), 501 with `inf` daily returns, 5,076 with >500% single-day
  moves, 867k rows under $0.001, plus reverse-split artifacts (BINI 7.48e19). Almost all
  OTC/shell tickers — AAPL's max daily move is 15.33%, so the liquid universe is fine.
  Consequence: **`event_study()`'s `baseline_pct`/`edge_pct` are meaningless over a wide
  universe**, because `event_backtest.py:274` builds the baseline from the
  cross-sectional mean daily return across every symbol in the close matrix and one
  broken series explodes it (observed: 3.36e+22). `mean_pct`/`t_stat`/date-level stats
  are unaffected — they read only `res.car`/`res.events`. `validate.py` has no `close > 0`
  rule yet.
- **`event_backtest` does not scale to wide universes.** `load_close()` probes every
  price table per symbol and keeps the longest series — fine for a handful of symbols,
  but a 2,935-symbol study issues ~22,000 DuckDB queries against a 47M-row table (90+
  min, CPU-busy, looks hung but isn't). Mitigate by pinning `price_table=` and running a
  single study with a side/group column instead of one call per group; see
  `experiments/congressional_disclosure_event_study.py`. Real fix would be a batched
  `load_close_matrix()`.

## Known-broken / dead ends (don't re-attempt without a new angle)

- **California Form 700 (FPPC form700search) -- closed to automation 2026-10-28.** Search
  now needs a browser-solved proof-of-work ticket (`/Home/SearchTicket`), export carries a
  honeypot, and robots.txt is `Disallow: /` (it was open when vetted 2026-09-01). NO-GO:
  do not solve the puzzle or fake a browser. `california_disclosures` unwired 2026-12-14;
  its six tables are frozen history. It showed PASS for 48 days because a failed search
  returned `[]` ("no filings"); it now returns None and exits 1. Same lesson as VanEck /
  Global X below: **"nothing found" and "could not look" must be different results.**

- **ETF holdings sources (vetted 2026-11-13).** `securitiesdb.com` is dead: every URL,
  homepage included, 301-redirects to itself via Cloudflare; `etf_holdings_pipeline.py`
  failed nightly from 2026-10-02 and is unwired (table kept as frozen history). Its 58
  funds now come from issuers into `fund_holdings`. Verdicts:
  - **ARK -- NO-GO direct.** `assets.ark-funds.com/robots.txt` is `User-agent: * /
    Disallow: /`; www 403s. ARK comes from SEC N-PORT instead (`nport_series_holdings`).
  - **WisdomTree -- NO-GO direct.** robots.txt disallows `/api`. DGRW via N-PORT.
  - **Vanguard -- no keyless file** (site API 404s). Equity ETFs via N-PORT, matched on
    series_id: `Fund(ticker)` resolves an ETF to its Admiral share class.
  - **Global X -- www is behind a Vercel bot checkpoint (429); don't fetch it.** The S3
    CDN still serves `{ticker_LOWERCASE}_full-holdings_YYYYMMDD.csv` without it. The
    uppercase filename the pipeline used 404'd, so it had never written a row.
  - **Amplify (DIVO) -- Firestore feed 403s** since ~2026-09; `amplify_holdings` is
    unwired. DIVO comes from `nport_series_holdings` (series S000055107).
  - **Name guards that match the wrong fund.** fund_holdings_pipeline's `Fund(ticker)`
    resolved BND/BNDX/VTEB/DIVO to sibling funds (Total Bond Market *II*, Total Intl
    Bond *II*, Intermediate-Term Tax-Exempt, Amplify BlackSwan), and their
    `NPORT_ETF_NAME_GUARD` entries had been edited to match those wrong names, so the
    guard passed for months. All four moved to `nport_series_holdings`; 1.16M
    wrong-fund rows removed 2026-11-13. A guard names what the ticker IS; when it
    fails, fix the resolution, never the guard.
  - **USO -- from SEC 10-Q/10-K** (`uso_10q_holdings`, source `edgar_10q:USO`, wired
    2026-11-13, backfilled to 2024-12-31). USO is a commodity pool, so no N-PORT; the
    Schedule of Investments HTML is parsed. `uscf_holdings_pipeline.py` (USCF
    Marketing API) was never wired and stays unwired: it scrapes a Bearer token from
    the site's `api_key.php`, flagged as unauthorized access in review. Its weights
    sum past 100% by design: futures/swaps are exposure, T-bills/MMFs the collateral.
  - **J.P. Morgan -- GO**: `am.jpmorgan.com/FundsMarketingHandler/excel?type=
    dailyETFHoldings&cusip=...` (robots.txt only fences `/asset-management/`).
  - **SSGA SPLG was renamed SPYM** (late Oct 2025); the SPLG file still downloads,
    frozen at 2025-10-29. A holdings file that "works" can be a year old: check its
    as-of date, not the HTTP status.
  - **N-PORT holdings are quarterly with a ~60-day lag.** Use `reporting_period_end`
    for anything point-in-time. Since 2026-12-19 `snapshot_date` equals it for every
    `edgar_nport:*` row, and a fund whose filing is already the live one is not
    rewritten (`iceberg_utils.prepare_nport_rows`). Before that, four pipelines wrote
    the same quarter nightly under the fetch day: 12.6M of fund_holdings' 34.7M curated
    rows were 221 fund-quarters stored 5,820 times. curated dates those old copies by
    period (`_SNAPSHOT_DATE_FROM_PERIOD`), so the newest fetch of each quarter wins.
  - **Mutual funds: EdgarTools `Fund(...).get_latest_report()` returns the newest NPORT-P
    of the whole TRUST**, whichever fund filed it (a trust files one per fund). 44 of the
    53 funds in `MUTUAL_FUND_UNIVERSE` stored a sibling's portfolio for part of their
    history and 38 still did on 2026-12-18: FXAIX held the Series Total Market Index
    Fund's, four Fidelity index funds a municipal bond fund's, four Schwab funds a 2010
    target-date fund's. Fixed 2026-12-19: series ID from SEC's ticker list, EDGAR's
    company browse by that series ID (lists only that fund's filings), and the parsed
    report's `series_id` must match. Identical holdings across tickers are right only
    for share classes of one series (VWELX/VWENX). The wrong files were moved, not
    deleted, to `storage/quarantine/fund_holdings_wrong_fund_2026-12-19/` (manifest.csv
    says which fund each held) by `scripts/fix_mf_wrong_fund_history.py`, which also
    wrote each fund's own filing for those quarters. Earlier (to 2026-12-18) CWGIX never
    resolved at all: EdgarTools reads a ticker starting with "C" as a class ID.
- **A pipeline that exits 0 after fetching nothing reads as PASS.** VanEck (a header-row
  move plus `str.contains(compiled_re, case=False)`, which raises) and Global X wrote
  nothing for weeks while `run_all` showed them green. Exit non-zero when zero funds land.

- `nasdaq_data_link_pipeline.py` — Incapsula WAF 403s everything; needs a replacement source.
  `market_valuation` is still NO DATA. `treasury_yield_curve` is NOT: since 2026-08-26
  `treasury_curve_pipeline.py` (home.treasury.gov, keyless) writes it to the same glob
  (1990-01-02 onward).
- USDA_NASS keys in .env return 401 (need fresh key); CENSUS_API_KEY not set.
- Baker Hughes rig count (JS SPA), AAR rail traffic (member-gated), Stooq (JS proof-of-work),
  Motley Fool transcripts (ToS prohibits scraping) — all ruled out.
- IEX_CLOUD_API_KEY is dead (service shut down 2025).
- **Finnhub free tier tightened sometime before 2026-08-01** — many endpoints 403 with
  `"You don't have access to this resource."`. Each pipeline kept calling them nightly,
  printed "No data collected" and exited 0, so the steps showed PASS. **Removed
  2026-12-17** (calls, catalog tables, validate/curated entries; none ever held a row):
  `/stock/dividend2` (dividends now from `alpha_vantage_dividends`), `/stock/price-target`,
  `/upgrade-downgrade`, `/esg`, `/congressional-trading`, `/supply-chain`,
  `/social-sentiment`, `/earnings-quality-score`, `/economic-calendar`, `/eps-estimate`,
  `/revenue-estimate`, `/ownership`, `/split`, `/executive`, `/filings-sentiment`,
  `/transcripts/list`, `/news-sentiment` (~450 refused calls a night). Restore from git
  history only with a paid key. **Still served free** (checked 2026-12-17): profile, quote,
  metric, recommendation, company-news, earnings, peers, insider-sentiment, filings,
  lobbying, usa-spending, uspto-patent, visa-application. Lobbying and visa data run
  months behind (newest lobbying year 2025, newest MSFT visa filing 2026-06-23), so
  their incremental window is 365 days (`INCREMENTAL_LOOKBACK`; 90 days caught nothing).
  Their dedup keys were wrong until 2026-12-17 (visa kept 245 of 7,746 cases) and both
  stored a bare `year`, now `obs_year` (the 22 raw files were rewritten). Visa answers
  stop at 500 rows (the latest by beginDate, which is what from/to filter on), so
  `_visa_rows()` halves a window that comes back at the cap (MSFT: 500 -> 2,222). The Finnhub
  pipelines now exit 1 when a feed that always has rows for the Dow 30 comes back empty.
- **Tiingo corporate-actions add-on is not on the free/Power plan** — `/tiingo/
  corporate-actions/<symbol>/distributions` and `/splits` 403 "symbol likely lacks
  corporate actions add-on entitlement" for every symbol (confirmed 2026-08-01). The
  sibling `/distributions-yield` (no add-on gate) still works fine — that's the only
  live sub-table of `tiingo_corporate_actions_*`.
- ~~Congressional trades -- both House and Senate disclosure aggregator endpoints
  403~~ **RESOLVED 2026-08-28.** The community `senate-stock-watcher` /
  `house-stock-watcher` S3 aggregators are permanently dead, but they were only
  ever scraping the official sources, which work keyless:
  `congressional_trades_pipeline.py` now reads the House Clerk archive
  (`{YYYY}FD.ZIP` index -> `ptr-pdfs/{YYYY}/{DocID}.pdf`) and Senate eFD
  (`efdsearch.senate.gov`, CSRF + `prohibition_agreement=1` POST, then
  `/search/report/data/`). **General lesson: when a community data aggregator
  dies, check what it was aggregating before writing the data off.**
- **UKMTO incident reports** (`www.ukmto.org/recent-incidents`) — Next.js SPA whose
  `/_next/data/...` route returns only an empty Sitecore layout shell; real incidents
  load from a deeper internal API. Would need a headless browser — ruled out
  2026-08-23 during piracy-pipeline vetting. Somali incident dating instead comes
  from Wikipedia (backfill) + ICC IMB markers (`piracy_pipeline.py`); EU NAVFOR
  news pages are server-rendered and remain the upgrade path for dated current
  narratives.

## Where deeper knowledge lives

- `docs/EXPERT_BRIEF.md` — the judgment layer: prioritized roadmap with reasoning, strategic
  traps, cross-repo synergy. **Read it before planning any substantial work here.**
- `docs/PROJECT_NOTES.md` — living project-state reference, updated in place (not
  append-only): active automations, verified hard API constraints/quotas, cross-repo
  dependencies. Check this before assuming a constraint is still true.
- `work-notes/financial-data-pipeline/CLAUDE_SESSION_NOTES.md` + `work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-03.md` — running session log with
  per-pipeline API quirks (SimFin v3 codes, EDGAR 13F parsing, Pink Sheet URL rotation…).
- `docs/` — source research notes. `docs/FinancialDataPipeline_Future_Improvements.md` — roadmap.
- `docs/SHORT_INTEREST_SOURCES.md` — short-interest source comparison.

## Open work (as of 2026-07-06)

- `short_pressure` factor ACTIVE (2026-07-06): FINRA's biweekly CDN path 403s everything —
  the dataset moved behind the FINRA Query API, which needs registered client credentials
  from developer.finra.org (the 20-char FINRA_API_KEY in .env does NOT work for OAuth).
  `analytics/features.py` now falls back to the yfinance `short_interest` snapshot table
  (same biweekly filing, watchlist-only coverage) — keep running the pipeline daily so
  filing dates accumulate. Registering FINRA API credentials would restore full-market data.
  **Re-confirmed 2026-08-02**: the keyless `api.finra.org/data/group/otcMarket/name/
  equityShortInterest` endpoint (found 2026-08-01, used successfully for `dark_pool_volume`)
  is OTC-scoped, not NMS — verified live, AAPL/MSFT/TSLA/SPY all return 204. The NMS-scoped
  `equityMarket/equityShortInterest` (what this factor actually needs) is 401 keyless. No
  keyless path exists; registered credentials remain the only fix.
- `sentiment` factor ACTIVE (2026-07-06): `news_sentiment_pipeline.py` rewritten to local
  VADER + finance lexicon (no ANTHROPIC_API_KEY needed; deterministic, free). Backfilled
  1,235 articles. `fed_sentiment_pipeline.py` still requires ANTHROPIC_API_KEY (Claude API).
- Sentiment evaluation IN PROGRESS (2026-07-06 session 2, uncommitted): `sentiment_eval.py`
  (PIT-safe IC/spread harness) + `finnhub_pipeline.py --news-days N` (deep news backfill,
  5-day chunks). 365-day news pull was running when notes were written — see
  work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-06.md session 2 for the remaining steps (score → curated → eval
  baseline → then decide FinBERT vs lexicon tuning).
- Deep backfills pending: FDIC financials (1992+), Fed SOMA (~2002+, slow), Schwab full
  price history (deferred until storage sized).
- Daily accumulators: `tradingview_pipeline.py`, `schwab_movers_pipeline.py` (snapshot-only
  sources — history only exists if run daily; both in run_all.py).
- Earnings event studies blocked: `earnings_calendar` holds ±6 weeks only; needs historical
  earnings + matching price backfills.
- `analytics/options.py` REPAIRED (2026-07-16): `put_call_ratio` now volume-based from
  `options_history`; `iv_summary` sources `schwab_options` → `options_chain` with column
  normalizer. Both return empty gracefully when no data. `iv_summary` will return results
  once Schwab OAuth lands chain data with `implied_volatility`. See
  work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-12.md (design) and work-notes/financial-data-pipeline/SESSION_NOTES_2026-07-16.md (implementation).
