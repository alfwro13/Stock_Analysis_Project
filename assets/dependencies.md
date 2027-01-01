# Dependency Reference

Maps every entry in `requirements.txt` to what it's actually used for in this
codebase and any upgrade-risk notes. Update this file whenever a dependency
is added, removed, or a major-version upgrade is deliberately taken.

## `requirements.txt` and `requirements.lock`

`requirements.txt` is the hand-edited list of direct dependencies, with the
pins and floors that matter. `requirements.lock` is generated from it by
`uv pip compile requirements.txt --universal --python-version 3.13 --generate-hashes -o requirements.lock`
(the command is also the lock's header). It pins every package, transitive ones
included, with SHA-256 hashes, and is resolved for CPython 3.13 and newer on
every platform (environment markers on the lines that apply to one). CI, the
README install step, the Settings post-pull/restart reinstall
(`utils.pip_install_command()`) and the startup drift check
(`utils.check_requirements_drift()`) all use the lock with
`pip install --require-hashes`, so the packages tested are the packages run, and
a package whose files do not match its hash is refused.

- **Changing a dependency:** edit `requirements.txt`, then regenerate the lock
  with the command above and commit both. Regeneration keeps every version that
  still satisfies `requirements.txt`; add `--upgrade` (or `-P <package>`) to move
  versions. `tests/test_05_config_and_utils.py` fails when the lock does not
  satisfy `requirements.txt` or has an unhashed pin.
- **Automation:** `.github/workflows/refresh-lock.yml` regenerates the lock when
  `requirements.txt` changes on `main` and pushes it to a `refresh-lock` branch,
  with a link in the run summary to open the pull request (the repository setting
  that lets Actions open pull requests is off on purpose; a pull request you open
  yourself runs `tests.yml`). On a Dependabot pull request that changes
  `requirements.txt` it commits the new lock to the PR branch using the
  `LOCK_REFRESH_TOKEN` secret, a fine-grained PAT (this repository only,
  Contents: read and write). It must be stored as a **Dependabot** secret
  (Settings > Secrets and variables > Dependabot), because Dependabot-triggered
  runs cannot see Actions secrets. A push made with the PAT, unlike one made with
  the workflow token, starts `tests.yml` on the PR. Only `dependabot[bot]` pull
  requests run the job, and the PAT is read in the push step only. Once the lock
  commit is on the branch Dependabot stops rebasing it; comment
  `@dependabot recreate` to start over. Dispatched by hand from another branch it
  commits with the workflow token, so close and reopen that branch's pull
  request.
- **Advisories:** `.github/workflows/pip-audit.yml` runs `pip-audit` against the
  lock every Monday and on demand; it fails the run on any advisory. Fix by
  regenerating with `-P <package>` and merging.
- **Python upgrade:** change `--python-version` in the command and regenerate
  once every pinned package publishes wheels for the new interpreter.
- **CI interpreters:** `tests.yml` runs the full suite on Python 3.13 and 3.14
  (`fail-fast` off, so one leg failing does not hide the other). Production runs
  3.13, whose `tarfile` default extraction filter differs from 3.14's, so a
  restore-safety test could pass on 3.14 alone and fail open there.
  Each version runs as three parallel jobs (`run_tests.sh --shard=1/3` and so
  on), split by test file, so a run is green only when all six jobs pass. Each
  job's summary page lists its slowest tests and files. `tests/suite_speed.py`
  holds the split, the limit on database connections per test and the check for
  rows a test file leaves behind.
- **GitHub Actions:** every `uses:` in `.github/workflows/` is pinned to a commit
  SHA with the release tag in a trailing comment. `.github/dependabot.yml` has a
  `github-actions` ecosystem that proposes new SHAs weekly; review them like any
  other Dependabot PR. Never replace a SHA with a moving tag such as `@v7`.

Dependabot itself cannot read this file — it has no concept of "usage docs."
Its own risk controls are configured in `.github/dependabot.yml` (grouping,
labels, schedule). This file exists so a human (or an agent) reviewing a
Dependabot PR can quickly answer "what does this package actually do here,
and what should I test?" without grepping the whole codebase first.

## How to use this file when a Dependabot PR appears

1. Find the package below. Read "Used for" and "What could break."
2. Check "Pin style" — an exact `==` pin means the maintainer wants upgrades
   reviewed one at a time (this is the default Dependabot already respects:
   it proposes a new exact pin rather than loosening it). A `>=` floor means
   any newer version is already allowed at install time; the PR is just
   raising the documented minimum.
3. Run `./run_tests.sh` against the PR branch. If it's a package with no
   direct test coverage (see notes below), do a manual smoke check of the
   feature it powers before merging.
4. CI (`.github/workflows/tests.yml`) already runs the full suite on every
   Dependabot PR automatically — check the PR's checks tab first. CI installs
   `requirements.lock`, not `requirements.txt`, so a Dependabot PR that only
   edits `requirements.txt` is tested against the old versions until the lock is
   regenerated; **Refresh dependency lock** does this on the Dependabot branch
   and the push re-runs CI, so wait for the second run. If the job fails on the
   missing `LOCK_REFRESH_TOKEN` secret, create it (see Automation above) or run
   the workflow by hand on the branch, then close and reopen the PR.

## Web framework & server

| Package | Used for | What could break |
|---|---|---|
| `fastapi` | Core web framework — every route in `*_routes*.py` | Route signature/dependency-injection changes; response model validation |
| `starlette` | ASGI toolkit under FastAPI: request/response objects and the middleware stack in `main.py`. Floor `>=1.7.0` clears published advisories | Middleware, `request.url` and form-parsing behaviour — run the page and API test files and log in once |
| `uvicorn` | ASGI server that runs `main.py` | Startup flags, worker/reload behaviour |
| `websockets` | Client of the LSE Data live price websockets (`data_sources/lsedata_stream.py`, Live Price Stream), through `websockets.asyncio.client`; `yfinance` requires it too. Pinned | The `connect()` arguments (`max_size`, `open_timeout`, ping settings, `family`, `local_addr`) and the exception classes |
| `mcp` | Official Model Context Protocol SDK (2.x), serving the MCP Server at `/mcp` (`mcp_server/`: `MCPServer`, Streamable HTTP in stateless JSON mode). Brings `httpx2`, `mcp-types`, `sse-starlette`, `jsonschema`, `pyjwt[crypto]` (so `cryptography`), `truststore`, `opentelemetry-api`. Capped `<3` | The server class and the protocol revisions change between majors (v1's `FastMCP` became `MCPServer` in v2, and v1 now only gets security fixes). A minor bump can also change the Host/Origin check, the HTTP status of a JSON-RPC error (a refusal raised inside a handler is answered `200` with an `error` body), the stateless-mode behaviour (a `GET` is held open instead of refused, which `mcp_server.transport._Endpoint` works around) or the `session_manager.run()` once-only rule. After a bump run `tests/mcp_server/` and connect Claude Code once with `claude mcp list` |
| `starlette-csrf` | CSRF middleware wrapping all POST endpoints (`main.py`) | Any CSRF bypass or token-validation change is a security-relevant upgrade — test login + a POST action manually |
| `slowapi` | Rate limiting (`api/deps.py` limiter used across all `api/routes*.py`) | Rate-limit key function / storage backend signature |
| `python-multipart` | Multipart form parsing (file uploads — CSV imports) | Form-parsing edge cases (large files, encoding) |
| `python-dotenv` | Loads `.env` secrets at startup | `.env` parsing rules |

## Data & market data

| Package | Used for | What could break |
|---|---|---|
| `yfinance` | Underlying Yahoo Finance client, wrapped by `data_sources/yahoo_engine.py` (the only sanctioned caller per AGENTS.md rule 12) | Yahoo response schema changes (`.info` keys, history columns) — the most failure-prone dependency in this list since it tracks an undocumented external API. The private `PriceHistory._fix_zeroes` and `cache._TzCacheManager`, which the wrapper overrides (`TestRepairedMark` in `tests/data_sources/test_yahoo_engine.py` runs the first one for real). The Yahoo sign-in (`data_sources/yahoo_account.py`) swaps the private `YfData` state (`_session`, `_crumb`, `_cookie`, `_cookie_strategy`, `_logged_in`) |
| `finvizfinance` | Parses finviz quote pages and statements; imported only by `data_sources/finviz.py`, which gives it the app's own paced session with the library's retries off | finviz changes its HTML or URLs without notice, which shows as parse-drift failures; anonymous scraping at low volume, so a block pauses the source; the adapter sets `finvizfinance.util.MAX_RETRIES` and the private `util._session_var` and rewrites the library's old page paths, so a version bump re-checks those names and the URLs it builds |
| `pandas` | DataFrame layer for nearly every engine | dtype inference changes, deprecated indexing APIs |
| `pyarrow` | Parquet read/write for `data/historical/*.parquet` and `data/intraday/*.parquet` | Parquet format compatibility with existing on-disk files |
| `requests` | HTTP client used directly by several engines (news, macro, insider, account scraper, Ghostfolio sync) | Session/adapter API, SSL default changes |
| `urllib3` | Not imported directly; HTTP transport under `requests` and `yfinance`. Floor `>=2.8` clears published advisories | Connection-pool and retry behaviour for every outbound fetch |
| `idna` | Not imported directly; host-name encoding under `requests`. Floor `>=3.15` clears published advisories | Non-ASCII host names in scraper and news URLs |
| `ta` | Technical indicators (RSI, MACD, SMA, OBV) in `quant/indicators.py`, `quant/quant_signals.py`, `ml/anomaly_engine.py`, `alerts/bull_bear_trap_engine.py`, `alerts/crash_engine.py`, `alerts/moonshot_engine.py` | Indicator formula changes would silently shift scores — no dedicated regression test compares indicator values against a fixed expected output beyond `tests/quant/test_indicators_equivalence.py` |
| `exchange_calendars` | Holiday-aware trading-day calendar, used only inside `time_engine.py` per AGENTS.md rule 12 | New/changed exchange calendar codes (`time_engine._EXCHANGE_CALENDAR_CODES`); the last year with known holidays of `XSHG`, `XBOM` and `XSES` (each class's `bound_max()`) |
| `fake-useragent` | Random User-Agent header generation in `news/sentiment_engine.py` | API surface (`UserAgent()` constructor / `.random` property) — verified compatible through 2.2.0 |
| `python-slugify` | URL-safe label slugging in `accounts/ghostfolio_sync.py` | Minimal risk — pure string transform |
| `lxml` | HTML parsing backend, used directly (`accounts/account_scraper_engine.py`'s and the Google News Fetcher's (`news/gfetcher/parse.py`) `lxml.html`, and Glossary Learning's card text (`learn/glossary_card_text.py`)) and as `trafilatura`'s/`BeautifulSoup`'s parser | Parsing edge cases on malformed HTML |
| `cssselect` | CSS-selector support for `lxml.html` (Account Price Scraper, Google News Fetcher news cards) | Selector syntax edge cases |
| `html5lib` | Fallback HTML5 parser (used transitively by `trafilatura`/`BeautifulSoup`) | Rarely invoked directly — low risk |
| `trafilatura` | Full-text article extraction for the News Feed (`news/news_feed_engine.py`) and the Google News Fetcher (`news/gfetcher/article_text.py`, `bare_extraction()` for the text and the page's own date); it only parses HTML that `helpers.outbound_fetch_helpers.fetch_body()` has already downloaded and never fetches a URL itself | Extraction heuristics changing what counts as "article body" |

## Charts & templating

| Package | Used for | What could break |
|---|---|---|
| `plotly` | All interactive charts (`visuals/*.py`, client-side JS) | `fig.to_html()` output format — see AGENTS.md rule 18's server-rendered-chart caveats |
| `matplotlib` | Static Fear & Greed chart image (`news/sentiment_engine.py`), sent as a file attachment via Nextcloud | Rendering/backend changes for headless (non-GUI) image generation |
| `pillow` | Not imported directly; `matplotlib`'s image backend. Floor `>=12.3` clears published advisories | Rendering of the Fear & Greed PNG |
| `Jinja2` | Template engine for every page in `templates/` | Template syntax changes (rare — Jinja2 is very stable) |
| `markdown` | Renders markdown to HTML for a Learn/glossary surface (`pages/page_routes.py`) | Markdown syntax edge cases |

## Scheduling & system

| Package | Used for | What could break |
|---|---|---|
| `apscheduler` | The only sanctioned scheduler per AGENTS.md rule 12 (`scheduling/scheduler_engine.py`) | `CronTrigger`/job-store API changes — test that scheduled jobs still register (`tests/scheduling/test_scheduler_engine.py`'s manifest-completeness check) |
| `pip` | The installer behind the reinstall that runs before a restart when packages are out of date (`api/routes_system.py`) and the startup drift check (`utils.py`). Floor `>=26.2` clears published advisories; the reinstall passes `--require-hashes` and `--resume-retries`, which needs pip 25.1 or newer | Nothing at runtime; the next `pip install --require-hashes -r requirements.lock` upgrades it. A large upgrade (torch pulls several GB of CUDA wheels) is bounded by `constants.DEPENDENCY_INSTALL_TIMEOUT_SECONDS` |
| `psutil` | System diagnostics (CPU/memory/disk) surfaced in Settings → System Diagnostics (`ops/system_check_engine.py`, `memory_helpers.py` for Process Memory Telemetry and the memory readers of `ml/ml_training_engine.py`, `job_process.py` for the child-job memory watchdog) | Platform-specific metric availability |

## ML / AI

| Package | Used for | What could break |
|---|---|---|
| `scikit-learn` | RF models, cross-sectional scaling (`ml/ml_training_engine.py`, `macro/regime_engine.py`); `sklearn.covariance.ledoit_wolf` for the long-only Steadiest Mix (`backtesting/portfolio_optimizer_engine.py`) | Persisted estimators are not supported across versions. `ml/model_compatibility_engine.py` records a version sidecar, rejects mismatches before unpickling, and queues the affected APScheduler training jobs sequentially after restart, shortest expected duration first. A pull that changes this pin is held back and applied as a Scheduled Dependency Update in a quiet stretch (pull, reinstall, restart and retraining), so the running models are never loaded under an incompatible version; Apply now overrides. Legacy artifacts without a sidecar fall back to `InconsistentVersionWarning` detection and gain a sidecar after a compatible load. |
| `xgboost` | Gradient-boosted models in the ML ensemble and the Q10/Q50/Q90 quantile models (`ml/ml_training_engine.py`) | Persisted boosters are guarded like scikit-learn ones: `ml/model_compatibility_engine.py` writes a `.xgboost-version` sidecar next to any artifact that embeds XGBoost, rejects a mismatch before unpickling and queues the training job. A legacy artifact without that sidecar is caught by XGBoost's own "older version of XGBoost" load warning, which is recorded rather than promoted to an error (XGBoost raises it from a C callback that swallows exceptions), so an XGBoost upgrade retrains the models instead of silently loading them and logging the warning on every load. A pull that changes the XGBoost pin is held back and applied as a Scheduled Dependency Update, like a scikit-learn change. |
| `hmmlearn` | GaussianHMM regime classification (`macro/regime_engine.py`) | Model API stability — this package has historically had breaking API changes across majors; pin conservatively |
| `scipy` | Statistical/optimization routines underpinning `scikit-learn`/`hmmlearn` and used directly in risk calculations; `scipy.optimize.minimize(method="SLSQP")` solves the Portfolio Optimizer's Long-Only mode and, through `backtesting.portfolio_optimizer_engine.long_only_steadiest_mix()` / `long_only_max_sharpe()`, the Strategy Backtester's rolling Steadiest/Best Reward-for-Risk strategies | Rarely breaking on its own; mostly a transitive-compatibility concern with scikit-learn/hmmlearn pins. After an upgrade, run `tests/backtesting/test_portfolio_optimizer_engine.py` and `tests/backtesting/test_strategy_backtest_engine.py` — their hand-computed Long-Only answers and look-ahead checks catch SLSQP behaviour changes |
| `joblib` | Serializes/deserializes every `models/*.joblib` artifact | **Pickle-compatibility risk**: a joblib major upgrade can fail to deserialize models trained under an older version — always retrain (Settings → Machine Learning & AI Engine) after a joblib major-version bump, don't assume old `.joblib` files still load |
| `transformers` | FinBERT sentiment pipeline (`news/huggingface_engine.py`) — the only sanctioned NLP path per AGENTS.md rule 4 | `pipeline()` call signature, tokenizer defaults. The floor in `requirements.txt` (`>=5.22.1`) matches the 5.x series the project is tested on |
| `torch` | Backend tensor library required by `transformers`'s pipeline; never imported directly by app code. Floor `>=2.14.1` is well above 2.6, the first release that closes the `torch.load` code-execution bug (CVE-2025-32434) | CUDA/CPU wheel selection, not usually an app-code compatibility risk |

## Testing (dev-only, not shipped)

| Package | Used for | What could break |
|---|---|---|
| `pytest` | Test runner for the whole `tests/` suite | Fixture/marker API changes — would surface immediately as `./run_tests.sh` failing to collect tests |

## Packages deliberately not installed

- **`ghostfolio`** (the `ghostfolio` PyPI client) — never imported. `accounts/ghostfolio_sync.py`
  talks to the Ghostfolio API with `requests`, so the integration does not need it.
- **`shap`** — never imported, and nothing loads `models/xgb_explainer*.pkl`;
  those files are orphaned artifacts of a retired training step. Neither package is in
  `requirements.txt` (nor are `numba`, `llvmlite` and `slicer`, which only `shap` pulled in).

## Vendored Mermaid

`static/vendor/mermaid/mermaid-<version>.min.js` is the unmodified
`dist/mermaid.min.js` from the Mermaid npm package (MIT license). It is loaded
only by the Workflow Monitor Dependency Graph page (`/workflow-monitor/graph`), where
`static/js/workflow_tab.js` draws the job graph. It is committed to git like every other front-end library;
the application does not download it at startup.

**Tracking new releases:** `package.json` at the repository root records the
vendored version (`"mermaid"`, an exact pin). Nothing is installed from
it, and it has no lockfile. `.github/dependabot.yml` has an `npm` ecosystem, so
Dependabot opens a weekly PR when Mermaid releases and GitHub raises security
alerts for Mermaid advisories. That PR only changes the version in `package.json`,
and `test_workflow_graph_page_loads_vendored_mermaid_that_exists_in_the_repo` fails on it
until the vendored file matches.

**Automation:** `.github/workflows/refresh-mermaid.yml` runs on Dependabot pull
requests that change `package.json` (and by hand on a branch). It runs
`npm pack mermaid@<version>`, which checks the tarball against the registry's
integrity hash, extracts `dist/mermaid.min.js` as
`static/vendor/mermaid/mermaid-<version>.min.js`, deletes the previous file,
points the `<script>` in `templates/workflow_monitor_graph.html` at it, bumps `CSS_VERSION`
and pushes one commit to the branch; the file's SHA-256 is in the commit message
and the run summary. It pushes with the same `LOCK_REFRESH_TOKEN` Dependabot
secret as the lock refresh (see Automation above), because a workflow-token push
does not start `tests.yml`; dispatched by hand it uses the workflow token, so
close and reopen the pull request. It refuses to run on `main` and refuses a
`package.json` version that is not an exact `x.y.z`. The workflow cannot judge
rendering: **a person must still open the Full graph view of the Dependency Graph page before merging.**

To do the same by hand, run `npm pack mermaid@<version>`, extract
`package/dist/mermaid.min.js`, store it under the versioned name, update the
`<script>` in `templates/workflow_monitor_graph.html`, delete the old file and bump
`CSS_VERSION`.
Then check on the Dependency Graph page, after pressing Full graph, that the graph renders (nodes, status colours,
edges) and that single- and double-click on a node work: `static/js/workflow_tab.js`
finds the job from the `data-id` Mermaid 13 puts on each node, or from the element id
Mermaid 12 builds (`<diagram id>-flowchart-<job id>-<n>`), and a major upgrade can change either.
Mermaid also changes defaults between majors (`elk` layout in 12, `rounded` edges in 13),
which is why `workflow_monitor.js` pins `layout: "dagre"`, `flowchart.curve` and
`flowchart.wrappingWidth`, and raises `maxEdges` and `maxTextSize` because the job
graph exceeds Mermaid's defaults: re-check the defaults of any new major against
what is set there.

## Vendored column reordering

`static/vendor/datatables/dataTables.colReorder.min.js` is DataTables ColReorder **1.7.0**, distributed under the MIT license by SpryMedia: [official release](https://cdn.datatables.net/colreorder/1.7.0/), [license](https://datatables.net/license/mit). It matches the application's DataTables **1.13.7** and is loaded locally on Portfolio and Watchlist only. No runtime CDN request or package installation is needed. Required drag-feedback CSS is integrated into `styles.css` with the application's theme variables.

When upgrading DataTables or ColReorder, verify fixed-first Ticker, desktop mouse dragging, disabled touch/mobile dragging, hidden-column positions, sorting/filter identity after reorder, responsive child rows and saved View restoration. ColReorder 2.x targets DataTables 2.x and changes the fixed-column options; do not independently replace this 1.x extension with a 2.x release.
