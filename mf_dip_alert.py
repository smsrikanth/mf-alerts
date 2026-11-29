"""
Mutual fund dip alert for multiple schemes.
For each scheme, checks NAV drop over 7/15/30 days and sends a Telegram alert
if any drop >= threshold. Each scheme has its own cooldown.
One scheme failing does not stop the others.
After every run, a status summary of ALL schemes (alert sent / in cooldown /
no trigger) is also sent to Telegram.

Setup:
  pip install requests
  export TG_TOKEN="<bot token from @BotFather>"
  export TG_CHAT_ID="<your chat id>"

Exit codes: 0 = all schemes processed, 1 = at least one scheme failed.
"""

import os
import sys
import json
import time
import logging
import datetime as dt

import requests

# Schemes are read from schemes.json (same folder as this script).
# Each entry: {"code": "120503", "buy_amount": 10000, "cooldown": 30,
#               "threshold": -5.0}                      <- one threshold, windows 7/15/30
#   or          "thresholds": {"60": -6, "90": -8, "180": -10, "365": -12}  <- per window
# Only "code" is required. If "thresholds" is given, ONLY those windows are checked
# (add "7", "15", "30" keys too if you want the short windows as well).
SCHEMES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemes.json")


def _env_threshold(default=-5.0):
    """MF_DIP_THRESHOLD env var, e.g. "5" or "-5" (both mean a 5% drop)."""
    raw = os.environ.get("MF_DIP_THRESHOLD", "").strip()
    if not raw:
        return default
    try:
        return -abs(float(raw))
    except ValueError:
        logging.getLogger("mf_dip_alert").error(
            "Invalid MF_DIP_THRESHOLD %r, using default %s", raw, default
        )
        return default


DEFAULT_THRESHOLD = _env_threshold()
DEFAULT_COOLDOWN_DAYS = 15
WINDOWS = (7, 15, 30)  # default windows when a scheme has no "thresholds"
RETRIES = 3
BACKOFF_SECONDS = 5
TELEGRAM_LIMIT = 3500  # Telegram max is 4096 chars; stay well under
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mf_state.json")

STATUS_LABEL = {
    "alert": "ALERT SENT",
    "cooldown": "TRIGGERED, IN COOLDOWN",
    "no_trigger": "No trigger",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mf_dip_alert")


class DataError(Exception):
    """NAV data missing, malformed or insufficient."""


class AlertError(Exception):
    """Alert could not be delivered."""


def load_schemes():
    try:
        with open(SCHEMES_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise DataError(f"Schemes file not found: {SCHEMES_FILE}") from None
    except (json.JSONDecodeError, OSError) as e:
        raise DataError(f"Could not read schemes file: {e}") from None

    if not isinstance(data, list) or not data:
        raise DataError("schemes.json must be a non-empty JSON list")

    schemes = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict) or not item.get("code"):
            log.error('schemes.json entry #%d skipped (needs a "code"): %r', i, item)
            continue
        schemes.append(item)
    if not schemes:
        raise DataError("No valid entries in schemes.json")
    return schemes


def with_retries(fn, what):
    last = None
    for attempt in range(1, RETRIES + 1):
        try:
            return fn()
        except (requests.RequestException, ValueError) as e:
            last = e
            log.warning("%s failed (attempt %d/%d): %s", what, attempt, RETRIES, e)
            if attempt < RETRIES:
                time.sleep(BACKOFF_SECONDS * attempt)
    raise last


def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
            return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Could not read state file, starting fresh: %s", e)
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log.error("Could not save state: %s", e)


def send_telegram(msg):
    token = os.environ.get("TG_TOKEN")
    chat = os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        raise AlertError("TG_TOKEN / TG_CHAT_ID environment variables are not set")

    def _post():
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": msg},
            timeout=15,
        )
        r.raise_for_status()
        return r

    try:
        with_retries(_post, "Telegram send")
    except requests.RequestException as e:
        status = getattr(getattr(e, "response", None), "status_code", "n/a")
        raise AlertError(
            f"Telegram send failed (HTTP {status}, {type(e).__name__})"
        ) from None


def fetch_navs(code):
    def _get():
        r = requests.get(f"https://api.mfapi.in/mf/{code}", timeout=20)
        r.raise_for_status()
        return r.json()

    try:
        resp = with_retries(_get, f"NAV fetch {code}")
    except (requests.RequestException, ValueError) as e:
        raise DataError(f"[{code}] Could not fetch NAV data: {e}") from e

    rows = resp.get("data") if isinstance(resp, dict) else None
    if not rows:
        raise DataError(f"[{code}] No NAV data returned (wrong scheme code?)")

    nav = {}
    for d in rows:
        try:
            day = dt.datetime.strptime(d["date"], "%d-%m-%Y").date()
            nav[day] = float(d["nav"])
        except (KeyError, ValueError, TypeError):
            continue

    if not nav:
        raise DataError(f"[{code}] NAV rows present but none could be parsed")

    name = (resp.get("meta") or {}).get("scheme_name", f"Scheme {code}")
    return name, nav


def resolve_thresholds(cfg):
    """Returns ({window_days: threshold_pct}, source).
    Precedence: schemes.json "thresholds" (per window) > schemes.json "threshold"
    (one value) > MF_DIP_THRESHOLD env var / built-in default (5%)."""
    code = cfg.get("code", "?")
    per_window = cfg.get("thresholds")
    if per_window is not None:
        if not isinstance(per_window, dict) or not per_window:
            raise DataError(
                f'[{code}] "thresholds" must be a non-empty object like {{"60": -6}}'
            )
        out = {}
        for k, v in per_window.items():
            try:
                days = int(k)
                if days <= 0:
                    raise ValueError
                out[days] = -abs(float(v))
            except (TypeError, ValueError):
                raise DataError(f"[{code}] bad thresholds entry {k!r}: {v!r}") from None
        return dict(sorted(out.items())), "schemes.json thresholds"
    source = "schemes.json threshold" if "threshold" in cfg else "env/default"
    try:
        t = -abs(float(cfg.get("threshold", DEFAULT_THRESHOLD)))
    except (TypeError, ValueError):
        raise DataError(f'[{code}] bad "threshold": {cfg.get("threshold")!r}') from None
    return {w: t for w in WINDOWS}, source


def compute_drops(code, nav, windows):
    latest_date = max(nav)
    latest = nav[latest_date]
    earliest = min(nav)

    age = (dt.date.today() - latest_date).days
    if age > 7:
        raise DataError(
            f"[{code}] Latest NAV is {age} days old ({latest_date}); looks stale"
        )

    def nav_on(days_ago):
        d = latest_date - dt.timedelta(days=days_ago)
        if d < earliest:
            return None  # fund is younger than this window
        while d not in nav:  # skip weekends/holidays
            d -= dt.timedelta(days=1)
        return d, nav[d]  # the date actually used, and its NAV

    drops, skipped = {}, []
    for w in sorted(windows):
        found = nav_on(w)
        if found is None:
            skipped.append(w)
            continue
        past_date, past = found
        # (earlier NAV, % change, date of that earlier NAV)
        drops[w] = (past, (latest / past - 1) * 100, past_date)
    if not drops:
        raise DataError(
            f"[{code}] Not enough NAV history for any window in {sorted(windows)}"
        )
    return latest_date, latest, drops, skipped


def process_scheme(cfg, state):
    """Returns a result dict (status: alert / cooldown / no_trigger).
    Raises DataError / AlertError on failure."""
    code = str(cfg["code"])
    thresholds, source = resolve_thresholds(cfg)  # {window_days: threshold_pct}
    cooldown = cfg.get("cooldown", DEFAULT_COOLDOWN_DAYS)
    buy_amount = cfg.get("buy_amount")

    name, nav = fetch_navs(code)
    latest_date, latest, drops, skipped = compute_drops(code, nav, list(thresholds))
    if skipped:
        log.warning("[%s] Skipped windows (history too short): %s", code, skipped)
    log.info(
        "%s | NAV %s (%s) | changes: %s | thresholds: %s [%s]",
        name,
        latest,
        latest_date,
        {w: round(c, 2) for w, (_, c, _d) in drops.items()},
        thresholds,
        source,
    )

    result = {
        "code": code,
        "name": cfg.get("name") or name,
        "latest": latest,
        "latest_date": latest_date,
        "drops": drops,
        "thresholds": thresholds,
        "source": source,
        "skipped": skipped,
        "status": "no_trigger",
        "note": "",
    }

    hits = {w: v for w, v in drops.items() if v[1] <= thresholds[w]}
    if not hits:
        log.info("[%s] No trigger.", code)
        return result

    last = state.get(code)
    if last:
        try:
            gap = (dt.date.today() - dt.date.fromisoformat(last)).days
            if gap < cooldown:
                log.info(
                    "[%s] Trigger hit but in cooldown (%d/%d days).",
                    code,
                    gap,
                    cooldown,
                )
                result["status"] = "cooldown"
                result["note"] = f"{gap}/{cooldown} days since last alert"
                return result
        except ValueError:
            log.warning("[%s] Bad date in state (%r), ignoring cooldown.", code, last)

    lines = [
        f"{w}-day: {past:.4f} ({past_date}) -> {latest:.4f} ({latest_date}) | "
        f"{c:+.1f}% (threshold {thresholds[w]:.1f}%)"
        for w, (past, c, past_date) in hits.items()
    ]
    msg = (
        f"Dip alert: {result['name']}\n"
        f"Current NAV: {latest:.4f} ({latest_date})\n" + "\n".join(lines)
    )
    if buy_amount:
        msg += f"\nPlanned buy: Rs {buy_amount}"

    send_telegram(msg)  # failure raises -> state not updated -> retried next run
    log.info("[%s] Alert sent.", code)

    state[code] = dt.date.today().isoformat()
    save_state(state)
    result["status"] = "alert"
    return result


def build_summary(results):
    """One status block per scheme, whether or not it triggered."""
    lines = [f"MF check {dt.date.today()} ({len(results)} funds)"]
    for r in results:
        label = STATUS_LABEL[r["status"]]
        if r["note"]:
            label += f" ({r['note']})"
        window_lines = [
            f"{w}d: {past:.4f} ({past_date}) -> {c:+.1f}% (thr {r['thresholds'][w]:.1f}%)"
            for w, (past, c, past_date) in r["drops"].items()
        ]
        if r["skipped"]:
            window_lines.append(
                "n/a (short history): " + ", ".join(f"{w}d" for w in r["skipped"])
            )
        lines += [
            "",
            f"{r['name']}: {label}",
            f"NAV {r['latest']:.4f} ({r['latest_date']}) | thr from {r['source']}",
            *window_lines,
        ]
    return "\n".join(lines)


def split_message(text, limit=TELEGRAM_LIMIT):
    """Split on blank lines so a long summary stays under Telegram's size limit."""
    chunks, current = [], ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def notify_failure(errors):
    """Best effort: one summary message for all failures. Never raises."""
    try:
        send_telegram("MF dip alert FAILURES:\n" + "\n".join(errors))
    except Exception as e:
        log.error("Could not send failure notice either: %s", e)


def main():
    try:
        schemes = load_schemes()
    except DataError as e:
        log.error("%s", e)
        notify_failure([str(e)])
        sys.exit(1)

    state = load_state()
    failures = []  # all failures, for exit code
    notifiable = []  # failures worth messaging about (not alert-delivery failures)
    results = []  # successfully processed schemes, for the status summary

    for cfg in schemes:
        code = str(cfg.get("code", "?"))
        try:
            results.append(process_scheme(cfg, state))
        except DataError as e:
            log.error("%s", e)
            failures.append(str(e))
            notifiable.append(str(e))
        except AlertError as e:
            log.error("[%s] %s", code, e)
            failures.append(f"[{code}] {e}")
        except Exception as e:
            log.exception("[%s] Unexpected error", code)
            failures.append(f"[{code}] unexpected: {type(e).__name__}")
            notifiable.append(f"[{code}] unexpected error: {type(e).__name__}")

    # Status summary: sent every run, even with no trigger or in cooldown
    if results:
        try:
            for chunk in split_message(build_summary(results)):
                send_telegram(chunk)
            log.info("Status summary sent.")
        except AlertError as e:
            log.error("Status summary not sent: %s", e)
            failures.append(f"summary: {e}")

    if notifiable:
        notify_failure(notifiable)
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
