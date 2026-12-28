# Automation — financial-data-pipeline

Set up 2026-07-06 (by Claude, with Zander's approval).

## ClaudeAuto-PipelineQuality (Windows Scheduled Task)

- **What:** runs `scripts\weekly_data_quality.ps1` every Monday 9:30 AM (catches up after
  boot if the machine was off): `validate.py` over all tables, full output archived to
  `storage\quality_reports\validate_YYYY-MM-DD.txt`, one summary line per week appended
  to `storage\quality_reports\summary_log.txt`.
- **Failure signal:** `QUALITY_FAIL.txt` appears at repo root when validate.py reports
  any FAIL. Any future Claude session should check for that file. Auto-clears on the
  next clean run.
- **Also runs `coverage_audit.py --fail-on-gap`** (added 2026-09-10), archived to
  `storage\quality_reports\coverage_audit_YYYY-MM-DD.txt`, one summary line per week
  appended to `storage\quality_reports\coverage_audit_summary_log.txt`. Checks the
  commodity/FX pipelines against closed upstream catalogs FRED and Frankfurter
  publish in full (FRED's IMF PCPS "Global price of X" series, Frankfurter/ECB's
  currency list) — a gap here means a series/currency the source publishes that no
  pipeline tracks. Added after a session found (and fixed) Uranium, Dubai/APSP
  crude, a never-wired-up Silicon USGS entry, and 6 missing IMF agriculture series
  (Hides/Olive Oil/Swine/Salmon/Wool) all in one sitting — this makes that check
  recurring instead of ad-hoc. It also does a second-pass keyword search against a
  curated-table allowlist before calling something a GAP, because a different
  pipeline can cover the same commodity under a totally different series ID (this
  is how 21 of that session's first 27 "gaps" turned out to already be covered by
  `worldbank_pink_sheet.py` under different names — a source-code-only grep can't
  see that). Ambiguous matches are reported as "POSSIBLE DUPLICATE" for a human/
  Claude to judge, not silently dropped or silently flagged.
  **Failure signal:** `COVERAGE_GAP.txt` appears at repo root when a confirmed gap
  is found. Separate from `QUALITY_FAIL.txt` — a coverage gap is "we should add a
  series," not "something is broken." Auto-clears on the next clean run.
- **Also runs `depth_audit.py --fail-on-thin`** (added 2026-10-26), archived to
  `storage\quality_reports\depth_audit_YYYY-MM-DD.txt`, summary line appended to
  `depth_audit_summary_log.txt`. Depth, not presence: for every CATALOG table it
  reports rows, entity count, date span and future-dated rows from the curated
  snapshot, and judges the tables listed in `DEPTH_FLOORS` against what a consumer
  needs (THIN / SHALLOW / STALE). Exists because `options_history` held rows and
  passed validation with 4 symbols from 2023-12 — a consumer found that, not this
  repo. Floors marked `known_gap` (no free source) are reported but don't trip it.
  **Failure signal:** `DEPTH_GAP.txt` at repo root when a declared floor fails.
  Auto-clears on the next clean run.

## ClaudeAuto-DailyAccumulators (Windows Scheduled Task)

- **What:** runs `scripts\daily_accumulators.ps1` every day at 9:00 AM (catches up
  after boot if the machine was off): `run_all.py --only tradingview,short_interest,
  finnhub_events`, output archived to `storage\quality_reports\accumulators_YYYY-MM-DD.txt`,
  one summary line per day appended to `storage\quality_reports\accumulators_summary_log.txt`.
  All three are keyless/unattended-safe: history only exists if pulled daily (`tv_ratings`,
  `short_interest` filing dates, `earnings_calendar`) — missed days are permanent gaps,
  no backfill recovers them (confirmed 2026-07-23: Finnhub's free tier will not return
  earnings_calendar rows older than ~1 year even with `--backfill`, so incremental daily
  accumulation is the only way this table gets deeper). Deliberately NOT included: Schwab
  pipelines (`schwab_movers` etc.) — OAuth is interactive and would hang an unattended run.
- **Failure signal:** `DAILY_ACCUMULATOR_FAIL.txt` appears at repo root when run_all.py
  reports any FAIL. Any future Claude session should check for that file. Auto-clears on
  the next clean run.

## ClaudeAuto-DailyPipelines (Windows Scheduled Task)

> Renamed 2026-08-11 from `ClaudeAuto-DailyStage1` (`scripts\daily_stage1.ps1`) when it was
> widened from stage 1 to all three stages. The old task was unregistered — it had never
> successfully run, and after the rename it pointed at a file that no longer exists.

- **What:** runs `scripts\daily_pipelines.ps1` every day at 3:00 AM (catches up after boot if
  the machine was off): `run_all.py --skip <17 names>`, all three dependency stages, output
  archived to `storage\quality_reports\daily_pipelines_YYYY-MM-DD.txt`, one summary line per
  day appended to `storage\quality_reports\daily_pipelines_summary_log.txt`.
  `ExecutionTimeLimit` is **8h** (was 6h until 2026-09-29).
- **Runtime outgrew the old limit (found 2026-09-29).** The original budget was 2.5-3h for 71
  pipelines. By late September about 104 ran, taking 4.5-6.7h of pipeline time alone, so the
  6h limit killed the wrapper on most nights. `run_all.py` survived and finished (09-29's run
  ended ~09:17 with 99 PASS / 5 FAIL), but the wrapper died before writing its summary line or
  `DAILY_PIPELINES_FAIL.txt`: the summary log has only 2 entries between 09-12 and 09-29. The
  watchdog reports this as `0x41306 terminated`. Heaviest pipelines: `fund_holdings` 45-100
  min, `yahoo_options` ~33, `etf_holdings` 20-30, `stockanalysis` ~24. An overrun also pushes
  stage 2's Schwab calls past 09:00 into `ClaudeAuto-DailyAccumulators`. If runtime creeps
  toward 8h again, trim or split the job rather than raising the limit.
- **Why it exists:** added 2026-08-11. Until then the only scheduled *fetching* was
  `ClaudeAuto-DailyAccumulators` — seven pipelines. Everything else refreshed only when a
  human happened to run `run_all.py`, and a `fetched_at` sweep found 11 of 182 curated tables
  stale in clusters dated to those manual runs (`cot` 56d, `alpha_vantage_forex`/`_technical`
  49d, `bls_*` 27d, `eia_*`/`fred_rates_gdp`/`treasury_exchange_rates` 19d, `prices` 9d).
  None of those pipelines were broken. Nothing ran them.
- **Why all three stages** (widened 2026-08-11, was `--stage 1`): stage 1 alone left 13 specs
  unreachable, and the gap was invisible because the job would have passed every night while
  doing nothing about them. Stage 3 is where it showed — it holds `signal_monitor` and
  `news_sentiment`, which feed the **active** signal-health and sentiment factors, and
  `signal_health` had gone 38 days stale unnoticed. `run_all.py` already orders the stages by
  dependency, so one job running all three beats a second job racing this one on a guessed
  start time: stage 3 reads what stages 1 and 2 just wrote.
- **Why `--skip` and not `--only <list>`:** a hand-maintained `--only` list is the same defect
  one level up — add a pipeline, forget the list, and it is silently never scheduled, which is
  exactly how six sources went dark for six weeks before `891d97d`. Stage selection picks up
  new pipelines automatically; only the skip list is hand-maintained, and it names things that
  are known bad, which changes slowly. `tests/test_catalog.py::TestScheduledJobSkipLists` fails
  the suite if a skip entry stops matching a real pipeline (`--skip` ignores unknown names
  silently, so a typo would otherwise be invisible).
- **Excluded, and why:** metered keys — `alpha_vantage` **and** `alpha_vantage_fundamentals`
  (25/day/key, reserved for `ClaudeAuto-AVEarningsPacing` and the earnings-transcript work;
  this is why stage 3's `alpha_vantage` is excluded even though stage 3 is otherwise cheap,
  locally-derived work), `bls_expansion`/`bls_oes_qcew` (BLS keyless 25/day),
  `eia`/`eia_expansion`/`eia_petng_prices`/`eia_hourly_grid`, `gas_prices`. Known-dead per
  CLAUDE.md — `nasdaq_data_link`, `usda`, `trade`, `congressional_trades` (they fail every run
  and would keep the job permanently red, masking real failures). Already daily —
  `tradingview`, `short_interest`, `finnhub_events`. Failing every night, skipped 2026-09-29:
  `schwab_portfolio` (needs the Schwab Trader API, not enabled). Take it off the list once
  that is enabled. Two more were skipped for a few hours the same day and fixed:
  `lda_lobbying` re-paged the whole year (~2h at 25 filings/page) into a 30-min timeout,
  failing every night since at least 09-01 with no output (stdout was block-buffered); it now
  fetches only filings posted since the newest stored one. `ibkr_borrow_fee` had never stored
  a row: IBKR's `ftp3` host stopped answering on every port (not a local FTP block, as first
  assumed), and `ftp2` works; its parser also didn't handle the file's `#BOF`/`#EOF` lines.
- **Stage 2 needs a live Schwab token.** The refresh token expires every 7 days and renewing it
  requires a human at a browser (`scripts\schwab_reauth.py`), so this job **will** go red for
  the Schwab specs whenever it lapses. That is the intended signal — a silent skip would hide
  the outage. The FAIL flag says so and names the renewal command.
- **Still not covered:** `alpha_vantage_forex` and `alpha_vantage_technical` (owned by the
  excluded `alpha_vantage` spec — they refresh only when someone spends the AV quota on them),
  and the four tables whose owners are skipped as metered: `bls_cps_demographics`, `bls_qcew`,
  `eia_petroleum_futures`, `eia_refiner_margins`. These will show as permanently stale in the
  pipeline-explorer scan **by design**; that is the cost of the quota decision, not a fault.
- **Failure signal:** `DAILY_PIPELINES_FAIL.txt` at repo root, naming the failed pipelines and
  the archived report. Auto-clears on the next clean run. (Until 2026-12-18 the list of failed
  pipelines in it came out empty: its pattern `^\s+FAILED:` never matched run_all's
  timestamp-prefixed summary lines.) The task's LastTaskResult is 0 even on a FAIL night,
  because the script never calls `exit`; read the flag and summary log, not the task result.
- **yahoo_options watch (2026-12-18):** after run_all, the script runs
  `scripts\yahoo_options_watch.py --since <this run's start>`, which reads the run log
  `storage\logs\yahoo_options_runs.jsonl` (one JSON line per yahoo_options run) and raises
  **`YAHOO_OPTIONS_WATCH.txt`** at repo root when tonight's run is missing (killed at the
  timeout or crashed), stopped at its `--time-budget`, used over 75% of the budget, had over
  2% of chart requests fail, or planned 25%+ more contracts than the median of the last 7
  full runs. The flag carries a 7-run table (awake minutes, % of budget, contracts, errors)
  and clears after a clean run; changes are logged to
  `storage\quality_reports\yahoo_options_watch_log.txt`. It is a warning, not a failure: it
  does not change the run's status. Why: yahoo_options went from ~50 contracts on weeknights
  to ~5,200 every night on 2026-12-10 (36-39 awake min against a 60-min timeout) and was
  killed on 12-13 and 12-18, losing the symbol in progress. It now stops itself at an 80-min
  budget and saves what it has; the run_all timeout is 90 min.
- **HuggingFace syncs:** `run_all.py` syncs the whole curated snapshot at the end of every
  run, so twice a day (this job and the accumulators). The third, from the PC's universe price
  job, ended when that job moved to GitHub Actions on 2026-12-14 (see "universe-prices"):
  this job now pulls the universe files in through `cloud_landing` and its `prices` pipeline
  rebuilds and publishes curated `prices`.

## HuggingFace dataset sync (`run_all.py`)

`run_all.py` automatically syncs `storage/curated/` to the public HuggingFace dataset
(`ZanderL1337/financial-data-pipeline`) at the end of every run, via `upload_huggingface.py`.
The sync is gated on all of: `HF_TOKEN`/`HUGGINGFACE_TOKEN` being set, `--no-compact` not
being passed (curated compaction must have had a chance to run this session), and at least
one pipeline having PASSed. It uploads the full curated snapshot, then verifies the upload
by listing remote files — not just the tables that ran this session. This can be disabled
per-invocation with `--no-hf-sync`. An `hf_sync` FAIL (e.g. rate limit, transient network
error, expired token) is reported in the summary table but does **not** flip `run_all.py`'s
overall exit code — it's an HF-side concern, distinct from a pipeline/data-collection
failure, so it will not trigger `DAILY_ACCUMULATOR_FAIL.txt` on its own.

**Two design questions resolved 2026-08-04:**
- *Verification depth:* existence-check (`HfApi().list_repo_files()`) only, no
  content/SHA comparison. Kept as-is — HF's `upload_folder` commits are hash-verified
  on the HF side already (git-lfs/Xet content addressing), so "file exists remotely
  but is silently corrupted" is not a realistic failure mode this needs to guard
  against. Revisit only if a real corruption incident is ever observed.
- *`daily_accumulators.ps1` and `--no-hf-sync`:* NOT added. The 3 accumulator
  pipelines (`tradingview`, `short_interest`, `finnhub_events`) are specifically
  the ones where "history only exists if pulled daily" — each run produces
  genuinely new rows (new filing dates, new calendar entries), not just a
  same-data re-upload. Syncing those to HF daily is the intended behavior, not
  spurious churn from the README's date stamp.

## ClaudeAuto-AVEarningsPacing (Windows Scheduled Task)

- **What:** runs `scripts\av_earnings_pacing.ps1` every day at 10:45 AM:
  `alpha_vantage_fundamentals_pipeline.py` (incremental, default 20-request budget) to
  pace the DJI-30 earnings-history backfill (`alpha_vantage_earnings`/
  `alpha_vantage_earnings_calendar` CATALOG tables), still at 9/30 symbols as of
  2026-08-04. Output archived to `storage\quality_reports\av_earnings_pacing_YYYY-MM-DD.txt`.
- **Cross-repo quota coordination (decided 2026-08-04):** Alpha Vantage's 25 req/day
  quota is shared **per IP, rolling-24h** (not per-key, not midnight-reset) across this
  machine's two repos — this one and `earnings_sentiment_tool`, whose own
  `ClaudeAuto-TranscriptPull` fires daily at 10:30 AM. A one-time retry at 10:05 AM
  (BEFORE 10:30) was tried on 07-31 and 08-01 and failed both times with zero progress,
  because rolling-24h means yesterday's ~10:30 usage doesn't roll off until ~10:30
  *today* — a 10:05 run still saw it as unexpired quota. Fixed by scheduling this task
  AFTER TranscriptPull's run (10:45, not 10:05) instead of before it. This will still
  legitimately report `QUOTA` status most days until `earnings_sentiment_tool`'s
  725-file transcript cache finishes (~2026-08-06 per that repo's own ETA) and its
  daily pull becomes a zero-quota no-op — at that point this task starts making real
  daily progress automatically, no further changes needed.
- **Failure signal:** `AV_EARNINGS_PACING_FAIL.txt` appears at repo root — `FAIL` status
  means the pipeline crashed, `QUOTA` status means it hit AV's rate limit with no real
  progress (expected during the coordination window above, not itself an error). Any
  future Claude session should check for that file. Auto-clears on the next OK run.

## ClaudeAuto-FundamentalsHFRefresh (Windows Scheduled Task)

- **What:** runs `scripts\fundamentals_hf_refresh.ps1` every Sunday at 8:00 AM (catches up
  after boot if the machine was off): `fundamentals_pipeline.py --full-market` (extraction
  only; the pipeline no longer pushes raw files to HF) -> `curated.py` ->
  `build_fundamentals_dataset.py` (assembles the Option-D snapshot — facts/companies/
  filings/wide-latest/metrics — and pushes all files to HF in ONE atomic commit, one
  coherent revision per run) -> `verify_hf.py --repo
  ZanderL1337/financial-fundamentals`, combined output archived to `storage\quality_reports\
  fundamentals_hf_YYYY-MM-DD.txt`, one summary line per week appended to
  `storage\quality_reports\fundamentals_hf_summary_log.txt`. Added 2026-08-04 after the
  dataset was found stale for ~7 weeks (2026-06-15 -> 08-04) with no automation catching it.
  Weekly cadence chosen deliberately: SEC filings don't change fast enough to justify a daily
  ~1.3GB EDGAR re-download, and Sunday 8:00 AM avoids overlapping `ClaudeAuto-DailyAccumulators`
  (daily 9:00 AM) and `ClaudeAuto-PipelineQuality` (Monday 9:30 AM).
- **2026-08-05 schema change:** dataset converted from two long files to the 5-file
  Option-D snapshot (foreign issuers via `ifrs-full`, forms 20-F/40-F/6-K/10-K/A/10-Q/A/8-K,
  accession-tracked restatements). Old `financials_*_latest.parquet` filenames now hold the
  WIDE latest-filing-wins tables. See `work-notes/financial-data-pipeline/SESSION_NOTES_2026-08-05.md`.
- **Failure signal:** `FUNDAMENTALS_HF_FAIL.txt` appears at repo root if any of the four
  steps fails (pipeline crash, `curated.py` failure, `build_fundamentals_dataset.py` failure,
  or `verify_hf.py` VERIFY FAIL — stale data, row-count drop, excess duplicate rate, or
  snapshot.json/actual row-count mismatch). Any future Claude session should check for
  that file. Auto-clears on the next clean run.

## SchwabUniverseIncrementalPrices (Windows Scheduled Task) — DISABLED 2026-12-14

**Replaced by the `universe-prices` GitHub workflow (below).** The task kept the PC busy for
~7 hours every evening (7 PM to 2 AM by 2026-12-13), and was killed twice in three nights
(`0x40010004`) when the PC was in use. It is disabled, not deleted, and
`scripts\universe_prices.ps1` still works for a manual run on the PC. Don't re-enable it
while the cloud job runs: both would fetch, which is harmless (curated dedups on
`symbol, date`) but doubles the Schwab traffic. What follows describes the old task.

- **What:** runs `scripts\universe_prices.ps1` daily at **8:00 PM**. Keeps the full-universe
  `prices` table current. The 27,759-symbol `schwab_universe_backfill.py` full-history pull is
  a one-shot backfill, so without this job the universe's daily bars freeze while only the
  watchlist (`prices` pipeline) stays fresh.
- **Chain:** `schwab_auth.py` token preflight (stops cleanly instead of letting schwabdev
  thrash on an expired token) -> `schwab_universe_backfill.py --incremental --days N
  --chunk-size 250 --skip-empty-from schwab_universe_backfill_progress.json` (~4-5h at
  0.55s/request; one request per symbol whatever the window) -> `curated.py --table prices`
  -> `upload_huggingface.py` with default flags, the same call `run_all.py`'s
  `sync_huggingface()` makes (the dataset is public, and the default leaves it public).
- **Window N self-heals missed nights:** N = days since the last *completed* run
  (`storage\quality_reports\universe_prices_last_ok.txt`) + 7 overlap, minimum 14. It is
  measured from the last completed run, not the newest file, because a killed run still
  writes today-dated batches. Re-running the same UTC day resumes via the date-stamped
  progress file `schwab_universe_incremental_YYYY-MM-DD.json`.
- **Output:** report `storage\quality_reports\universe_prices_<date>.txt`, one line per run in
  `universe_prices_summary_log.txt`, and flag `UNIVERSE_PRICES_FAIL.txt` on a failed
  preflight, a crash, >500 network-failed symbols, a failed curate, or an upload that didn't
  print its `Done!` line (`upload_huggingface.py` exits 0 even when it refuses to publish).
- **Why 8 PM:** finishes ~1 AM, before `ClaudeAuto-DailyPipelines` (3:00 AM), which also uses
  the Schwab token DB and recompacts `prices`.
- **History:** registered 2026-08-11 pointing at `%TEMP%\opencode\schwab_universe_incr.bat`.
  That `.bat` was later cleaned out of `%TEMP%`, and the job had never written a single
  `prices_incr_batch*` file. So universe coverage stopped at 2026-07-23 and nothing reported
  it. Rebuilt into the repo 2026-09-29; the first run catches up the whole gap (~74 days).
  Never keep a scheduled job's script in `%TEMP%`.

## ClaudeAuto-TaskWatchdog (Windows Scheduled Task)

Hourly: `scripts\task_watchdog.ps1` reads every `ClaudeAuto-*` / `SchwabUniverse*` task's
`LastTaskResult` and writes **`SCHEDULED_TASK_FAIL.txt`** (repo root) listing each job whose
last run failed or whose next run is 3h+ overdue. The file is deleted once every job is
clean. Changes are logged to `storage\quality_reports\task_watchdog_log.txt`.

**Why it exists:** the other wrappers write their FAIL flag only *after* python returns. If
the wrapper process itself is killed, no flag and no summary-log row are written. That
happened 2026-09-28: after a wake from Modern Standby at 15:11:33, four catch-up tasks died
~20s later with `0xC000013A` (DailyPipelines died the same way at 03:48), and none of them
left a trace. The task's own last result is the one record that survives, so this checks
that from outside. A job stays listed until its next run succeeds. Codes are decoded in the
flag file (`0xC000013A` killed, `0x800710E0` refused to start, etc.).

## cloud-collect (GitHub Actions) + `cloud_landing`

Some pipelines run on GitHub's servers instead of this PC, so a night with the PC off doesn't
leave a permanent hole in snapshot-only tables. The list lives in `cloud_jobs.py`
(`CLOUD_PIPELINES`: 4 since 2026-12-10, 80 since 2026-12-27; `SUNDAY_ONLY` ones run weekly).
The goal is that the PC collects, processes and publishes nothing.

- **Cloud side:** `.github/workflows/cloud-collect.yml`, daily 11:00 UTC, runs
  `scripts/cloud_collect.py --shard K` in 5 parallel groups, each uploading its own files. Group 5 is Schwab and uploads to the private `fdp-store`, not the landing dataset. Each pipeline runs through `run_all.py --only <name>` with
  curated, validation and HF sync off, then every raw Parquet file goes to the public HF
  dataset `ZanderL1337/fdp-cloud-landing` under `raw/` (same layout as `storage/raw/`), in one
  commit with a `runs/<stamp>.json` manifest. Logs are not uploaded (public dataset; a log
  can echo a key). Secrets: `HF_TOKEN` (write) and the API keys listed in the workflow. A missing
  secret fails the job instead of passing as SKIP, and so does a pipeline that writes no file.
- **Trying a pipeline in the cloud:** add it to `TRIAL_PIPELINES` and run the workflow with
  `trials_only`; output is discarded and row counts are printed. Compare them with the PC's:
  a job can pass with a fraction of the data (the Schwab jobs covered 30 stocks, 2026-12-27).
- **Merging and publishing in the cloud (not live yet):** `scripts/cloud_publish.py` and
  `cloud-publish.yml` rebuild each changed table from the private store `ZanderL1337/fdp-store`
  plus the landing dataset, and refuse any table that would lose rows. No schedule until the PC
  stops publishing: two publishers would overwrite each other.
- **Manual test run:** Actions -> cloud-collect -> Run workflow, folder `test` (the default
  for manual runs). The PC never pulls `test/`.
- **PC side:** `cloud_landing` (`cloud_landing_pipeline.py`) is first in stage 1. It copies
  new files from `raw/` into `storage/raw/` (never overwriting), and run_all rebuilds curated
  for the cloud pipelines' tables and syncs HF as usual. It runs in the 9:00 accumulators job
  and in the nightly job. It FAILS if nothing was uploaded to `raw/` for 36 h, so a broken
  cloud job shows up on this PC too.
- **The PC must not also run them:** a second fetch on the same day doubles that day
  (`tv_ratings` has no curated key). They're in the nightly `$skip` list and out of the
  accumulators `--only` list; `tests/test_cloud_jobs.py` checks both.
- **`scripts/cloud_collect.py` refuses to run if `storage/raw/` already holds Parquet**: on
  this PC it would upload and then delete the whole store. Test it in a fresh worktree.

## universe-prices (GitHub Actions, Schwab) — since 2026-12-14

The daily-bar catch-up for the ~27.7k-symbol universe, moved off the PC (see the disabled
SchwabUniverseIncrementalPrices above). The one Schwab job in the cloud.

- **Cloud side:** `.github/workflows/universe-prices.yml`, Mon-Fri 22:30 UTC (5:30 PM ET,
  after the close). `plan` computes the window: days since the newest *complete* run + 7,
  at least 14, as the PC script did. Then three shards (`cloud_jobs.UNIVERSE_SHARDS`) run
  one after another, each `scripts/cloud_universe_prices.py run`, which runs
  `schwab_universe_backfill.py --incremental --shard K/3` on an interleaved third of the
  universe (~2.3 h each; GitHub stops a job at 6 h, and one pass took ~7 h). Each shard
  uploads its Parquet to `fdp-cloud-landing` under `raw/prices/...` and records
  `runs/universe_prices/raw/<stamp>/shard<K>of3-<ok|fail>.json`. File names carry the run id
  and shard (`prices_incr_gh<run>s<K>_batch...`), so they never collide with the PC's
  files or another run's. `universe_known_empty.json` (committed) lists the 1,614 symbols
  Schwab has no data for at all, so they're skipped.
- **Schwab token:** repo secret `SCHWAB_TOKENS_DB` = base64 of the PC's `tokens.db`, plus
  `SCHWAB_API_KEY` / `SCHWAB_APP_SECRET`. `scripts\schwab_reauth.py` pushes the new store to
  the secret with `gh secret set` after every successful weekly login, and says so (or
  warns). If that step fails, the cloud job fails at its preflight once the old token
  expires; re-run the reauth after fixing `gh auth`.
- **PC side:** nothing runs the fetch here any more. `cloud_landing` copies the files at the
  start of the 2 AM nightly run (and the accumulators run), and the nightly `prices`
  pipeline's curated rebuild and HF sync publish them. `cloud_landing` FAILS when no run has
  completed for 4 days (the job skips weekends), so a lapsed token or a broken workflow
  shows up in the nightly report.
- **Triggers:** GitHub's schedule (often hours late), plus `workflow_dispatch` from the
  dashboard's dispatchers (pipeline-dashboard `scripts/dispatch_workflows.ps1`,
  `sql/dispatch_cron.sql`). The `gate` job skips a raw run when an earlier raw run that UTC
  day finished all three shards; a failed run doesn't block a retry.
- **Manual test run:** Actions -> universe-prices -> Run workflow, folder `test`, e.g. 20
  symbols per shard. The PC never pulls `test/`.

## ClaudeAuto-SchwabReauthReminder (Windows Scheduled Task)

Daily 10:00 AM (catches up after sleep): `scripts\schwab_reauth_reminder.py` under `pythonw`
reads the Schwab refresh token's issue time from `tokens.db` (no network). It stays silent
until the token expires within 48 h or is already unusable, then shows a dialog; **Yes** opens
a terminal running `scripts\schwab_reauth.py`. Daily rather than weekly because the 7-day
clock restarts at each renewal, so a fixed weekday would drift from the real expiry; 48 h
gives two chances before it lapses. Try it with `--dry-run` (prints the decision) or
`--force` (shows the dialog now). Registered 2026-12-09.

## Battery gating — read this before diagnosing a task that "didn't run"

`Register-ScheduledTask` defaults `DisallowStartIfOnBatteries` and
`StopIfGoingOnBatteries` to **true**, and every task here inherited that. On a laptop that
means a scheduled job silently refuses to start whenever you happen to be unplugged, and
reports last-result **`2147946720`** (`0x800710E0`, "The operator or administrator has
refused the request") — which reads like a permissions problem and is not one. This is what
was wrong with `ClaudeAuto-PipelineExplorerScan`; the script was fine and ran clean (exit 0)
the moment it was started on AC power.

Both flags were cleared on all tasks 2026-08-11, so they now run on battery and a long job
is not killed mid-run by unplugging. To check or re-apply:

```powershell
# audit
Get-ScheduledTask | Where-Object { $_.TaskName -like "ClaudeAuto*" -or $_.TaskName -like "SchwabUniverse*" } |
  ForEach-Object { [PSCustomObject]@{ Name=$_.TaskName
                                      NoBattStart=$_.Settings.DisallowStartIfOnBatteries
                                      StopOnBatt=$_.Settings.StopIfGoingOnBatteries } }

# re-apply to all
Get-ScheduledTask | Where-Object { $_.TaskName -like "ClaudeAuto*" -or $_.TaskName -like "SchwabUniverse*" } |
  ForEach-Object { $s = $_.Settings
                   $s.DisallowStartIfOnBatteries = $false
                   $s.StopIfGoingOnBatteries = $false
                   Set-ScheduledTask -TaskName $_.TaskName -TaskPath $_.TaskPath -Settings $s }
```

A newly registered task will silently reacquire the default unless you pass
`New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries`.

## No-window wrapper — every task starts through `run_hidden.pyw`

Since 2026-10-30 every task's action is
`pythonw.exe %USERPROFILE%\Scripts\run_hidden.pyw <original exe> <original args>`
(the script lives outside this repo). It starts the real command with `CREATE_NO_WINDOW`
and exits with the child's exit code.

**Why:** with the default terminal left on "Let Windows decide", any console a task starts,
even `powershell -WindowStyle Hidden`, opens a *visible* Windows Terminal window. Closing
that window sends CTRL_CLOSE to everything on the console: the wrapper and the pipeline exit
`0xC000013A` and `run_all.py` dies mid-call with `PyEval_SaveThread ... GIL is released`.
That is the cause of the kills that were long read as Ctrl+C or schwabdev crashes (10-26,
10-29, 10-30 and the post-wake bursts). `conhost.exe --headless` also hides the window but
always reports exit 0, which would blind the watchdog; the wrapper passes the code through.

A task registered in future must use the same wrapper. Audit:

```powershell
Get-ScheduledTask | Where-Object { $_.TaskName -like "ClaudeAuto*" -or $_.TaskName -like "SchwabUniverse*" } |
  ForEach-Object { "{0}  {1}" -f $_.TaskName, $_.Actions[0].Execute }   # all should be pythonw.exe
```

## Paper-trading forward test (GitHub Actions + Streamlit, runs in the cloud)

Set up 2026-11-23. Six Alpaca **paper** accounts (no real money) trade three TV-catalog
candidates (joey_stochrsi_atr, capitulation_stretch_reversion, rsi_bb_inside_strategy),
each at $5,000 (Alpaca login A) and $10,000 (login B). Design and pass bar:
`docs/superpowers/specs/2026-11-23-paper-trading-design.md` (section 5).
Nothing here runs on the laptop.

**What runs, where**
- `.github/workflows/paper_trade.yml`: hourly on weekdays (`0 14-21 * * 1-5` UTC) from the
  default branch. `python -m paper.live` acts once per trading day between 09:35 and 15:40 New York time
  (close minus 20 min on half days). It downloads yfinance daily bars, decides entries and exits,
  and sends market-on-close orders. Later runs that day see the orders already placed and do nothing.
  Actions logs carry one status line per account. They never show keys or dollar values (the repo is public).
- **Orders go out only when the repo variable `PAPER_LIVE` is `true`.** Any other value, or a manual run
  with `dry_run` ticked, decides and logs but submits nothing.
- Run log: the private repo named by `PAPER_LOG_REPO`, with one file per month, `runs/YYYY-MM.jsonl`
  (one row per account per run), written through the GitHub contents API.
- Dashboard: Streamlit Community Cloud app, main file `paper/dashboard_app.py`, viewable only
  by Zander. It reads the Alpaca accounts and the run log live.
- `.github/workflows/paper_data_gate.yml`: a one-off check that yfinance prices on a GitHub
  runner give the same signals as the local store. Check its artifact with `python -m paper.check_data_gate`.

**Secrets** (fdp: Settings > Secrets and variables > Actions; the same names go in the
Streamlit app's secrets, plus `PAPER_LAUNCH_DATE`)
- `APCA_KEY_<KEY>` / `APCA_SECRET_<KEY>` for KEY in `JOEY_5K CAP_5K RSIBB_5K` (login A) and
  `JOEY_10K CAP_10K RSIBB_10K` (login B)
- `PAPER_LOG_REPO` (`owner/paper-trading-log`), `PAPER_LOG_TOKEN` (fine-grained, Contents
  read/write on that repo only)
- Variable (not secret): `PAPER_LIVE`

**Stopping it**
- Pause all orders: set `PAPER_LIVE` to anything but `true`. Runs continue as dry runs.
- Stop everything: `gh workflow disable paper-trade` (re-enable with `gh workflow enable paper-trade`).
- An account down $1,000 stops itself and closes its positions ("hit your loss limit"). Once it trips,
  it stays stopped.

**Manual runs**
```powershell
gh workflow run paper-trade -f dry_run=true     # decide + log only
gh run list --workflow paper-trade --limit 5    # recent runs
```

**Pre-launch key check** (`paper_key_check.yml`, runs `paper/key_check.py`): with the real secrets, checks
that each key is a working paper key, the balance is the planned $5,000 / $10,000, the account is empty,
the six keys reach six different accounts, the daily history has no zero-equity points and its labels map
to trading days, and the log token can write (to `checks/key_check.jsonl`, which the dashboard ignores).
It also places one 1-share market-on-close SPY order on the first account and cancels it at once (never
between 15:30 and 16:15 ET); if the log says `cancelled=NO`, cancel that order by hand in Alpaca. Rerun:
`gh run rerun <run-id>` (or `gh workflow run paper-key-check` once merged). The log ends `KEY CHECK PASS`.

## Managing

```powershell
Get-ScheduledTask ClaudeAuto-DailyPipelines | Get-ScheduledTaskInfo         # last/next run
Start-ScheduledTask ClaudeAuto-DailyPipelines                               # run now (5-6h)
Unregister-ScheduledTask ClaudeAuto-DailyPipelines -Confirm:$false          # remove

Get-ScheduledTask ClaudeAuto-PipelineQuality | Get-ScheduledTaskInfo        # last/next run
Start-ScheduledTask ClaudeAuto-PipelineQuality                              # run now
Unregister-ScheduledTask ClaudeAuto-PipelineQuality -Confirm:$false         # remove

Get-ScheduledTask ClaudeAuto-DailyAccumulators | Get-ScheduledTaskInfo      # last/next run
Start-ScheduledTask ClaudeAuto-DailyAccumulators                            # run now
Unregister-ScheduledTask ClaudeAuto-DailyAccumulators -Confirm:$false       # remove

Get-ScheduledTask SchwabUniverseIncrementalPrices | Get-ScheduledTaskInfo   # last/next run
Start-ScheduledTask SchwabUniverseIncrementalPrices                         # run now
Unregister-ScheduledTask SchwabUniverseIncrementalPrices -Confirm:$false    # remove

Get-ScheduledTask ClaudeAuto-FundamentalsHFRefresh | Get-ScheduledTaskInfo  # last/next run
Start-ScheduledTask ClaudeAuto-FundamentalsHFRefresh                       # run now
Unregister-ScheduledTask ClaudeAuto-FundamentalsHFRefresh -Confirm:$false  # remove

Get-ScheduledTask ClaudeAuto-AVEarningsPacing | Get-ScheduledTaskInfo      # last/next run
Start-ScheduledTask ClaudeAuto-AVEarningsPacing                            # run now
Unregister-ScheduledTask ClaudeAuto-AVEarningsPacing -Confirm:$false       # remove
```
