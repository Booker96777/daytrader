# Code style

Conventions the code on `main` actually follows.

## Python

- Flat layout: one module per concern at the repo root, `tests/` for tests, `static/` for the page.
- Every module starts with a docstring saying what it does and its limits (for example "No broker imports", "never touches cash"). Classes and most public functions have short docstrings.
- Comments explain *why* (a past bug, a broker quirk, a timezone trap), not what the line does.
- `snake_case` for functions and variables, `UPPER_CASE` for settings and constants, leading underscore for private helpers.
- Almost no type hints (only `llm.py` uses a few). Match the surrounding file.
- Settings are read only in `config.py` (books settings in `virtual_books.py`); other modules import `config`. New settings get an env var, a default, and a commented line in `.env.example`.
- Times: ET via `zoneinfo.ZoneInfo("America/New_York")` for trading days; compare clock values through `clocks.as_time()`.
- Errors: trading loops catch exceptions per cycle, log them with `log("error", ...)` or `log("crypto_error", ...)`, and keep running. Tool errors are returned to the model as `{"error": ...}`. Optional dashboard data (charts, setup P&L) never fails the whole payload.
- Persistence: atomic JSON writes (`.tmp` then `os.replace`).
- Percent settings are plain numbers in percent (`0.20` means 0.20%).
- Keep `market.py` and `crypto_market.py` free of broker imports so the backtester can reuse them.
- No formatter or linter is configured in the repo. Lines are not strictly capped (some exceed 100 characters). Keep diffs small and in the style of the file.

## Front end

- One file, `static/index.html`: inline `<style>`, inline `<script>`, no framework, no build.
- Colors come from the `:root` variables; reuse existing classes (`.panel`, `.pill`, `.k`, `.v`, `.up`, `.down`).
- Escape dynamic text with the existing `esc()` helper before putting it in HTML.
- Keep the 10-second refresh and phone layouts (760px and 520px breakpoints) working.

## Tests

See [TESTING.md](TESTING.md).
