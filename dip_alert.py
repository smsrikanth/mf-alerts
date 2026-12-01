import json
import logging
import os
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

MFAPI_BASE_URL = "https://api.mfapi.in/mf"
TELEGRAM_BASE_URL = "https://api.telegram.org"

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
HTTP_TIMEOUT_SECONDS = 30
ROLLING_WINDOW_DAYS = 365


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


@dataclass(frozen=True)
class NavPoint:
    date: datetime
    nav: float


@dataclass(frozen=True)
class ThresholdRule:
    trigger: float
    rearm_below: float


@dataclass(frozen=True)
class DailyState:
    date: datetime
    nav: float
    rolling_high: float
    drawdown_pct: float
    triggered_levels: list[float]


@dataclass(frozen=True)
class SchemeResult:
    scheme_code: int
    scheme_name: str
    label: str
    latest: DailyState
    previous_drawdown_pct: float | None
    triggered_levels: list[float]
    next_level: float | None


def load_config() -> tuple[list[ThresholdRule], list[dict[str, Any]]]:
    with open(CONFIG_FILE) as file:
        config = json.load(file)

    raw_thresholds = config.get("thresholds", [])
    schemes = config.get("schemes", [])

    if not raw_thresholds:
        raise ValueError("No threshold rules are configured")

    if not schemes:
        raise ValueError("No mutual fund schemes are configured")

    rules: list[ThresholdRule] = []

    for item in raw_thresholds:
        trigger = float(item["trigger"])
        rearm_below = float(item["rearm_below"])

        if trigger <= 0:
            raise ValueError(f"Trigger must be greater than zero: {trigger}")

        if rearm_below < 0:
            raise ValueError(f"Re-arm value cannot be negative: {rearm_below}")

        if rearm_below >= trigger:
            raise ValueError(
                f"Re-arm value {rearm_below}% must be lower than " f"trigger {trigger}%"
            )

        rules.append(
            ThresholdRule(
                trigger=trigger,
                rearm_below=rearm_below,
            )
        )

    rules.sort(key=lambda rule: rule.trigger)

    trigger_values = [rule.trigger for rule in rules]

    if len(trigger_values) != len(set(trigger_values)):
        raise ValueError("Duplicate trigger levels are not allowed")

    return rules, schemes


def fetch_nav_history(
    scheme_code: int,
) -> tuple[str, list[NavPoint]]:
    url = f"{MFAPI_BASE_URL}/{scheme_code}"
    print(url)

    response = requests.get(
        url,
        headers={
            "User-Agent": "mutual-fund-dip-alert/1.0",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    latest_nav = requests.get(
        url=f"{url}/latest",
        headers={
            "User-Agent": "mutual-fund-dip-alert/1.0",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    latest_nav_json = latest_nav.json()
    payload = response.json()
    if payload.get("status") != "SUCCESS":
        raise RuntimeError(f"MFAPI did not return SUCCESS for scheme {scheme_code}")

    metadata = payload.get("meta") or {}
    scheme_name = (
        metadata.get("scheme_name") or metadata.get("schemeName") or str(scheme_code)
    )
    nav_data = payload.get("data") or []
    nav_data.insert(0, latest_nav_json.get("data")[0])
    nav_history: list[NavPoint] = []

    for item in nav_data:
        try:
            nav_date = datetime.strptime(
                item["date"],
                "%d-%m-%Y",
            )
            nav_value = float(item["nav"])

            if nav_value <= 0:
                continue

            nav_history.append(
                NavPoint(
                    date=nav_date,
                    nav=nav_value,
                )
            )

        except (KeyError, TypeError, ValueError):
            logging.warning(
                "Skipping invalid NAV entry for scheme %s: %r",
                scheme_code,
                item,
            )

    # MFAPI normally returns newest first.
    # The replay algorithm requires oldest first.

    nav_history = list(set(nav_history))
    print(nav_history[:5])
    nav_history.sort(key=lambda point: point.date)

    if len(nav_history) < 2:
        raise RuntimeError(f"Scheme {scheme_code} does not have enough NAV history")

    return scheme_name, nav_history


def calculate_drawdown(
    current_nav: float,
    rolling_high: float,
) -> float:
    return (rolling_high - current_nav) / rolling_high * 100


def add_to_rolling_window(
    window: deque[NavPoint],
    point: NavPoint,
) -> None:
    """
    Maintain a rolling window containing only NAV values
    from the previous 365 calendar days, including the
    current point.
    """

    window_start = point.date - timedelta(days=ROLLING_WINDOW_DAYS)

    while window and window[0].date < window_start:
        window.popleft()

    window.append(point)


def replay_scheme_history(
    nav_history: list[NavPoint],
    rules: list[ThresholdRule],
) -> tuple[
    DailyState,
    float | None,
    list[float],
    dict[float, bool],
]:
    """
    Replay the complete NAV history.

    Historical observations reconstruct threshold state.
    Only triggers from the newest NAV are returned as
    notification candidates.
    """

    armed: dict[float, bool] = {rule.trigger: True for rule in rules}

    rolling_window: deque[NavPoint] = deque()

    latest_state: DailyState | None = None
    previous_drawdown: float | None = None
    latest_triggers: list[float] = []

    for index, point in enumerate(nav_history):
        add_to_rolling_window(rolling_window, point)

        rolling_high = max(nav_point.nav for nav_point in rolling_window)

        drawdown = calculate_drawdown(
            current_nav=point.nav,
            rolling_high=rolling_high,
        )

        # Step 1: Re-arm levels after sufficient recovery.
        for rule in rules:
            if drawdown < rule.rearm_below:
                armed[rule.trigger] = True

        # Step 2: Trigger every armed level reached today.
        triggered_today: list[float] = []

        for rule in rules:
            if drawdown >= rule.trigger and armed[rule.trigger]:
                triggered_today.append(rule.trigger)
                armed[rule.trigger] = False

        is_latest_observation = index == len(nav_history) - 1

        if is_latest_observation:
            latest_triggers = triggered_today

            latest_state = DailyState(
                date=point.date,
                nav=point.nav,
                rolling_high=rolling_high,
                drawdown_pct=drawdown,
                triggered_levels=triggered_today,
            )
        else:
            previous_drawdown = drawdown

    if latest_state is None:
        raise RuntimeError("Could not calculate the latest NAV state")

    return (
        latest_state,
        previous_drawdown,
        latest_triggers,
        armed,
    )


def find_next_level(
    current_drawdown: float,
    rules: list[ThresholdRule],
) -> float | None:
    for rule in rules:
        if rule.trigger > current_drawdown:
            return rule.trigger

    return None


def analyse_scheme(
    scheme_code: int,
    label: str,
    rules: list[ThresholdRule],
) -> SchemeResult:
    scheme_name, nav_history = fetch_nav_history(scheme_code)
    print(nav_history[0])
    (
        latest_state,
        previous_drawdown,
        triggered_levels,
        _armed_state,
    ) = replay_scheme_history(
        nav_history=nav_history,
        rules=rules,
    )

    return SchemeResult(
        scheme_code=scheme_code,
        scheme_name=scheme_name,
        label=label,
        latest=latest_state,
        previous_drawdown_pct=previous_drawdown,
        triggered_levels=triggered_levels,
        next_level=find_next_level(
            current_drawdown=latest_state.drawdown_pct,
            rules=rules,
        ),
    )


def format_percentage(value: float) -> str:
    if value.is_integer():
        return f"{int(value)}%"

    return f"{value:g}%"


def build_combined_message(
    results: list[SchemeResult],
    monitored_count: int,
) -> str:
    lines = [
        "📉 Mutual Fund Dip Alerts 1Yr Rolling Returns strategy",
        "",
    ]
    print(results)
    alerting_schemes = [result for result in results if result.triggered_levels]
    for result in results:

        if len(result.triggered_levels) > 0:
            highest_trigger = max(result.triggered_levels)
            levels = ", ".join(
                format_percentage(level) for level in result.triggered_levels
            )

            lines.extend(
                [
                    f"🔔 {format_percentage(highest_trigger)} DIP ALERT",
                    f"Fund: {result.label}",
                    f"Scheme: {result.scheme_name}",
                    f"Scheme code: {result.scheme_code}",
                    f"NAV date: {result.latest.date:%d %b %Y}",
                    f"Latest NAV: ₹{result.latest.nav:,.4f}",
                    ("52-week high: " f"₹{result.latest.rolling_high:,.4f}"),
                    ("Current drawdown: " f"{result.latest.drawdown_pct:.2f}%"),
                    f"Newly triggered: {levels}",
                ]
            )

            if result.next_level is not None:
                lines.append(f"Next level: {format_percentage(result.next_level)}")
            else:
                lines.append("Next level: No higher level configured")

            lines.append("")

        else:
            lines.extend(
                [
                    # add a symbol for no new alerts
                    f"😴 {result.label} has no new dip alerts",
                    f"Scheme: {result.scheme_name}",
                    f"Scheme code: {result.scheme_code}",
                    f"NAV date: {result.latest.date:%d %b %Y}",
                    f"Latest NAV: ₹{result.latest.nav:,.4f}",
                    ("52-week high: " f"₹{result.latest.rolling_high:,.4f}"),
                    ("Current drawdown: " f"{result.latest.drawdown_pct:.2f}%\n"),
                ]
            )
    lines.extend(
        [
            (
                f"{len(alerting_schemes)} alerting scheme(s) from "
                f"{monitored_count} monitored schemes."
            ),
            "",
            "Automated tracking alert, not investment advice.",
        ]
    )

    return "\n".join(lines)


def send_telegram_message(message: str) -> None:
    token = os.environ.get("TG_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")

    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    if not chat_id:
        raise RuntimeError("TELEGRAM_CHAT_ID is not configured")

    url = f"{TELEGRAM_BASE_URL}/bot{token}/sendMessage"

    response = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": message,
            "disable_web_page_preview": True,
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    payload = response.json()

    if not payload.get("ok"):
        raise RuntimeError(
            "Telegram rejected the message: " f"{payload.get('description')}"
        )


def main() -> int:
    try:
        rules, schemes = load_config()
    except Exception:
        logging.exception("Could not load configuration")
        return 1

    results_with_alerts: list[SchemeResult] = []
    failures = 0

    for scheme in schemes:
        try:
            scheme_code = int(scheme["scheme_code"])
            label = str(scheme.get("label") or scheme_code)

            result = analyse_scheme(
                scheme_code=scheme_code,
                label=label,
                rules=rules,
            )

            logging.info(
                (
                    "%s | NAV date %s | NAV %.4f | "
                    "52-week high %.4f | drawdown %.2f%%"
                ),
                result.label,
                result.latest.date.strftime("%d-%m-%Y"),
                result.latest.nav,
                result.latest.rolling_high,
                result.latest.drawdown_pct,
            )

            if result.triggered_levels:
                logging.info(
                    "%s newly triggered levels: %s",
                    result.label,
                    result.triggered_levels,
                )
                # results_with_alerts.append(result)
            else:
                logging.info(
                    "%s has no newly triggered levels",
                    result.label,
                )
            results_with_alerts.append(result)

        except Exception:
            failures += 1
            logging.exception(
                "Failed to process scheme configuration: %r",
                scheme,
            )

    if results_with_alerts:
        try:
            message = build_combined_message(
                results=results_with_alerts,
                monitored_count=len(schemes),
            )

            send_telegram_message(message)

            logging.info(
                "Combined Telegram notification sent for %s schemes",
                len(results_with_alerts),
            )

        except Exception:
            logging.exception("Could not send the combined Telegram notification")
            return 1
    else:
        logging.info("No new dip alerts today")

    logging.info(
        "Run complete | monitored: %s | alerts: %s | failures: %s",
        len(schemes),
        len(results_with_alerts),
        failures,
    )

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
