"""Tests for commands/webhook_edit.py."""

from commands.webhook_edit import parse_message_ref


def test_parse_message_ref_raw_id():
    assert parse_message_ref("1585764584793579634", default_channel_id=123) == (123, 1585764584793579634)


def test_parse_message_ref_link():
    link = "https://discord.com/channels/1191620159320903822/1585764580007874661/1585764584793579634"
    assert parse_message_ref(link, default_channel_id=999) == (1585764580007874661, 1585764584793579634)


def test_parse_message_ref_invalid():
    assert parse_message_ref("not-an-id", default_channel_id=123) == (None, None)
