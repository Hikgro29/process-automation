"""Creator applications for the Partners module: who writes and what they write.

Creators (bloggers) apply to partner with the studio through the website form,
Discord or email, in Russian, Romanian or English. Every creator is made up and
every email address is on example.com. All randomness comes from the
random.Random the caller passes in, so the same seed gives the same texts.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from simulator import config as cfg
from simulator.model import weighted_choice

# Channels of the intake webhook. Telegram is not here: it comes to the studio bot.
CHANNELS = ("form", "discord", "email")
CHANNEL_SHARES = {"form": 0.45, "discord": 0.25, "email": 0.30}
# Free-text applications (Discord, email) that leave out the link or the audience.
NO_LINK_SHARE = 0.10
NO_AUDIENCE_SHARE = 0.15

PLATFORM_SHARES = {
    "youtube": 0.30,
    "tiktok": 0.28,
    "twitch": 0.17,
    "instagram": 0.15,
    "telegram": 0.10,
}
PLATFORM_NAMES = {
    "youtube": "YouTube",
    "twitch": "Twitch",
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "telegram": "Telegram",
}
CHANNEL_URLS = {
    "youtube": "https://www.youtube.com/@{}",
    "twitch": "https://www.twitch.tv/{}",
    "tiktok": "https://www.tiktok.com/@{}",
    "instagram": "https://www.instagram.com/{}/",
    "telegram": "https://t.me/{}",
}
# How a handle may look on each platform (Twitch allows no dots, Telegram neither).
HANDLE_STYLES = {
    "youtube": ["camel", "lower", "dot"],
    "twitch": ["lower", "underscore"],
    "tiktok": ["lower", "underscore", "dot"],
    "instagram": ["lower", "underscore", "dot"],
    "telegram": ["camel", "lower", "underscore"],
}

# Audience language by the language of the message: mostly the same one.
AUDIENCE_LANGUAGES = {
    "ru": {"ru": 0.90, "en": 0.04, "other": 0.06},
    "ro": {"ro": 0.80, "ru": 0.15, "other": 0.05},
    "en": {"en": 0.80, "ru": 0.05, "other": 0.15},
}
# Where the audience lives. RU, IN and BR are outside the game's markets.
AUDIENCE_COUNTRIES = {
    "ru": {"MD": 0.25, "KZ": 0.35, "UZ": 0.25, "RU": 0.15},
    "ro": {"RO": 0.65, "MD": 0.35},
    "en": {"GB": 0.25, "US": 0.30, "DE": 0.12, "PL": 0.10, "IN": 0.13, "BR": 0.10},
}
# Audiences that speak none of the game's languages: country -> their language.
OTHER_AUDIENCES = {
    "TR": "Turkish",
    "ES": "Spanish",
    "BR": "Portuguese",
    "PL": "Polish",
    "DE": "German",
}
# (share of creators, smallest, largest audience): most creators who apply are small.
AUDIENCE_BUCKETS = [
    (0.10, 500, 1_000),
    (0.42, 1_000, 10_000),
    (0.32, 10_000, 50_000),
    (0.14, 50_000, 300_000),
    (0.02, 300_000, 1_200_000),
]

# The default "Scoring rules" sheet (sheets/partners/scoring_rules.csv) makes a
# creator hot only when all of this is true: 30 + 20 + 10 = 60 points.
BIG_AUDIENCE = 50_000
GAME_LANGUAGES = set(cfg.LANGUAGES)
MARKETS = {country for countries in cfg.COUNTRIES.values() for country in countries}
VIDEO_PLATFORMS = ("youtube", "twitch")

# Invented nickname parts. No first word is a word of the players' nicknames,
# of the partners the studio has or of the demo creators: a new creator never
# takes one of their names.
NICK_FIRST = [
    "Amber", "Anvil", "Bellows", "Bolt", "Cinder", "Clank", "Cobalt", "Dusk",
    "Ember", "Flint", "Gilded", "Hollow", "Jade", "Kettle", "Lantern", "Marble",
    "Mossy", "Nimble", "Pebble", "Rivet", "Saffron", "Spindle", "Thistle",
    "Velvet", "Whistle", "Zinc",
]  # fmt: skip
NICK_SECOND = [
    "Badger", "Beacon", "Bramble", "Comet", "Ferret", "Finch", "Gecko", "Heron",
    "Lynx", "Magpie", "Marten", "Mole", "Moth", "Newt", "Otter", "Owl", "Pike",
    "Rook", "Sparrow", "Stoat", "Toad", "Vole", "Weasel", "Wren",
]  # fmt: skip
NICK_SUFFIXES = ["TV", "Plays", "Live", "Games"]
SUFFIX_SHARE = 0.25

# What creators offer: the short English name the CRM shows, the platforms it
# fits, and how the creator says it in each language.
OFFERS = {
    "sponsored integration": (
        {"youtube", "tiktok"},
        {
            "en": "a sponsored integration in a video",
            "ru": "рекламную интеграцию в видео",
            "ro": "o integrare sponsorizată într-un video",
        },
    ),
    "review video": (
        {"youtube", "tiktok"},
        {
            "en": "a review video about the game",
            "ru": "видеообзор игры",
            "ro": "un video-review al jocului",
        },
    ),
    "giveaway": (
        set(PLATFORM_SHARES),
        {
            "en": "a giveaway with in-game prizes",
            "ru": "розыгрыш игровых призов",
            "ro": "un giveaway cu premii în joc",
        },
    ),
    "stream sponsorship": (
        {"twitch", "youtube"},
        {
            "en": "a sponsored stream",
            "ru": "спонсорский стрим",
            "ro": "un stream sponsorizat",
        },
    ),
    "shorts series": (
        {"youtube", "tiktok", "instagram"},
        {
            "en": "a series of shorts about the game",
            "ru": "серию коротких видео об игре",
            "ro": "o serie de clipuri scurte despre joc",
        },
    ),
    "long-term ambassador": (
        set(PLATFORM_SHARES),
        {
            "en": "a long-term ambassador partnership",
            "ru": "долгосрочное сотрудничество в роли амбассадора",
            "ro": "un parteneriat pe termen lung ca ambasador",
        },
    ),
    "sponsored post": (
        {"telegram", "instagram"},
        {
            "en": "a sponsored post",
            "ru": "рекламный пост",
            "ro": "o postare sponsorizată",
        },
    ),
}

# Words of the texts, per message language.
TOPICS = {
    "en": ["about strategy games", "about mobile games", "about mobile strategy games"],
    "ru": ["про стратегии", "про мобильные игры", "про мобильные стратегии"],
    "ro": [
        "despre jocuri de strategie",
        "despre jocuri mobile",
        "despre strategii pe mobil",
    ],
}
ON_PLATFORM = {
    "en": {platform: f"on {name}" for platform, name in PLATFORM_NAMES.items()},
    "ru": {
        "youtube": "на YouTube",
        "twitch": "на Twitch",
        "tiktok": "в TikTok",
        "instagram": "в Instagram",
        "telegram": "в Telegram",
    },
    "ro": {platform: f"pe {name}" for platform, name in PLATFORM_NAMES.items()},
}
AUDIENCE_WORDS = {
    "en": {
        "youtube": "subscribers",
        "telegram": "subscribers",
        "twitch": "followers",
        "tiktok": "followers",
        "instagram": "followers",
    },
    "ru": {
        "youtube": "подписчиков",
        "telegram": "подписчиков",
        "twitch": "фолловеров",
        "tiktok": "подписчиков",
        "instagram": "подписчиков",
    },
    "ro": {
        "youtube": "abonați",
        "telegram": "abonați",
        "twitch": "urmăritori",
        "tiktok": "urmăritori",
        "instagram": "urmăritori",
    },
}
# The audience's language as each message language names it.
LANGUAGE_NAMES = {
    "en": {
        "ru": "Russian-speaking",
        "ro": "Romanian-speaking",
        "en": "English-speaking",
        **{name: f"{name}-speaking" for name in OTHER_AUDIENCES.values()},
    },
    "ru": {
        "ru": "русскоязычная",
        "ro": "румыноязычная",
        "en": "англоязычная",
        "Turkish": "турецкоязычная",
        "Spanish": "испаноязычная",
        "Portuguese": "португалоязычная",
        "Polish": "польскоязычная",
        "German": "немецкоязычная",
    },
    "ro": {
        "ru": "vorbitor de rusă",
        "ro": "vorbitor de română",
        "en": "vorbitor de engleză",
        "Turkish": "vorbitor de turcă",
        "Spanish": "vorbitor de spaniolă",
        "Portuguese": "vorbitor de portugheză",
        "Polish": "vorbitor de poloneză",
        "German": "vorbitor de germană",
    },
}
# Country names after "from", "из" and "din".
COUNTRY_NAMES = {
    "en": {
        "MD": "Moldova", "KZ": "Kazakhstan", "UZ": "Uzbekistan", "RU": "Russia",
        "RO": "Romania", "GB": "the UK", "US": "the US", "DE": "Germany",
        "PL": "Poland", "IN": "India", "BR": "Brazil", "TR": "Turkey", "ES": "Spain",
    },
    "ru": {
        "MD": "Молдовы", "KZ": "Казахстана", "UZ": "Узбекистана", "RU": "России",
        "RO": "Румынии", "GB": "Великобритании", "US": "США", "DE": "Германии",
        "PL": "Польши", "IN": "Индии", "BR": "Бразилии", "TR": "Турции", "ES": "Испании",
    },
    "ro": {
        "MD": "Republica Moldova", "KZ": "Kazahstan", "UZ": "Uzbekistan", "RU": "Rusia",
        "RO": "România", "GB": "Marea Britanie", "US": "SUA", "DE": "Germania",
        "PL": "Polonia", "IN": "India", "BR": "Brazilia", "TR": "Turcia", "ES": "Spania",
    },
}  # fmt: skip

# Message templates: per channel, a list of templates, each in ru, ro and en.
# A part in [brackets] is left out when the application does not state the
# link ({link}) or the audience ({audience}) inside it.
TEMPLATES = {
    "form": [
        {
            "en": "Hi! I'd love to work with {game}. The details are in the form.",
            "ru": "Здравствуйте! Хочу поработать с {game}, подробности в форме.",
            "ro": "Bună ziua! Aș vrea să colaborez cu {game}, detaliile sunt în formular.",
        },
        {
            "en": "Big fan of strategy games. I'd like to offer {offer} for {game}.",
            "ru": "Обожаю стратегии! Хочу предложить {offer} для {game}.",
            "ro": "Îmi plac jocurile de strategie. Vă propun {offer} pentru {game}.",
        },
        {
            "en": "Hello from {nick}! Looking forward to working together.",
            "ru": "Привет от {nick}! Давайте сотрудничать.",
            "ro": "Salutări de la {nick}! Abia aștept să colaborăm.",
        },
    ],
    "discord": [
        {
            "en": (
                "hey! {nick} here, I make content {topic} {on_platform}[ ({link})]\n"
                "[{audience}, ]mostly {aud_lang} folks from {aud_country}\n"
                "would love to do {offer} for {game}, who should I talk to?"
            ),
            "ru": (
                "привет! это {nick}, делаю контент {topic} {on_platform}[ ({link})]\n"
                "[{audience}, ]аудитория в основном {aud_lang}, из {aud_country}\n"
                "хочу предложить {offer} для {game}, к кому обратиться?"
            ),
            "ro": (
                "salut! sunt {nick}, fac conținut {topic} {on_platform}[ ({link})]\n"
                "[{audience}, ]publicul e mai ales {aud_lang}, din {aud_country}\n"
                "aș vrea să vă propun {offer} pentru {game}, cu cine pot vorbi?"
            ),
        },
        {
            "en": (
                "Hi {game} team 👋\n"
                "I'm {nick}, a {platform} creator.[ Channel: {link}]\n"
                "[I have {audience}. ]My audience is mostly {aud_lang}, from {aud_country}.\n"
                "I'm interested in {offer}. Can we chat?"
            ),
            "ru": (
                "Здравствуйте, команда {game} 👋\n"
                "Я {nick}, веду канал {on_platform}.[ Ссылка: {link}]\n"
                "[У меня {audience}. ]Аудитория в основном {aud_lang}, из {aud_country}.\n"
                "Предлагаю {offer}. Можно обсудить?"
            ),
            "ro": (
                "Bună ziua, echipa {game} 👋\n"
                "Sunt {nick} și am un canal {on_platform}.[ Link: {link}]\n"
                "[Am {audience}. ]Publicul meu este în mare parte {aud_lang}, "
                "din {aud_country}.\n"
                "Vă propun {offer}. Putem discuta?"
            ),
        },
        {
            "en": (
                "is this the right place for partnerships?\n"
                "{nick} {on_platform}[: {link}]\n"
                "[{audience}, ]{aud_lang} audience, mostly {aud_country}\n"
                "thinking about {offer}, lmk"
            ),
            "ru": (
                "сюда писать по партнёрству?\n"
                "{nick} {on_platform}[: {link}]\n"
                "[{audience}, ]в основном {aud_lang} аудитория из {aud_country}\n"
                "хочу предложить {offer}, напишите плиз"
            ),
            "ro": (
                "aici se scrie pentru parteneriate?\n"
                "{nick} {on_platform}[: {link}]\n"
                "[{audience}, ]public {aud_lang}, mai ales din {aud_country}\n"
                "m-ar interesa {offer}, scrieți-mi vă rog"
            ),
        },
    ],
    # Email: (subject, body).
    "email": [
        {
            "en": (
                "Partnership proposal: {nick} x {game}",
                "Hello,\n\n"
                "My name is {nick} and I run a {platform} channel {topic}."
                "[ Here it is: {link}]\n"
                "[The channel has {audience}. ]Most of my audience is {aud_lang}, "
                "from {aud_country}.\n\n"
                "I would like to offer {offer}. I can share channel statistics "
                "if needed.\n\n"
                "Best regards,\n{nick}",
            ),
            "ru": (
                "Сотрудничество: {nick} и {game}",
                "Здравствуйте!\n\n"
                "Меня зовут {nick}, я веду канал {on_platform} {topic}."
                "[ Ссылка: {link}]\n"
                "[На канале {audience}. ]Аудитория в основном {aud_lang}, "
                "из {aud_country}.\n\n"
                "Хочу предложить {offer}. Могу прислать статистику канала.\n\n"
                "С уважением,\n{nick}",
            ),
            "ro": (
                "Propunere de colaborare: {nick} x {game}",
                "Bună ziua,\n\n"
                "Mă numesc {nick} și am un canal {on_platform} {topic}."
                "[ Link: {link}]\n"
                "[Canalul are {audience}. ]Publicul este în mare parte {aud_lang}, "
                "din {aud_country}.\n\n"
                "Aș dori să vă propun {offer}. Pot trimite statisticile canalului.\n\n"
                "Cu respect,\n{nick}",
            ),
        },
        {
            "en": (
                "Collaboration with {game}",
                "Hi there!\n\n"
                "I'm {nick}, a {platform} creator.[ My channel: {link}]\n"
                "[I have {audience}. ]My viewers are mostly {aud_lang}, "
                "from {aud_country}.\n\n"
                "I'm interested in {offer} for {game}. Let me know if this works "
                "for you.\n\n"
                "Thanks,\n{nick}\n{email}",
            ),
            "ru": (
                "Предложение о сотрудничестве",
                "Добрый день!\n\n"
                "Я {nick}, автор канала {on_platform} {topic}.[ Вот он: {link}]\n"
                "[У меня {audience}. ]Аудитория {aud_lang}, больше всего зрителей "
                "из {aud_country}.\n\n"
                "Предлагаю {offer} для {game}. Жду ответа.\n\n"
                "{nick}\n{email}",
            ),
            "ro": (
                "Colaborare cu {game}",
                "Salut!\n\n"
                "Sunt {nick}, creator {on_platform}.[ Canalul meu: {link}]\n"
                "[Am {audience}. ]Publicul meu e mai ales {aud_lang}, "
                "din {aud_country}.\n\n"
                "M-ar interesa {offer} pentru {game}. Aștept un răspuns.\n\n"
                "Mulțumesc,\n{nick}\n{email}",
            ),
        },
    ],
}
OPTIONAL_PART = re.compile(r"\[([^\[\]]*)\]")
# Discord message ids count milliseconds from the start of 2015.
DISCORD_EPOCH_MS = 1_420_070_400_000
# Tracking tokens in shared links: ?si=..., ?igsh=...
TOKEN_CHARACTERS = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass
class CreatorProfile:
    nickname: str
    platform: str
    channel_url: str
    audience_size: int | None
    audience_language: str  # ru, ro, en or other
    audience_country: str  # ISO 3166 alpha-2
    offer: str  # short English name, as the CRM shows it
    email: str
    discord_user: str
    telegram_user: str
    message_language: str  # ru, ro or en


@dataclass
class Application:
    channel: str  # form, discord or email
    external_id: str
    received_at: datetime  # UTC
    raw_text: str
    form_fields: dict
    creator: CreatorProfile
    has_link: bool = True  # the application states the channel link
    has_audience: bool = True  # the application states the audience size

    def to_payload(self) -> dict:
        return build_intake_payload(
            self.channel,
            self.external_id,
            self.raw_text,
            self.form_fields,
            self.received_at,
        )

    def stated_fields(self) -> dict:
        """What a correct reading of this application finds, as the AI answer.

        The creator's own fields, without the link or the audience when the
        application leaves them out.
        """
        creator = self.creator
        return {
            "nickname": creator.nickname,
            "platform": creator.platform,
            "channel_url": creator.channel_url if self.has_link else None,
            "contact": creator.discord_user
            if self.channel == "discord"
            else creator.email,
            "audience_size": creator.audience_size if self.has_audience else None,
            "audience_language": creator.audience_language,
            "audience_country": creator.audience_country,
            "offer": creator.offer,
        }


def build_intake_payload(
    channel: str,
    external_id: str,
    raw_text: str,
    form_fields: dict,
    received_at: datetime | None = None,
) -> dict:
    """The JSON body of POST /webhook/partner-intake.

    received_at goes in ISO 8601, in UTC, and only when given: without it the
    database stamps the time of arrival.
    """
    if channel not in CHANNELS:
        raise ValueError(f"channel must be one of: {', '.join(CHANNELS)}")
    payload = {
        "channel": channel,
        "external_id": external_id,
        "raw_text": raw_text,
        "form_fields": form_fields,
    }
    if received_at is not None:
        if received_at.tzinfo is None:
            raise ValueError("received_at needs a time zone")
        payload["received_at"] = received_at.astimezone(timezone.utc).isoformat()
    return payload


def is_hot(creator: CreatorProfile) -> bool:
    """Hot under the default scoring rules."""
    return (
        creator.audience_size is not None
        and creator.audience_size >= BIG_AUDIENCE
        and creator.audience_language in GAME_LANGUAGES
        and creator.audience_country in MARKETS
        and creator.platform in VIDEO_PLATFORMS
    )


def round_audience(size: float) -> int:
    """Round the way people state it: 640, 4 700, 23 000, 185 000, 1 200 000."""
    if size < 1_000:
        step = 10
    elif size < 10_000:
        step = 100
    elif size < 1_000_000:
        step = 1_000
    else:
        step = 100_000
    return max(step, round(size / step) * step)


def build_creator(
    nickname: str,
    handle: str,
    platform: str,
    audience_size: int | None,
    audience_language: str,
    audience_country: str,
    offer: str,
    message_language: str,
) -> CreatorProfile:
    """A creator whose link and contacts all come from one handle."""
    return CreatorProfile(
        nickname=nickname,
        platform=platform,
        channel_url=CHANNEL_URLS[platform].format(handle),
        audience_size=audience_size,
        audience_language=audience_language,
        audience_country=audience_country,
        offer=offer,
        email=f"{handle.lower().replace('_', '.')}@example.com",
        discord_user=handle.lower(),
        telegram_user=handle.replace(".", "_"),
        message_language=message_language,
    )


def make_handle(rng: random.Random, words: list[str], platform: str) -> str:
    style = rng.choice(HANDLE_STYLES[platform])
    if style == "camel":
        return "".join(words)
    separator = {"lower": "", "underscore": "_", "dot": "."}[style]
    return separator.join(words).lower()


def _draw_creator(
    rng: random.Random, message_language: str | None, hot: bool
) -> CreatorProfile:
    language = message_language or weighted_choice(rng, cfg.LANGUAGES)
    if hot:
        audience_language = language
        countries = AUDIENCE_COUNTRIES[language]
        country = weighted_choice(
            rng, {c: share for c, share in countries.items() if c in MARKETS}
        )
        platform = weighted_choice(
            rng, {p: PLATFORM_SHARES[p] for p in VIDEO_PLATFORMS}
        )
        buckets = [bucket for bucket in AUDIENCE_BUCKETS if bucket[1] >= BIG_AUDIENCE]
    else:
        audience_language = weighted_choice(rng, AUDIENCE_LANGUAGES[language])
        if audience_language == "other":
            country = rng.choice(list(OTHER_AUDIENCES))
        else:
            country = weighted_choice(rng, AUDIENCE_COUNTRIES[audience_language])
        platform = weighted_choice(rng, PLATFORM_SHARES)
        buckets = AUDIENCE_BUCKETS
    _, low, high = rng.choices(buckets, weights=[bucket[0] for bucket in buckets])[0]
    audience = round_audience(math.exp(rng.uniform(math.log(low), math.log(high))))
    offer = rng.choice([name for name, (fits, _) in OFFERS.items() if platform in fits])
    words = [rng.choice(NICK_FIRST), rng.choice(NICK_SECOND)]
    if rng.random() < SUFFIX_SHARE:
        words.append(rng.choice(NICK_SUFFIXES))
    return build_creator(
        nickname="".join(words),
        handle=make_handle(rng, words, platform),
        platform=platform,
        audience_size=audience,
        audience_language=audience_language,
        audience_country=country,
        offer=offer,
        message_language=language,
    )


def make_creator(
    rng: random.Random,
    *,
    message_language: str | None = None,
    hot: bool | None = None,
) -> CreatorProfile:
    """A made-up creator who writes in message_language (random when None).

    hot=True gives a creator who is hot under the default scoring rules,
    hot=False one who is not, None either, as often as it happens.
    """
    while True:
        creator = _draw_creator(rng, message_language, hot is True)
        if hot is None or is_hot(creator) == hot:
            return creator


def audience_numbers(size: int, language: str) -> list[str]:
    """Ways people write an audience size: 45,000 / 45 000 / 45.000, 45k, 1.2M."""
    separator = {"en": ",", "ru": " ", "ro": "."}[language]
    decimal = "." if language == "en" else ","
    numbers = [f"{size:,}".replace(",", separator)]
    if 1_000 <= size < 1_000_000:
        thousands = f"{size / 1_000:g}".replace(".", decimal)
        numbers += {
            "en": [f"{thousands}k", f"{thousands}K"],
            "ru": [f"{thousands} тыс.", f"{thousands}к"],
            "ro": [f"{thousands}k"],
        }[language]
    elif size >= 1_000_000:
        millions = f"{size / 1_000_000:g}".replace(".", decimal)
        numbers += {
            "en": [f"{millions}M"],
            "ru": [f"{millions} млн"],
            "ro": [f"{millions}M"],
        }[language]
    return numbers


def audience_phrases(size: int, platform: str, language: str) -> list[str]:
    """Every way a creator states the audience: '45k followers', '45.000 de abonați'."""
    word = AUDIENCE_WORDS[language][platform]
    phrases = []
    for number in audience_numbers(size, language):
        # Romanian puts "de" after numbers ending in 20..99 or 00: 45.000 de abonați.
        last_two = size % 100
        if (
            language == "ro"
            and number[-1].isdigit()
            and (last_two == 0 or last_two >= 20)
        ):
            phrases.append(f"{number} de {word}")
        else:
            phrases.append(f"{number} {word}")
    return phrases


def form_audiences(size: int) -> list[int | str]:
    """Every way the audience may be typed into the form: 45000, '45 000', '45k'."""
    grouped = f"{size:,}"
    values = [
        size,
        str(size),
        grouped,
        grouped.replace(",", " "),
        grouped.replace(",", "."),
    ]
    if 1_000 <= size < 1_000_000:
        values.append(f"{size / 1_000:g}k")
    elif size >= 1_000_000:
        values.append(f"{size / 1_000_000:g}M")
    return values


def written_link(rng: random.Random, creator: CreatorProfile) -> str:
    """The channel link the way people paste it into a message."""
    url = creator.channel_url
    style = rng.random()
    if style < 0.5:
        return url
    if style < 0.8:
        return re.sub(r"^https://(www\.)?", "", url).rstrip("/")
    token = "".join(rng.choices(TOKEN_CHARACTERS, k=8))
    return {
        "youtube": url + rng.choice(["/videos", "/featured", f"?si={token}"]),
        "twitch": url + "/about",
        "tiktok": f"{url}?lang={creator.message_language}",
        "instagram": f"{url}?igsh={token}",
        "telegram": url.replace("https://t.me/", "https://telegram.me/"),
    }[creator.platform]


def fill(
    template: str, values: dict, include_link: bool, include_audience: bool
) -> str:
    """Fill a template; leave out the [parts] with a link or audience not stated."""

    def optional(part: re.Match) -> str:
        text = part.group(1)
        if ("{link}" in text and not include_link) or (
            "{audience}" in text and not include_audience
        ):
            return ""
        return text

    return OPTIONAL_PART.sub(optional, template).format(**values)


def external_id(channel: str, received_at: datetime, seq: int) -> str:
    """An id that looks like the channel's own message id and is unique per seq."""
    moment = received_at.astimezone(timezone.utc)
    if channel == "discord":
        milliseconds = int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS
        return str((milliseconds << 22) | (seq % 4096))
    if channel == "email":
        return f"<{moment:%Y%m%d%H%M%S}.{seq}@example.com>"  # the Message-ID header
    return f"form-{moment:%Y%m%d%H%M%S}-{seq}"


def render_application(
    rng: random.Random,
    creator: CreatorProfile,
    channel: str,
    received_at: datetime,
    seq: int,
    *,
    include_link: bool = True,
    include_audience: bool = True,
    template: int | None = None,
) -> Application:
    """One application of the creator through the channel.

    seq makes the external id unique. template picks a template by its number;
    None picks one at random.
    """
    if channel not in CHANNELS:
        raise ValueError(f"channel must be one of: {', '.join(CHANNELS)}")
    language = creator.message_language
    include_audience = include_audience and creator.audience_size is not None
    if creator.audience_language == "other":
        audience_language = OTHER_AUDIENCES[creator.audience_country]  # 'Turkish'
    else:
        audience_language = creator.audience_language
    values = {
        "nick": creator.nickname,
        "platform": PLATFORM_NAMES[creator.platform],
        "on_platform": ON_PLATFORM[language][creator.platform],
        "link": written_link(rng, creator),
        "audience": rng.choice(
            audience_phrases(creator.audience_size, creator.platform, language)
        )
        if include_audience
        else "",
        "aud_lang": LANGUAGE_NAMES[language][audience_language],
        "aud_country": COUNTRY_NAMES[language][creator.audience_country],
        "topic": rng.choice(TOPICS[language]),
        "offer": OFFERS[creator.offer][1][language],
        "game": cfg.GAME_NAME,
        "email": creator.email,
    }
    templates = TEMPLATES[channel]
    chosen = templates[template] if template is not None else rng.choice(templates)
    if channel == "form":
        raw_text = fill(chosen[language], values, include_link, include_audience)
        form_fields = {
            "nickname": creator.nickname,
            "platform": creator.platform,
            "channel_url": creator.channel_url if include_link else "",
            "audience_size": rng.choice(form_audiences(creator.audience_size))
            if include_audience
            else "",
            "audience_language": creator.audience_language,
            "country": creator.audience_country,
            "offer": creator.offer,
            "email": creator.email,
        }
    elif channel == "discord":
        raw_text = fill(chosen[language], values, include_link, include_audience)
        form_fields = {"discord_user": creator.discord_user}
    else:
        subject, body = chosen[language]
        subject = fill(subject, values, include_link, include_audience)
        body = fill(body, values, include_link, include_audience)
        raw_text = f"Subject: {subject}\n\n{body}"
        form_fields = {"from": creator.email, "subject": subject}
    return Application(
        channel=channel,
        external_id=external_id(channel, received_at, seq),
        received_at=received_at,
        raw_text=raw_text,
        form_fields=form_fields,
        creator=creator,
        has_link=include_link,
        has_audience=include_audience,
    )


def random_application(
    rng: random.Random, received_at: datetime, seq: int
) -> Application:
    """A new creator's application through a random channel.

    About 10% of free-text applications leave out the link and 15% the audience.
    """
    creator = make_creator(rng)
    channel = weighted_choice(rng, CHANNEL_SHARES)
    free_text = channel != "form"
    return render_application(
        rng,
        creator,
        channel,
        received_at,
        seq,
        include_link=not (free_text and rng.random() < NO_LINK_SHARE),
        include_audience=not (free_text and rng.random() < NO_AUDIENCE_SHARE),
    )
