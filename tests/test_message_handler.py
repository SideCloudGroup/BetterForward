"""Core message forwarding and stale-topic compensation tests."""

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from telebot.types import Message

from src.handlers.message_handler import MessageHandler
from src.utils.permissions import PermissionManager
from src.utils.spam_detector_manager import SpamDetectorManager
from src.utils.spam_detectors import KeywordSpamDetector
from tests.helpers import (
    init_core_db,
    make_api_error,
    make_cache,
    make_message,
    make_quote,
)


GROUP_ID = -1001234567890


@pytest.fixture
def handler_env(tmp_path):
    db_path = str(tmp_path / "test.db")
    init_core_db(db_path)
    cache = make_cache({"setting_captcha": "disable"})
    bot = MagicMock()
    bot.token = "TEST_TOKEN"
    captcha = MagicMock()
    captcha.is_user_verified.return_value = True
    auto_response = MagicMock()
    auto_response.match_auto_response.return_value = None
    permission_manager = PermissionManager(db_path=db_path, cache=cache)

    handler = MessageHandler(
        bot=bot,
        group_id=GROUP_ID,
        db_path=db_path,
        cache=cache,
        captcha_manager=captcha,
        auto_response_manager=auto_response,
        permission_manager=permission_manager,
    )
    return handler, bot, cache, db_path


def _seed_topic(db_path: str, user_id: int, thread_id: int):
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO topics (user_id, thread_id) VALUES (?, ?)",
            (user_id, thread_id),
        )
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (11, 22, thread_id, False),
        )
        conn.commit()


def test_is_topic_missing_error_detects_known_markers():
    assert MessageHandler._is_topic_missing_error(
        make_api_error("Bad Request: message thread not found")
    )
    assert MessageHandler._is_topic_missing_error(make_api_error("TOPIC_DELETED"))
    assert MessageHandler._is_topic_missing_error(make_api_error("Bad Request: topic not found"))
    assert not MessageHandler._is_topic_missing_error(make_api_error("Forbidden: bot was blocked"))


def _enable_keyword_spam(handler, tmp_path, keyword="promo"):
    detector = KeywordSpamDetector(str(tmp_path / "keywords.json"))
    detector.add_keyword(keyword)
    handler.spam_detector_manager = SpamDetectorManager()
    handler.spam_detector_manager.register_detector(detector)
    return detector


def _album_photo(message_id, *, caption=None, media_group_id="album-1", user_id=101):
    return make_message(
        message_id=message_id,
        chat_id=user_id,
        user_id=user_id,
        content_type="photo",
        text=None,
        caption=caption,
        photo=[SimpleNamespace(file_id=f"photo-{message_id}")],
        media_group_id=media_group_id,
    )


def _assert_photos_go_to_thread(bot, thread_id, count):
    assert bot.send_photo.call_count == count
    for call in bot.send_photo.call_args_list:
        assert call.kwargs["message_thread_id"] == thread_id
        assert call.kwargs["disable_notification"] is True


def _stub_send_photo(bot, start_id=9000):
    ids = iter(range(start_id, start_id + 1000))

    def factory(*args, **kwargs):
        forwarded = MagicMock(spec=Message)
        forwarded.message_id = next(ids)
        return forwarded

    bot.send_photo.side_effect = factory


def test_photo_with_spam_caption_goes_to_spam_topic(handler_env, tmp_path):
    handler, bot, cache, _ = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    message = make_message(
        content_type="photo", text=None, caption="New PROMO today",
        photo=[SimpleNamespace(file_id="photo-id")],
    )

    with patch.object(handler, "_get_or_create_thread", return_value=None) as user_thread:
        handler.handle_message(message)

    user_thread.assert_not_called()
    bot.send_photo.assert_called_once()
    assert bot.send_photo.call_args.kwargs["message_thread_id"] == 777
    assert bot.send_photo.call_args.kwargs["disable_notification"] is True


def test_text_spam_goes_to_spam_topic(handler_env, tmp_path):
    handler, bot, cache, _ = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    message = make_message(text="New PROMO today")

    with patch.object(handler, "_get_or_create_thread", return_value=None) as user_thread:
        handler.handle_message(message)

    user_thread.assert_not_called()
    spam_forwards = [
        call for call in bot.send_message.call_args_list
        if call.kwargs.get("message_thread_id") == 777 and call.kwargs.get("text") == "New PROMO today"
    ]
    assert len(spam_forwards) == 1
    assert spam_forwards[0].kwargs["disable_notification"] is True


def test_photo_without_caption_is_not_spam(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    user_id = 101
    thread_id = 555
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    _stub_send_photo(bot)
    message = make_message(
        content_type="photo", text=None, caption=None,
        photo=[SimpleNamespace(file_id="photo-id")],
    )

    handler.handle_message(message)

    bot.send_photo.assert_called_once()
    assert bot.send_photo.call_args.kwargs["message_thread_id"] == thread_id


def test_album_uncaptioned_then_spam_caption_all_go_to_spam_topic(handler_env, tmp_path):
    handler, bot, cache, _ = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    first = _album_photo(11, caption=None)
    second = _album_photo(12, caption="New PROMO today")

    with patch.object(handler, "_get_or_create_thread", return_value=None) as user_thread:
        handler.handle_message(first)
        handler.handle_message(second)

    user_thread.assert_not_called()
    _assert_photos_go_to_thread(bot, 777, 2)
    assert [call.kwargs["photo"] for call in bot.send_photo.call_args_list] == ["photo-11", "photo-12"]


def test_album_spam_caption_then_uncaptioned_sibling_goes_to_spam_topic(handler_env, tmp_path):
    handler, bot, cache, _ = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    first = _album_photo(21, caption="New PROMO today")
    second = _album_photo(22, caption=None)

    with patch.object(handler, "_get_or_create_thread", return_value=None) as user_thread:
        handler.handle_message(first)
        handler.handle_message(second)

    user_thread.assert_not_called()
    _assert_photos_go_to_thread(bot, 777, 2)
    assert [call.kwargs["photo"] for call in bot.send_photo.call_args_list] == ["photo-21", "photo-22"]


def test_album_clean_caption_goes_to_user_topic(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    user_id = 101
    thread_id = 555
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    _stub_send_photo(bot)

    first = _album_photo(31, caption=None)
    second = _album_photo(32, caption="weekend photos")
    handler.handle_message(first)
    handler.handle_message(second)

    assert bot.send_photo.call_count == 2
    for call in bot.send_photo.call_args_list:
        assert call.kwargs["message_thread_id"] == thread_id


def test_album_without_captions_goes_to_user_topic_after_flush(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    cache.insert("spam_topic_id", 777)
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    user_id = 101
    thread_id = 555
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    _stub_send_photo(bot)

    first = _album_photo(41, caption=None)
    second = _album_photo(42, caption=None)
    handler.handle_message(first)
    handler.handle_message(second)
    bot.send_photo.assert_not_called()

    handler._flush_album_group(handler._album_group_key(first))
    assert bot.send_photo.call_count == 2
    for call in bot.send_photo.call_args_list:
        assert call.kwargs["message_thread_id"] == thread_id


def _rate_limit_error(retry_after: int = 7):
    error = make_api_error(f"Too Many Requests: retry after {retry_after}", error_code=429)
    error.result_json["parameters"] = {"retry_after": retry_after}
    return error


@pytest.mark.parametrize("last_caption", [None, "weekend photos"])
def test_album_survives_rate_limit(handler_env, tmp_path, last_caption):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    delivered = []
    limited = []

    def send_photo(**kwargs):
        if len(delivered) == 1 and not limited:
            limited.append(kwargs["photo"])
        if limited and not sleep.called:
            raise _rate_limit_error()
        delivered.append(kwargs["photo"])
        return SimpleNamespace(message_id=9000 + len(delivered))

    bot.send_photo.side_effect = send_photo

    messages = [_album_photo(51), _album_photo(52), _album_photo(53, caption=last_caption)]
    with patch("time.sleep") as sleep:
        for message in messages:
            handler.handle_message(message)
        handler._flush_album_group(handler._album_group_key(messages[0]))

    assert limited == ["photo-52"]
    sleep.assert_called_once_with(7)
    assert delivered == ["photo-51", "photo-52", "photo-53"]
    bot.send_message.assert_not_called()
    bot.forward_message.assert_not_called()


def test_album_verification_replay_survives_rate_limit(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    copied = []
    rate_limited_once = False

    def copy_message(**kwargs):
        nonlocal rate_limited_once
        if kwargs["message_id"] == 52 and not rate_limited_once:
            rate_limited_once = True
            raise _rate_limit_error(retry_after=5)
        copied.append(kwargs["message_id"])
        return SimpleNamespace(message_id=9100 + len(copied))

    bot.copy_message.side_effect = copy_message

    messages = [_album_photo(51), _album_photo(52), _album_photo(53, caption="verified")]
    for message in messages:
        message._verification_replay = True

    with patch("time.sleep") as sleep:
        for message in messages:
            handler.handle_message(message)

    sleep.assert_called_once_with(5)
    assert copied == [51, 52, 53]
    bot.send_message.assert_not_called()
    bot.forward_message.assert_not_called()


def test_album_new_user_topic_creation_survives_rate_limit(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _stub_send_photo(bot)
    bot.send_message.return_value = SimpleNamespace(message_id=8001)

    messages = [_album_photo(81), _album_photo(82), _album_photo(83)]
    with patch(
        "src.handlers.message_handler.create_forum_topic",
        side_effect=[_rate_limit_error(retry_after=4), {"message_thread_id": 888}],
    ) as create_topic, patch("time.sleep") as sleep:
        for message in messages:
            handler.handle_message(message)
        handler._flush_album_group(handler._album_group_key(messages[0]))

    assert create_topic.call_count == 2
    sleep.assert_called_once_with(4)
    assert [call.kwargs["photo"] for call in bot.send_photo.call_args_list] == [
        "photo-81", "photo-82", "photo-83",
    ]
    for call in bot.send_photo.call_args_list:
        assert call.kwargs["message_thread_id"] == 888


def test_album_per_item_rate_limit_retry_budget(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    failed_once = set()
    delivered = []

    def send_photo(**kwargs):
        photo = kwargs["photo"]
        if photo not in failed_once:
            failed_once.add(photo)
            raise _rate_limit_error(retry_after=2)
        delivered.append(photo)
        return SimpleNamespace(message_id=9200 + len(delivered))

    bot.send_photo.side_effect = send_photo

    # 6 items each hitting 429 once exceeds a single shared antiflood budget (5 attempts / 4 sleeps).
    messages = [_album_photo(100 + i) for i in range(6)]
    with patch("time.sleep") as sleep:
        for message in messages:
            handler.handle_message(message)
        handler._flush_album_group(handler._album_group_key(messages[0]))

    assert sleep.call_count == 6
    assert delivered == [f"photo-{100 + i}" for i in range(6)]
    bot.send_message.assert_not_called()
    bot.forward_message.assert_not_called()


def test_album_stops_when_user_is_banned_during_rate_limit_sleep(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    delivered = []

    def send_photo(**kwargs):
        if kwargs["photo"] == "photo-92":
            raise _rate_limit_error(retry_after=3)
        delivered.append(kwargs["photo"])
        return SimpleNamespace(message_id=9300 + len(delivered))

    def ban_during_sleep(_seconds):
        with sqlite3.connect(db_path) as conn:
            conn.execute("INSERT INTO blocked_users (user_id) VALUES (101)")
            conn.commit()

    bot.send_photo.side_effect = send_photo

    messages = [_album_photo(91), _album_photo(92), _album_photo(93)]
    with patch("time.sleep", side_effect=ban_during_sleep) as sleep:
        for message in messages:
            handler.handle_message(message)
        handler._flush_album_group(handler._album_group_key(messages[0]))

    sleep.assert_called_once_with(3)
    assert delivered == ["photo-91"]
    assert [call.kwargs["photo"] for call in bot.send_photo.call_args_list] == [
        "photo-91", "photo-92",
    ]


def test_album_continues_after_one_item_fails(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    bot.send_photo.side_effect = [
        SimpleNamespace(message_id=9001), ConnectionError("reset"), SimpleNamespace(message_id=9003)]

    messages = [_album_photo(message_id) for message_id in (61, 62, 63)]
    for message in messages:
        handler.handle_message(message)
    handler._flush_album_group(handler._album_group_key(messages[0]))

    assert [call.kwargs["photo"] for call in bot.send_photo.call_args_list] == [
        "photo-61", "photo-62", "photo-63"]


def test_album_stops_when_user_is_banned_while_waiting(handler_env, tmp_path):
    handler, bot, cache, db_path = handler_env
    _enable_keyword_spam(handler, tmp_path)
    handler._album_settle_seconds = None
    _seed_topic(db_path, 101, 555)
    _stub_send_photo(bot)

    message = _album_photo(71)
    handler.handle_message(message)
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO blocked_users (user_id) VALUES (101)")
    handler._flush_album_group(handler._album_group_key(message))

    bot.send_photo.assert_not_called()


def test_forward_user_message_to_existing_topic(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9001
    bot.send_message.return_value = forwarded

    message = make_message(message_id=77, chat_id=user_id, user_id=user_id, text="hi")
    handler.handle_message(message)

    bot.send_message.assert_called()
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == GROUP_ID
    assert kwargs["message_thread_id"] == thread_id
    assert kwargs["text"] == "hi"

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT received_id, forwarded_id, topic_id, in_group FROM messages WHERE received_id = ?",
            (77,),
        ).fetchone()
    assert row == (77, 9001, thread_id, 0)


def test_stale_topic_compensation_recreates_and_retries(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 202
    stale_thread_id = 111
    new_thread_id = 222
    _seed_topic(db_path, user_id, stale_thread_id)
    cache.insert(f"chat_{user_id}_threadid", stale_thread_id)
    cache.insert(f"threadid_{stale_thread_id}_userid", user_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 8002
    bot.send_message.side_effect = [
        make_api_error("Bad Request: message thread not found"),
        forwarded,
    ]
    pin_message = MagicMock(spec=Message)
    pin_message.message_id = 1

    message = make_message(message_id=88, chat_id=user_id, user_id=user_id, text="retry me")

    with patch(
        "src.handlers.message_handler.create_forum_topic",
        return_value={"message_thread_id": new_thread_id},
    ) as create_topic, patch(
        "src.handlers.message_handler.send_and_pin_user_info"
    ) as pin_info:
        handler.handle_message(message)

    create_topic.assert_called_once()
    pin_info.assert_called_once()
    assert bot.send_message.call_count == 2
    retry_kwargs = bot.send_message.call_args_list[1].kwargs
    assert retry_kwargs["message_thread_id"] == new_thread_id
    assert retry_kwargs["text"] == "retry me"
    assert retry_kwargs.get("reply_to_message_id") is None

    assert cache.get(f"chat_{user_id}_threadid") == new_thread_id
    assert cache.get(f"threadid_{stale_thread_id}_userid") is None

    with sqlite3.connect(db_path) as conn:
        topics = conn.execute("SELECT user_id, thread_id FROM topics").fetchall()
        stale_msgs = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE topic_id = ?",
            (stale_thread_id,),
        ).fetchone()[0]
        new_msg = conn.execute(
            "SELECT received_id, forwarded_id, topic_id FROM messages WHERE topic_id = ?",
            (new_thread_id,),
        ).fetchone()

    assert topics == [(user_id, new_thread_id)]
    assert stale_msgs == 0
    assert new_msg == (88, 8002, new_thread_id)
    bot.forward_message.assert_not_called()


def test_group_message_forwards_to_mapped_user(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 303
    thread_id = 777
    _seed_topic(db_path, user_id, thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 5001
    bot.send_message.return_value = forwarded

    message = make_message(
        message_id=66,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=999,
        text="reply to user",
        message_thread_id=thread_id,
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == user_id
    assert kwargs["message_thread_id"] is None
    assert kwargs["text"] == "reply to user"

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT received_id, forwarded_id, topic_id, in_group FROM messages WHERE received_id = ?",
            (66,),
        ).fetchone()
    assert row == (66, 5001, thread_id, 1)


def test_long_group_text_is_split_when_forwarding_to_user(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 505
    thread_id = 888
    _seed_topic(db_path, user_id, thread_id)

    long_text = ("hello world\n" * 400)
    assert len(long_text) > 4096

    sent = []

    def _send_message(**kwargs):
        msg = MagicMock(spec=Message)
        msg.message_id = 7000 + len(sent)
        sent.append(kwargs)
        return msg

    bot.send_message.side_effect = _send_message

    message = make_message(
        message_id=99,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=999,
        text=long_text,
        message_thread_id=thread_id,
    )
    handler.handle_message(message)

    assert len(sent) >= 2
    assert all(call["chat_id"] == user_id for call in sent)
    assert all(len(call["text"]) <= 4096 for call in sent)
    assert "".join(call["text"] for call in sent) == long_text
    assert sent[0].get("reply_to_message_id") is None
    assert all(call.get("reply_to_message_id") is None for call in sent[1:])

    alert_calls = [
        call for call in bot.send_message.call_args_list
        if call.kwargs.get("chat_id") == GROUP_ID
        or (call.args and call.args[0] == GROUP_ID)
    ]
    assert alert_calls == []

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT forwarded_id FROM messages WHERE received_id = ? AND topic_id = ? ORDER BY id",
            (99, thread_id),
        ).fetchall()
    assert len(rows) == len(sent)
    assert [row[0] for row in rows] == [7000 + i for i in range(len(sent))]


def test_partial_long_text_resumes_after_stale_topic(handler_env):
    """Already-sent chunks must not be resent when topic is recreated mid-split."""
    handler, bot, cache, db_path = handler_env
    user_id = 606
    stale_thread_id = 333
    new_thread_id = 444
    _seed_topic(db_path, user_id, stale_thread_id)
    cache.insert(f"chat_{user_id}_threadid", stale_thread_id)

    long_text = ("hello world\n" * 400)
    assert len(long_text) > 4096

    first = MagicMock(spec=Message)
    first.message_id = 8100
    resumed = MagicMock(spec=Message)
    resumed.message_id = 8101

    bot.send_message.side_effect = [
        first,
        make_api_error("Bad Request: TOPIC_DELETED"),
        resumed,
    ]

    message = make_message(
        message_id=101,
        chat_id=user_id,
        user_id=user_id,
        text=long_text,
    )

    with patch(
        "src.handlers.message_handler.create_forum_topic",
        return_value={"message_thread_id": new_thread_id},
    ), patch("src.handlers.message_handler.send_and_pin_user_info"):
        handler.handle_message(message)

    # 1 success on stale topic + 1 failure + 1 resume on new topic (not a full resend).
    assert bot.send_message.call_count == 3
    first_text = bot.send_message.call_args_list[0].kwargs["text"]
    resume_call = bot.send_message.call_args_list[2].kwargs
    assert resume_call["message_thread_id"] == new_thread_id
    assert resume_call.get("reply_to_message_id") is None
    assert first_text + resume_call["text"] == long_text
    assert len(resume_call["text"]) <= 4096
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT forwarded_id, topic_id FROM messages WHERE received_id = ? ORDER BY id",
            (101,),
        ).fetchall()
    # Only chunks delivered on the new topic are persisted.
    assert rows == [(8101, new_thread_id)]
    bot.forward_message.assert_not_called()


def test_denied_permission_blocks_forward(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 404
    permission_manager = PermissionManager(db_path=db_path, cache=cache)
    permission_manager.set_user_override(user_id, "link", "deny")
    handler.permission_manager = permission_manager

    message = make_message(
        message_id=55,
        chat_id=user_id,
        user_id=user_id,
        text="visit https://spam.example",
    )
    handler.handle_message(message)

    bot.send_message.assert_called()
    # Restriction reply goes to the private chat, not the forum group.
    assert all(
        call.kwargs.get("chat_id") != GROUP_ID and call.args[:1] != (GROUP_ID,)
        for call in bot.send_message.call_args_list
    )
    with sqlite3.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert count == 0


def test_excerpt_quote_detects_manual_partial_quote():
    message = make_message(quote=make_quote("only this part", position=4, is_manual=True))
    quote = MessageHandler._excerpt_quote(message)
    assert quote is not None
    assert quote.text == "only this part"

    auto_quote = make_message(quote=make_quote("preview", is_manual=False))
    assert MessageHandler._excerpt_quote(auto_quote) is None
    assert MessageHandler._excerpt_quote(make_message()) is None
    assert MessageHandler._excerpt_quote(make_message(quote=make_quote(""))) is None


def test_full_reply_from_user_maps_to_source_message(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id = 11
    user_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (admin_msg_id, user_copy_id, thread_id, True),
        )
        conn.commit()

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9002
    bot.send_message.return_value = forwarded

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="whole source")
    message = make_message(
        message_id=80,
        chat_id=user_id,
        user_id=user_id,
        text="full reply",
        reply_to_message=source,
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == GROUP_ID
    assert kwargs["reply_to_message_id"] == admin_msg_id
    assert kwargs["allow_sending_without_reply"] is True
    assert "reply_parameters" not in kwargs
    assert kwargs["text"] == "full reply"


def test_manual_quote_from_user_forwards_excerpt(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id = 11
    user_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (admin_msg_id, user_copy_id, thread_id, True),
        )
        conn.commit()

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9003
    bot.send_message.return_value = forwarded

    source = make_message(
        message_id=user_copy_id,
        chat_id=user_id,
        user_id=0,
        text="Hello world, this is a long message",
    )
    message = make_message(
        message_id=81,
        chat_id=user_id,
        user_id=user_id,
        text="got it",
        reply_to_message=source,
        quote=make_quote("this is a long", position=13, is_manual=True),
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == GROUP_ID
    assert "reply_to_message_id" not in kwargs
    reply = kwargs["reply_parameters"]
    assert reply.message_id == admin_msg_id
    assert reply.quote == "this is a long"
    assert reply.quote_position == 13
    assert reply.allow_sending_without_reply is True
    assert kwargs["text"] == "got it"


def test_auto_quote_keeps_full_reply_behavior(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id = 11
    user_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (admin_msg_id, user_copy_id, thread_id, True),
        )
        conn.commit()

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9004
    bot.send_message.return_value = forwarded

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="long original")
    message = make_message(
        message_id=82,
        chat_id=user_id,
        user_id=user_id,
        text="swipe reply",
        reply_to_message=source,
        quote=make_quote("long original", position=0, is_manual=False),
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["reply_to_message_id"] == admin_msg_id
    assert kwargs["allow_sending_without_reply"] is True
    assert "reply_parameters" not in kwargs
    assert kwargs["text"] == "swipe reply"


def test_group_manual_quote_forwards_excerpt_to_user(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 303
    thread_id = 777
    user_msg_id = 11
    group_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 5002
    bot.send_message.return_value = forwarded

    source = make_message(
        message_id=group_copy_id,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=0,
        text="user said several things here",
        message_thread_id=thread_id,
    )
    message = make_message(
        message_id=67,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=999,
        text="about this part",
        message_thread_id=thread_id,
        reply_to_message=source,
        quote=make_quote("several things", position=10, is_manual=True),
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == user_id
    reply = kwargs["reply_parameters"]
    assert reply.message_id == user_msg_id
    assert reply.quote == "several things"
    assert reply.quote_position == 10
    assert reply.allow_sending_without_reply is True
    assert kwargs["text"] == "about this part"


def test_unmapped_quote_embeds_excerpt_as_blockquote(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9005
    bot.send_message.return_value = forwarded

    source = make_message(message_id=404, chat_id=user_id, user_id=0, text="not in mapping")
    message = make_message(
        message_id=83,
        chat_id=user_id,
        user_id=user_id,
        text="still reply",
        reply_to_message=source,
        quote=make_quote("not in", position=0, is_manual=True),
    )
    handler.handle_message(message)

    kwargs = bot.send_message.call_args.kwargs
    assert "reply_to_message_id" not in kwargs
    assert "reply_parameters" not in kwargs
    assert kwargs["text"] == "<blockquote>not in</blockquote>\nstill reply"


def test_invalid_quote_falls_back_to_embed_and_full_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id = 11
    user_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (admin_msg_id, user_copy_id, thread_id, True),
        )
        conn.commit()

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9006
    bot.send_message.side_effect = [
        make_api_error("Bad Request: QUOTE_TEXT_INVALID"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="original")
    message = make_message(
        message_id=84,
        chat_id=user_id,
        user_id=user_id,
        text="comment",
        reply_to_message=source,
        quote=make_quote("missing slice", position=2, is_manual=True),
    )
    handler.handle_message(message)

    assert bot.send_message.call_count == 2
    retry = bot.send_message.call_args.kwargs
    assert retry["reply_to_message_id"] == admin_msg_id
    assert retry["allow_sending_without_reply"] is True
    assert "reply_parameters" not in retry
    assert retry["text"] == "<blockquote>missing slice</blockquote>\ncomment"


def test_is_reply_not_found_error_detects_known_markers():
    assert MessageHandler._is_reply_not_found_error(
        make_api_error("Bad Request: message to be replied not found")
    )
    assert MessageHandler._is_reply_not_found_error(
        make_api_error("Bad Request: replied message not found")
    )
    assert MessageHandler._is_reply_not_found_error(
        make_api_error("MESSAGE_TO_BE_REPLIED_NOT_FOUND")
    )
    assert not MessageHandler._is_reply_not_found_error(
        make_api_error("Bad Request: QUOTE_TEXT_INVALID")
    )
    assert not MessageHandler._is_quote_error(
        make_api_error("Bad Request: message to be replied not found")
    )


def test_reply_send_kwargs_sets_allow_sending_without_reply():
    assert MessageHandler._reply_send_kwargs(None) == {}
    kwargs = MessageHandler._reply_send_kwargs(42)
    assert kwargs == {"reply_to_message_id": 42, "allow_sending_without_reply": True}
    quoted = MessageHandler._reply_send_kwargs(42, make_quote("slice", position=3))
    reply = quoted["reply_parameters"]
    assert reply.message_id == 42
    assert reply.quote == "slice"
    assert reply.allow_sending_without_reply is True


def _seed_admin_copy(db_path: str, user_id: int, thread_id: int, admin_msg_id=11, user_copy_id=22):
    _seed_topic(db_path, user_id, thread_id)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
            (admin_msg_id, user_copy_id, thread_id, True),
        )
        conn.commit()
    return admin_msg_id, user_copy_id


def test_user_reply_to_deleted_group_message_forwards_without_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id, user_copy_id = _seed_admin_copy(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9100
    bot.send_message.side_effect = [
        make_api_error("Bad Request: message to be replied not found"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="old admin")
    message = make_message(
        message_id=90,
        chat_id=user_id,
        user_id=user_id,
        text="有客服吗，这个",
        reply_to_message=source,
    )
    handler.handle_message(message)

    assert bot.send_message.call_count == 2
    first = bot.send_message.call_args_list[0].kwargs
    retry = bot.send_message.call_args_list[1].kwargs
    assert first["reply_to_message_id"] == admin_msg_id
    assert first["allow_sending_without_reply"] is True
    assert retry["text"] == "有客服吗，这个"
    assert retry.get("reply_to_message_id") is None
    assert "reply_parameters" not in retry
    assert retry.get("allow_sending_without_reply") is None
    bot.forward_message.assert_not_called()
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT forwarded_id, topic_id FROM messages WHERE received_id = ?",
            (90,),
        ).fetchone()
    assert row == (9100, thread_id)


def test_group_reply_to_deleted_user_message_forwards_without_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 303
    thread_id = 777
    user_msg_id = 11
    group_copy_id = 22
    _seed_topic(db_path, user_id, thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 5100
    bot.send_message.side_effect = [
        make_api_error("Bad Request: replied message not found"),
        forwarded,
    ]

    source = make_message(
        message_id=group_copy_id,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=0,
        text="user original",
        message_thread_id=thread_id,
    )
    message = make_message(
        message_id=68,
        chat_id=GROUP_ID,
        chat_type="supergroup",
        user_id=999,
        text="admin reply",
        message_thread_id=thread_id,
        reply_to_message=source,
    )
    handler.handle_message(message)

    assert bot.send_message.call_count == 2
    retry = bot.send_message.call_args.kwargs
    assert retry["chat_id"] == user_id
    assert retry["text"] == "admin reply"
    assert retry.get("reply_to_message_id") is None
    assert "reply_parameters" not in retry
    alert_calls = [
        call for call in bot.send_message.call_args_list
        if call.kwargs.get("chat_id") == GROUP_ID
        or (call.args and call.args[0] == GROUP_ID)
    ]
    assert alert_calls == []


def test_sticker_reply_to_deleted_message_retries_without_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id, user_copy_id = _seed_admin_copy(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9101
    bot.send_sticker.side_effect = [
        make_api_error("Bad Request: message to be replied not found"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="old")
    message = make_message(
        message_id=91,
        chat_id=user_id,
        user_id=user_id,
        text=None,
        content_type="sticker",
        sticker=SimpleNamespace(file_id="STICKER_ID"),
        reply_to_message=source,
    )
    handler.handle_message(message)

    assert bot.send_sticker.call_count == 2
    first = bot.send_sticker.call_args_list[0].kwargs
    retry = bot.send_sticker.call_args_list[1].kwargs
    assert first["reply_to_message_id"] == admin_msg_id
    assert first["allow_sending_without_reply"] is True
    assert retry.get("reply_to_message_id") is None
    assert retry.get("allow_sending_without_reply") is None
    bot.forward_message.assert_not_called()


def test_photo_reply_to_deleted_message_retries_without_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id, user_copy_id = _seed_admin_copy(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9102
    bot.send_photo.side_effect = [
        make_api_error("Bad Request: message to be replied not found"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="old")
    message = make_message(
        message_id=92,
        chat_id=user_id,
        user_id=user_id,
        text=None,
        content_type="photo",
        caption="see this",
        photo=[SimpleNamespace(file_id="PHOTO_ID")],
        reply_to_message=source,
    )
    handler.handle_message(message)

    assert bot.send_photo.call_count == 2
    first = bot.send_photo.call_args_list[0].kwargs
    retry = bot.send_photo.call_args_list[1].kwargs
    assert first["reply_to_message_id"] == admin_msg_id
    assert first["allow_sending_without_reply"] is True
    assert first["caption"] == "see this"
    assert retry.get("reply_to_message_id") is None
    assert retry["caption"] == "see this"
    bot.forward_message.assert_not_called()


def test_quoted_reply_to_deleted_message_drops_reply_not_quote_fallback(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id, user_copy_id = _seed_admin_copy(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9103
    bot.send_message.side_effect = [
        make_api_error("Bad Request: message to be replied not found"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="original")
    message = make_message(
        message_id=93,
        chat_id=user_id,
        user_id=user_id,
        text="comment",
        reply_to_message=source,
        quote=make_quote("orig", position=0, is_manual=True),
    )
    handler.handle_message(message)

    assert bot.send_message.call_count == 2
    first = bot.send_message.call_args_list[0].kwargs
    retry = bot.send_message.call_args.kwargs
    assert first["reply_parameters"].message_id == admin_msg_id
    assert retry["text"] == "comment"
    assert retry.get("reply_to_message_id") is None
    assert "reply_parameters" not in retry
    bot.forward_message.assert_not_called()


def test_invalid_quote_then_missing_reply_embeds_excerpt_without_reply(handler_env):
    handler, bot, cache, db_path = handler_env
    user_id = 101
    thread_id = 555
    admin_msg_id, user_copy_id = _seed_admin_copy(db_path, user_id, thread_id)
    cache.insert(f"chat_{user_id}_threadid", thread_id)

    forwarded = MagicMock(spec=Message)
    forwarded.message_id = 9104
    bot.send_message.side_effect = [
        make_api_error("Bad Request: QUOTE_TEXT_INVALID"),
        make_api_error("Bad Request: message to be replied not found"),
        forwarded,
    ]

    source = make_message(message_id=user_copy_id, chat_id=user_id, user_id=0, text="original")
    message = make_message(
        message_id=94,
        chat_id=user_id,
        user_id=user_id,
        text="comment",
        reply_to_message=source,
        quote=make_quote("missing slice", position=2, is_manual=True),
    )
    handler.handle_message(message)

    assert bot.send_message.call_count == 3
    retry = bot.send_message.call_args.kwargs
    assert retry.get("reply_to_message_id") is None
    assert "reply_parameters" not in retry
    assert retry["text"] == "<blockquote>missing slice</blockquote>\ncomment"
    bot.forward_message.assert_not_called()
