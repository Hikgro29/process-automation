"""The payload of the intake webhook, without n8n."""

import random
import re
from datetime import datetime, timedelta, timezone

import pytest

from simulator.demo import CHANNELS, EXAMPLES, build_intake_payload, message_id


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
