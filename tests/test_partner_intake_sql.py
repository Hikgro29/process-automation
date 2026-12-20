"""Partner intake in SQL: parsing without AI, duplicates, the inbox queue."""

import re
import threading
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from simulator.db import connect

FORM = {
    "nickname": "SteamWarden",
    "platform": "",
    "channel_url": "https://www.youtube.com/@SteamWarden",
    "email": "steam.warden@example.com",
    "audience_size": "120k",
    "audience_language": "RU",
    "country": "md",
    "offer": "Sponsored integration in a weekly stream",
}


def one(conn, query: str, *params):
    return conn.execute(query, params).fetchone()[0]


def add_inbox(
    conn,
    channel: str,
    raw_text: str = "",
    form_fields: dict | None = None,
    received_at: str = "2026-12-19 08:00+00",
) -> int:
    return one(
        conn,
        "INSERT INTO partner_inbox (channel, external_id, raw_text, form_fields, received_at) "
        "VALUES (%s, gen_random_uuid()::text, %s, %s, %s) RETURNING id",
        channel,
        raw_text,
        Jsonb(form_fields or {}),
        received_at,
    )


def register(conn, inbox_id: int) -> dict:
    """What the processing workflow does without AI: fields, then registration."""
    return one(
        conn,
        "SELECT register_application(%s, fields_from_inbox(%s))",
        inbox_id,
        inbox_id,
    )


def partner(conn, partner_id: int) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            "SELECT * FROM partners WHERE id = %s", (partner_id,)
        ).fetchone()


def claim(conn) -> list[tuple]:
    return conn.execute("SELECT id, attempts FROM claim_inbox()").fetchall()


CHANNEL_KEYS = {
    "https://www.YouTube.com/@IronWolf/videos?si=1": "youtube.com/@ironwolf",
    "http://m.youtube.com/channel/UCAbC123": "youtube.com/channel/UCAbC123",
    "https://twitch.tv/GearQueen#about": "twitch.tv/gearqueen",
    "https://telegram.me/BaronPlays": "t.me/baronplays",
    "HTTPS://TikTok.com/@Knight_MD": "tiktok.com/@knight_md",
    "youtube.com/c/CogMaster/featured": "youtube.com/c/cogmaster",
    "https://twitter.com/RavenRO/": "x.com/ravenro",
    "https://raven.example.com/Streams/": "raven.example.com/streams",
    "@ironwolf": None,
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ": None,  # a video, not a channel
    "https://twitch.tv/videos/123456": None,  # a recording, not a channel
    "https://www.tiktok.com/": None,  # the site, not a channel
    "   ": None,
}


def test_channel_links_are_normalised(conn):
    keys = {
        url: one(conn, "SELECT normalize_channel_url(%s)", url) for url in CHANNEL_KEYS
    }
    assert keys == CHANNEL_KEYS
    assert one(conn, "SELECT normalize_channel_url(NULL)") is None


# A link to one video, post or clip names its channel where its path carries
# one, and no channel where it does not.
VIDEO_LINKS = {
    "youtu.be/dQw4w9WgXcQ": None,
    "https://youtu.be/dQw4w9WgXcQ?t=42": None,
    "tiktok.com/@IronWolf/video/123": "tiktok.com/@ironwolf",
    "tiktok.com/t/ZT123": None,
    "https://www.tiktok.com/embed/v2/123": None,
    "vm.tiktok.com/ZM123": None,
    "https://vt.tiktok.com/ZS123/": None,
    "instagram.com/p/C0d3x": None,
    "instagram.com/reel/abc": None,
    "https://www.instagram.com/stories/ironwolf/123/": "instagram.com/ironwolf",
    "instagram.com/IronWolf/": "instagram.com/ironwolf",
    "instagram.com/ironwolf/reels": "instagram.com/ironwolf",
    "x.com/RavenRO/status/123": "x.com/ravenro",
    "https://twitter.com/RavenRO/status/123?s=20": "x.com/ravenro",
    "x.com/i/web/status/1": None,
    "https://x.com/search?q=clockwork": None,
    "t.me/BaronPlays/123": "t.me/baronplays",
    "t.me/s/BaronPlays": "t.me/baronplays",
    "t.me/+AbCdEf": None,
    "t.me/joinchat/AbC": None,
    "clips.twitch.tv/SomeClip": None,
    "twitch.tv/gearqueen/clip/xyz": "twitch.tv/gearqueen",
}


def test_a_link_to_one_video_names_its_channel_or_none(conn):
    keys = {
        url: one(conn, "SELECT normalize_channel_url(%s)", url) for url in VIDEO_LINKS
    }
    assert keys == VIDEO_LINKS


# On t.me, instagram.com, x.com and twitch.tv a path names an account only when
# it looks like a username there and is not a path the site keeps for itself. A
# key such as t.me/c would merge every creator who sends a private-chat link.
SITE_PATHS = {
    "t.me/c/1234567890/42": None,
    "t.me/addstickers/SomePack": None,
    "t.me/addlist/AbCdEf": None,
    "t.me/boost/BaronPlays": "t.me/baronplays",
    "t.me/proxy?server=x": None,
    "t.me/ab": None,  # too short for a Telegram username
    "t.me/1channel": None,  # a Telegram username starts with a letter
    "instagram.com/share/AbC": None,
    "instagram.com/s/AbC": None,
    "instagram.com/_u/IronWolf": "instagram.com/ironwolf",
    "instagram.com/stories/IronWolf/123": "instagram.com/ironwolf",
    "instagram.com/stories/highlights/17912345678901234": None,
    "instagram.com/reels/xyz": None,
    "instagram.com/tv/xyz": None,
    "instagram.com/explore/tags/x": None,
    "x.com/home": None,
    "x.com/hashtag/x": None,
    "x.com/intent/tweet": None,
    "x.com/share": None,
    "x.com/explore": None,
    "x.com/this_name_is_far_too_long": None,
    "m.twitch.tv/clip/SomeSlug": None,
    "twitch.tv/directory/game/X": None,
    "twitch.tv/gearqueen/clip/xyz": "twitch.tv/gearqueen",
    "twitch.tv/abc": None,  # too short for a Twitch username
    # Creators write the account with an @ the site does not use in its links.
    "instagram.com/@IronWolf": "instagram.com/ironwolf",
    "t.me/@BaronPlays": "t.me/baronplays",
    "https://x.com/@RavenRO/status/1": "x.com/ravenro",
}


def test_paths_a_site_keeps_for_itself_name_no_account(conn):
    keys = {
        url: one(conn, "SELECT normalize_channel_url(%s)", url) for url in SITE_PATHS
    }
    assert keys == SITE_PATHS


# Only the known shapes of a link to an account count there; any other path
# names no account, whatever its segments look like. Every shape has a row here
# or in VIDEO_LINKS and SITE_PATHS.
ACCOUNT_LINKS = {
    # t.me: <user>, <user>/<post>, s/<user>, s/<user>/<post>, boost/<user>
    "t.me/s/BaronPlays/123": "t.me/baronplays",
    "t.me/s/boost": None,
    "t.me/@boost/x": None,
    "t.me/BaronPlays/notapost": None,
    # instagram.com: <user>, <user>/reels|tagged|guides, stories/<user>,
    # stories/<user>/<id>, _u/<user>
    "https://www.instagram.com/invites/contact/?i=1abc&utm_content=2def": None,
    "instagram.com/IronWolf/tagged": "instagram.com/ironwolf",
    "instagram.com/IronWolf/guides": "instagram.com/ironwolf",
    "instagram.com/stories/IronWolf": "instagram.com/ironwolf",
    "instagram.com/IronWolf/unknown/page": None,
    "instagram.com/_u/_u": None,
    "instagram.com/@_u": None,
    "instagram.com/invites": None,
    "instagram.com/stories": None,
    # x.com: <user>, <user>/status/<id>/..., <user>/media and the other tabs
    "x.com/RavenRO/media": "x.com/ravenro",
    "x.com/RavenRO/with_replies": "x.com/ravenro",
    "x.com/RavenRO/verified_followers": "x.com/ravenro",
    "x.com/RavenRO/likes": "x.com/ravenro",
    "x.com/RavenRO/highlights": "x.com/ravenro",
    "x.com/RavenRO/articles": "x.com/ravenro",
    "x.com/RavenRO/followers": "x.com/ravenro",
    "x.com/RavenRO/following": "x.com/ravenro",
    "x.com/RavenRO/status/1/photo/1": "x.com/ravenro",
    "x.com/premium": None,
    "x.com/verified": None,
    "x.com/communities": None,
    "x.com/lists": None,
    "x.com/bookmarks": None,
    "x.com/topics": None,
    "x.com/en": None,
    "x.com/RavenRO/unknown": None,
    "x.com/RavenRO/status/notanumber": None,
    # twitch.tv: <user>, <user>/videos|clips|about|schedule|collections,
    # <user>/clip/<slug>, subs/<user>
    "https://www.twitch.tv/subs/GearQueen": "twitch.tv/gearqueen",
    "https://www.twitch.tv/embed/gearqueen/chat?parent=example.com": None,
    "twitch.tv/gearqueen/videos": "twitch.tv/gearqueen",
    "twitch.tv/gearqueen/about": "twitch.tv/gearqueen",
    "twitch.tv/gearqueen/clips": "twitch.tv/gearqueen",
    "twitch.tv/gearqueen/schedule": "twitch.tv/gearqueen",
    "twitch.tv/gearqueen/collections": "twitch.tv/gearqueen",
    "twitch.tv/gearqueen/somethingelse/x": None,
    "twitch.tv/embed": None,
    "twitch.tv/subs": None,
}


def test_only_the_known_shapes_of_an_account_link_count(conn):
    keys = {
        url: one(conn, "SELECT normalize_channel_url(%s)", url) for url in ACCOUNT_LINKS
    }
    assert keys == ACCOUNT_LINKS


# On a site the rules do not know, the creator may be named in the query or the
# fragment, which url_parts drops: a link with ? or # gives no key there.
OTHER_SITES = {
    "https://www.facebook.com/profile.php?id=100012345678901": None,
    "https://m.facebook.com/profile.php?id=100098765432109": None,
    "https://www.facebook.com/watch/?v=123": None,
    "https://web.telegram.org/k/#@BaronPlays": None,
    "https://player.twitch.tv/?channel=gearqueen&parent=example.com": None,
    "https://ironwolf.example.com/#streams": None,
    # without ? or #, as before: a bare own site, a page of a site
    "https://ironwolf.example.com/": "ironwolf.example.com",
    "https://example.com/ironwolf": "example.com/ironwolf",
}


def test_a_link_to_an_unknown_site_with_a_query_gives_no_key(conn):
    keys = {
        url: one(conn, "SELECT normalize_channel_url(%s)", url) for url in OTHER_SITES
    }
    assert keys == OTHER_SITES
    # The named platforms still drop their query: it names no account there.
    query = "SELECT normalize_channel_url(%s)"
    assert one(conn, query, "https://www.youtube.com/@IronWolf?si=1") == (
        "youtube.com/@ironwolf"
    )
    assert one(conn, query, "https://www.instagram.com/ravenro/?igsh=AbC") == (
        "instagram.com/ravenro"
    )


DOCS = Path(__file__).resolve().parents[1] / "docs" / "partners.md"


def test_the_keys_in_the_docs_are_the_keys_the_function_gives(conn):
    # The examples table of the Deduplication section: `link` | `key` or no key.
    text = DOCS.read_text(encoding="utf-8")
    section = text.split("\n## Deduplication\n", 1)[1].split("\n## ", 1)[0]
    lines = [line.strip() for line in section.splitlines()]
    start = lines.index("| Written | Key |")
    table = []
    for line in lines[start + 2 :]:  # after the header and the |---|---| line
        if not line.startswith("|"):
            break
        table.append(line)
    rows = re.findall(r"^\| `([^`]+)` \| (?:`([^`]+)`|no key)", "\n".join(table), re.M)
    assert len(rows) == len(table)  # every row of the table is checked
    for url, key in rows:
        assert one(conn, "SELECT normalize_channel_url(%s)", url) == (key or None), url


PLATFORMS = {
    "https://www.youtube.com/@IronWolf": "youtube",
    "youtu.be/dQw4w9WgXcQ": "youtube",
    "twitch.tv/gearqueen": "twitch",
    "https://www.tiktok.com/@knight_md": "tiktok",
    "instagram.com/raven.ro": "instagram",
    "https://telegram.me/BaronPlays": "telegram",
    "https://x.com/ravenro": "other",
    # short links to one video or clip still say which platform it is
    "vm.tiktok.com/ZM123": "tiktok",
    "https://vt.tiktok.com/ZS123/": "tiktok",
    "clips.twitch.tv/SomeClip": "twitch",
    "@ironwolf": None,
}


def test_platform_comes_from_the_link(conn):
    platforms = {
        url: one(conn, "SELECT platform_from_url(%s)", url) for url in PLATFORMS
    }
    assert platforms == PLATFORMS
    assert one(conn, "SELECT platform_from_url(NULL)") is None


# The handle in a link, as written: it becomes the nickname when nobody gives one.
HANDLES = {
    "https://www.youtube.com/@IronWolf/videos": "IronWolf",
    "youtube.com/channel/UCAbC123": None,  # a channel id is no handle
    "tiktok.com/@Knight_MD/video/123": "Knight_MD",
    "https://twitch.tv/GearQueen#about": "GearQueen",
    "twitch.tv/directory/game/X": None,
    "x.com/RavenRO/status/1": "RavenRO",
    "x.com/home": None,
    "t.me/s/BaronPlays": "BaronPlays",
    "t.me/BaronPlays/123": "BaronPlays",
    "t.me/c/1234567890/42": None,
    "instagram.com/IronWolf/reels": "IronWolf",
    "instagram.com/stories/IronWolf/123": "IronWolf",
    "instagram.com/p/C0d3x": None,
    "youtu.be/dQw4w9WgXcQ": None,
    "instagram.com/@IronWolf/": "IronWolf",
    "t.me/@BaronPlays": "BaronPlays",
    "x.com/@RavenRO": "RavenRO",
}


def test_the_handle_is_read_from_the_link_as_written(conn):
    handles = {url: one(conn, "SELECT handle_from_url(%s)", url) for url in HANDLES}
    assert handles == HANDLES


def test_on_account_sites_the_handle_names_the_account_of_the_key(conn):
    # t.me, instagram.com, x.com and twitch.tv: a link without a key has no
    # handle, and a key's account is the handle in lower case.
    links = [*CHANNEL_KEYS, *VIDEO_LINKS, *SITE_PATHS, *ACCOUNT_LINKS, *HANDLES]
    query = (
        "SELECT p.host, handle_from_url(%s), normalize_channel_url(%s) "
        "FROM url_parts(%s) AS p"
    )
    checked = 0
    for url in links:
        host, handle, key = conn.execute(query, (url, url, url)).fetchone()
        if host in ("t.me", "instagram.com", "x.com", "twitch.tv"):
            account = key.split("/", 1)[1] if key else None
            assert (handle.lower() if handle else None) == account, url
            checked += 1
    assert checked >= 70


def test_nicknames_and_contacts_are_normalised(conn):
    def nickname(value):
        return one(conn, "SELECT normalize_nickname(%s)", value)

    def contact(value):
        return one(conn, "SELECT normalize_contact(%s)", value)

    assert nickname("@Iron Wolf ") == "ironwolf"
    assert nickname("   ") is None
    assert contact(" Iron.Wolf@Example.com") == "iron.wolf@example.com"
    assert contact("@BaronPlays") == "@baronplays"
    assert contact("") is None


LANGUAGES = {
    "Привет! У меня канал про стратегии": "ru",
    "Bună ziua, am un canal de jocuri": "ro",  # diacritics
    "Salut, am un canal si caut colaborare": "ro",  # Romanian words without them
    "Hi, I film my walks along the canal": "en",  # one Romanian-looking word is not enough
    "Hello! I stream strategy games": "en",
}


def test_message_language_is_detected(conn):
    languages = {
        text: one(conn, "SELECT detect_language(%s)", text) for text in LANGUAGES
    }
    assert languages == LANGUAGES
    assert one(conn, "SELECT detect_language('')") is None


AUDIENCES = {
    "120k subscribers": 120000,
    "120 000 подписчиков": 120000,
    "45.000 de abonați": 45000,
    "1.2M followers": 1200000,
    "Подписчиков: 15 тыс.": 15000,
    "Am 30 mii de urmăritori pe TikTok": 30000,
    "My channel has 500 videos and 20k subscribers": 20000,
    "I posted 300 videos": None,
}


def test_audience_size_is_found_next_to_its_word(conn):
    query = "SELECT (extract_basic_fields(%s)->>'audience_size')::integer"
    audiences = {text: one(conn, query, text) for text in AUDIENCES}
    assert audiences == AUDIENCES


# The multiplier written as a word, with a decimal comma; Romanian puts "de"
# before it from 20 on.
SPELLED_AUDIENCES = {
    "1.2 million subscribers": 1200000,
    "3 mln followers": 3000000,
    "1 миллион подписчиков": 1000000,
    "1,2 миллиона подписчиков": 1200000,
    "5 миллионов подписчиков": 5000000,
    "1,5 млн подписчиков": 1500000,
    "1 milion de abonați": 1000000,
    "1,2 milioane de abonați": 1200000,
    "45 de mii de abonați": 45000,
    "20 mii de urmăritori": 20000,
    # a space only groups thousands, also before a multiplier
    "Подписчиков: 1 200 тыс.": 1200000,
    "1 200 de mii de abonați": 1200000,
}


def test_audience_multiplier_may_be_a_word(conn):
    query = "SELECT (extract_basic_fields(%s)->>'audience_size')::integer"
    audiences = {text: one(conn, query, text) for text in SPELLED_AUDIENCES}
    assert audiences == SPELLED_AUDIENCES
    typed = {
        "1,2 млн": 1200000,
        "1.2 million": 1200000,
        "45 de mii": 45000,
        "1 200k": 1200000,
    }
    query = "SELECT clean_audience(to_jsonb(%s::text))"  # the form takes them too
    assert {value: one(conn, query, value) for value in typed} == typed


def test_free_text_gives_basic_fields(conn):
    text = (
        "Hi! I'm Iron Wolf, my channel is https://www.youtube.com/@IronWolf/videos "
        "with 120k subscribers. Write to iron.wolf@example.com."
    )
    assert one(conn, "SELECT extract_basic_fields(%s)", text) == {
        "nickname": "IronWolf",
        "platform": "youtube",
        "channel_url": "https://www.youtube.com/@IronWolf/videos",
        "contact": "iron.wolf@example.com",
        "audience_size": 120000,
        "audience_language": None,
        "audience_country": None,
        "offer": None,
        "message_language": "en",
    }


# The link that extract_basic_fields() finds in a text.
LINKS_IN_TEXT = {
    # a longer domain is not the platform's
    "Our x.company profile": None,
    "see t.messages": None,
    "instagram.community": None,
    # the end of a sentence is not part of the link
    "Find me on x.com/RavenRO.": "x.com/RavenRO",
    "Канал: t.me/BaronPlays, пишите!": "t.me/BaronPlays",
    "My channel (youtube.com/@IronWolf) has 120k subscribers": "youtube.com/@IronWolf",
    "Streams on twitch.tv": "twitch.tv",
}


def test_a_platform_link_ends_where_its_domain_ends(conn):
    query = "SELECT extract_basic_fields(%s)->>'channel_url'"
    links = {text: one(conn, query, text) for text in LINKS_IN_TEXT}
    assert links == LINKS_IN_TEXT


def test_contact_is_a_handle_outside_the_links(conn):
    text = "Канал t.me/BaronPlays и youtube.com/@BaronPlays, пишите @baron_manager."
    fields = one(conn, "SELECT extract_basic_fields(%s)", text)
    assert fields["channel_url"] == "t.me/BaronPlays"
    assert fields["contact"] == "@baron_manager"


def test_form_fields_are_taken_as_they_are(conn):
    inbox_id = add_inbox(conn, "form", form_fields=FORM)
    assert one(conn, "SELECT fields_from_inbox(%s)", inbox_id) == {
        "nickname": "SteamWarden",
        "platform": "youtube",
        "channel_url": "https://www.youtube.com/@SteamWarden",
        "contact": "steam.warden@example.com",
        "audience_size": 120000,
        "audience_language": "ru",
        "audience_country": "MD",
        "offer": "Sponsored integration in a weekly stream",
        "message_language": "en",
        "flag": None,
    }


def test_form_without_link_and_nickname_needs_manual_review(conn):
    form = {"email": "pixel.bard@example.com", "audience_size": 22000}
    fields = one(
        conn, "SELECT fields_from_inbox(%s)", add_inbox(conn, "form", form_fields=form)
    )
    assert fields["flag"] == "manual_review"
    assert fields["audience_size"] == 22000


@pytest.mark.parametrize(
    "channel, sender, contact",
    [
        ("telegram", {"telegram_user": "BaronPlays"}, "@BaronPlays"),
        (
            "telegram",
            {"telegram_user": "@BaronPlays", "telegram_chat_id": 100000001},
            "@BaronPlays",
        ),
        # Without a username the chat number names the sender: a display name is
        # free text, anyone may take "Baron" or even "BaronPlays".
        (
            "telegram",
            {"telegram_name": "Baron", "telegram_chat_id": 100000001},
            "tg:100000001",
        ),
        (
            "telegram",
            {"telegram_user": "Baron Plays", "telegram_chat_id": 100000001},
            "tg:100000001",
        ),
        ("discord", {"discord_user": "baron.plays"}, "baron.plays"),
        (
            "email",
            {"from": "Baron Plays <baron.plays@example.com>"},
            "baron.plays@example.com",
        ),
    ],
)
def test_free_text_is_parsed_by_rules_with_the_sender_as_contact(
    conn, channel, sender, contact
):
    text = "Salut! Am un canal twitch.tv/BaronPlays cu 45.000 de abonați, vreau o colaborare."
    inbox_id = add_inbox(conn, channel, raw_text=text, form_fields=sender)
    assert one(conn, "SELECT fields_from_inbox(%s)", inbox_id) == {
        "nickname": "BaronPlays",
        "platform": "twitch",
        "channel_url": "twitch.tv/BaronPlays",
        "contact": contact,
        "audience_size": 45000,
        "audience_language": None,
        "audience_country": None,
        "offer": None,
        "message_language": "ro",
        "flag": "manual_review",
    }


def test_ai_answer_is_cleaned(conn):
    answer = {
        "nickname": "  PixelBard ",
        "platform": "Kick",
        "channel_url": "kick.com/pixelbard",
        "contact": "",
        "audience_size": 22000,
        "audience_language": "EN",
        "audience_country": "gb",
        "offer": "Review of the new kingdom",
    }
    assert one(conn, "SELECT validate_ai_fields(%s)", Jsonb(answer)) == {
        "nickname": "PixelBard",
        "platform": "other",
        "channel_url": "kick.com/pixelbard",
        "contact": None,
        "audience_size": 22000,
        "audience_language": "en",
        "audience_country": "GB",
        "offer": "Review of the new kingdom",
    }


def test_ai_values_outside_the_rules_become_null(conn):
    answer = {
        "nickname": "PixelBard",
        "channel_url": "my channel",
        "audience_size": -5,
        "audience_language": "fr",
        "audience_country": "GBR",
    }
    fields = one(conn, "SELECT validate_ai_fields(%s)", Jsonb(answer))
    assert {key: value for key, value in fields.items() if value is not None} == {
        "nickname": "PixelBard"
    }
    assert one(conn, "SELECT validate_ai_fields('{\"audience_size\": 12.5}')") is None


def test_unusable_ai_answer_gives_null(conn):
    assert one(conn, "SELECT validate_ai_fields(NULL)") is None
    assert one(conn, "SELECT validate_ai_fields(%s)", Jsonb(["IronWolf"])) is None
    assert one(conn, "SELECT validate_ai_fields(%s)", Jsonb({"nickname": " "})) is None


RULES = {
    "nickname": "BaronPlays",
    "platform": "twitch",
    "channel_url": "twitch.tv/BaronPlays",
    "contact": "@BaronPlays",
    "audience_size": 45000,
    "audience_language": None,
    "audience_country": None,
    "offer": None,
    "message_language": "ro",
    "flag": "manual_review",
}


def test_ai_values_win_and_the_flag_drops(conn):
    ai = {
        "nickname": "Baron Plays",
        "platform": "twitch",
        "channel_url": None,
        "contact": None,
        "audience_size": 46000,
        "audience_language": "ro",
        "audience_country": "RO",
        "offer": "Stream sponsorship",
    }
    assert one(conn, "SELECT merge_extracted(%s, %s)", Jsonb(RULES), Jsonb(ai)) == {
        **RULES,
        "nickname": "Baron Plays",
        "audience_size": 46000,
        "audience_language": "ro",
        "audience_country": "RO",
        "offer": "Stream sponsorship",
        "flag": None,
    }


def test_merge_keeps_the_rules_without_ai_and_flags_missing_identity(conn):
    assert one(conn, "SELECT merge_extracted(%s, NULL)", Jsonb(RULES)) == RULES
    nameless = {**RULES, "nickname": None, "channel_url": None}
    merged = one(
        conn,
        "SELECT merge_extracted(%s, %s)",
        Jsonb(nameless),
        Jsonb({"offer": "Shorts"}),
    )
    assert merged["flag"] == "manual_review"
    assert merged["offer"] == "Shorts"


def test_new_application_creates_a_partner(conn):
    inbox_id = add_inbox(
        conn, "form", raw_text="Hello from the form!", form_fields=FORM
    )
    result = register(conn, inbox_id)
    assert result == {
        "partner_id": result["partner_id"],
        "is_repeat": False,
        "already_registered": False,
        "applications_count": 1,
        "channels": ["form"],
    }
    row = partner(conn, result["partner_id"])
    assert row["nickname"] == "SteamWarden"
    assert row["channel_key"] == "youtube.com/@steamwarden"
    assert row["contact_key"] == "steam.warden@example.com"
    assert (row["platform"], row["audience_size"], row["flag"]) == (
        "youtube",
        120000,
        None,
    )
    assert row["texts"] == "[form · 2026-12-19 10:00] Hello from the form!"
    received = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    assert row["first_application_at"] == row["last_application_at"] == received
    inbox = conn.execute(
        "SELECT partner_id, is_repeat FROM partner_inbox WHERE id = %s", (inbox_id,)
    ).fetchone()
    assert inbox == (result["partner_id"], False)


def test_same_link_written_differently_is_one_partner(conn):
    first = register(conn, add_inbox(conn, "form", form_fields=FORM))
    text = "Hi again! youtube.com/@steamwarden/featured, any news?"
    second = register(
        conn, add_inbox(conn, "discord", text, {"discord_user": "steam_w"})
    )
    assert second["partner_id"] == first["partner_id"]
    assert second["is_repeat"] is True


def test_same_nickname_counts_only_on_a_known_platform(conn):
    def partner_of(**form) -> int:
        """The partner a form application is registered to."""
        return register(conn, add_inbox(conn, "form", form_fields=form))["partner_id"]

    gear_queen = partner_of(nickname="@Gear Queen", platform="twitch")
    assert partner_of(nickname="gearqueen", platform="Twitch") == gear_queen
    assert partner_of(nickname="gearqueen", platform="tiktok") != gear_queen
    duke = partner_of(nickname="Duke")
    assert partner_of(nickname="Duke") != duke  # platform unknown: not enough


def register_form(conn, **form) -> dict:
    return register(conn, add_inbox(conn, "form", form_fields=form))


def test_two_channel_links_are_two_partners_whatever_the_nickname(conn):
    # A common display name: two YouTube creators who both call themselves Alex.
    gaming = register_form(
        conn,
        nickname="Alex",
        platform="youtube",
        channel_url="https://www.youtube.com/@alexgaming",
        email="alex.gaming@example.com",
    )
    plays = register_form(
        conn,
        nickname="Alex",
        platform="youtube",
        channel_url="youtube.com/@alexplays",
        email="alex.plays@example.com",
    )
    assert plays["partner_id"] != gaming["partner_id"]
    assert (plays["is_repeat"], plays["applications_count"]) == (False, 1)
    keys = conn.execute("SELECT channel_key, contact_key FROM partners ORDER BY id")
    assert keys.fetchall() == [
        ("youtube.com/@alexgaming", "alex.gaming@example.com"),
        ("youtube.com/@alexplays", "alex.plays@example.com"),
    ]


def test_a_nickname_merges_when_one_side_has_no_link(conn):
    # The application has no link: it joins the partner with the nickname.
    linked = register_form(
        conn,
        nickname="Alex",
        platform="youtube",
        channel_url="https://www.youtube.com/@alexgaming",
        email="alex.gaming@example.com",
    )
    unlinked = register_form(
        conn, nickname="alex", platform="youtube", email="alex@example.com"
    )
    assert unlinked["partner_id"] == linked["partner_id"]
    assert unlinked["is_repeat"] is True
    # The partner has no link: the application's link joins it and becomes its key.
    first = register_form(
        conn, nickname="Duke", platform="twitch", email="duke@example.com"
    )
    second = register_form(
        conn,
        nickname="Duke",
        platform="twitch",
        channel_url="https://twitch.tv/Duke",
        email="duke.streams@example.com",
    )
    assert second["partner_id"] == first["partner_id"]
    assert partner(conn, first["partner_id"])["channel_key"] == "twitch.tv/duke"


def test_several_namesakes_are_not_merged_by_nickname(conn):
    def alex(**form) -> dict:
        return register_form(conn, nickname="Alex", platform="youtube", **form)

    gaming = alex(
        channel_url="youtube.com/@alexgaming", email="alex.gaming@example.com"
    )
    # One keyed Alex: an application without a link joins him.
    assert alex(email="alex@example.com")["partner_id"] == gaming["partner_id"]
    plays = alex(channel_url="youtube.com/@alexplays", email="alex.plays@example.com")
    # Two of them: the nickname cannot tell which one wrote, so it picks none,
    # and an application with a new contact makes a new partner...
    third = alex(email="alex.third@example.com")
    assert third["is_repeat"] is False
    assert third["partner_id"] not in (gaming["partner_id"], plays["partner_id"])
    # ...while the contact of one of them finds that one.
    again = alex(email="Alex.Plays@example.com")
    assert (again["partner_id"], again["is_repeat"]) == (plays["partner_id"], True)


def test_a_video_link_finds_its_creator_by_nickname(conn):
    # youtu.be names one video, not a channel: no key, so the nickname decides.
    channel = register_form(
        conn,
        nickname="IronWolf",
        platform="youtube",
        channel_url="youtube.com/@IronWolf",
        email="iron.wolf@example.com",
    )
    video = register_form(
        conn,
        nickname="IronWolf",
        platform="youtube",
        channel_url="https://youtu.be/dQw4w9WgXcQ",
        email="wolf.business@example.com",
    )
    assert video["partner_id"] == channel["partner_id"]
    assert (
        partner(conn, channel["partner_id"])["channel_key"] == "youtube.com/@ironwolf"
    )


def test_two_private_chat_links_are_two_partners(conn):
    # t.me/c/<chat>/<post> names a private chat, not an account: no key, so two
    # creators who each send one stay apart.
    baron = register_form(
        conn,
        nickname="BaronPlays",
        platform="telegram",
        channel_url="https://t.me/c/1234567890/42",
        email="baron.plays@example.com",
    )
    raven = register_form(
        conn,
        nickname="RavenRO",
        platform="telegram",
        channel_url="https://t.me/c/9876543210/7",
        email="raven.ro@example.com",
    )
    assert raven["partner_id"] != baron["partner_id"]
    assert partner(conn, raven["partner_id"])["channel_key"] is None


def test_two_facebook_profiles_are_two_partners(conn):
    # facebook.com/profile.php names the account in its query, which the key
    # cannot keep: no key, and two creators stay apart.
    first = register_form(
        conn,
        nickname="Iron Wolf",
        channel_url="https://www.facebook.com/profile.php?id=100012345678901",
        email="iron.wolf@example.com",
    )
    second = register_form(
        conn,
        nickname="Gear Queen",
        channel_url="https://www.facebook.com/profile.php?id=100098765432109",
        email="gear.queen@example.com",
    )
    assert second["partner_id"] != first["partner_id"]
    assert partner(conn, second["partner_id"])["channel_key"] is None


def test_two_tiktok_videos_of_one_creator_join_by_key(conn):
    # Other nicknames and emails: only the account in the video links joins them.
    first = register_form(
        conn,
        nickname="Knight",
        platform="tiktok",
        channel_url="https://www.tiktok.com/@Knight_MD/video/7300000000000000001",
        email="knight@example.com",
    )
    second = register_form(
        conn,
        nickname="Knight of Moldova",
        platform="tiktok",
        channel_url="tiktok.com/@knight_md/video/7300000000000000002?lang=ro",
        email="knight.md@example.com",
    )
    assert second["partner_id"] == first["partner_id"]
    assert partner(conn, first["partner_id"])["channel_key"] == "tiktok.com/@knight_md"


def test_same_contact_is_one_partner_and_fills_the_gaps(conn):
    email = add_inbox(
        conn,
        "email",
        "Hello! I'd like to collaborate.",
        {"from": "<raven.ro@example.com>"},
    )
    first = register(conn, email)
    assert partner(conn, first["partner_id"])["nickname"] == "raven.ro"
    form = {
        "nickname": "RavenRO",
        "channel_url": "instagram.com/raven.ro",
        "email": "Raven.RO@Example.com",
    }
    second = register(conn, add_inbox(conn, "form", form_fields=form))
    assert second["partner_id"] == first["partner_id"]
    row = partner(conn, first["partner_id"])
    assert (row["nickname"], row["platform"]) == ("RavenRO", "instagram")
    assert row["channel_key"] == "instagram.com/raven.ro"
    assert row["contact"] == "raven.ro@example.com"  # the first contact stays


def test_one_creator_in_three_channels_is_one_partner(conn):
    form = add_inbox(conn, "form", "Hello from the form!", FORM, "2026-12-19 08:00+00")
    discord = add_inbox(
        conn,
        "discord",
        "Привет! Это SteamWarden, youtube.com/@SteamWarden. Форму уже заполнил.",
        {"discord_user": "steamwarden"},
        "2026-12-19 08:01+00",
    )
    email = add_inbox(
        conn,
        "email",
        "Hi, SteamWarden here again. Did you get my form?",
        {"from": "SteamWarden <steam.warden@example.com>"},
        "2026-12-19 08:02+00",
    )
    results = [register(conn, inbox_id) for inbox_id in (form, discord, email)]
    assert len({result["partner_id"] for result in results}) == 1
    assert [result["is_repeat"] for result in results] == [False, True, True]
    assert results[-1]["applications_count"] == 3
    assert results[-1]["channels"] == ["form", "discord", "email"]
    row = partner(conn, results[0]["partner_id"])
    assert row["texts"].split("\n\n") == [
        "[form · 2026-12-19 10:00] Hello from the form!",
        "[discord · 2026-12-19 10:01] Привет! Это SteamWarden, youtube.com/@SteamWarden. "
        "Форму уже заполнил.",
        "[email · 2026-12-19 10:02] Hi, SteamWarden here again. Did you get my form?",
    ]
    assert row["last_application_at"] == datetime(
        2026, 12, 19, 8, 2, tzinfo=timezone.utc
    )


def test_registration_is_idempotent(conn):
    inbox_id = add_inbox(conn, "form", form_fields=FORM)
    first = register(conn, inbox_id)
    assert register(conn, inbox_id) == {**first, "already_registered": True}
    assert one(conn, "SELECT applications_count FROM partners") == 1


def test_parallel_applications_of_one_creator_wait_for_each_other(conn, db_url):
    first = add_inbox(conn, "form", form_fields=FORM)
    second = add_inbox(conn, "form", form_fields=FORM)
    conn.commit()
    register(conn, first)  # the transaction stays open and holds the lock
    outcome = {}

    def register_second() -> None:
        try:
            with connect(db_url) as other:
                outcome["result"] = register(other, second)
        except Exception as error:  # checked below, in the test's own thread
            outcome["error"] = error

    worker = threading.Thread(target=register_second)
    worker.start()
    worker.join(timeout=0.5)
    assert worker.is_alive()  # waits until the first registration commits
    conn.commit()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert outcome.get("error") is None
    assert outcome["result"]["is_repeat"] is True
    totals = conn.execute("SELECT count(*), max(applications_count) FROM partners")
    assert totals.fetchone() == (1, 2)


def test_claim_takes_new_applications_oldest_first(conn):
    ids = [add_inbox(conn, "form", form_fields=FORM) for _ in range(3)]
    claimed = conn.execute("SELECT id, status, attempts FROM claim_inbox(2)").fetchall()
    assert claimed == [(ids[0], "processing", 1), (ids[1], "processing", 1)]
    assert claim(conn) == [(ids[2], 1)]
    assert claim(conn) == []


def test_failed_application_waits_one_minute_per_attempt(conn):
    inbox_id = add_inbox(conn, "form", form_fields=FORM)
    fail = (
        "UPDATE partner_inbox SET status = 'failed', attempts = %s, "
        "claimed_at = now() - %s * interval '1 minute' WHERE id = %s"
    )
    conn.execute(fail, (3, 2, inbox_id))  # third attempt failed 2 minutes ago: wait
    assert claim(conn) == []
    conn.execute(fail, (3, 4, inbox_id))  # 4 minutes ago: try again
    assert claim(conn) == [(inbox_id, 4)]
    conn.execute(fail, (10, 60, inbox_id))  # ten attempts: give up
    assert claim(conn) == []


def test_application_stuck_in_processing_is_claimed_again(conn):
    inbox_id = add_inbox(conn, "form", form_fields=FORM)
    stuck = (
        "UPDATE partner_inbox SET status = 'processing', attempts = 1, "
        "claimed_at = now() - %s * interval '1 minute' WHERE id = %s"
    )
    conn.execute(stuck, (5, inbox_id))
    assert claim(conn) == []
    conn.execute(stuck, (11, inbox_id))
    assert claim(conn) == [(inbox_id, 2)]


def set_claim(conn, inbox_id: int, status: str, minutes_ago: int) -> None:
    conn.execute(
        "UPDATE partner_inbox SET status = %s, attempts = 1, "
        "claimed_at = now() - %s * interval '1 minute' WHERE id = %s",
        (status, minutes_ago, inbox_id),
    )


def claim_ages(conn) -> dict[int, int | None]:
    """Minutes since each inbox row was claimed, by id: 0 is now, None is never."""
    rows = conn.execute(
        "SELECT id, (extract(epoch FROM now() - claimed_at) / 60)::integer "
        "FROM partner_inbox ORDER BY id"
    ).fetchall()
    return {inbox_id: age for inbox_id, age in rows}


def test_renewal_keeps_the_rest_of_the_batch_claimed(conn):
    # One batch, claimed together 9 minutes ago and processed in id order: the
    # first application is finished, the second failed and waits for the
    # dispatcher, the third is processed now, the fourth waits for its turn.
    batch = [add_inbox(conn, "form") for _ in range(4)]
    finished, failed, current, waiting = batch
    statuses = ("processed", "processing", "processing", "processing")
    for inbox_id, status in zip(batch, statuses):
        set_claim(conn, inbox_id, status, 9)
    # Outside the batch: a new application, a failed one that waits for its
    # next attempt, and one that a dead run left in processing.
    new, retry, dead = [add_inbox(conn, "form") for _ in range(3)]
    set_claim(conn, retry, "failed", 30)
    set_claim(conn, dead, "processing", 25)
    queue = "SELECT id, status, attempts FROM partner_inbox ORDER BY id"
    before = conn.execute(queue).fetchall()
    assert one(conn, "SELECT renew_inbox_claims(%s)", current) == 2
    assert claim_ages(conn) == {
        finished: 9,
        failed: 9,  # the dispatcher finds its failed step by this claim time
        current: 0,
        waiting: 0,
        new: None,
        retry: 30,
        dead: 25,  # left for claim_inbox to take back
    }
    assert conn.execute(queue).fetchall() == before


def test_renewal_leaves_a_finished_batch_alone(conn):
    # A run started again for an application whose batch is over (a past run
    # retried in the editor): the failed application keeps its claim time,
    # which counts its pause before the next attempt.
    batch = [add_inbox(conn, "form") for _ in range(3)]
    for inbox_id, status in zip(batch, ("processed", "failed", "processed")):
        set_claim(conn, inbox_id, status, 9)
    assert one(conn, "SELECT renew_inbox_claims(%s)", batch[0]) == 0
    assert claim_ages(conn) == dict.fromkeys(batch, 9)


def test_renewed_batch_is_not_claimed_again_but_a_dead_run_is(conn):
    # Claims older than 10 minutes look like a dead run's. The renewal keeps a
    # slow batch with its run. A claim of another run is not renewed, and
    # claim_inbox takes it back.
    slow = [add_inbox(conn, "form") for _ in range(2)]
    dead = add_inbox(conn, "form")
    for inbox_id in slow:
        set_claim(conn, inbox_id, "processing", 11)
    set_claim(conn, dead, "processing", 25)
    assert one(conn, "SELECT renew_inbox_claims(%s)", slow[0]) == 2
    assert claim(conn) == [(dead, 2)]


def test_finish_marks_processed_or_failed(conn):
    done, broken = add_inbox(conn, "form"), add_inbox(conn, "form")
    finished = (
        "SELECT status, error, processed_at IS NOT NULL FROM finish_inbox(%s, %s)"
    )
    assert conn.execute(finished, (done, None)).fetchone() == ("processed", None, True)
    failed = conn.execute(finished, (broken, "Google Sheets: 503")).fetchone()
    assert failed == ("failed", "Google Sheets: 503", False)


def test_admin_is_alerted_once_per_application(conn):
    inbox_id = add_inbox(conn, "form")
    assert one(conn, "SELECT mark_inbox_alerted(%s)", inbox_id) is True
    assert one(conn, "SELECT mark_inbox_alerted(%s)", inbox_id) is False


def ai_alerts(conn) -> list[tuple]:
    return conn.execute(
        "SELECT workflow, entity_type, entity_id, action, result, error "
        "FROM automation_log WHERE action = 'ai_alerted' ORDER BY id"
    ).fetchall()


def test_claude_alert_goes_out_at_most_once_in_24_hours(conn):
    first = add_inbox(conn, "discord", "Hi!")
    second = add_inbox(conn, "email", "Hello!")
    assert one(conn, "SELECT mark_ai_alerted(%s)", first) is True
    alert = ("partners-process", "partner_inbox", str(first), "ai_alerted", "ok", None)
    assert ai_alerts(conn) == [alert]
    assert one(conn, "SELECT mark_ai_alerted(%s)", second) is False
    assert ai_alerts(conn) == [alert]
    move = (
        "UPDATE automation_log SET logged_at = now() - %s * interval '1 hour' "
        "WHERE action = 'ai_alerted'"
    )
    conn.execute(move, (23,))
    assert one(conn, "SELECT mark_ai_alerted(%s)", second) is False
    conn.execute(move, (25,))
    assert one(conn, "SELECT mark_ai_alerted(%s)", second) is True
    assert len(ai_alerts(conn)) == 2


def test_two_runs_at_once_send_one_claude_alert(conn, db_url):
    first = add_inbox(conn, "discord", "Hi!")
    second = add_inbox(conn, "email", "Hello!")
    conn.commit()
    # The transaction stays open and holds the lock.
    assert one(conn, "SELECT mark_ai_alerted(%s)", first) is True
    outcome = {}

    def mark_second() -> None:
        try:
            with connect(db_url) as other:
                outcome["first"] = one(other, "SELECT mark_ai_alerted(%s)", second)
        except Exception as error:  # checked below, in the test's own thread
            outcome["error"] = error

    worker = threading.Thread(target=mark_second)
    worker.start()
    worker.join(timeout=0.5)
    assert worker.is_alive()  # waits until the first run commits its mark
    conn.commit()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert outcome.get("error") is None
    assert outcome["first"] is False
    assert len(ai_alerts(conn)) == 1


def test_partners_are_marked_notified_once(conn, add_partner):
    ids = [add_partner(nickname="IronWolf"), add_partner(nickname="GearQueen")]
    assert one(conn, "SELECT mark_partner_notified(%s)", ids) == 2
    assert one(conn, "SELECT mark_partner_notified(%s)", ids) == 0


def test_n8n_app_can_run_the_intake(conn):
    inbox_id = add_inbox(conn, "form", form_fields=FORM)
    conn.execute("SET ROLE n8n_app")
    assert claim(conn) == [(inbox_id, 1)]
    assert one(conn, "SELECT renew_inbox_claims(%s)", inbox_id) == 1
    assert register(conn, inbox_id)["is_repeat"] is False
    conn.execute("SELECT finish_inbox(%s)", (inbox_id,))
    assert one(conn, "SELECT mark_ai_alerted(%s)", inbox_id) is True
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("DELETE FROM partners")
