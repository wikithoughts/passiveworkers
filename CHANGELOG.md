# Changelog

> This is a dated history — entries below predate the `council`→`passiveworkers` import-package
> rename and `pw`→`pworkers` CLI-command rename (R36); they intentionally describe the pre-rename
> names as they were true at the time, not rewritten to say `passiveworkers`/`pworkers`.

All notable changes to Passive Workers are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and the project uses
[semantic versioning](https://semver.org/). See `docs/ROADMAP.md` for the full
round-by-round (R#) history and `docs/DECISIONS.md` for the rationale behind each change.

## [Unreleased]
Not yet itemized here: the earlier post-0.5.0 merges #2–#28 (`git log v0.5.0..main`), including
two user-visible ones — the `council`→`passiveworkers` / `pw`→`pworkers` rename (#18) and the
OpenAI-compatible inference backend, `PW_INFERENCE_BACKEND` (#7). See `docs/ROADMAP.md` Round 39.
### Added
- **`pworkers doctor --coordinator-db PATH`** — a read-only SQLite audit of a coordinator DB:
  counts of `__*__` reserved-handle users and of user handles that overlap a node owner
  (case/whitespace-insensitive). Output is counts only, never identities. Pre-existing
  collision order is reported as unknown because `nodes` stores `last_seen`, not a
  registration time. The operator still has to point the command at the live file
  (`docs/network/SELF_HOST.md`).
### Fixed
- **FastAPI is pinned below 0.142.** Native OpenTelemetry request telemetry
  (0.142+) calls `get_logger` with three positional arguments against the default
  1-arg provider, so every TestClient/coordinator HTTP test failed (`TypeError`).
  The pin is `fastapi>=0.115,<0.142` (0.140.0 is the last release without
  `_native_telemetry`).
- **The coordinator no longer has a `dev-token` default (PW-3, D56).** With `PW_TOKEN` unset it
  generates a random admin token on first start and persists it `0600` at
  `~/.passiveworkers/admin_token` (never logged; the startup line names the file). `PW_TOKEN=dev-token`
  is no longer accepted anywhere: the generated token is used and the startup message says to read it.
  `pworkers` clients and node agents no longer default their token to `dev-token` either. An explicitly
  empty `PW_TOKEN=` still disables the admin routes. Upgrade note in `docs/network/SELF_HOST.md`.
  The token file is rotated (never adopted) if it has any group/other permission bit, and the
  coordinator refuses a `PW_HOME` that is not ours or is group/world-writable. A non-loopback bind
  now refuses any weak `PW_TOKEN` (empty, shorter than 24 characters), not just empty/`dev-token`.
  Token generation/rotation is serialised with an `flock`; on a filesystem that ignores `chmod` a
  loose token file is refused (set `PW_TOKEN`) unless `PW_ALLOW_LOOSE_TOKEN_FILE=1` keeps it with a
  "readable by others" warning, instead of rotating on every restart; a 0775 `PW_HOME` whose group is
  your private group is accepted with a warning (world-writable or foreign-owned is still refused).
- **`pworkers fetch` refuses auto-loaded and executable file names (PW-5).** Beyond dotfiles, a
  delivered file may no longer be named `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `conftest.py`,
  `sitecustomize.py`, `Makefile`, `package.json`, `*.pth` and similar names that agents, shells,
  build tools and interpreters load or execute from a directory (case-insensitive), nor end in
  a dot/space or contain `:`. Ordinary names such as `report.md` are unaffected.
- **An empty `PW_TOKEN` no longer authenticates the admin routes** (`/admin/enroll`, node
  registration): a missing `X-PW-Token` header was read as `""` and matched an empty configured
  token, so a blank `PW_TOKEN=` on the documented loopback-behind-a-tunnel setup let anyone mint
  enrollment grants. The coordinator now answers 401 until a token is set, and the startup guard
  warns (it still refuses a public bind) when the token is empty, `dev-token`, or under 24
  characters, even on loopback.
- **`pworkers fetch` never overwrites an existing file.** The deliverable's name comes from a
  manifest the other party writes, so a name like `.zshrc` could replace the asker's own file.
  Names with a path separator, a leading dot, a control character or over 200 bytes are now
  refused, and a name that is already taken is saved as `name (1).ext`, `name (2).ext`, ...
- `docs/preview/make_screens.py` reads its demo handle and secret from `PW_SHOT_HANDLE` and
  `PW_SHOT_SECRET` instead of carrying them in the file; the helper scripts under `scripts/` no
  longer default to a private host name or SSH key file.
- **`POST /jobs` and `POST /tasks/{id}/result` are no longer the 4 MiB body ceiling.** Each is
  capped at the payload the store already keeps (a 200×2,000-character item list, repeated on up
  to 8 `then` stages, for `/jobs`; 200 result rows, each item escaped as `\uXXXX` plus 8 KiB of
  escaped output, for `/result`), and an over-count body is rejected even when it is still small
  (job stage and requires counts after the user secret; result counts after the node secret).
  The 0.4.0 note below records
  `pyright` when the CI `types` job was still advisory. That job is a blocking gate now: `pyright`
  (`basic`, `passiveworkers/net`) fails `types` and therefore the required `ci-ok`.
- **Expired assisted offers can no longer be accepted or paid** — the reaper now expires the
  offer's task row with the job, and escrow may not go negative (#29).
- **Signup can't claim a reserved or already-owned handle** — `__*__` system handles and any
  existing ledger account (node owners, escrow) are rejected, case- and whitespace-insensitively (#30).
- **Web fetch hardening** — linear-time HTML stripping on hostile markup, one 30 s total
  deadline across redirects and body read, and every response closed (#31).
- **Ledger rollback on failed escrow persistence** — `deliver_assisted` and the reaper restore
  the in-memory ledger when the SQL write fails; the coordinator's `Store.conservation_ok()` now
  also checks escrow against outstanding holds (#32).
- **Non-ASCII retrieval** — the BM25/fidelity tokenizer keeps Arabic, accented and CJK text
  (diacritic-folded, CJK bigrams), and `12,500` matches `12500` in citation fidelity (#33).
- **Artifacts and library** — chunk reassembly writes to a temp file and replaces atomically
  (reassembled files are now `0600`), library re-index embeds before deleting old rows, and the
  corpus cache is shared across `Library()` instances (#34).
- **Assisted create and settlement roll back SQL and ledger together** on any failed write (#35).
- **Automated `create_job` rolls back SQL and ledger together** on any failed write (#36).

## [0.5.0] — 2026-08-02
Two rounds (37 and 38): a founder-review-driven pass across the whole product surface, then the
two recommendations deferred from it. Two Workflow adversarial review passes before commit found
27 real, confirmed bugs total (16 in Round 37, 11 in Round 38) — including one genuine credential-
permission bug in engine code, caught by a *docs* review checking its own claims against reality.
### Added
- **`pw ask` / `pw credit` / `pw invite`** — a persisted asker identity (fixes a mint-and-forget
  secret bug), a node's own balance/reputation without minting a throwaway identity, and a real
  CLI for minting enrollment tokens instead of hand-rolled curl.
- **Stage-level research progress** (planning / searching / refining / fetching / drafting /
  citation-check), surfaced in `pw research`'s terminal output, `pw serve`'s live log, and as real
  MCP progress notifications on the `research` tool (verified live, not just unit-tested).
- **`pw status --eta`** — an opt-in tok/s probe with a structural low/high time estimate per
  research depth; default `pw status` stays the documented ~1-second preflight.
- **A "🖥️ Join the network" waitlist** (`.github/ISSUE_TEMPLATE/join-the-network.yml`) — the
  network stays invite-only, but there's now a real door to ask through instead of "open an issue
  or reach the maintainer." GitHub Private Vulnerability Reporting is now enabled for this repo.
- `docs/VISION.md`, `SECURITY.md`, `docs/INSTALL.md`, `llms.txt`, `CLAUDE.md`/`AGENTS.md`,
  `docs/network/SELF_HOST.md` + `ASKING.md` — new docs consolidating positioning, the full threat
  model, and agent-executable onboarding. `docs/GLOSSARY.md` and `docs/ARCHITECTURE.md` rewritten
  to current vocabulary. Full README rewrite.
- `.dockerignore` (600MB+ → ~5KB build context), a coordinator `docker-compose` service, a
  `release.yml` for tag-triggered PyPI Trusted Publishing.
### Fixed
- `pw status` no longer crashes on a joined machine (was iterating a `"default"` sentinel key as
  if it were a node entry); a research run that gathers zero sources now refuses to compile a
  report instead of shipping an empty one; the DDG circuit breaker got a TTL cooldown (it used to
  stay open for a whole process's lifetime once tripped); analyst/judge/editor failures degrade
  instead of crashing the whole run.
- `operator.json` (a bearer node-secret) was still written world-readable-then-chmod'd — the exact
  anti-pattern `join.json`/`asker.json` had already been fixed to avoid. Routed through the same
  owner-only write helper, with a regression test.
- A stalled/broken MCP client used to leave a progress notification scheduled-but-abandoned; since
  MCP's stdio transport serializes every write (including the eventual tool response) through one
  shared channel, this could have blocked a finished report from ever being delivered. Now cancelled
  on timeout.
- The `pw status --eta` formula silently omitted the default-on web-evidence reranker's generation
  cost and a real draft-retry path, and assumed a token floor `judge.py`'s own math doesn't
  guarantee on short fallback answers — all corrected; "quick" silently deepening for breaking-news
  briefs is now a disclosed caveat rather than a false computation.
- SECURITY.md and README.md overstated privacy guarantees for the network's default `chat` job type
  and `--editor api` (both send more than "just derived search queries") — now disclosed plainly,
  alongside corrected DNS-rebinding and reputation-gating claims.
### Docs
- The network's consent promise reworded ("you always see and consent to what your machine does"
  overstated a daemon that auto-runs most task classes) — now states honest, class-level consent
  matching the tiered-consent design already in place, not a behavior change.

## [0.4.0] — 2026-07-10
A broad round (R36 / D52): two flagship research-quality levers, a code-hardening sweep, and a
bigger-model evidence pass. Everything is pure local code; adversarially reviewed before commit.
### Added
- **Web-evidence reranking.** On non-time-sensitive briefs, `pw research` now reranks the web search
  results by relevance to the brief *before* the context cap and page-fetch, so the strongest sources
  survive and get read in full — instead of drafting from whatever order the search backend returned.
  Reuses the same one-call local reranker as the private library (`council/rerank.py`, shared).
  Default on; `PW_RESEARCH_RERANK=0` opts out. (Time-sensitive briefs keep recency ordering, unchanged.)
- **Adaptive (recursive) research depth.** The fixed refine rounds became a *budgeted* loop: it keeps
  issuing gap-filling follow-up queries while the model still finds gaps and each round surfaces new
  sources, then stops — bounded by round, wall-clock (`PW_RESEARCH_DEADLINE`, default 240s), and source
  (`PW_RESEARCH_MAX_SOURCES`, default 30) budgets. Hard briefs go deeper; well-covered ones stop early.
- Measured (gemma3:12b/4b, `--depth standard`): the rerank held the grounded rate (88% both arms) and
  nudged mean source-overlap 68%→71% — directional, since between-runs variance dominates the magnitude
  on a small local rig; and with **all** levers on the free currency gap held (static ≈tie +0.25, recent
  +3.0), i.e. **no regression**. The levers are safe by construction (rerank only reorders; deeper search
  only adds evidence). Full numbers in the `docs/BENEFIT.md` R36 appendix.
### Fixed
- **Escrow refund no longer strands an asker's hold.** When an assisted offer expired, a refund that
  raised (e.g. a ledger desync) still marked the job failed — losing the held credit. The reaper now
  leaves the offer open to retry on the next tick, and `Ledger.refund` is atomic (it resolves the asker
  account before moving any credit, so a missing account can't decrement escrow and burn credit).
### Internal
- **One dark theme for all three web UIs.** `council/net/ui_common.py` now holds the canonical `:root`
  palette, footer, Leaflet/CARTO map bootstrap, and status colors — ending the drift between the research
  desk, marketplace, and operator dashboard (three different `--bg`/`--card` values, a `--muted`/`--mut`
  name split, and a divergent map attribution). All three surfaces browser-verified to render coherently.
- **Scoped type-checking.** A `[tool.pyright]` config (`basic`, `council/net` only) + a CI `types`
  job, advisory in this release. Fixed the genuine annotation issues it surfaced (`Store.__init__`
  path, `create_job` `then` accepting a pipeline list, a heterogeneous profile dict). The job is a
  blocking gate now; see Unreleased.
- Tests for the previously-uncovered web-UI routes (`GET /`, `/dashboard`) and the legacy in-process
  `Council` orchestrator; the shared reranker and the adaptive-depth budgets are unit-pinned.

## [0.3.0] — 2026-07-10
A "quality + proof" round (R35 / D51): the flagship reports now self-check their own citations at
inference time, and the benefit evidence gets stronger **without any paid API spend**. Both halves are
pure local code; every change was adversarially reviewed before commit.
### Added
- **Citation-fidelity self-repair in `pw research`.** After each analyst drafts, the engine scores every
  cited claim against the exact source text the model saw (the same `council.fidelity` grounding check
  that powers the offline eval) and, when a claim is unsupported or asserts a number/date absent from its
  source, does one bounded re-prompt to correct or drop just that claim. The revision is **accepted only
  if it measurably reduces the unsupported set without losing grounded content** — so by its own metric
  the pass can never lower a report's grounding, and it adds a model call only when there is something to
  fix. On by default; `PW_FIDELITY_REPAIR=0` opts out. Measured paired (same-run, same-evidence via
  `--paired`) on local Ollama: it removes fixable unsupported claims with **zero regression by
  construction**; on a capable analyst (gemma3:12b) an illustrative run improved the grounded rate
  85%→88% (2 of 4 drafts repaired), while the weaker gemma3:4b analyst safely *declined* every revision
  (no change). A small, honest effect on a 2-model rig — the guarantee, not the magnitude, is the point.
- **Free local baseline for the currency eval.** `eval_currency_gap.py --baseline local` compares the
  council (local models + live web) against the **same local models answering from their own memory** —
  no web, no API key, **$0**. This is the apples-to-apples read the product's claim actually makes (and
  removes the paid frontier dependency that gated deepening this eval). The paid frontier stays available
  as `--baseline frontier` (default, unchanged). The question bank was expanded and re-verified from the
  live web as of 2026-07-10 (4 static / 7 recent / 5 breaking) so the two moving windows clear the
  "paired n < 3 = noise" floor. Measured (gemma3:4b + live web vs the same model from memory, graded
  0–10 vs curated refs, `$0`): static control ≈ tie (**−0.5**, baseline even slightly ahead — the eval
  isn't rigged), **recent +4.6 (n=7)**, **breaking +4.0 (n=5)**, overall +3.1.
- `eval_citation_fidelity.py --paired` (confound-free: scores the same draft pre/post-repair against the
  same evidence) and `--compare` (between-runs) — measure the self-repair's grounded-rate effect.
### Changed
- The currency-eval result/matrix keys are `baseline_*` (was `frontier_*`), and the matrix now labels
  which baseline it ran against; the API-key requirement and the `MAX_PAID_QUESTIONS` ceiling apply only
  to runs that actually spend (frontier baseline and/or api grader).
### Internal
- `council/fidelity.py` gained pure `unsupported_claims` / `grounded_counts` / `grounded_word_count`
  helpers (no Ollama/network); `ResearchWorker`'s source-block rendering was factored into `_ev` /
  `_source_block` and reused by the repair pass. New `tests/test_critic.py` pins the acceptance gate.

## [0.2.0] — 2026-07-05 – 07-07
A broad "usable, trustworthy, competitive" pass (R32 / D48): security/privacy hardening, engine
reliability, new CLI + export features, marketplace UX, and a hardened trust surface — plus a
configuration & connectivity round (R33 / D49): persistent `pw config` and keyed search backends —
and an engineering-debt round (R34 / D50): pricing consolidation, a shared UI module, and test
coverage for the operator/asker CLI (which caught a broken `pw rate`). Every phase was adversarially
reviewed before commit — the reviews caught real defects the green test suite had missed.
### Security
- **`/status` privacy:** the public dashboard feed no longer exposes the per-account balance sheet or
  asker handles / job-ids — only a de-identified pulse (type · status · age). Pseudonymous operator
  ranking stays at `/leaderboard`; a user reads their own balance at `/me`.
- **`GET /jobs/{id}` is now a capability URL:** the result stays readable by the unguessable id (the
  shareable link), but the asker's identity, credit receipt, settlement error, and pipeline chain-ids
  are returned only to the authenticated asker.
- Constant-time admin-token compare (was a timing side channel; a non-ASCII token now 401s, not 500s).
- Enrollment/signup tokens redeem atomically with the node/user they gate — a failed insert or a
  "handle taken" collision no longer burns a single-use token or leaves a phantom ledger account.
### Added
- **`pw config`** — persist any setting (Ollama URL, models, web backend, API keys) once to an
  owner-only (0600) `~/.passiveworkers/config.json` instead of re-`export`-ing env vars each shell;
  `get`/`set`/`unset`/`list` with secrets masked. Precedence: explicit env var > config file > default.
- **Keyed web search (Brave / Tavily / Serper)** — opt-in alternatives to DuckDuckGo, which
  rate-limits at scale. A configured keyed backend is also used **automatically as a fallback** when
  DDG fails, so research stays reliable. Honest tradeoff: keyed engines are central APIs and do not
  geo-localize on your egress like DDG/SearXNG (documented; default stays DDG).
- **`pw status` / `pw doctor`** — a one-second preflight (Ollama up? which models? library? joined?
  which search backend, and is its key set?).
- **`pw version`**, **`pw reports`**, **`pw library search <query>`**.
- **`pw research --json`** (report + deduped web+library sources + per-analyst stats) and **`--html`**
  (a self-contained, printable page) — plus a "Save as PDF" button on the research desk.
- Research desk: a sources selector (web / library / both), a **Cancel** button, and `PW_SERVE_PORT`.
- Marketplace: **account recovery** ("I have a key") + show-key-once on signup.
### Changed
- **Remote Ollama actually works:** one shared `council/ollama.py` so `PW_OLLAMA_BASE` reaches the
  analysts, editor, worker, and batch (they had hardcoded localhost) — four duplicate clients become one.
- Reports default to a shared `~/.passiveworkers/reports` so `pw research`, `pw serve`, and `pw mcp`
  share one history regardless of directory (`PW_REPORTS_DIR` / `--out` override).
- `--editor api` validates the key BEFORE the multi-minute run; the marketplace cost preview reads real
  prices from `GET /job-types`; the "contribute your computer" snippet uses `pw join`.
- CI gains a `ruff` lint gate, a Python 3.10–3.13 matrix, coverage, and a core-only-install job; the
  README gains badges, an architecture diagram, and a comparison table.
### Fixed
- **`pw rate <job> <score>` never worked:** it posted its JSON body without a `Content-Type`, so the
  coordinator rejected it (422). It now sends `application/json` (found by the new client test coverage).
- All-errored council **or batch** jobs are marked failed and the asker is not charged.
- Bounded desk concurrency + job-map pruning (+ 404-safe polling); nested `--out` dirs; non-Latin report
  filenames; Ctrl-C handling; balanced parens in exported citation links.
### Internal (R34 / D50)
- The worker-pool price is derived in one place (`council.net.config.pool_for`) instead of copy-pasted
  across 6 sites; the marketplace cost preview now reads real prices from `/job-types` (its hardcoded
  `30/20/10` fallback lied the moment an operator retuned `PW_WORKER_POOL`/`PW_FLEET_SIZE`/`PW_JUDGE_FEE`).
- A shared `council/net/ui_common.py` (HTML-escape helper + country-centroid table) removes drift across
  the three web UIs — an unmapped/`local` node now resolves to the same spot on both maps.
- The operator/asker CLI client (`pw tasks`/`accept`/`deliver`/`rate` and `council.net.submit`) gained
  integration test coverage via a `requests`→`TestClient` shim (previously untested).

## [0.1.5] — 2026-06-14
`pw join` actually works now — two bugs found by dogfooding the real operator flow on a VPS (R31 / D47).
### Fixed
- **Enrollment-mode auth:** an operator who joined with `pw join` (and so never has the shared admin
  token) was rejected (401) on every authenticated call after registering — heartbeat, task poll,
  result, progress, assisted offers/accept/deliver, blob upload — so every job it touched failed. The
  per-node secret now authenticates those endpoints on its own (it's minted at register, itself gated).
  Backward-compatible. This made `pw join` + enrollment usable end-to-end for the first time.
- **Lone-operator judging:** `pw join` defaulted to non-judging, so a single-operator deployment failed
  every job with "no judge node online". Judging is now **on by default** (reuses the answer model);
  `--no-judge` opts out. A lone operator can now answer *and* judge a job end-to-end.

## [0.1.4] — 2026-06-14
Network features + a UI/UX polish pass (R29–R30 / D42–D46).
### Added
- **`pw join <url> <token>` / `pw work`** — one-command operator onboarding: persists identity to
  `~/.passiveworkers/join.json` (owner-only), redeems via the existing enrollment path, seeds the
  agent's env, and resumes from cache. Backward-compatible with the env-var flow.
- **Offline GeoIP verification** (`[geoip]` extra, `PW_GEOIP_DB`): verify a node's self-reported
  country against the IP the coordinator saw — no egress, spoof-resistant (`PW_TRUST_XFF`-gated),
  surfaced as `geo_country`/`geo_mismatch` (never the IP). Default-off → falls back to self-reported.
- **Operator leaderboard** (`GET /leaderboard` + dashboard card): pseudonymous, ranked by
  reputation / jobs helped / credits earned.
### Changed
- UI/UX polish across the research desk, marketplace app, and operator dashboard: accessibility
  (labels, live-regions, focus), mobile responsiveness, button states + a loading spinner, a unified
  wordmark, and a version footer (injected, not hardcoded).
- Packaging metadata + a CHANGELOG and git tags landed in 0.1.3; this continues that hygiene.
### Fixed
- `pw join` config write is owner-only even on the fallback path (no world-readable window for the
  node secret).

## [0.1.3] — 2026-06-14
First-run robustness and a benefit-to-people showcase (R28 / D40–D41).
### Added
- `docs/USE_CASES.md` — 15 concrete, runnable, honesty-bounded scenarios (privacy & confidentiality,
  access & cost, sovereignty & honest citations, the commons), each with the exact `pw` command, plus a
  README "Who this is for" section.
- Friendlier first-run errors: Ollama-not-running prints `Start it with ` + "`ollama serve`" instead of a
  traceback; a missing optional extra hints `pip install 'passiveworkers[docs]'` / `[mcp]`.
- Flagship-path tests: `tests/test_local.py`, `tests/test_mcp.py`, `tests/test_serve.py`.
### Fixed
- `SystemExit` (a `BaseException`) no longer slips past `except Exception` in the library directory walk
  (a missing `[docs]` extra now halts with the install hint instead of silently skipping every PDF), in the
  MCP `library_add` boundary, or in the `pw serve` worker (a job no longer hangs forever on Ollama-down).
### Packaging
- PEP 639 SPDX `license = "MIT"`, expanded classifiers, authors, and project URLs (Issues/Docs/Changelog).

## [0.1.2] — 2026-06-14
Phase-3 tail of the distributed network (R26–R27 / D38–D39).
### Added
- Multi-producer **file reassembly**: a sharded job (`as_file=True`) returns its combined output as one
  downloadable, content-addressed, integrity-verified file instead of a JSON array.
- Generic **multi-stage pipeline**: `then` accepts a list of stages of any task type, self-propagating
  (e.g. `code_generation → assisted → assisted`), backward-compatible with the single-hop `then`.

## [0.1.1] — 2026-06-14
The distributed task network (R20–R25 / D32–D37).
### Added
- Distributed task orchestration: capacity-weighted split, progress reporting, and failover.
- Task-type registry with `download_extract` and `code_generation` types; stage chaining.
- Public-launch auth: per-identity rate limiting and per-operator enrollment tokens (Sybil closure).
### Security
- Hardened the asker-influenced fetch + upload surface (SSRF redirect checks, blob memory caps).

## [0.1.0] — 2026-06-13
Initial public release — the single-player deep-research engine.
### Added
- `pw research` — multiple local models research the live web as independent analysts; a blind editor
  compiles one cited markdown report. `pw serve` — a local research desk UI.
- Private-document RAG (`pw library add` + `--local`), MCP server (`pw mcp`), and the opt-in network layer
  (`council/net/`) with a live two-country deployment.
- Eval instruments: SimpleQA bench, citation-fidelity, and currency-gap scripts.

[0.4.0]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.4.0
[0.3.0]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.3.0
[0.2.0]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.2.0
[0.1.5]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.5
[0.1.4]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.4
[0.1.3]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.3
[0.1.2]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.2
[0.1.1]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.1
[0.1.0]: https://github.com/wikithoughts/passiveworkers/releases/tag/v0.1.0
