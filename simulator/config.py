"""Parameters of the fictional game Clockwork Kingdoms.

The numbers are made up but plausible for a small mobile strategy game.
"""

GAME_NAME = "Clockwork Kingdoms"

KINGDOM_CAPACITY = 5_000
HISTORY_DAYS = 90
# Kingdoms 1 and 2 are full and kingdom 3 is about 75% full: 5,000 + 5,000 + 3,750.
TARGET_PLAYERS = 13_750
WEEKEND_UPLIFT = 1.2  # more installs on Saturdays and Sundays
DAILY_NOISE = (0.85, 1.15)  # day-to-day spread of installs

# Small studios pay the stores 15%, large ones 30%.
STORE_COMMISSION = 0.15

LANGUAGES = {"ru": 0.40, "ro": 0.30, "en": 0.30}
COUNTRIES = {
    "ru": {"MD": 0.3, "KZ": 0.4, "UZ": 0.3},
    "ro": {"RO": 0.6, "MD": 0.4},
    "en": {"GB": 0.3, "US": 0.3, "DE": 0.2, "PL": 0.2},
}
TIMEZONES = {
    "MD": "Europe/Chisinau",
    "RO": "Europe/Bucharest",
    "KZ": "Asia/Almaty",
    "UZ": "Asia/Tashkent",
    "GB": "Europe/London",
    "US": "America/New_York",
    "DE": "Europe/Berlin",
    "PL": "Europe/Warsaw",
}
PLATFORMS = {"android": 0.65, "ios": 0.35}
PUSH_OPT_IN = {"android": 0.80, "ios": 0.50}
SOURCES = {"organic": 0.45, "ads": 0.45, "partner": 0.10}
AD_CAMPAIGNS = [
    "meta_install_q4",
    "google_uac_q4",
    "tiktok_spark_q4",
    "unity_rewarded_q4",
]
# Codes of the creators the studio already works with.
PARTNER_CODES = [
    "IRONWOLF",
    "GEARQUEEN",
    "BARONPLAYS",
    "KNIGHTMD",
    "RAVENRO",
    "TINKERTV",
    "COGMASTER",
    "DUKEKZ",
    "STEAMLANCE",
    "BRASSFOX",
    "FORGEMAMA",
    "SPRINGLORD",
]
# (history day the version was released, version)
APP_VERSIONS = [(0, "2.0.0"), (30, "2.1.0"), (60, "2.2.0"), (80, "2.3.0")]

# How many days after install a player keeps playing.
# (share of players, min days, max days, chance to become a payer)
LIFETIME_BUCKETS = [
    (0.55, 0, 0, 0.005),
    (0.25, 1, 6, 0.03),
    (0.12, 7, 29, 0.10),
    (0.08, 30, 400, 0.25),
]
PLAY_PROBABILITY = (
    0.5,
    0.9,
)  # chance to open the game on each day of the player's lifetime
EXTRA_SESSIONS_MEAN = 1.2  # sessions per active day: 1 + Poisson(1.2)
SESSION_MEDIAN_S = 8 * 60
SESSION_SIGMA = 0.6
SESSION_LIMITS_S = (30, 2 * 60 * 60)

PACKS = {
    "starter_pack": "1.99",
    "crystals_small": "4.99",
    "crystals_medium": "9.99",
    "crystals_large": "19.99",
    "crystals_huge": "49.99",
}
# (share of payers, min purchases, max purchases, packs they buy)
SPENDER_TYPES = [
    (0.70, 1, 2, ["starter_pack", "crystals_small"]),
    (0.25, 3, 8, ["crystals_small", "crystals_medium", "crystals_large"]),
    (0.05, 10, 40, ["crystals_large", "crystals_huge"]),
]
PAYMENT_STATUSES = {"success": 0.95, "failed": 0.04, "refunded": 0.01}
# Share of successful payments whose crystals were never delivered (a delivery bug).
UNDELIVERED_SHARE = 0.005

AD_VIEW_PROBABILITY = {
    "payer": 0.1,
    "non_payer": 0.3,
}  # chance of a rewarded ad per session
AD_REVENUE_RANGE = (0.010, 0.030)  # dollars per view

TUTORIAL_STEPS = 5
TUTORIAL_STEP_PASS = 0.9
LEVEL_UP_PROBABILITY = 0.3
MAX_CASTLE_LEVEL = 25
ALLIANCE_JOIN_PROBABILITY = 0.5

NICK_ADJECTIVES = [
    "Iron",
    "Brass",
    "Copper",
    "Silent",
    "Golden",
    "Rusty",
    "Swift",
    "Grim",
    "Royal",
    "Clever",
    "Steam",
    "Shadow",
]
NICK_NOUNS = [
    "Gear",
    "Knight",
    "Baron",
    "Wolf",
    "Forge",
    "Cog",
    "Raven",
    "Duke",
    "Tinker",
    "Lancer",
    "Hammer",
    "Spring",
]

# Players module: the simulated effect of the campaigns in the history. Without a push
# some players reach the goal anyway; with a push more do. The evaluation does
# not know these numbers: it finds the difference from the control group.
CAMPAIGN_HISTORY_DAYS = 30
CAMPAIGN_RESPONSE = {  # chance to reach the goal within 7 days
    "comeback_gift": {"push": 0.12, "control": 0.05},  # came back
    "favourite_pack": {"push": 0.10, "control": 0.04},  # bought
}

# Live mode (make live): the players who played in the last LIVE_RECENT_DAYS days
# keep playing at their usual rate, LIVE_SPEED times faster.
LIVE_SPEED = 20
LIVE_RECENT_DAYS = 7
