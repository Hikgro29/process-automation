"""The demo commands without n8n: the intake payload and the result checks."""

import random
import re
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.rows import dict_row

from simulator.applications import is_hot
from simulator.demo import (
    CHANNELS,
    EXAMPLES,
    broken_setting,
    build_intake_payload,
    check_digest,
    check_multichannel,
    check_outage,
    check_stream,
    digest_results,
    free_nickname,
    message_id,
    multichannel_results,
    new_creator,
    outage_results,
    outage_timeline,
    stream_plan,
    stream_results,
)


def test_payload_of_a_form_application():
    payload = build_intake_payload(
        "form", "form-1a2b3c4d", "Hello", {"nickname": "QuillAndCog"}, None
    )
    assert payload == {
        "channel": "form",
        "external_id": "form-1a2b3c4d",
        "raw_text": "Hello",
        "form_fields": {"nickname": "QuillAndCog"},
    }


def test_payload_time_is_sent_in_utc():
    received_at = datetime(2026, 12, 18, 9, 30, tzinfo=timezone(timedelta(hours=2)))
    payload = build_intake_payload(
        "discord", "1188000000000000001", "Salut!", {}, received_at
    )
    assert payload["received_at"] == "2026-12-18T07:30:00+00:00"


def test_payload_refuses_other_channels_and_times_without_a_zone():
    with pytest.raises(ValueError, match="channel"):
        build_intake_payload("telegram", "1", "Hi", {}, None)
    with pytest.raises(ValueError, match="time zone"):
        build_intake_payload(
            "email", "<1@mail.example.com>", "Hi", {}, datetime(2026, 12, 18)
        )


def test_message_ids_look_like_the_channel_and_follow_the_seed():
    assert re.fullmatch(r"form-[0-9a-f]{8}", message_id("form", random.Random(1)))
    assert re.fullmatch(r"\d{19}", message_id("discord", random.Random(1)))
    assert re.fullmatch(
        r"<[0-9a-f]{16}@mail\.example\.com>", message_id("email", random.Random(1))
    )
    assert message_id("email", random.Random(7)) == message_id(
        "email", random.Random(7)
    )


def test_every_channel_has_an_example_the_webhook_accepts():
    for channel in CHANNELS:
        example = EXAMPLES[channel]
        payload = build_intake_payload(
            channel, "id-1", example["raw_text"], example["form_fields"], None
        )
        assert payload["raw_text"].strip()
        assert isinstance(payload["form_fields"], dict)


def test_examples_use_the_keys_fields_from_inbox_reads():
    assert set(EXAMPLES["form"]["form_fields"]) == {
        "nickname",
        "platform",
        "channel_url",
        "email",
        "audience_size",
        "audience_language",
        "country",
        "offer",
    }
    assert set(EXAMPLES["discord"]["form_fields"]) == {"discord_user"}
    assert set(EXAMPLES["email"]["form_fields"]) == {"from", "subject"}


def multichannel_rows() -> dict:
    """What a successful partner-multichannel run reads from the database."""
    return {
        "inbox": [
            {"id": 706, "channel": "form", "status": "processed", "partner_id": 613},
            {"id": 707, "channel": "discord", "status": "processed", "partner_id": 613},
            {"id": 708, "channel": "email", "status": "processed", "partner_id": 613},
        ],
        "partners": [
            {
                "id": 613,
                "nickname": "SteamWarden",
                "applications_count": 3,
                "channels": ["form", "discord", "email"],
                "category": "hot",
                "manager": "Irina Volkova",
            }
        ],
        "actions": {
            "registered": 3,
            "scored": 3,
            "routed": 1,
            "sheet_upserted": 3,
            "notified_hot": 1,
            "notified_repeat": 2,
            "finished": 3,
        },
    }


def test_multichannel_passes_when_three_applications_make_one_hot_partner():
    rows = multichannel_rows()
    assert check_multichannel(rows) == []
    assert ("manager: Irina Volkova", None) in multichannel_results(rows)


def test_multichannel_fails_while_an_application_is_not_processed():
    rows = multichannel_rows()
    rows["inbox"][2]["status"] = "failed"
    assert check_multichannel(rows) == ["3 applications, not processed: #708 failed"]


def test_multichannel_fails_when_the_applications_make_two_partners():
    rows = multichannel_rows()
    rows["inbox"][2]["partner_id"] = 614
    rows["partners"].append({**rows["partners"][0], "id": 614})
    assert check_multichannel(rows) == [
        "partner ids: 613, 614",
        "no single partner to check",
    ]


def test_multichannel_fails_on_a_wrong_applications_count():
    rows = multichannel_rows()
    rows["partners"][0]["applications_count"] = 2
    assert check_multichannel(rows) == ["applications_count = 2"]


def test_multichannel_fails_on_missing_channels():
    rows = multichannel_rows()
    rows["partners"][0]["channels"] = ["form", "email"]
    assert check_multichannel(rows) == ["channels: form, email"]


def test_multichannel_fails_when_the_partner_is_not_hot():
    rows = multichannel_rows()
    rows["partners"][0]["category"] = "warm"
    assert check_multichannel(rows) == ["category warm"]


def test_multichannel_fails_without_a_manager():
    rows = multichannel_rows()
    rows["partners"][0]["manager"] = None
    assert check_multichannel(rows) == ["no manager"]


def test_multichannel_fails_without_exactly_one_hot_alert():
    rows = multichannel_rows()
    rows["actions"]["notified_hot"] = 2
    assert check_multichannel(rows) == ["notified_hot x2"]


def test_multichannel_fails_without_two_wrote_again_notes():
    rows = multichannel_rows()
    del rows["actions"]["notified_repeat"]
    assert check_multichannel(rows) == ["notified_repeat x0"]


def test_multichannel_fails_without_three_sheet_updates():
    rows = multichannel_rows()
    rows["actions"]["sheet_upserted"] = 1
    assert check_multichannel(rows) == ["sheet_upserted x1"]


def test_free_nickname_takes_the_first_number_not_used():
    assert free_nickname("SteamWarden", set()) == "SteamWarden"
    assert free_nickname("SteamWarden", {"steamwarden"}) == "SteamWarden2"
    assert (
        free_nickname("SteamWarden", {"steamwarden", "steamwarden2", "steamwarden4"})
        == "SteamWarden3"
    )


def test_stream_plan_mixes_channels_languages_and_the_special_cases():
    plan = stream_plan(12)
    kinds = [kind for kind, _, _ in plan]
    assert kinds == ["hot", "no_audience"] + ["new"] * 8 + ["hot", "repeat"]
    # Hot creators and the one without the audience write through the form.
    assert {channel for kind, channel, _ in plan if kind in ("hot", "no_audience")} == {
        "form"
    }
    assert {channel for _, channel, _ in plan} == set(CHANNELS)
    assert {language for _, _, language in plan} == {"ru", "ro", "en"}
    # Every channel hears every language from new creators.
    new = [(channel, language) for kind, channel, language in plan if kind == "new"]
    for channel in ("discord", "email"):
        assert {language for c, language in new if c == channel} == {"ru", "ro", "en"}
    # The repeat: the creator of application 3 again, through another channel.
    _, first_channel, first_language = plan[2]
    _, repeat_channel, repeat_language = plan[-1]
    assert plan[2][0] == "new"
    assert repeat_channel != first_channel
    assert repeat_language == first_language


def test_stream_plan_needs_five_applications():
    assert [kind for kind, _, _ in stream_plan(5)] == [
        "hot",
        "no_audience",
        "new",
        "hot",
        "repeat",
    ]
    with pytest.raises(ValueError, match="at least 5"):
        stream_plan(4)


def test_new_creator_skips_taken_nicknames():
    first = new_creator(random.Random(3), set(), "ro", hot=True)
    taken = {first.nickname.lower()}
    second = new_creator(random.Random(3), taken, "ro", hot=True)
    assert second.nickname != first.nickname
    assert taken == {first.nickname.lower(), second.nickname.lower()}
    assert is_hot(first) and is_hot(second)
    assert second.message_language == "ro"
    assert not is_hot(new_creator(random.Random(3), set(), "en", hot=False))


def stream_rows() -> dict:
    """What a successful partner-stream run of five applications reads."""
    told = datetime(2026, 12, 19, 21, 0, tzinfo=timezone.utc)

    def partner(id_, nickname, channels, category, flag=None, notified_at=None):
        return {
            "id": id_,
            "nickname": nickname,
            "channels": channels,
            "applications_count": len(channels),
            "score": {"hot": 60, "warm": 35, "cold": 5}[category],
            "category": category,
            "flag": flag,
            "manager": "Emily Carter",
            "notified_at": notified_at,
        }

    return {
        "inbox": [
            {"id": 720 + n, "channel": channel, "status": "processed", "partner_id": p}
            for n, (channel, p) in enumerate(
                [("form", 620), ("form", 621), ("discord", 622), ("form", 623)]
                + [("email", 622)]
            )
        ],
        "partners": [
            partner(620, "AmberBadger", ["form"], "hot", notified_at=told),
            partner(621, "FlintOwl", ["form"], "warm", flag="clarify"),
            partner(622, "ZincMoth", ["discord", "email"], "cold"),
            partner(623, "JadeToad", ["form"], "hot", notified_at=told),
        ],
        "repeat": [722, 724],
        "no_audience": 721,
    }


def test_stream_passes_when_every_check_holds():
    rows = stream_rows()
    assert check_stream(rows) == []
    names = [name for name, _ in stream_results(rows)]
    assert names == [
        "5 applications processed",
        "the repeat merged: ZincMoth (discord, email)",
        "every partner has a manager",
        "hot partners notified at once: AmberBadger, JadeToad",
        "warm and cold wait for the digest: 2 partners",
        "no audience: flag clarify (FlintOwl)",
    ]


def test_stream_fails_while_an_application_is_not_processed():
    rows = stream_rows()
    rows["inbox"][4]["status"] = "processing"
    assert check_stream(rows) == ["not processed: #724 processing"]


def test_stream_fails_when_the_repeat_makes_a_second_partner():
    rows = stream_rows()
    rows["inbox"][4]["partner_id"] = 624
    rows["partners"][2]["applications_count"] = 1
    rows["partners"].append({**rows["partners"][2], "id": 624, "channels": ["email"]})
    assert check_stream(rows) == ["two partners: #622 and #624"]


def test_stream_fails_without_a_manager():
    rows = stream_rows()
    rows["partners"][1]["manager"] = None
    assert check_stream(rows) == ["no manager: FlintOwl"]


def test_stream_fails_when_a_hot_partner_was_not_notified():
    rows = stream_rows()
    rows["partners"][3]["notified_at"] = None
    assert check_stream(rows) == ["not notified: JadeToad"]


def test_stream_fails_with_fewer_than_two_hot_partners():
    rows = stream_rows()
    rows["partners"][3]["category"] = "warm"
    rows["partners"][3]["notified_at"] = None
    assert check_stream(rows) == ["1 hot partner, expected at least 2"]


def test_stream_fails_when_warm_or_cold_was_notified_before_the_digest():
    rows = stream_rows()
    rows["partners"][2]["notified_at"] = datetime(2026, 12, 19, tzinfo=timezone.utc)
    assert check_stream(rows) == ["already notified: ZincMoth"]


def test_stream_fails_without_the_clarify_flag():
    rows = stream_rows()
    rows["partners"][1]["flag"] = None
    assert check_stream(rows) == ["flag empty"]


def digest_rows() -> dict:
    """What a successful partner-digest-now run reads."""
    return {
        "waiting": [
            {"partner_id": 607, "manager": "Irina Volkova"},
            {"partner_id": 611, "manager": "Andrei Popescu"},
            {"partner_id": 610, "manager": "Irina Volkova"},
        ],
        "notified": [607, 610, 611],
        "log": [
            {"entity_id": "Andrei Popescu", "result": "ok"},
            {"entity_id": "Irina Volkova", "result": "ok"},
        ],
    }


def test_digest_passes_when_every_waiting_application_is_marked():
    assert check_digest(digest_rows()) == []
    assert [name for name, _ in digest_results(digest_rows())] == [
        "3 waiting applications marked as notified",
        "digest_sent for Andrei Popescu, Irina Volkova",
    ]


def test_digest_fails_on_an_unmarked_application_or_a_missing_message():
    rows = digest_rows()
    rows["notified"] = [607, 611]
    rows["log"] = rows["log"][:1]
    assert check_digest(rows) == [
        "not marked: 610",
        "no digest_sent for Irina Volkova",
    ]


def test_digest_with_nothing_waiting_expects_a_skipped_row():
    empty = {"waiting": [], "notified": [], "log": []}
    assert check_digest(empty) == ["no digest_sent row with the result skipped"]
    empty["log"] = [{"entity_id": None, "result": "skipped"}]
    assert check_digest(empty) == []


def outage_rows() -> dict:
    """What a successful partner-outage run reads: failed once, then processed."""
    return {
        "inbox": {"id": 726, "status": "processed", "attempts": 2, "partner_id": 628},
        "partner": {"id": 628, "nickname": "EmberFinchTV", "applications_count": 1},
        "actions": {
            "received": 1,
            "registered": 2,
            "scored": 2,
            "routed": 2,
            "sheet_upserted": 2,
            "failed": 1,
            "alerted": 1,
            "notified_hot": 1,
            "finished": 1,
        },
    }


def test_outage_passes_when_the_retry_processed_the_application_once():
    rows = outage_rows()
    assert check_outage(rows) == []
    assert [name for name, _ in outage_results(rows)] == [
        "processed on attempt 2",
        "applications_count = 1 (EmberFinchTV)",
        "alerted x1",
        "notified_hot x1",
        "sheet_upserted x2",
    ]


def test_outage_fails_while_the_application_waits_for_the_retry():
    rows = outage_rows()
    rows["inbox"].update(status="failed", attempts=1)
    assert check_outage(rows) == ["status failed after 1 attempt"]


def test_outage_fails_when_the_first_attempt_did_not_fail():
    rows = outage_rows()
    rows["inbox"]["attempts"] = 1
    del rows["actions"]["alerted"]
    assert check_outage(rows) == ["status processed after 1 attempt", "alerted x0"]


def test_outage_fails_when_the_retry_counted_the_application_twice():
    rows = outage_rows()
    rows["partner"]["applications_count"] = 2
    assert check_outage(rows) == ["applications_count = 2"]


def test_outage_fails_without_a_partner():
    rows = outage_rows()
    rows["partner"] = None
    assert check_outage(rows) == ["the application has no partner"]


def test_outage_fails_on_a_second_admin_alert():
    rows = outage_rows()
    rows["actions"]["alerted"] = 2
    assert check_outage(rows) == ["alerted x2"]


def test_outage_fails_without_the_hot_alert():
    rows = outage_rows()
    del rows["actions"]["notified_hot"]
    assert check_outage(rows) == ["notified_hot x0"]


def test_outage_fails_without_a_sheet_update():
    rows = outage_rows()
    del rows["actions"]["sheet_upserted"]
    assert check_outage(rows) == ["sheet_upserted x0"]


def test_outage_timeline_is_in_time_order_with_seconds_from_the_start():
    start = datetime(2026, 12, 20, 0, 12, 1, tzinfo=timezone.utc)
    events = [
        (start + timedelta(seconds=75), "demo", "telegram_team_chat_id restored"),
        (start, "demo", 'telegram_team_chat_id = "0"'),
        (start + timedelta(seconds=13), "partners-dispatch", "failed: chat not found"),
    ]
    assert outage_timeline(events) == [
        '  02:12:01     +0 s  demo                    telegram_team_chat_id = "0"',
        "  02:12:14    +13 s  partners-dispatch       failed: chat not found",
        "  02:13:16    +75 s  demo                    telegram_team_chat_id restored",
    ]


def test_broken_setting_puts_the_value_back_even_after_an_error(conn):
    conn.row_factory = dict_row
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('telegram_team_chat_id', '-1001')"
    )

    def value() -> str:
        return conn.execute(
            "SELECT value FROM app_settings WHERE key = 'telegram_team_chat_id'"
        ).fetchone()["value"]

    with pytest.raises(RuntimeError):
        with broken_setting(conn, "telegram_team_chat_id", "0"):
            assert value() == "0"
            raise RuntimeError("the demo stopped halfway")
    assert value() == "-1001"


def test_broken_setting_refuses_a_value_left_by_a_stopped_run(conn):
    conn.row_factory = dict_row
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('partners_sheet_id', 'broken-sheet-id-for-demo')"
    )
    with pytest.raises(SystemExit, match="make n8n-setup"):
        with broken_setting(conn, "partners_sheet_id", "broken-sheet-id-for-demo"):
            pass
    with pytest.raises(SystemExit, match="no telegram_team_chat_id"):
        with broken_setting(conn, "telegram_team_chat_id", "0"):
            pass
