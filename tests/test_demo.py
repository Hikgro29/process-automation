"""The demo commands without n8n: the intake payload and the result checks."""

import random
import re
from datetime import datetime, timedelta, timezone

import pytest

from simulator.demo import (
    CHANNELS,
    EXAMPLES,
    build_intake_payload,
    check_multichannel,
    free_nickname,
    message_id,
    multichannel_results,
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
