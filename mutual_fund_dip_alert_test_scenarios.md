# Mutual Fund Dip Alert: Test Scenarios

This document contains test scenarios for the stateless, multi-scheme mutual fund dip-alert algorithm.

## Threshold configuration

```python
THRESHOLDS = [
    (5, 3),
    (10, 7),
    (15, 11),
    (20, 15),
    (25, 20),
    (30, 25),
    (35, 30),
    (40, 35),
    (45, 40),
    (50, 45),
]
```

Each tuple is `(trigger, rearm_below)`. Re-arming is strictly below the configured value.

## Core test scenarios

Assume the rolling 52-week high stays at **₹100**, so NAV maps directly to drawdown.

| Scenario | NAV sequence | Expected alerts |
|---|---|---|
| No dip | 100 → 99 → 98 → 97 | None |
| First 5% | 100 → 97 → 94 | 5% |
| Continue falling | 100 → 94 → 93 → 92 | 5% only |
| Reach 10% | 100 → 94 → 89 | 5%, then 10% |
| Exact threshold | 100 → 95 | 5% |
| Just below threshold | 100 → 95.01 | None |
| Jump 4% → 16% | 100 → 96 → 84 | One event containing 5%, 10%, 15% |
| Recover insufficiently | 100 → 94 → 96 → 94 | 5% only |
| Recover enough | 100 → 94 → 98 → 94 | 5%, then 5% again |
| Exact re-arm boundary | 100 → 94 → 97 → 94 | 5% only |
| Below re-arm boundary | 100 → 94 → 97.01 → 94 | 5%, then 5% again |
| Deep crash | 100 → 74 | 5%, 10%, 15%, 20%, 25% together |
| 50%+ | 100 → 49 | All 5–50% levels together |
| New high | 100 → 105 | No alert; drawdown 0% |

The exact-boundary cases are important because re-arm is **strictly below**, not equal to, the configured value.

## Test helper

Extract the state-machine logic so it can be tested without calling the NAV API or Telegram.

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    trigger: float
    rearm_below: float


RULES = [
    Rule(5, 3),
    Rule(10, 7),
    Rule(15, 11),
    Rule(20, 15),
    Rule(25, 20),
    Rule(30, 25),
    Rule(35, 30),
    Rule(40, 35),
    Rule(45, 40),
    Rule(50, 45),
]


def process_drawdowns(drawdowns, rules=RULES):
    armed = {rule.trigger: True for rule in rules}
    events = []

    for drawdown in drawdowns:
        # Re-arm after sufficient recovery.
        for rule in rules:
            if drawdown < rule.rearm_below:
                armed[rule.trigger] = True

        # Trigger every armed level reached by this observation.
        triggered = []

        for rule in rules:
            if drawdown >= rule.trigger and armed[rule.trigger]:
                triggered.append(rule.trigger)
                armed[rule.trigger] = False

        events.append(triggered)

    return events


def get_latest_event(drawdowns):
    return process_drawdowns(drawdowns)[-1]
```

## Pytest scenarios

Create a file named `test_dip_logic.py` with the following content.

```python
# Import these from your application module in the real project.
# from dip_logic import process_drawdowns, get_latest_event


def test_no_dip():
    events = process_drawdowns([0, 1, 2, 3])
    assert events == [[], [], [], []]


def test_first_5_percent_trigger():
    events = process_drawdowns([0, 3, 4, 6])
    assert events[-1] == [5]


def test_exact_5_percent_threshold_triggers():
    events = process_drawdowns([0, 5])
    assert events[-1] == [5]


def test_just_below_5_percent_does_not_trigger():
    events = process_drawdowns([0, 4.99])
    assert events[-1] == []


def test_5_percent_does_not_repeat_without_recovery():
    events = process_drawdowns([0, 6, 7, 8, 9])
    assert events == [[], [5], [], [], []]


def test_multiple_levels_over_time():
    events = process_drawdowns([0, 6, 8, 11])
    assert events == [[], [5], [], [10]]


def test_large_single_day_drop():
    events = process_drawdowns([4, 16])
    assert events[-1] == [5, 10, 15]


def test_insufficient_recovery():
    events = process_drawdowns([0, 6, 4, 6])
    assert events == [[], [5], [], []]


def test_5_percent_rearms():
    events = process_drawdowns([0, 6, 2, 6])
    assert events == [[], [5], [], [5]]


def test_exact_rearm_boundary_does_not_rearm():
    events = process_drawdowns([6, 3, 6])
    assert events == [[5], [], []]


def test_below_rearm_boundary_rearms():
    events = process_drawdowns([6, 2.99, 6])
    assert events == [[5], [], [5]]


def test_10_percent_rearm_is_independent():
    events = process_drawdowns([
        11,  # Triggers 5% and 10%.
        6,   # Re-arms 10%, but not 5%.
        11,  # Triggers 10% again.
    ])
    assert events == [[5, 10], [], [10]]


def test_30_percent_crash():
    events = process_drawdowns([0, 31])
    assert events[-1] == [5, 10, 15, 20, 25, 30]


def test_50_percent_threshold():
    events = process_drawdowns([0, 51])
    assert events[-1] == [
        5, 10, 15, 20, 25, 30, 35, 40, 45, 50
    ]


def test_drawdown_beyond_maximum_creates_no_new_level():
    events = process_drawdowns([0, 55, 60])
    assert events[1] == [
        5, 10, 15, 20, 25, 30, 35, 40, 45, 50
    ]
    assert events[2] == []


def test_50_percent_rearm():
    events = process_drawdowns([
        51,  # Triggers through 50%.
        46,  # Does not re-arm 50%.
        44,  # Re-arms 50% because 44 < 45.
        51,  # Triggers 50% again.
    ])
    assert 50 in events[0]
    assert events[1] == []
    assert events[2] == []
    assert events[3] == [50]


def test_new_high_rearms_all_thresholds():
    events = process_drawdowns([31, 0, 31])
    assert events[0] == [5, 10, 15, 20, 25, 30]
    assert events[1] == []
    assert events[2] == [5, 10, 15, 20, 25, 30]


def test_stateless_replay_returns_today_only():
    historical_plus_today = [
        0,
        2,
        6,   # Old 5% trigger.
        8,
        11,  # Old 10% trigger.
        8,
        4,
        2,   # Recovery re-arms 5% and 10%.
        4,
        6,   # Latest observation.
    ]

    assert get_latest_event(historical_plus_today) == [5]


def test_schemes_are_independent():
    fund_a = get_latest_event([0, 2, 6])
    fund_b = get_latest_event([0, 6, 8])
    fund_c = get_latest_event([0, 6, 2, 11])

    assert fund_a == [5]
    assert fund_b == []
    assert fund_c == [5, 10]
```

## Expected behavior notes

### No daily repetition

After the 5% level fires, continued drawdowns of 6%, 7%, 8%, or 9% do not fire another 5% alert. The level remains disarmed until drawdown recovers below 3%.

### Independent re-arm states

Every threshold has its own armed state. At a 6% drawdown:

- The 10% threshold is re-armed because `6 < 7`.
- The 5% threshold is not re-armed because `6 < 3` is false.

### Multiple levels in one event

If drawdown jumps from 4% to 16%, the algorithm returns `[5, 10, 15]`. The Telegram layer should send one combined notification using 15% as the headline and list all newly crossed levels.

### Maximum threshold

If drawdown reaches 55%, all configured thresholds through 50% fire. A later move to 60% creates no new alert because there is no configured threshold above 50%.

### Stateless replay

The complete history is replayed on every run. Historical events reconstruct armed/disarmed states, but only the event generated by the latest NAV observation becomes a notification candidate.

## Run the tests

Install pytest:

```bash
pip install pytest
```

Run the suite:

```bash
pytest -v
```

The highest-priority tests are:

1. No repeated alert without recovery.
2. Exact re-arm boundary.
3. Recovery followed by a new trigger.
4. Multiple thresholds crossed in one move.
5. Stateless replay returning the latest event only.
6. Independence between schemes.
