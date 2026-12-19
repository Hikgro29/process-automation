"""Generates the game history in memory, without the database.

All randomness comes from one random.Random(seed): the same seed always gives
the same history, so the history can be checked by tests.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from simulator import config as cfg

UTC = timezone.utc
CENT = Decimal("0.01")


@dataclass
class Kingdom:
    id: int
    name: str
    capacity: int
    status: str
    opened_at: datetime


@dataclass
class Player:
    id: int
    registered_at: datetime
    kingdom_id: int
    country: str
    language: str
    timezone: str
    platform: str
    app_version: str
    push_enabled: bool
    source: str
    ad_campaign: str | None
    partner_code: str | None
    nickname: str


@dataclass
class Session:
    player_id: int
    started_at: datetime
    duration_s: int


@dataclass
class Payment:
    player_id: int
    paid_at: datetime
    pack: str
    amount_gross: Decimal
    amount_net: Decimal
    store: str
    transaction_id: str
    status: str
    delivered_at: datetime | None


@dataclass
class AdView:
    player_id: int
    viewed_at: datetime
    revenue: Decimal


@dataclass
class GameEvent:
    player_id: int
    happened_at: datetime
    event_type: str
    properties: dict = field(default_factory=dict)


@dataclass
class History:
    start_date: date
    end_date: date
    kingdoms: list[Kingdom]
    players: list[Player]
    sessions: list[Session]
    payments: list[Payment]
    ad_views: list[AdView]
    events: list[GameEvent]


@dataclass
class Activity:
    sessions: list[Session]
    payments: list[Payment]
    ad_views: list[AdView]
    events: list[GameEvent]
    app_version: str


def weighted_choice(rng: random.Random, weights: dict):
    keys = list(weights)
    return rng.choices(keys, weights=[weights[key] for key in keys], k=1)[0]


def poisson(rng: random.Random, mean: float) -> int:
    limit, count, product = math.exp(-mean), 0, 1.0
    while True:
        product *= rng.random()
        if product <= limit:
            return count
        count += 1


def daily_install_counts(
    rng: random.Random, start: date, days: int, target: int
) -> list[int]:
    factors = [
        cfg.WEEKEND_UPLIFT if (start + timedelta(days=d)).weekday() >= 5 else 1.0
        for d in range(days)
    ]
    base = target / sum(factors)
    low, high = cfg.DAILY_NOISE
    return [max(1, round(base * factor * rng.uniform(low, high))) for factor in factors]


def app_version_for(day_index: int) -> str:
    version = cfg.APP_VERSIONS[0][1]
    for release_day, release in cfg.APP_VERSIONS:
        if day_index >= release_day:
            version = release
    return version


def random_moment(
    rng: random.Random, day: date, not_before: datetime | None = None
) -> datetime:
    """A random moment of the day between 06:00 and 23:59 UTC, never before not_before."""
    earliest = datetime.combine(day, time(6, 0), UTC)
    latest = datetime.combine(day, time(23, 59), UTC)
    if not_before is not None and not_before > earliest:
        earliest = not_before
    if earliest >= latest:
        return earliest
    span = int((latest - earliest).total_seconds())
    return earliest + timedelta(seconds=rng.randint(0, span))


def money(value: str) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def net_amount(gross: Decimal) -> Decimal:
    share = Decimal(1) - Decimal(str(cfg.STORE_COMMISSION))
    return (gross * share).quantize(CENT, rounding=ROUND_HALF_UP)


def transaction_id(rng: random.Random, store: str, used: set[str]) -> str:
    while True:
        if store == "app_store":
            candidate = f"2000000{rng.randint(10**8, 10**9 - 1)}"
        else:
            candidate = (
                f"GPA.{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}-"
                f"{rng.randint(1000, 9999)}-{rng.randint(10000, 99999)}"
            )
        if candidate not in used:
            used.add(candidate)
            return candidate


def make_player(
    rng: random.Random,
    player_id: int,
    registered_at: datetime,
    kingdom_id: int,
    day_index: int,
) -> Player:
    language = weighted_choice(rng, cfg.LANGUAGES)
    country = weighted_choice(rng, cfg.COUNTRIES[language])
    platform = weighted_choice(rng, cfg.PLATFORMS)
    source = weighted_choice(rng, cfg.SOURCES)
    return Player(
        id=player_id,
        registered_at=registered_at,
        kingdom_id=kingdom_id,
        country=country,
        language=language,
        timezone=cfg.TIMEZONES[country],
        platform=platform,
        app_version=app_version_for(day_index),
        push_enabled=rng.random() < cfg.PUSH_OPT_IN[platform],
        source=source,
        ad_campaign=rng.choice(cfg.AD_CAMPAIGNS) if source == "ads" else None,
        partner_code=rng.choice(cfg.PARTNER_CODES) if source == "partner" else None,
        nickname=f"{rng.choice(cfg.NICK_ADJECTIVES)}{rng.choice(cfg.NICK_NOUNS)}{rng.randint(1, 999)}",
    )


def simulate_activity(
    rng: random.Random,
    player: Player,
    day_index: int,
    start_date: date,
    end_date: date,
    used_ids: set[str],
) -> Activity:
    buckets = cfg.LIFETIME_BUCKETS
    _, min_days, max_days, payer_probability = rng.choices(
        buckets, weights=[bucket[0] for bucket in buckets], k=1
    )[0]
    lifetime = rng.randint(min_days, max_days)
    play_probability = rng.uniform(*cfg.PLAY_PROBABILITY)

    install_day = start_date + timedelta(days=day_index)
    active_days = [install_day]
    for offset in range(1, lifetime + 1):
        day = install_day + timedelta(days=offset)
        if day > end_date:
            break
        if rng.random() < play_probability:
            active_days.append(day)

    # Sessions: the first one starts right at registration.
    sessions: list[Session] = []
    low_s, high_s = cfg.SESSION_LIMITS_S
    for day in active_days:
        count = 1 + poisson(rng, cfg.EXTRA_SESSIONS_MEAN)
        not_before = player.registered_at if day == install_day else None
        starts = sorted(random_moment(rng, day, not_before) for _ in range(count))
        if day == install_day:
            starts[0] = player.registered_at
        for started_at in starts:
            seconds = rng.lognormvariate(
                math.log(cfg.SESSION_MEDIAN_S), cfg.SESSION_SIGMA
            )
            sessions.append(
                Session(player.id, started_at, int(min(max(seconds, low_s), high_s)))
            )

    # Game events: tutorial on the install day, castle levels and alliances later.
    events: list[GameEvent] = []
    step_time = sessions[0].started_at
    for step in range(1, cfg.TUTORIAL_STEPS + 1):
        if step > 1 and rng.random() > cfg.TUTORIAL_STEP_PASS:
            break
        step_time += timedelta(seconds=rng.randint(20, 90))
        events.append(GameEvent(player.id, step_time, "tutorial_step", {"step": step}))
    else:
        events.append(
            GameEvent(player.id, step_time + timedelta(seconds=5), "tutorial_completed")
        )

    level, joined = 1, False
    for number, day in enumerate(active_days[1:], start=2):
        first_session = min(
            s.started_at for s in sessions if s.started_at.date() == day
        )
        moment = first_session + timedelta(minutes=1)
        if level < cfg.MAX_CASTLE_LEVEL and rng.random() < cfg.LEVEL_UP_PROBABILITY:
            level += 1
            events.append(
                GameEvent(player.id, moment, "castle_level_up", {"level": level})
            )
        if not joined and number >= 3 and rng.random() < cfg.ALLIANCE_JOIN_PROBABILITY:
            joined = True
            events.append(
                GameEvent(player.id, moment + timedelta(minutes=1), "alliance_joined")
            )

    # Payments: the first purchase happens within the first three active days.
    payments: list[Payment] = []
    is_payer = rng.random() < payer_probability
    if is_payer:
        types = cfg.SPENDER_TYPES
        _, min_buys, max_buys, packs = rng.choices(
            types, weights=[t[0] for t in types], k=1
        )[0]
        buys = min(rng.randint(min_buys, max_buys), len(sessions))
        early = [s for s in sessions if s.started_at.date() in active_days[:3]]
        chosen = [rng.choice(early)] + [rng.choice(sessions) for _ in range(buys - 1)]
        store = "app_store" if player.platform == "ios" else "google_play"
        for session in sorted(chosen, key=lambda s: s.started_at):
            paid_at = session.started_at + timedelta(
                seconds=rng.randint(10, session.duration_s)
            )
            pack = rng.choice(packs)
            gross = money(cfg.PACKS[pack])
            status = weighted_choice(rng, cfg.PAYMENT_STATUSES)
            delivered_at = None
            if status in ("success", "refunded"):
                delivered_at = paid_at + timedelta(seconds=rng.randint(1, 5))
                if status == "success" and rng.random() < cfg.UNDELIVERED_SHARE:
                    delivered_at = None
            payments.append(
                Payment(
                    player.id,
                    paid_at,
                    pack,
                    gross,
                    net_amount(gross),
                    store,
                    transaction_id(rng, store, used_ids),
                    status,
                    delivered_at,
                )
            )

    # Rewarded ads: payers watch fewer of them.
    ad_views: list[AdView] = []
    probability = cfg.AD_VIEW_PROBABILITY["payer" if is_payer else "non_payer"]
    low_rev, high_rev = cfg.AD_REVENUE_RANGE
    for session in sessions:
        if rng.random() < probability:
            viewed_at = session.started_at + timedelta(
                seconds=rng.randint(5, session.duration_s)
            )
            revenue = Decimal(str(round(rng.uniform(low_rev, high_rev), 4)))
            ad_views.append(AdView(player.id, viewed_at, revenue))

    last_day_index = (active_days[-1] - start_date).days
    return Activity(
        sessions, payments, ad_views, events, app_version_for(last_day_index)
    )


def generate_history(
    end_date: date,
    days: int = cfg.HISTORY_DAYS,
    target_players: int = cfg.TARGET_PLAYERS,
    seed: int = 42,
    capacity: int = cfg.KINGDOM_CAPACITY,
) -> History:
    rng = random.Random(seed)
    start_date = end_date - timedelta(days=days - 1)

    registrations = []
    for day_index, count in enumerate(
        daily_install_counts(rng, start_date, days, target_players)
    ):
        day = start_date + timedelta(days=day_index)
        registrations += [(random_moment(rng, day), day_index) for _ in range(count)]
    registrations.sort(key=lambda item: item[0])

    kingdoms: list[Kingdom] = []
    players: list[Player] = []
    sessions: list[Session] = []
    payments: list[Payment] = []
    ad_views: list[AdView] = []
    events: list[GameEvent] = []
    used_ids: set[str] = set()

    for index, (registered_at, day_index) in enumerate(registrations):
        kingdom_id = index // capacity + 1  # new players fill one kingdom after another
        if kingdom_id > len(kingdoms):
            opened_at = (
                datetime.combine(start_date, time(0, 0), UTC)
                if kingdom_id == 1
                else registered_at
            )
            kingdoms.append(
                Kingdom(
                    kingdom_id, f"Kingdom {kingdom_id}", capacity, "open", opened_at
                )
            )
        player = make_player(rng, index + 1, registered_at, kingdom_id, day_index)
        activity = simulate_activity(
            rng, player, day_index, start_date, end_date, used_ids
        )
        player.app_version = activity.app_version
        players.append(player)
        sessions += activity.sessions
        payments += activity.payments
        ad_views += activity.ad_views
        events += activity.events

    counts = Counter(player.kingdom_id for player in players)
    for kingdom in kingdoms:
        kingdom.status = "full" if counts[kingdom.id] >= kingdom.capacity else "open"

    return History(
        start_date, end_date, kingdoms, players, sessions, payments, ad_views, events
    )
