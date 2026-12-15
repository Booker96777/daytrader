# Design system

Source: `static/index.html` on `main` (`713f099`, after PR #12 and PR #13). The dashboard is one HTML file with inline CSS and vanilla JavaScript. There is no build step, framework or CSS library.

## Theme tokens (`:root`)

| Token | Value | Use |
| --- | --- | --- |
| `--bg` | `#0b0f14` | page background, header, tooltips; `<meta name="theme-color">` |
| `--panel` | `#121821` | panel and card background; marker fill |
| `--line` | `#1f2a36` | table, feed and sweep row dividers, tooltips; panel, card, header and tab borders are overridden to `--edge` (see PR #12 below) |
| `--text` | `#d8e1ea` | main text |
| `--dim` | `#7a8a9a` | labels, panel titles, secondary text |
| `--green` | `#3ddc97` | gains, wins, running, profit exits, vault amounts |
| `--red` | `#ff5c6c` | losses, errors, halts, LIVE mode pill, CLOSE ALL |
| `--amber` | `#ffb84d` | warnings, crypto book accent, paused, exits |
| `--blue` | `#5aa9ff` | PAPER mode pill, stocks book accent, entry markers, summaries |
| `--edge` | `rgba(122,138,154,.18)` | 1px low-opacity borders on panels, book cards, header, tabs, tape, pipeline boxes, signal line |
| `--edge-hi` | `rgba(122,138,154,.32)` | border of the active tab |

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

- Header: padding `12px 16px`, gap `8px`, sticky, bottom border (now `1px solid var(--edge)`).
- Main: CSS grid, `repeat(auto-fit, minmax(320px, 1fr))`, gap `12px`, padding `12px 16px 32px`, max-width `1280px`, centered. `.wide` spans all columns.
- Panels (`.panel`) and book cards (`.bookcard`): background `--panel`, `1px solid var(--line)` (now `1px solid var(--edge)`), `border-radius: 10px`, padding `14px`.
- Book cards originally had a `3px` top border (blue for stocks, amber for crypto); PR #12 replaced it with a `1px` accent top border.
- Stat grids (`.grid`): `auto-fill, minmax(120px, 1fr)` (110px in book cards), gap `12px 16px`.
- Two-column book rows (`.books`) collapse to one column under 760px. Under 520px the feed rows restack.
- Charts: combined equity SVG height `180px`; per-book equity SVG height `200px`.

## Components

- **Pills** (`.pill`): rounded (`99px`), `1px solid currentColor`, colored text. Mode, market, stocks agent, crypto engine status.
- **Buttons**: transparent background, `6px` radius, `600 11px` mono, outline in their color, fill on hover. CLOSE ALL red, CLOSE CRYPTO amber, RESUME CRYPTO green.
- **Tabs** (`.tabs button`): `1px solid var(--line)` (now `--edge`), `5px` radius; active `.on` uses `--text` and `--dim` border.
- **Color classes**: `.up` green, `.down` red; `.c-*` color helpers.
- **Tables**: right-aligned numbers, first column left, rows separated by `1px` top border `--line`.
- **Feed rows** (`.ev`): time, tag, body. Tag colors: trades and fallbacks green; blocked, halted, error red; summary and setup P&L blue; flatten, declined, stops, targets, trails, paused amber; thoughts and starts dim.
- **Charts**: SVG line, green when at or above the baseline, red below, gradient fill fading to transparent (`.25` to `0` opacity), dashed baseline. Per-book charts add markers: entry = hollow blue ring, profit exit = green dot, loss exit = red dot, a pulsing live dot, crosshair tooltip.
- **Error banner** `#err`: red outline box.

## Visual upgrades from PR #12 (merged)

Merged into `main` as `713f099`. These are current.

- **Thin borders and glow**: panels, book cards, header, tabs and new components use `1px solid var(--edge)`. Book cards now have a `1px` top border at 60% of their accent color (blue for stocks, amber for crypto) with a faint top gradient (`rgba(accent,.07)` fading out by 56px), replacing the old `3px` top border. Active tabs, green/blue/amber pills and hovered control buttons get a soft glow (`box-shadow` of 8 to 12px with negative spread). No heavy shadows.
- **Ticker tape** (`.tape`): a faint strip under the header listing the stock watchlist (blue symbols) and crypto watchlist (amber symbols) in `11px` mono at `.55` opacity, edges faded with a mask. Held symbols show their unrealized P&L %. It scrolls over `max(40, symbols * 3.2)` seconds, pauses on hover, and is hidden from screen readers (`aria-hidden`).
- **Hero P&L** (`.pnlhero`, top of `<main>`): title `COMBINED P&L · STOCKS + CRYPTO` with the note "closed trades: last 30 days". The big figure is `books.combined.total_pnl`; if the virtual books are unavailable it falls back to the Alpaca account's day P&L with the title `ACCOUNT P&L TODAY`. The figure is green when positive, red when negative, with a matching soft radial glow in the panel corner.
  - **Odometer** (`.odo`): `600 clamp(36px, 8.5vw, 60px)` mono, tabular numbers, soft text glow. Each digit is a rolling column (`.9s` ease). The first paint counts up from zero, and later changes roll only the digits that changed.
  - Subline: today, total on the base, and the vault if it is above zero.
  - **Stat row**: TRADES, WINS, LOSSES, WIN % from `stats.all_time` (last 30 days), values `20px`.
  - **Last-12 dot grid** (`.dots`): 4 columns of `20px` dots (`22px` under 760px). Green is a win, red is a loss (a P&L of zero counts as a loss), empty slots are dim, and the newest is outlined. Order is oldest to newest, with the newest at the bottom right.
- **Pipeline strip** (`#pipePanel`): one lane per book. Stocks: DATA + SIGNALS, AI DECISION, RISK GATE, EXECUTOR, EXIT MANAGER, SETUP P&L. Crypto: the same without AI DECISION. Boxes are joined by `›` arrows, have `8px` radius and `1px` `--edge` borders, and show ACTIVE or IDLE, the last event in plain words, and its age plus count in the past hour. A stage is lit (`.on`) if its last event is within 10 minutes. Active colors are blue by default, red for the risk gate, green for the executor and amber for the exit manager. A new event plays a short ring animation (`.fresh`). Data comes from the `pipeline` key of `/api/state`.
- **Signal line** (`.sigline`): `>` plus the latest bot decision in plain language, colored by tone (good green, bad red, warn amber, info text), then the book and age, and a blinking cursor.
- **WIN / LOSS badges** (`.badge`): a new Result column in the closed-trades table. Solid green WIN or red LOSS fill, dark (`--bg`) `700 10px` mono text, `4px` radius. A trade with P&L of zero shows LOSS.
- **Equity chart polish**: each per-book chart line is one color for the period, green if the last equity is at or above the baseline and red otherwise, with a soft glow filter. The gradient fill goes from `.34` opacity at the line's average height down to `0` at the bottom. Trade markers get a small drop-shadow glow. The dashed baseline is at `.7` opacity.
- **Responsive and motion**: under 760px, pipeline lanes wrap to two boxes per row and the arrows hide. `prefers-reduced-motion: reduce` stops the tape, odometer, pipeline and cursor animations.
