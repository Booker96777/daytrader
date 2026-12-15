# Design system

Source: `static/index.html` on `main` (`a66a4fc`). The dashboard is one HTML file with inline CSS and vanilla JavaScript. There is no build step, framework or CSS library.

## Theme tokens (`:root`)

| Token | Value | Use |
| --- | --- | --- |
| `--bg` | `#0b0f14` | page background, header, tooltips; `<meta name="theme-color">` |
| `--panel` | `#121821` | panel and card background; marker fill |
| `--line` | `#1f2a36` | 1px borders, table and feed row dividers |
| `--text` | `#d8e1ea` | main text |
| `--dim` | `#7a8a9a` | labels, panel titles, secondary text |
| `--green` | `#3ddc97` | gains, wins, running, profit exits, vault amounts |
| `--red` | `#ff5c6c` | losses, errors, halts, LIVE mode pill, CLOSE ALL |
| `--amber` | `#ffb84d` | warnings, crypto book accent, paused, exits |
| `--blue` | `#5aa9ff` | PAPER mode pill, stocks book accent, entry markers, summaries |

One extra hardcoded color: the equity-chart baseline stroke `#4a5a6a`.

## Type

- Fonts from Google Fonts: **JetBrains Mono** (400, 600) and **Inter** (400, 500, 600).
- Body: `14px/1.45 Inter, system-ui, sans-serif`. Numbers, titles, pills, tables and feeds use `--mono`.
- `h1` DAYTRADER: `600 14px` mono, letter-spacing `.08em`.
- Panel titles (`h2`): `600 11px` mono, `--dim`, letter-spacing `.1em`, uppercase in the markup.
- Hero equity `.hero .big`: `600 36px` mono (30px under 520px). Book card `.big`: `600 30px` mono.
- Values `.v`: `600 18px` mono; `15px` inside book cards. Chart current equity `.eqnow`: `600 20px` mono.
- Labels `.k`: `12px` `--dim`. Tables: `12px` mono. Pills and tags: `600 10px` mono. Chart axis: `11px` mono.

## Spacing and layout

- Header: padding `12px 16px`, gap `8px`, sticky, bottom border `1px solid var(--line)`.
- Main: CSS grid, `repeat(auto-fit, minmax(320px, 1fr))`, gap `12px`, padding `12px 16px 32px`, max-width `1280px`, centered. `.wide` spans all columns.
- Panels (`.panel`) and book cards (`.bookcard`): background `--panel`, `1px solid var(--line)`, `border-radius: 10px`, padding `14px`.
- Book cards have a `3px` top border: blue for stocks, amber for crypto.
- Stat grids (`.grid`): `auto-fill, minmax(120px, 1fr)` (110px in book cards), gap `12px 16px`.
- Two-column book rows (`.books`) collapse to one column under 760px. Under 520px the feed rows restack.
- Charts: combined equity SVG height `180px`; per-book equity SVG height `200px`.

## Components

- **Pills** (`.pill`): rounded (`99px`), `1px solid currentColor`, colored text. Mode, market, stocks agent, crypto engine status.
- **Buttons**: transparent background, `6px` radius, `600 11px` mono, outline in their color, fill on hover. CLOSE ALL red, CLOSE CRYPTO amber, RESUME CRYPTO green.
- **Tabs** (`.tabs button`): `1px solid var(--line)`, `5px` radius; active `.on` uses `--text` and `--dim` border.
- **Color classes**: `.up` green, `.down` red; `.c-*` color helpers.
- **Tables**: right-aligned numbers, first column left, rows separated by `1px` top border `--line`.
- **Feed rows** (`.ev`): time, tag, body. Tag colors: trades and fallbacks green; blocked, halted, error red; summary and setup P&L blue; flatten, declined, stops, targets, trails, paused amber; thoughts and starts dim.
- **Charts**: SVG line, green when at or above the baseline, red below, gradient fill fading to transparent (`.25` to `0` opacity), dashed baseline. Per-book charts add markers: entry = hollow blue ring, profit exit = green dot, loss exit = red dot, a pulsing live dot, crosshair tooltip.
- **Error banner** `#err`: red outline box.

## Pending: PR #12 (open, not merged)

PR #12 (branch `dashboard-visual-upgrades`) proposes visual-only changes. They are **not** on `main`. If it merges, update this file.

- Hero combined P&L at the top with an odometer-style count-up, large `clamp(36px, 8.5vw, 60px)` mono figure, green or red with a soft text glow, and a stat row (trades, wins, losses, win %).
- Last-12-trades dot grid (4 columns) of green win and red loss dots, newest outlined.
- Pipeline status strip with one lane per book and stage boxes mapped to real modules (stocks: data + signals, AI decision, risk gate, executor, exit manager, setup P&L; crypto: same without the AI stage), lit from idle to active from the feed. Backed by a new read-only `pipeline.py`.
- Plain-language signal line of the latest decision.
- Equity chart polish: glow on the line and markers.
- Solid WIN / LOSS badges in the closed-trades table (green or red fill, dark text).
- Faint scrolling ticker tape of watched symbols under the header.
- Thin low-opacity borders: `--edge: rgba(122,138,154,.18)`, `--edge-hi: rgba(122,138,154,.32)`; subtle glows on active pills and buttons; no heavy shadows.
