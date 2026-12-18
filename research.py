"""Structured research-bias and event-avoidance hook for both paper engines.

The Research bot posts a daily brief to POST /api/research. The brief is stored
as DATA_DIR/research_brief.json and read fresh on every entry decision, so a new
brief (or a DELETE) takes effect on the next cycle without a restart.

Research can only make the engines more conservative:
* macro_blackouts block NEW entries for a book during a time window.
* avoid_symbols blocks NEW entries for listed symbols.
* symbol_bias can keep (1.0x), shrink (<1.0x) or skip (0.0x) a new entry. Every
  multiplier is clamped to [0.0, 1.0], so research never raises size or any
  stock/crypto risk limit.
Exits, stops, trails, flattens and other position management never consult the
hook.

A missing, corrupt or expired brief (past expires_at, default generated_at +
24h) is a no-op. Every read is wrapped so a research failure can never block or
crash trading.

Every block, shrink or tag is logged as a "research_action" event in the trader
log and appended to research_actions.jsonl next to the brief, so the dashboard
and GET /api/research can show exactly what the engine did according to
Research.
"""
import json
import os
import threading
from datetime import datetime, timedelta, timezone

import config

DEFAULT_TTL = timedelta(hours=24)
BOOKS = ("stocks", "crypto")
BIASES = ("bullish", "bearish", "neutral")
MAX_ACTIONS = 500
RECENT_ACTIONS = 20

_LOCK = threading.Lock()
_CACHE = {"path": None, "mtime": None, "size": None, "brief": None, "error": None}


class ResearchError(ValueError):
    """The posted brief does not match the schema."""


# ---- storage paths ---------------------------------------------------------

def data_dir():
    """DATA_DIR, else the folder holding VIRTUAL_BOOKS_FILE (the /data volume on
    Railway), else /data when it is mounted, else the working directory."""
    explicit = str(os.getenv("DATA_DIR") or "").strip()
    if explicit:
        return explicit
    books = str(os.getenv("VIRTUAL_BOOKS_FILE") or "").strip()
    if books and os.path.dirname(books):
        return os.path.dirname(books)
    if os.path.isdir("/data"):
        return "/data"
    return "."


def brief_path():
    explicit = str(os.getenv("RESEARCH_BRIEF_FILE") or "").strip()
    return explicit or os.path.join(data_dir(), "research_brief.json")


def actions_path():
    explicit = str(os.getenv("RESEARCH_ACTIONS_FILE") or "").strip()
    if explicit:
        return explicit
    return os.path.join(os.path.dirname(brief_path()) or ".", "research_actions.jsonl")


# ---- time helpers ------------------------------------------------------------

def _utcnow():
    return datetime.now(timezone.utc)


def parse_time(value, field="timestamp"):
    """ISO-8601 string to aware UTC datetime. Naive values are read as UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            raise ResearchError(f"{field} is required")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise ResearchError(f"{field} must be ISO-8601, got {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_now(now):
    if now is None:
        return _utcnow()
    if isinstance(now, str):
        try:
            return parse_time(now)
        except ResearchError:
            return _utcnow()
    if isinstance(now, datetime):
        return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return _utcnow()


# ---- symbols -----------------------------------------------------------------

def canon_symbol(symbol):
    """Case-insensitive key. Crypto pairs are normalized to BASE/QUOTE
    (SOLUSD, SOL-USD and sol/usd all become SOL/USD)."""
    raw = str(symbol or "").strip().upper().replace(" ", "")
    if not raw:
        return ""
    try:
        norm = config.normalize_crypto_symbol(raw)
        if norm and config.is_crypto_symbol(norm):
            return norm
    except Exception:
        pass
    return raw.replace("-", "")


def _symbol_keys(symbol):
    key = canon_symbol(symbol)
    keys = {key}
    if "/" in key:
        keys.add(key.replace("/", ""))
        keys.add(key.split("/", 1)[0])  # "SOL" also matches "SOL/USD"
    return {k for k in keys if k}


# ---- schema ------------------------------------------------------------------

def _clamp(value, field, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ResearchError(f"{field} must be a number")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ResearchError(f"{field} must be a number, got {value!r}")
    if num != num:  # NaN
        raise ResearchError(f"{field} must be a number")
    return min(1.0, max(0.0, num))


def _short(value, limit=500):
    text = "" if value is None else str(value)
    return " ".join(text.split())[:limit]


def normalize_brief(payload, now=None):
    """Validate and normalize a posted brief. Raises ResearchError on bad input.

    Multipliers above 1.0 are clamped to 1.0 and below 0.0 to 0.0.
    """
    if not isinstance(payload, dict):
        raise ResearchError("brief must be a JSON object")
    now = _coerce_now(now)
    generated = parse_time(payload["generated_at"], "generated_at") if payload.get("generated_at") else now
    if payload.get("expires_at"):
        expires = parse_time(payload["expires_at"], "expires_at")
    else:
        expires = generated + DEFAULT_TTL
    if expires <= generated:
        raise ResearchError("expires_at must be after generated_at")

    out = {
        "generated_at": _iso(generated),
        "expires_at": _iso(expires),
        "source": _short(payload.get("source") or "research-bot", 80),
        "summary": _short(payload.get("summary"), 1000),
        "macro_blackouts": [],
        "avoid_symbols": [],
        "symbol_bias": {},
    }

    blackouts = payload.get("macro_blackouts") or []
    if not isinstance(blackouts, list):
        raise ResearchError("macro_blackouts must be a list")
    for i, item in enumerate(blackouts):
        if not isinstance(item, dict):
            raise ResearchError(f"macro_blackouts[{i}] must be an object")
        start = parse_time(item.get("start"), f"macro_blackouts[{i}].start")
        end = parse_time(item.get("end"), f"macro_blackouts[{i}].end")
        if end <= start:
            raise ResearchError(f"macro_blackouts[{i}].end must be after start")
        books = item.get("books")
        if books in (None, []):
            books = list(BOOKS)
        if isinstance(books, str):
            books = [books]
        if not isinstance(books, list):
            raise ResearchError(f"macro_blackouts[{i}].books must be a list")
        books = [str(b).strip().lower() for b in books]
        bad = [b for b in books if b not in BOOKS]
        if bad:
            raise ResearchError(f"macro_blackouts[{i}].books has unknown book(s): {', '.join(bad)}")
        out["macro_blackouts"].append({
            "start": _iso(start), "end": _iso(end),
            "label": _short(item.get("label") or "macro event", 200),
            "books": list(dict.fromkeys(books)),
        })

    avoid = payload.get("avoid_symbols") or []
    if not isinstance(avoid, list):
        raise ResearchError("avoid_symbols must be a list")
    for i, item in enumerate(avoid):
        if isinstance(item, str):
            item = {"symbol": item}
        if not isinstance(item, dict):
            raise ResearchError(f"avoid_symbols[{i}] must be an object")
        sym = canon_symbol(item.get("symbol"))
        if not sym:
            raise ResearchError(f"avoid_symbols[{i}].symbol is required")
        row = {"symbol": sym, "reason": _short(item.get("reason") or "avoided by research", 300)}
        if item.get("expires_at"):
            row["expires_at"] = _iso(parse_time(item["expires_at"], f"avoid_symbols[{i}].expires_at"))
        out["avoid_symbols"].append(row)

    bias = payload.get("symbol_bias") or {}
    if not isinstance(bias, dict):
        raise ResearchError("symbol_bias must be an object mapping symbol to bias")
    for sym, item in bias.items():
        key = canon_symbol(sym)
        if not key:
            raise ResearchError("symbol_bias keys must be symbols")
        if isinstance(item, str):
            item = {"bias": item}
        if not isinstance(item, dict):
            raise ResearchError(f"symbol_bias[{sym}] must be an object")
        direction = str(item.get("bias") or "neutral").strip().lower()
        if direction not in BIASES:
            raise ResearchError(f"symbol_bias[{sym}].bias must be bullish, bearish or neutral")
        row = {
            "bias": direction,
            "size_mult": _clamp(item.get("size_mult"), f"symbol_bias[{sym}].size_mult", 1.0),
            "opposing_mult": _clamp(item.get("opposing_mult"), f"symbol_bias[{sym}].opposing_mult", 0.5),
        }
        if item.get("note"):
            row["note"] = _short(item.get("note"), 500)
        out["symbol_bias"][key] = row
    return out


# ---- persistence -------------------------------------------------------------

def save_brief(brief):
    path = brief_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with _LOCK:
        with open(tmp, "w") as f:
            json.dump(brief, f, indent=2)
        os.replace(tmp, path)
    _CACHE.update(path=None)
    return brief


def clear_brief():
    path = brief_path()
    with _LOCK:
        try:
            os.remove(path)
            removed = True
        except FileNotFoundError:
            removed = False
    _CACHE.update(path=None)
    return removed


def load_brief():
    """(brief, error). brief is None when missing or corrupt; never raises."""
    path = brief_path()
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    if _CACHE["path"] == path and _CACHE["mtime"] == st.st_mtime and _CACHE["size"] == st.st_size:
        return _CACHE["brief"], _CACHE["error"]
    brief, error = None, None
    try:
        with open(path) as f:
            raw = json.load(f)
        brief = normalize_brief(raw, now=parse_time(raw.get("generated_at")) if isinstance(raw, dict) and raw.get("generated_at") else None)
    except Exception as e:
        brief, error = None, f"research brief unreadable: {e}"
    _CACHE.update(path=path, mtime=st.st_mtime, size=st.st_size, brief=brief, error=error)
    return brief, error


def active_brief(now=None):
    """The brief if present, valid and not expired; else None."""
    brief, _err = load_brief()
    if not brief:
        return None
    now = _coerce_now(now)
    if now >= parse_time(brief["expires_at"]):
        return None
    if now < parse_time(brief["generated_at"]) - timedelta(hours=1):
        # A brief dated well in the future is not active yet.
        return None
    return brief


# ---- actions log -------------------------------------------------------------

def _log_event(kind, **data):
    try:
        from agent import log
        log(kind, **data)
    except Exception:
        pass


def record_action(action, book, symbol, side, detail, mult=None, qty_before=None, qty_after=None, brief=None):
    row = {
        "ts": _utcnow().isoformat(timespec="seconds"),
        "type": "research_action",
        "action": action,  # blocked | shrunk | tagged
        "book": book,
        "symbol": symbol,
        "side": side,
        "detail": detail,
    }
    if mult is not None:
        row["size_mult"] = round(float(mult), 4)
    if qty_before is not None:
        row["qty_before"] = qty_before
    if qty_after is not None:
        row["qty_after"] = qty_after
    if brief:
        row["brief_generated_at"] = brief.get("generated_at")
        row["source"] = brief.get("source")
    _log_event("research_action", **{k: v for k, v in row.items() if k not in ("ts", "type")})
    try:
        path = actions_path()
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with _LOCK:
            lines = []
            if os.path.exists(path):
                with open(path) as f:
                    lines = f.readlines()
            lines.append(json.dumps(row) + "\n")
            if len(lines) > MAX_ACTIONS:
                lines = lines[-MAX_ACTIONS:]
                tmp = f"{path}.tmp"
                with open(tmp, "w") as f:
                    f.writelines(lines)
                os.replace(tmp, path)
            else:
                with open(path, "a") as f:
                    f.write(json.dumps(row) + "\n")
    except Exception:
        pass
    return row


def recent_actions(n=RECENT_ACTIONS):
    try:
        with open(actions_path()) as f:
            rows = []
            for line in f.readlines()[-n:]:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
            return rows
    except Exception:
        return []


# ---- decisions ---------------------------------------------------------------

def _find_bias(brief, symbol):
    keys = _symbol_keys(symbol)
    for sym, row in (brief.get("symbol_bias") or {}).items():
        if _symbol_keys(sym) & keys:
            return sym, row
    return None, None


def entry_decision(book, symbol, side, now=None):
    """Research verdict for a NEW entry. Never raises.

    side: "long" or "short" (crypto is always long).
    Returns {"allow": bool, "mult": float in [0,1], "action": None|"blocked"|"shrunk"|"tagged",
             "detail": str, "brief": brief or None, "note": str}.
    """
    verdict = {"allow": True, "mult": 1.0, "action": None, "detail": "", "brief": None, "note": ""}
    try:
        now = _coerce_now(now)
        brief = active_brief(now)
        if not brief:
            return verdict
        verdict["brief"] = brief
        book = "crypto" if str(book).lower() == "crypto" else "stocks"
        side = "short" if str(side).lower() in ("short", "sell") else "long"
        label = f"{symbol} {side}"

        for bo in brief.get("macro_blackouts") or []:
            if book in bo.get("books", []) and parse_time(bo["start"]) <= now < parse_time(bo["end"]):
                verdict.update(allow=False, mult=0.0, action="blocked",
                               detail=f"macro blackout '{bo.get('label')}' until {bo['end']}: new {book} entries paused ({label})")
                return verdict

        keys = _symbol_keys(symbol)
        for item in brief.get("avoid_symbols") or []:
            if item.get("expires_at") and now >= parse_time(item["expires_at"]):
                continue
            if _symbol_keys(item.get("symbol")) & keys:
                verdict.update(allow=False, mult=0.0, action="blocked",
                               detail=f"{symbol} is on the research avoid list: {item.get('reason')}")
                return verdict

        sym, row = _find_bias(brief, symbol)
        if not row:
            return verdict
        bias = row.get("bias", "neutral")
        size_mult = min(1.0, max(0.0, float(row.get("size_mult", 1.0))))
        opposing = min(1.0, max(0.0, float(row.get("opposing_mult", 0.5))))
        note = row.get("note") or ""
        verdict["note"] = note
        if bias == "neutral":
            relation, mult = "neutral", size_mult
        elif (bias == "bullish" and side == "long") or (bias == "bearish" and side == "short"):
            relation, mult = "aligned", size_mult
        else:
            relation, mult = "opposing", min(size_mult, opposing)
        mult = min(1.0, max(0.0, mult))
        verdict["mult"] = mult
        suffix = f" ({note})" if note else ""
        if mult <= 0:
            verdict.update(allow=False, action="blocked",
                           detail=f"{label} skipped: research bias {bias} ({relation}), multiplier 0{suffix}")
        elif mult < 1:
            verdict.update(action="shrunk",
                           detail=f"{label} sized at {mult:g}x: research bias {bias} ({relation}){suffix}")
        elif relation == "aligned":
            verdict.update(action="tagged",
                           detail=f"{label} aligns with research bias {bias}{suffix}")
        return verdict
    except Exception as e:  # research must never break trading
        return {"allow": True, "mult": 1.0, "action": None, "detail": f"research hook error: {e}",
                "brief": None, "note": ""}


def apply_stock_entry(symbol, qty, side, now=None):
    """For a stock opening order. Returns (qty, block_reason)."""
    try:
        v = entry_decision("stocks", symbol, "long" if side == "buy" else "short", now)
    except Exception:
        return qty, None
    if not v["brief"]:
        return qty, None
    pos_side = "long" if side == "buy" else "short"
    if not v["allow"]:
        record_action("blocked", "stocks", symbol, pos_side, v["detail"], mult=0.0,
                      qty_before=qty, qty_after=0, brief=v["brief"])
        return qty, f"Research: {v['detail']}"
    if v["mult"] < 1.0:
        try:
            new_qty = int(float(qty) * v["mult"])
        except (TypeError, ValueError):
            return qty, None
        if new_qty < 1:
            detail = f"{v['detail']}; rounds below 1 share"
            record_action("blocked", "stocks", symbol, pos_side, detail, mult=v["mult"],
                          qty_before=qty, qty_after=0, brief=v["brief"])
            return qty, f"Research: {detail}"
        if new_qty < float(qty):
            record_action("shrunk", "stocks", symbol, pos_side, v["detail"], mult=v["mult"],
                          qty_before=qty, qty_after=new_qty, brief=v["brief"])
            return new_qty, None
    if v["action"] == "tagged":
        record_action("tagged", "stocks", symbol, pos_side, v["detail"], mult=1.0,
                      qty_before=qty, qty_after=qty, brief=v["brief"])
    return qty, None


def crypto_entry_block(symbol, now=None):
    """Crypto pre-size check. Returns a block reason or None (logs the block)."""
    v = entry_decision("crypto", symbol, "long", now)
    if v["brief"] and not v["allow"]:
        record_action("blocked", "crypto", symbol, "long", v["detail"], mult=0.0, brief=v["brief"])
        return f"Research: {v['detail']}"
    return None


def crypto_size_mult(symbol, now=None):
    v = entry_decision("crypto", symbol, "long", now)
    return v["mult"] if v["brief"] and v["allow"] else 1.0


def note_crypto_size(symbol, qty_before, qty_after, now=None):
    v = entry_decision("crypto", symbol, "long", now)
    if not v["brief"]:
        return
    if qty_after <= 0:
        record_action("blocked", "crypto", symbol, "long",
                      f"{v['detail'] or 'research shrink'}; rounds below the minimum size",
                      mult=v["mult"], qty_before=qty_before, qty_after=0, brief=v["brief"])
    elif v["action"] == "shrunk":
        record_action("shrunk", "crypto", symbol, "long", v["detail"], mult=v["mult"],
                      qty_before=qty_before, qty_after=qty_after, brief=v["brief"])
    elif v["action"] == "tagged":
        record_action("tagged", "crypto", symbol, "long", v["detail"], mult=1.0,
                      qty_before=qty_before, qty_after=qty_after, brief=v["brief"])


# ---- views -------------------------------------------------------------------

def prompt_block(book="stocks", now=None):
    """Text for the LLM trade-review prompt. Empty string when no brief is active."""
    try:
        now = _coerce_now(now)
        brief = active_brief(now)
        if not brief:
            return ""
        book = "crypto" if str(book).lower() == "crypto" else "stocks"
        lines = [f"Research brief ({brief.get('source')}, expires {brief['expires_at']}):"]
        if brief.get("summary"):
            lines.append(f"- Summary: {brief['summary']}")
        for bo in brief.get("macro_blackouts") or []:
            if book in bo.get("books", []):
                state = "ACTIVE NOW" if parse_time(bo["start"]) <= now < parse_time(bo["end"]) else "scheduled"
                lines.append(f"- Macro blackout ({state}): {bo.get('label')} {bo['start']} to {bo['end']}")
        avoid = [a for a in brief.get("avoid_symbols") or []
                 if not a.get("expires_at") or now < parse_time(a["expires_at"])]
        if avoid:
            lines.append("- Avoid new entries: " + "; ".join(f"{a['symbol']} ({a['reason']})" for a in avoid))
        for sym, row in (brief.get("symbol_bias") or {}).items():
            note = f": {row['note']}" if row.get("note") else ""
            lines.append(f"- {sym} bias {row['bias']} (size {row['size_mult']:g}x aligned, "
                         f"{min(row['size_mult'], row['opposing_mult']):g}x opposing){note}")
        lines.append("Research is enforced in code and can only shrink or skip entries, never enlarge them.")
        return "\n".join(lines)
    except Exception:
        return ""


def status(now=None):
    """Compact view for GET /api/research and /api/state."""
    now = _coerce_now(now)
    try:
        brief, error = load_brief()
    except Exception as e:
        brief, error = None, str(e)
    active = active_brief(now) if brief else None
    out = {
        "present": brief is not None,
        "active": active is not None,
        "expired": bool(brief) and active is None,
        "error": error,
        "summary": (brief or {}).get("summary", ""),
        "source": (brief or {}).get("source"),
        "generated_at": (brief or {}).get("generated_at"),
        "expires_at": (brief or {}).get("expires_at"),
        "active_blackouts": [],
        "avoided_symbols": [],
        "avoided_count": 0,
    }
    if active:
        out["active_blackouts"] = [bo for bo in active.get("macro_blackouts") or []
                                   if parse_time(bo["start"]) <= now < parse_time(bo["end"])]
        out["avoided_symbols"] = [a["symbol"] for a in active.get("avoid_symbols") or []
                                  if not a.get("expires_at") or now < parse_time(a["expires_at"])]
        out["avoided_count"] = len(out["avoided_symbols"])
    out["recent_actions"] = recent_actions()
    return out
