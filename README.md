# TokenStep for Windows

TokenStep turns your AI token usage into a daily "step ring" — like a step counter,
but for AI coding. It lives in the Windows **system tray**, shows today's progress
toward a token goal, and keeps a local history dashboard.

<p align="center">
  <img src="TokenStep-screenshot.png" alt="TokenStep today share card: today's tokens vs daily goal, completion %, and cumulative / active / on-target stats" width="540">
</p>

This is the Windows port of the macOS TokenStep menu-bar app. It reuses the same
cross-platform collector logic and matches the same data format, so the two stay
in sync conceptually. **Kept in sync through macOS v0.1.48**; v0.1.49 is a
Windows-specific packaging change; v0.1.50 (Cursor / Grok Build usage, estimated)
and v0.1.51 (WorkBuddy usage) are Windows-only features.

> **Credit & thanks:** This is a community **Windows port** of
> [TokenStep](https://github.com/Backtthefuture/TokenStep) (macOS) by **AI产品黄叔
> (Chaoqiang Huang)** — thank you for the original app and the "每天一个亿" idea 🙌
> Licensed under MIT; the original copyright and license are retained. Not affiliated
> with or endorsed by the original author.

## Download

Grab the latest **`TokenStep-<version>-win64.zip`** from
[Releases](https://github.com/jsun2020/TokenStep-Windows/releases), unzip, and run
**`TokenStep\TokenStep.exe`** — no install, no Python required. (The .exe is unsigned, so
Windows SmartScreen may warn on first run: **More info → Run anyway**.)

Keep the `TokenStep` folder together: the exe loads its runtime from the `_internal`
folder beside it. Move or copy the whole folder, not just the .exe.

> **Updating from 0.1.48 or earlier:** 0.1.49 changed the package from a single .exe to a
> folder, and older versions' auto-update can only replace a single file. Download the zip
> once by hand and run the new `TokenStep\TokenStep.exe`; your history in
> `%APPDATA%\TokenStep` is untouched, and auto-update works normally from 0.1.49 on.

## What's new (synced from macOS)

- **0.1.52** *(Windows-only)* — **Add up several computers; monthly and yearly totals.**
  Tray menu 导出用量数据 / 导入其他电脑数据 / 导出月度/年度报表(CSV); the dashboard
  has yearly and monthly tables over all devices (the rest of the page, the tray and
  the share cards stay this computer only). Export on computer B, import on computer
  A. Re-importing is safe: data is kept per device, a date keeps the larger reading,
  and A's own data inside a file is ignored. Only dates, tool names, token counts,
  estimated cost and the computer name are written to the file. Command line:
  `--export FILE`, `--import FILE...`, `--report [FILE.csv]`, `--remove-device ID`.
  Limits: if two computers count the *same* logs (a synced `.claude` / `.codex`
  folder, or a copied `%APPDATA%\TokenStep`), that usage is counted twice; dates are
  each computer's local dates.
- **0.1.51** *(Windows-only)* — **WorkBuddy joins the step count — with real numbers.**
  Unlike Cursor / Grok Build, WorkBuddy (CodeBuddy-based) writes the provider's own
  usage block next to every model response in
  `~/.workbuddy/projects/<project>/<session>.jsonl`, so nothing is estimated: input
  (cache included), output, cached-read and reasoning tokens are read as reported.
  `prompt_tokens` already contains the cached part and `completion_tokens` the
  reasoning, the same convention as Codex, so the total is input + output with no
  double counting. Only one line per response carries usage; the response's
  `messageId` is the dedup key, applied across files too, so a forked session that
  replays old lines cannot count twice. Cost uses the shared pricing table (the
  `glm` rate by default; edit `pricing.json` for the models you use). Shown in its
  own orange colour in the chart, the per-client list, the daily table and the data
  sources; switch it off in Settings ("统计 WorkBuddy"). History already recorded
  is kept when you turn it off.
- **0.1.50** *(Windows-only)* — **Cursor and Grok Build join the step count — as
  estimates.** Neither app records real per-request token usage on disk (Cursor's own
  `tokenCount` fields are all zero and its dashboard API needs a DPoP-bound token that
  cannot be replayed; Grok Build keeps only the conversation and a few context-window
  snapshots), so TokenStep measures what *is* there: the full conversation stored in
  `~/.grok/agent-host-daemon/sessions/*/session.sqlite`, the one host both agents use.
  The session's `origin` tells the two apps apart (`migrated-from-renderer-*` = Cursor,
  `host-native` = Grok Build), so nothing is counted twice.
  How the number is built: every assistant message is one model call; call *k* of *N*
  is assumed to have re-sent the fixed prompt (system + tools + skills, **measured** from
  the context-window snapshot in the same file, ~29k by default) plus the first *k/N* of
  the conversation, capped at the 300k context window. Text is counted at 4 ASCII chars
  or 1 non-ASCII char per token; hidden reasoning is not counted. A session has no
  per-message clock, so its total is spread over the prompts that carry a `<timestamp>`
  tag. Treat the result as an order-of-magnitude figure, not a bill: it is labelled
  *(估算)* in the dashboard and the data-source list, shows in its own blue / purple
  columns, and can be switched off in **Settings → 统计 Cursor / Grok Build**. Only
  counts are stored — conversation text is measured and discarded, never kept or
  uploaded. Because daily history is a high-water mark (0.1.44), turning it off later
  does not erase days already recorded.

- **0.1.49** — **TokenStep starts about 15x faster.** The app used to ship as one
  self-extracting .exe, which unpacked its entire 32 MB payload into `%TEMP%` on every
  single launch — 1,641 files, each one inspected by endpoint security. That took
  **15–17 seconds** before the tray icon could even appear, and *none* of it was doing
  any actual work: the same collection from plain Python took 1 second. The app now ships
  as a folder that loads in place, so startup is **~1.0 second** — the floor, with the
  unpacking gone entirely. The download is the same size (~32 MB); the extracted folder is
  larger, which is the whole trade. Auto-update now replaces the entire app folder, and
  rolls back to the previous version if anything goes wrong mid-swap.

- **0.1.48** — Synced with the macOS 0.1.46–0.1.48 line: **the tray got much cheaper
  to leave running.** Until now every refresh re-read all of your Codex and Claude Code
  logs from scratch — on this developer's machine, 455 files and ~5.5 seconds of work,
  every 60 seconds, whether or not a single token had been logged. TokenStep now records
  what your logs looked like when it last collected, and a refresh that would produce the
  same numbers is skipped after a ~0.2s check instead (**~30x cheaper**, measured). When
  something *has* changed, the expensive per-file content check is skipped in favour of
  size + modification time as long as a recent checkpoint vouches for them, which cuts a
  real collection from 6.4s to 2.7s — verified to produce a **byte-identical** snapshot.
  A full, thorough re-read still happens at least once a day, at startup, and whenever
  you refresh by hand. **The refresh interval now means "how fresh the numbers are when
  you look":** opening the dashboard refreshes if the snapshot is older than your setting,
  while the unattended background loop is floored at 15 minutes on AC power and 30 minutes
  on battery or battery saver — so a tray nobody is watching stops waking the disk every
  minute. Changing a setting or editing `config\pricing.json` still takes effect right
  away. The rest of the macOS line (the Agent usage rank card and WorkBuddy source in the
  popover) is native-UI and experimental-source work that doesn't apply to this tray port.
- **0.1.45** — Synced with the macOS 0.1.43–0.1.45 line, **collector parity**.
  **Codex token counts are recalibrated.** Codex writes a *running total* for each
  session; TokenStep used to add up the per-turn `last_token_usage` numbers instead,
  which drifts from the session's own totals whenever an event repeats, the counter
  restarts, or a subagent thread inherits its parent's totals. It now takes the
  difference between consecutive running totals, skips the "context window" marker
  events, and only counts a restart when the log corroborates it — so a forked
  subagent no longer re-counts everything its parent had already used. On upgrade the
  Codex history is recomputed once (on this developer's data: **-0.56%**); Claude Code
  days are untouched, and the 0.1.44 high-water-mark protection still guards every
  source whose logs have since rotated away. **Cached input is no longer counted or
  billed twice:** input tokens are now normalised to one meaning across sources
  (inclusive of cache reads/writes), which also corrects CC Switch proxy rows for
  Codex/Gemini traffic, where the cached portion was already inside the reported
  input. **Corrected Claude Opus cost estimate** ($5/$25 per 1M in/out, cache
  $6.25/$0.5 — was $15/$75/$18.75/$1.5); your `config\pricing.json` is migrated
  automatically unless you edited those rates yourself. **Fewer wrong dedup matches:**
  a CC Switch row is only treated as a duplicate of a native log record when they
  share a request id, or share a session *and* match on time/model/tokens — matching
  token counts alone used to be enough, which could delete genuinely concurrent
  requests. Ambiguous matches are now left alone. The rest of the macOS line (Agent
  activity views, Token Island polish, quota-refresh fixes) is native-UI only and
  doesn't apply to this tray port.
- **0.1.44** *(Windows-only)* — **Lifetime stats no longer shrink.** Cumulative tokens,
  active days, and goal-met (达标) days are now monotonic. TokenStep rebuilds its snapshot
  from whatever AI logs are *currently* on disk each refresh; as Claude Code / Codex
  sessions rotate or expire (and if the CC Switch proxy DB is cleared), past days used to
  lose tokens — so 累计 and 达标天数 could drift *down* over time even as 活跃天数 rose.
  The collector now keeps a per-day **high-water-mark** against the last saved snapshot
  (a past day's usage can't un-happen; today's row still grows normally), so those counters
  only ever go up. Note: this preserves history from now on — totals already eroded before
  upgrading can't be recovered (no historical backup existed).
- **0.1.43** *(Windows-only)* — **Yesterday AI Rhythm share card**, ported from the
  macOS 0.1.42 rhythm card. The tray gains **复制昨日节奏图** and **保存昨日节奏图…**:
  TokenStep buckets yesterday's tokens into 24 hourly slots, classifies the day's
  shape (双峰推进型 / 夜间 Agent 型 / 一波流型 / 碎片推进型 …), and renders a dark neon
  card with a glowing usage wave, the peak hour/value, yesterday's total, and the
  active-hours / night-share / longest-streak metrics. Data already collected (per-record
  timestamps) — no new sources, still 100% local. SF Symbols are redrawn as Pillow glyphs.
- **0.1.42** — Synced with the macOS 0.1.32–0.1.42 line, **collector parity**.
  **No more double-counting across native logs and the CC Switch proxy:** if you
  route Claude Code or Codex through the [CC Switch](https://github.com/farion1231/cc-switch)
  proxy, the same request used to be counted twice — once from the native JSONL log
  and once from the proxy database. TokenStep now matches them up (by request id, or
  by close timestamp + model + token counts) and keeps a single copy, carrying over
  the proxy's real billed cost. Gemini-via-proxy has no native source, so it is still
  counted. **Archived Codex sessions are no longer counted:** `~/.codex/archived_sessions`
  can hold restored logs with rewritten timestamps that inflated totals; only live
  sessions count now. (One-time cache rebuild on first run.) The other macOS changes in
  this line — Token Island popover polish and the new-user menu-bar default — are
  native-UI only and don't apply to this tray port; the rhythm share card is ported
  separately in **0.1.43** below.
- **0.1.32** — Synced with the macOS 0.1.29–0.1.32 line, **collector parity**.
  **More accurate Claude Code counts:** Claude Code logs each part of one response
  (thinking, text, every tool call) on its own line sharing one `message.id`.
  TokenStep now keeps a single record per response — preferring the completed one —
  instead of counting each line, so Claude totals no longer double-count multi-part
  replies. (One-time cache rebuild on first run.) The macOS-only fixes in this line
  — the autostart "drag to Applications" guard and the collector-subprocess timeout
  / sqlite-pipe hang fix — don't apply on Windows: the collector runs in-process and
  reads SQLite directly, with no helper subprocess to hang.
- **0.1.29** *(Windows-only)* — **Retain-all-history option.** By default refreshes
  skip log files older than your history window (default 180 days) for speed, so
  cumulative (累计) reflects roughly the last 6 months. Turn on **保留全部历史记录** in
  Settings to scan every log and keep all-time cumulative totals (slower on large
  log sets). Off by default.
- **0.1.28** — Synced with the macOS 0.1.15–0.1.28 line, **collector parity**. New
  **CC Switch Proxy** data source: if you route Claude/Codex/Gemini through the
  [CC Switch](https://github.com/farion1231/cc-switch) local proxy, its logged token
  usage is now counted too (read-only from `cc-switch.db`; the reader adapts to the
  installed schema). Refreshes also skip log files older than your history window
  (default 180 days) for faster collection on large histories. *Platform differences,
  on purpose:* the macOS-native UI added in this range — Token Island, the redesigned
  settings, share scorecards, and multilingual localization — is **not** ported; the
  Windows port keeps its tray + HTML dashboard and green identity.
- **0.1.15** — **In-app auto-update** (parity with macOS). When a newer release is
  found, the tray's *立即更新* downloads the win64 zip, verifies its **SHA-256** (when
  the release publishes one), swaps the portable app folder via a small helper,
  and relaunches — no manual unzip/replace. It asks before downloading by default
  (toggle: 下载前先询问) and you can require a verified checksum (仅安装校验通过的版本).
  Running from source instead of the built .exe falls back to opening the download page.
- **0.1.14** — Synced with the macOS 0.1.8–0.1.14 line. The collector cache format
  is bumped (a one-time re-parse on first launch), the settings file now round-trips
  the macOS **theme** field for cross-platform compatibility, and the macOS
  duplicate-instance guard (0.1.8) is already covered here by the Windows
  single-instance mutex. *Platform difference, on purpose:* the macOS theme-color
  palettes (ocean/violet/amber/graphite) are **not** ported — Windows keeps the green
  brand identity.
- **0.1.7** — Share-card screenshot. The tray gains **复制今日截图** and
  **保存今日截图…**: TokenStep renders a branded "今日" stats card (logo, step-ring,
  今日完成 %, 消耗/本月均值, 累计/活跃/达标) and copies it to the clipboard or saves
  it as a PNG, so you can share your AI step-count to the community. (`--screenshot
  [path]` also available from the CLI.)
- **0.1.5** — Refreshed brand icon (circular base, ring + 3×3 contribution-green
  token grid), carried into the portable .exe. Dashboard brought to parity with the
  macOS "今日" view: a today step-ring hero (today vs daily goal, completion %,
  消耗金额 / 本月均值), a stat strip with 达标天数, and a daily-goal line on the
  30-day chart.
- **0.1.4** — Accurate OpenAI per-part pricing for Codex GPT-5.5 ($5 / $0.5 cached /
  $30 per 1M) and GPT-5.4 ($2.5 / $0.25 / $15). Affects cost estimates only, not
  token counts.
- **0.1.3** — Incremental collector cache (per-file, keyed by size + mtime): only
  changed logs are re-parsed, so a refresh over hundreds of MB of logs drops from
  ~8s to under 1s. Plus startup update checking (see below).
- Codex daily attribution is JSONL-first (per-event timestamps → correct per-day
  numbers), already the behaviour of this port's collector.

## What it tracks

- **Claude Code** — usage metadata from `~/.claude/projects/**/*.jsonl`
- **Codex** — token metadata from `~/.codex/sessions/**/*.jsonl` (SQLite fallback)
- **CC Switch Proxy** — per-request token counts from the CC Switch proxy log
  (`~/.cc-switch/cc-switch.db`, also checked under `%APPDATA%`), when present
- **WorkBuddy** — real per-response usage from `~/.workbuddy/projects/**/*.jsonl`
  (0.1.51, can be switched off in Settings)

On Windows, `~` is your user folder (e.g. `C:\Users\<you>`), so these are exactly
the same locations the agents already write to.

> **Privacy:** For Codex, Claude Code, CC Switch and WorkBuddy, TokenStep only reads usage
> *metadata* — date, model, client name, and token counts. The one exception is the
> estimated Cursor / Grok Build source (0.1.50, can be switched off in Settings):
> those apps keep no usage records, so it measures the *length* of the locally stored
> conversation and keeps only the resulting counts. Nothing — code, prompts, or
> conversation text — is ever stored by TokenStep or uploaded. All data stays on your
> machine.

## Features

- **Tray progress ring** — a live icon that fills clockwise as you approach the
  daily goal (default 1 亿 / 100M tokens).
- **Tray menu** — today's AI steps, goal %, estimated cost, and active days.
- **HTML dashboard** — daily bars, per-client and per-model breakdowns, and a
  day-by-day table. Opens in your browser.
- **Settings dialog** — daily goal, refresh interval (manual / 1 / 5 / 15 min),
  and autostart-at-login.
- **Energy-aware refresh** — the interval is a *freshness target*: opening the
  dashboard refreshes when the snapshot is older than it, while the unattended
  background loop is floored at 15 min on AC / 30 min on battery or battery saver.
  Refreshes that would produce the same numbers are skipped outright.
- **Share-card screenshot** — 复制今日截图 / 保存今日截图… render a branded "今日"
  stats card (PNG) to the clipboard or a file, for sharing to the community.
- **Rhythm share card** — 复制昨日节奏图 / 保存昨日节奏图… render a dark neon "昨日 AI
  节奏" card: yesterday's hourly usage wave, the day's pattern, peak hour, and the
  active-hours / night-share / longest-streak metrics.
- **Autostart** — optional launch on login via the Windows Run registry key.
- **Auto-update** — on launch (toggle: 启动时检查更新) and via the tray's
  *检查更新* item, it checks GitHub Releases. If a newer version exists, the built
  .exe can **download, verify (SHA-256), install, and relaunch** itself from the
  tray's *立即更新* (asks first by default; 下载前先询问 / 仅安装校验通过的版本
  toggles). When run from source it instead opens the download page.
- **Local storage** — everything under `%APPDATA%\TokenStep`.

## Requirements

- Windows 10/11
- Python 3.10+ with `pystray` and `Pillow` (`tzdata` recommended for accurate
  timezone bucketing)

```powershell
python -m pip install -r requirements.txt
```

## Run (development)

```powershell
.\run.ps1
```

This launches the tray app with `pythonw.exe` (no console window). Look for the
green ring icon in the system tray (you may need to expand the tray overflow `^`).

One-shot data refresh without the UI (handy for testing):

```powershell
python tokenstep_app.py --collect
```

It prints `collection: unchanged` and does no work when no log has moved since the
last run. Add `--force` to re-read everything regardless.

## Build a portable EXE

```powershell
.\build.ps1
```

Produces a windowed `dist\TokenStep\TokenStep.exe` plus its `_internal` runtime, and
packages both into `dist\TokenStep-<version>-win64.zip`. No Python install is required on
the target machine. Double-click the exe, or drop a shortcut in `shell:startup` (or enable
**开机自启** in Settings) to run at login.

The build deliberately uses PyInstaller's `--onedir` rather than `--onefile`: a onefile
exe re-unpacks its whole payload into `%TEMP%` on every launch, which measured 15–17 s
per start on a machine with endpoint security, against ~1.0 s for onedir. `build.ps1`
reads the finished zip back and fails if `TokenStep/TokenStep.exe` or `_internal` is
missing, so a package that could not start never ships.

## Data locations

| Path | Purpose |
|------|---------|
| `%APPDATA%\TokenStep\data\usage.json` | aggregated usage snapshot |
| `%APPDATA%\TokenStep\dashboard.html`  | generated dashboard |
| `%APPDATA%\TokenStep\config\settings.json` | daily goal, interval, history, timezone, update prefs |
| `%APPDATA%\TokenStep\config\pricing.json`  | editable cost estimates |
| `%APPDATA%\TokenStep\cache\collector-cache.json` | per-file parse cache (safe to delete) |
| `%APPDATA%\TokenStep\cache\collection-checkpoint.json` | what the logs looked like at the last collection, so unchanged refreshes can be skipped (safe to delete) |
| `%APPDATA%\TokenStep\logs\tokenstep.log`   | error log |

## Settings

`settings.json` matches the macOS app:

```json
{
  "daily_goal_tokens": 100000000,
  "refresh_interval_seconds": 60,
  "history_days": 180,
  "timezone": "Asia/Shanghai",
  "auto_update_enabled": true,
  "ask_before_downloading_updates": true,
  "require_verified_updates": true,
  "skipped_update_version": null,
  "retain_all_history": false
}
```

`retain_all_history` is Windows-only: `false` (default) skips log files older than
`history_days` for faster refreshes; `true` scans everything for all-time totals.

Cost estimates are approximate (edit `pricing.json`) and are **not** a bill.

## Notes

- **Leaderboard / ranking** is intentionally left out of this first version: it is
  **local-only** for now. The snapshot in `usage.json` is a clean, stable shape to
  POST to a shared backend later — when the group's leaderboard API is known, add
  an uploader that sends `totals` + `daily` (no content) on each refresh.
- Timezone defaults to `Asia/Shanghai`. Windows lacks the IANA tz database; install
  `tzdata` for exact named-zone handling, otherwise it falls back to UTC+8.
