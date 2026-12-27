"""Message handling module."""

import threading
import time

import pytz
from telebot.apihelper import ApiTelegramException, create_forum_topic
from telebot.types import Message, ReplyParameters
from telebot.util import antiflood

from src.config import logger, _
from src.utils.captcha import captcha_serialized, parse_captcha_config, pick_captcha_type
from src.utils.db_helper import get_db_connection
from src.utils.helpers import (
    blocked_user_notice,
    build_user_info_pin_text,
    escape_markdown,
    is_user_blocked,
    send_and_pin_user_info,
    to_html,
)
from src.utils.message_permissions import classify_message_permissions
from src.utils.message_split import split_caption, split_html_text
from src.utils.stats import record_incoming, record_outgoing

TELEGRAM_ALBUM_LIMIT = 10
ALBUM_SETTLE_SECONDS = 1.0
ALBUM_DECISION_TTL = 120.0


class PartialSendError(Exception):
    """Raised when some chunks were sent before a Telegram API failure."""

    def __init__(self, cause: Exception, sent: list[Message], remaining_chunks: list[str],
                 *, needs_full_retry: bool = False):
        self.cause = cause
        self.sent = sent
        self.remaining_chunks = remaining_chunks
        self.needs_full_retry = needs_full_retry
        super().__init__(str(cause))


class MessageHandler:
    """Handles message forwarding between users and group."""

    def __init__(self, bot, group_id: int, db_path: str, cache, captcha_manager, auto_response_manager,
                 spam_detector_manager=None, bot_instance=None, permission_manager=None, reaction_ack=None):
        self.bot = bot
        self.group_id = group_id
        self.db_path = db_path
        self.cache = cache
        self.captcha_manager = captcha_manager
        self.auto_response_manager = auto_response_manager
        self.spam_detector_manager = spam_detector_manager
        self.bot_instance = bot_instance
        self.permission_manager = permission_manager or getattr(bot_instance, "permission_manager", None)
        self.reaction_ack = reaction_ack
        self.captcha_manager.on_verified = self._replay_verified_messages
        self._album_lock = threading.Lock()
        self._album_pending = {}
        self._album_spam = {}
        self._album_clean = {}
        self._album_timers = {}
        self._album_settle_seconds = ALBUM_SETTLE_SECONDS

    def _replay_verified_messages(self, user_id):
        for message in self.captcha_manager.take_messages(user_id):
            try:
                message._verification_replay = True
                self.handle_message(message)
            except Exception:
                logger.exception("Failed to replay pending message %s", message.message_id)

    def _remember_pending_message(self, message):
        result = self.captcha_manager.remember_message(message)
        if result == "first":
            self.bot.send_message(message.chat.id, _(
                "Your pending messages will be sent after verification. Please verify before the challenge expires."))
        elif result == "full":
            self.bot.send_message(message.chat.id, _(
                "Pending message limit reached. Please resend this message after verification."))

    def check_valid_chat(self, message: Message) -> bool:
        """Check if message is in valid chat context."""
        return message.chat.id == self.group_id and message.message_thread_id is None

    @captcha_serialized
    def handle_message(self, message: Message):
        """Main message handler."""
        # Not responding in General topic
        if self.check_valid_chat(message):
            return
        # Groups other than the forwarding group (the bot was added elsewhere) are ignored.
        if message.chat.id != self.group_id and message.chat.type != "private":
            return

        msg_text = to_html(message.text, message.entities) if message.text else None
        msg_caption = to_html(message.caption, getattr(message, "caption_entities", None)) \
            if message.caption else None

        # Autocommit + WAL connection: avoid holding a write transaction across Telegram I/O.
        with get_db_connection(self.db_path) as db:
            cursor = db.cursor()

            if message.chat.id != self.group_id:
                self._handle_user_message(message, msg_text, msg_caption, cursor, db)
            else:
                self._handle_group_message(message, msg_text, msg_caption, cursor, db)

    def _handle_user_message(self, message: Message, msg_text: str, msg_caption: str, cursor, db):
        """Handle messages from users."""
        start_time = time.time()

        logger.info(
            _("Received message from {}, content: {}, type: {}").format(
                message.from_user.id, message.text, message.content_type))

        # Ban first: never start or complete captcha / TGuard for blocked users.
        if self._reject_blocked_user(message, cursor, start_time):
            return

        # Captcha handler
        if not self._check_captcha(message, cursor, db):
            processing_time = (time.time() - start_time) * 1000
            logger.info(_("Message from user {} blocked by captcha ({:.2f}ms)").format(
                message.from_user.id, processing_time))
            return

        denied_permissions = self._get_denied_permissions(message)
        if denied_permissions and self._handle_permission_restriction(message, denied_permissions):
            processing_time = (time.time() - start_time) * 1000
            logger.info(_("Message from user {} blocked by permissions {} ({:.2f}ms)").format(
                message.from_user.id, ", ".join(denied_permissions), processing_time))
            return

        if self._handle_spam_and_album(message, msg_text, msg_caption, start_time):
            return

        self._deliver_verified_user_message(message, msg_text, msg_caption, cursor, db, start_time)

    def _deliver_verified_user_message(self, message: Message, msg_text: str, msg_caption: str,
                                       cursor, db, start_time: float):
        """Forward a user message that already passed ban, captcha, permission, and spam checks."""
        auto_response = self._handle_auto_response(message)

        thread_id = self._get_or_create_thread(message, cursor, db)
        if thread_id is None:
            return

        fwd_msg, thread_id = self._forward_to_group(message, msg_text, msg_caption, thread_id, cursor, db)
        if fwd_msg is None:
            return

        record_incoming(cursor, message.from_user.id, self._time_zone(),
                        getattr(message.from_user, "language_code", None))
        if self.reaction_ack is not None:
            self.reaction_ack.ack(message.chat.id, message.message_id)

        if auto_response is not None:
            self._send_auto_response(self.group_id, auto_response, thread_id=thread_id,
                                     label=_("[Auto Response]"))

        processing_time = (time.time() - start_time) * 1000
        logger.info(_("Message from user {} processed in {:.2f}ms").format(
            message.from_user.id, processing_time))

    @staticmethod
    def _album_group_key(message: Message) -> str | None:
        group_id = getattr(message, "media_group_id", None)
        if not group_id:
            return None
        user = getattr(message, "from_user", None)
        user_id = getattr(user, "id", None)
        if user_id is None:
            return None
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        return f"{chat_id}:{user_id}:{group_id}"

    def _expired_album_entry(self, store: dict, key: str):
        entry = store.get(key)
        if entry is None:
            return None
        value, expires = entry
        if expires <= time.time():
            store.pop(key, None)
            return None
        return value

    def _peek_album_spam(self, group_key: str):
        return self._expired_album_entry(self._album_spam, group_key)

    def _peek_album_clean(self, group_key: str) -> bool:
        return self._expired_album_entry(self._album_clean, group_key) is not None

    def _remember_album_spam(self, group_key: str, spam_info):
        self._album_spam[group_key] = (spam_info or {}, time.time() + ALBUM_DECISION_TTL)
        self._album_clean.pop(group_key, None)

    def _remember_album_clean(self, group_key: str):
        self._album_clean[group_key] = (True, time.time() + ALBUM_DECISION_TTL)

    def _cancel_album_timer_locked(self, group_key: str):
        timer = self._album_timers.pop(group_key, None)
        if timer is not None:
            timer.cancel()

    def _reschedule_album_flush_locked(self, group_key: str):
        self._cancel_album_timer_locked(group_key)
        delay = self._album_settle_seconds
        if delay is None:
            return
        timer = threading.Timer(delay, self._on_album_settle, args=(group_key,))
        timer.daemon = True
        self._album_timers[group_key] = timer
        timer.start()

    def _on_album_settle(self, group_key: str):
        with self._album_lock:
            self._album_timers.pop(group_key, None)
            pending = self._album_pending.pop(group_key, [])
            if not pending:
                return
            spam_info = self._peek_album_spam(group_key)
            if spam_info is None:
                self._remember_album_clean(group_key)
        if spam_info is not None:
            for message, msg_text, msg_caption, start_time in pending:
                self._forward_spam_message(
                    message, msg_text, msg_caption, spam_info,
                    notify=False, start_time=start_time)
            return
        self._deliver_album_items(pending)

    def _flush_album_group(self, group_key: str | None):
        """Flush a buffered album. Used by tests and the settle timer."""
        if group_key:
            self._on_album_settle(group_key)

    def _deliver_album_items(self, items: list):
        """Deliver buffered album items with per-item rate-limit retries.

        The message queue can no longer retry these items, so rate limits and
        failures are handled here; otherwise one error drops the rest of the album.
        """
        for message, msg_text, msg_caption, start_time in items:
            try:
                if not antiflood(
                    self._deliver_album_item,
                    message, msg_text, msg_caption, start_time,
                ):
                    return
            except Exception:
                logger.exception("Failed to deliver album message %s", message.message_id)

    def _deliver_album_item(self, message: Message, msg_text: str, msg_caption: str,
                            start_time: float) -> bool:
        user_id = message.from_user.id
        with self.captcha_manager.user_lock(user_id):
            with get_db_connection(self.db_path) as db:
                cursor = db.cursor()
                # The user may have been banned while the album was waiting.
                if is_user_blocked(cursor, user_id):
                    return False
                self._deliver_verified_user_message(
                    message, msg_text, msg_caption, cursor, db, start_time)
                return True

    def _handle_spam_and_album(self, message: Message, msg_text: str, msg_caption: str,
                               start_time: float) -> bool:
        """Handle spam detection and media-group association.

        Returns True when the message has been fully handled (spam, buffered, or
        flushed with its album) and the caller should stop.
        """
        group_key = self._album_group_key(message)

        if group_key and self.spam_detector_manager:
            with self._album_lock:
                known_spam = self._peek_album_spam(group_key)
            if known_spam is not None:
                self._forward_spam_message(
                    message, msg_text, msg_caption, known_spam,
                    notify=False, start_time=start_time)
                return True

        is_spam, spam_info = False, None
        if self.spam_detector_manager:
            is_spam, spam_info = self.spam_detector_manager.detect_spam(message)

        if group_key and self.spam_detector_manager:
            return self._collect_or_flush_album(
                group_key, message, msg_text, msg_caption, start_time, is_spam, spam_info)

        if is_spam:
            self._forward_spam_message(
                message, msg_text, msg_caption, spam_info,
                notify=True, start_time=start_time)
            return True
        return False

    def _collect_or_flush_album(self, group_key: str, message: Message, msg_text: str,
                                msg_caption: str, start_time: float, is_spam: bool,
                                spam_info) -> bool:
        item = (message, msg_text, msg_caption, start_time)
        detecting_id = message.message_id

        if is_spam:
            with self._album_lock:
                self._remember_album_spam(group_key, spam_info)
                pending = self._album_pending.pop(group_key, [])
                self._cancel_album_timer_locked(group_key)
            pending.append(item)
            pending.sort(key=lambda row: row[0].message_id)
            for msg, text, caption, started in pending:
                self._forward_spam_message(
                    msg, text, caption, spam_info,
                    notify=msg.message_id == detecting_id,
                    start_time=started)
            return True

        flush_clean = None
        with self._album_lock:
            if self._peek_album_clean(group_key):
                return False
            pending = self._album_pending.setdefault(group_key, [])
            pending.append(item)
            has_keyword_source = bool(message.text or message.caption)
            if has_keyword_source or len(pending) >= TELEGRAM_ALBUM_LIMIT:
                flush_clean = self._album_pending.pop(group_key)
                self._remember_album_clean(group_key)
                self._cancel_album_timer_locked(group_key)
            else:
                self._reschedule_album_flush_locked(group_key)

        if flush_clean is not None:
            flush_clean.sort(key=lambda row: row[0].message_id)
            self._deliver_album_items(flush_clean)
            return True
        return True

    def _spam_alert_text(self, user_id: int, spam_info, *, include_confidence: bool = True) -> str:
        alert_msg = f"🚫 {_('[Spam Detected]')}\n"
        alert_msg += f"{_('User ID')}: {user_id}\n"
        if spam_info:
            if "detector" in spam_info:
                alert_msg += f"{_('Detector')}: {spam_info['detector']}\n"
            if "method" in spam_info:
                alert_msg += f"{_('Method')}: {spam_info['method']}\n"
            if "matched" in spam_info:
                alert_msg += f"{_('Matched')}: {spam_info['matched']}\n"
            if include_confidence and "confidence" in spam_info:
                alert_msg += f"{_('Confidence')}: {spam_info['confidence']:.2%}\n"
        return alert_msg

    def _forward_spam_message(self, message: Message, msg_text: str, msg_caption: str,
                              spam_info, *, notify: bool = True, start_time: float | None = None):
        """Forward to the spam topic without creating a user thread."""
        spam_topic_id = self.cache.get("spam_topic_id")
        if spam_topic_id is None:
            logger.warning(_("Spam topic not configured, using main topic"))

        try:
            fwd_msgs = self._send_message_by_type(message, msg_text, msg_caption,
                                                  self.group_id, spam_topic_id, None, silent=True)
            if notify:
                self.bot.send_message(
                    self.group_id,
                    self._spam_alert_text(message.from_user.id, spam_info),
                    message_thread_id=spam_topic_id,
                    reply_to_message_id=fwd_msgs[0].message_id,
                    disable_notification=True
                )
        except (PartialSendError, ApiTelegramException) as e:
            api_error = e.cause if isinstance(e, PartialSendError) else e
            if self._is_topic_missing_error(api_error):
                logger.warning(_("Spam topic not found, attempting to recreate..."))
                if self.bot_instance:
                    try:
                        self.bot_instance._create_spam_topic()
                        spam_topic_id = self.cache.get("spam_topic_id")
                        logger.info(_("Spam topic recreated, retrying message forward..."))

                        fwd_msgs = self._send_message_by_type(message, msg_text, msg_caption,
                                                              self.group_id, spam_topic_id, None, silent=True)
                        if notify:
                            self.bot.send_message(
                                self.group_id,
                                self._spam_alert_text(
                                    message.from_user.id, spam_info, include_confidence=False),
                                message_thread_id=spam_topic_id,
                                reply_to_message_id=fwd_msgs[0].message_id,
                                disable_notification=True
                            )
                    except Exception as retry_error:
                        logger.error(
                            _("Failed to recreate spam topic and forward message: {}").format(str(retry_error)))
                        self.bot.send_message(
                            self.group_id,
                            f"⚠️ {_('[Spam - Topic Error]')}\n{_('User ID')}: {message.from_user.id}",
                            message_thread_id=None,
                            disable_notification=True
                        )
                else:
                    logger.error(_("Cannot recreate spam topic: bot instance not available"))
            else:
                logger.error(_("Failed to forward spam message: {}").format(str(api_error)))

        if start_time is not None:
            processing_time = (time.time() - start_time) * 1000
            logger.info(_("Spam message from user {} processed in {:.2f}ms (matched: {})").format(
                message.from_user.id, processing_time, (spam_info or {}).get('matched', 'unknown')))

    def _get_denied_permissions(self, message: Message) -> list[str]:
        """Return required permission keys denied for this user."""
        required_permissions = classify_message_permissions(message)
        if not required_permissions:
            return []

        if self.permission_manager is None:
            logger.warning(_("Permission manager not configured; allowing message from user {}").format(
                message.from_user.id))
            return []

        return [
            permission_key
            for permission_key in required_permissions
            if not self.permission_manager.resolve_permission(message.from_user.id, permission_key)
        ]

    def _handle_permission_restriction(self, message: Message, denied_permissions: list[str]) -> bool:
        """Send optional user-only restriction reply for denied permissions."""
        if self.permission_manager is None:
            return False

        reply_message = self.permission_manager.format_restricted_reply(denied_permissions)
        if reply_message is not None:
            try:
                self.bot.send_message(
                    message.chat.id,
                    reply_message,
                    reply_to_message_id=message.message_id
                )
            except Exception as e:
                logger.error(_("Failed to send permission restriction reply to user {}: {}").format(
                    message.from_user.id, str(e)))

        return True

    def _reject_blocked_user(self, message: Message, cursor, start_time: float) -> bool:
        """Notify and stop when the sender is banned. Returns True if rejected."""
        if not is_user_blocked(cursor, message.from_user.id):
            return False

        cursor.execute(
            "UPDATE blocked_users SET username = ?, first_name = ?, last_name = ? WHERE user_id = ?",
            (message.from_user.username, message.from_user.first_name,
             message.from_user.last_name, message.from_user.id)
        )

        processing_time = (time.time() - start_time) * 1000
        logger.info(_("Message from blocked user {} rejected ({:.2f}ms)").format(
            message.from_user.id, processing_time))

        try:
            self.bot.send_message(message.chat.id, blocked_user_notice(self.cache))
            logger.info(_("Sent auto-reply to blocked user {}").format(message.from_user.id))
        except Exception as e:
            logger.error(_("Failed to send auto-reply to blocked user {}: {}").format(
                message.from_user.id, str(e)))
        return True

    def _check_captcha(self, message: Message, cursor, db) -> bool:
        """Check and handle captcha verification."""
        config = parse_captcha_config(self.cache.get("setting_captcha"))
        if not config.get("methods"):
            return True

        user_id = message.from_user.id
        if is_user_blocked(cursor, user_id):
            return False

        pending = self.captcha_manager.get_pending(user_id)
        if pending:
            pending_type = pending.get("type")
            if pending_type in ("math", "qa"):
                if self.captcha_manager.verify_text_answer(user_id, message.text):
                    logger.info(_("User {} passed the captcha").format(user_id))
                    self.captcha_manager.set_user_verified(user_id, db)
                    return False
                logger.info(_("User {} entered an incorrect answer").format(user_id))
                self.bot.send_message(message.chat.id, _("The answer is incorrect, please try again"),
                                      reply_to_message_id=message.message_id)
                return False
            if pending_type == "sticker":
                if self.captcha_manager.verify_sticker_answer(user_id, getattr(message, "sticker", None)):
                    logger.info(_("User {} passed the captcha").format(user_id))
                    self.captcha_manager.set_user_verified(user_id, db)
                    return False
                logger.info(_("User {} entered an incorrect answer").format(user_id))
                self.bot.send_message(message.chat.id, _("The sticker is incorrect, please try again"),
                                      reply_to_message_id=message.message_id)
                return False
            if pending_type == "tguard":
                if self.captcha_manager.check_tguard_verification_status(user_id, db):
                    logger.info(
                        _("User {} completed TGuard verification (checked on message)").format(user_id))
                    return True
                self._remember_pending_message(message)
                logger.info(_("User {} verification still pending").format(user_id))
                self.bot.send_message(message.chat.id,
                                      _("⚠️ Your message was not sent. Please complete verification first."),
                                      reply_to_message_id=message.message_id)
                return False
            elif pending_type in ("button", "emoji"):
                self.bot.send_message(message.chat.id,
                                      _("⚠️ Your message was not sent. Please complete verification first."),
                                      reply_to_message_id=message.message_id)
                self._remember_pending_message(message)
                return False

        if self.cache.get(f"tguard_token_{user_id}") and not pending:
            if self.captcha_manager.check_tguard_verification_status(user_id, db):
                logger.info(
                    _("User {} completed TGuard verification (checked on message)").format(user_id))
            else:
                self._remember_pending_message(message)
                logger.info(_("User {} verification still pending").format(user_id))
                self.bot.send_message(message.chat.id,
                                      _("⚠️ Your message was not sent. Please complete verification first."),
                                      reply_to_message_id=message.message_id)
                return False

        if not self.captcha_manager.is_user_verified(user_id, db):
            logger.info(_("User {} is not verified").format(user_id))
            self.bot.send_message(message.chat.id,
                                  _("⚠️ Your message was not sent. Please complete verification first."),
                                  reply_to_message_id=message.message_id)
            captcha_type = pick_captcha_type(config, self.cache)
            if not captcha_type:
                logger.error(_("No captcha method is available. Please check captcha settings."))
                try:
                    self.bot.send_message(
                        self.group_id,
                        _("No captcha method is available. Please check captcha settings."),
                    )
                except Exception:
                    pass
                return False
            try:
                self.captcha_manager.generate_captcha(user_id, captcha_type, config)
                self._remember_pending_message(message)
            except Exception as e:
                logger.error(_("TGuard verification error: {}").format(e))
                try:
                    self.bot.send_message(message.chat.id,
                                          _("Verification system error. Please try again later."))
                except Exception:
                    pass
            return False
        return True

    def _handle_auto_response(self, message: Message):
        """Send a matching auto response to the user and return it, or None."""
        if (auto_response_result := self.auto_response_manager.match_auto_response(message.text)) is not None:
            self._send_auto_response(message.chat.id, auto_response_result)
        return auto_response_result

    def _send_auto_response(self, chat_id: int, auto_response: dict, thread_id: int = None,
                            label: str = None):
        """Send an auto response; `label` is shown as caption, or as a separate note for stickers."""
        response = auto_response["response"]
        match auto_response["type"]:
            case "text":
                self.bot.send_message(chat_id, (label or "") + response, message_thread_id=thread_id)
            case "photo":
                self.bot.send_photo(chat_id, photo=response, caption=label, message_thread_id=thread_id)
            case "sticker":
                if label:
                    self.bot.send_message(chat_id, label, message_thread_id=thread_id)
                self.bot.send_sticker(chat_id, sticker=response, message_thread_id=thread_id)
            case "video":
                self.bot.send_video(chat_id, video=response, caption=label, message_thread_id=thread_id)
            case "document":
                self.bot.send_document(chat_id, document=response, caption=label, message_thread_id=thread_id)
            case _:
                logger.error(_("Unsupported message type") + auto_response["type"])

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        """Return True when Telegram responds with HTTP 429 Too Many Requests."""
        return isinstance(exc, ApiTelegramException) and exc.error_code == 429

    @staticmethod
    def _is_topic_missing_error(exc: Exception) -> bool:
        """Return True when Telegram reports a deleted/missing forum topic."""
        description = getattr(exc, "description", "") or ""
        haystack = f"{exc} {description}".lower()
        markers = (
            "message thread not found",
            "thread not found",
            "topic_deleted",
            "topic not found",
        )
        return any(marker in haystack for marker in markers)

    def _invalidate_stale_topic(self, user_id: int, thread_id: int, cursor) -> None:
        """Remove stale topic mapping and related message links from DB/cache."""
        cursor.execute("DELETE FROM topics WHERE thread_id = ?", (thread_id,))
        cursor.execute("DELETE FROM messages WHERE topic_id = ?", (thread_id,))
        cursor.connection.commit()
        self.cache.delete(f"threadid_{thread_id}_userid")
        self.cache.delete(f"chat_{user_id}_threadid")
        logger.warning(_("Stale topic {} for user {} removed").format(thread_id, user_id))

    def _get_or_create_thread(self, message: Message, cursor, db) -> int:
        """Get or create a thread for the user."""
        userid = message.from_user.id
        if (thread_id := self.cache.get(f"chat_{userid}_threadid")) is None:
            result = cursor.execute("SELECT thread_id FROM topics WHERE user_id = ? LIMIT 1", (userid,))
            thread_id = result.fetchone()
            if thread_id is None:
                # Create a new thread
                logger.info(_("Creating a new thread for user {}").format(userid))
                try:
                    topic = create_forum_topic(chat_id=self.group_id,
                                               name=f"{message.from_user.first_name} | {userid}",
                                               token=self.bot.token)
                except Exception as e:
                    if self._is_rate_limit_error(e):
                        raise
                    logger.error(e)
                    return None
                cursor.execute("INSERT INTO topics (user_id, thread_id) VALUES (?, ?)",
                               (userid, topic["message_thread_id"]))
                db.commit()
                thread_id = topic["message_thread_id"]

                tag_row = cursor.execute(
                    "SELECT tag FROM user_tags WHERE user_id = ? LIMIT 1", (userid,)
                ).fetchone()
                pin_text = build_user_info_pin_text(
                    userid, message.from_user.first_name, message.from_user.last_name,
                    message.from_user.username,
                    language_code=getattr(message.from_user, "language_code", None),
                    tag=tag_row[0] if tag_row else None)
                send_and_pin_user_info(self.bot, self.group_id, thread_id, pin_text)
            else:
                thread_id = thread_id[0]
            self.cache.set(f"chat_{userid}_threadid", thread_id)
        return thread_id

    def _fallback_forward_to_general(self, message: Message, error: Exception) -> None:
        """Notify operators and dump the original message into General."""
        if getattr(message, "_verification_replay", False):
            logger.warning("Skipped unavailable pending message %s", message.message_id)
            return
        logger.error(_("Failed to forward message from user {}").format(message.from_user.id))
        logger.error(error)
        self.bot.send_message(self.group_id,
                              _("Failed to forward message from user {}").format(message.from_user.id),
                              message_thread_id=None)
        self.bot.forward_message(self.group_id, message.chat.id, message_id=message.message_id)

    def _store_forward_mappings(self, cursor, received_id: int, forwarded_msgs: list[Message],
                                topic_id: int, in_group: bool) -> None:
        """Persist one messages-row per forwarded chunk for reply lookup."""
        for fwd_msg in forwarded_msgs:
            cursor.execute(
                "INSERT INTO messages (received_id, forwarded_id, topic_id, in_group) VALUES (?, ?, ?, ?)",
                (received_id, fwd_msg.message_id, topic_id, in_group))

    def _forward_to_group(self, message: Message, msg_text: str, msg_caption: str,
                          thread_id: int, cursor, db) -> tuple[Message | None, int]:
        """Forward a message to the group.

        Returns (first_forwarded_message, effective_thread_id). When the stored topic is gone,
        invalidates stale state, recreates a topic, and retries only undelivered chunks.
        """
        try:
            reply_id = self._get_reply_id(message, thread_id, cursor, in_group=False)
            fwd_msgs = self._send_message_by_type(message, msg_text, msg_caption,
                                                  self.group_id, thread_id, reply_id)
            self._store_forward_mappings(cursor, message.message_id, fwd_msgs, thread_id, False)
            return fwd_msgs[0], thread_id
        except PartialSendError as e:
            return self._recover_stale_topic_send(
                message, msg_text, msg_caption, thread_id, cursor, db, e.cause,
                sent=e.sent, remaining_chunks=e.remaining_chunks,
                needs_full_retry=e.needs_full_retry or not e.sent)
        except ApiTelegramException as e:
            return self._recover_stale_topic_send(
                message, msg_text, msg_caption, thread_id, cursor, db, e,
                sent=[], remaining_chunks=[], needs_full_retry=True)

    def _recover_stale_topic_send(
            self, message: Message, msg_text: str, msg_caption: str,
            thread_id: int, cursor, db, error: Exception, *,
            sent: list[Message], remaining_chunks: list[str],
            needs_full_retry: bool) -> tuple[Message | None, int]:
        """Recreate a deleted topic and resume or fully retry the forward."""
        if self._is_rate_limit_error(error):
            raise error
        if not self._is_topic_missing_error(error):
            self._fallback_forward_to_general(message, error)
            return None, thread_id

        logger.warning(
            _("Topic {} missing for user {}, recreating and retrying").format(
                thread_id, message.from_user.id))
        self._invalidate_stale_topic(message.from_user.id, thread_id, cursor)

        new_thread_id = self._get_or_create_thread(message, cursor, db)
        if new_thread_id is None:
            self._fallback_forward_to_general(message, error)
            return None, thread_id

        try:
            # Reply targets from the deleted topic are invalid; send without reply.
            if needs_full_retry or not remaining_chunks:
                fwd_msgs = self._send_message_by_type(
                    message, msg_text, msg_caption, self.group_id, new_thread_id, None)
            else:
                # Already-delivered chunks lived on the deleted topic; only resume the rest.
                if sent:
                    logger.info(
                        _("Resuming {} remaining chunk(s) for user {} on new topic {}").format(
                            len(remaining_chunks), message.from_user.id, new_thread_id))
                fwd_msgs = self._send_text_chunks(
                    self.group_id, new_thread_id, remaining_chunks, reply_id=None, silent=False)
            if not fwd_msgs:
                self._fallback_forward_to_general(message, error)
                return None, new_thread_id
            self._store_forward_mappings(cursor, message.message_id, fwd_msgs, new_thread_id, False)
            return fwd_msgs[0], new_thread_id
        except PartialSendError as retry_error:
            if self._is_rate_limit_error(retry_error.cause):
                raise retry_error.cause
            self._fallback_forward_to_general(message, retry_error.cause)
            return None, new_thread_id
        except ApiTelegramException as retry_error:
            if self._is_rate_limit_error(retry_error):
                raise retry_error
            self._fallback_forward_to_general(message, retry_error)
            return None, new_thread_id

    def _handle_group_message(self, message: Message, msg_text: str, msg_caption: str, cursor, db):
        """Handle messages from group to users."""
        if (user_id := self.cache.get(f"threadid_{message.message_thread_id}_userid")) is None:
            result = cursor.execute("SELECT user_id FROM topics WHERE thread_id = ? LIMIT 1",
                                    (message.message_thread_id,))
            user_id = result.fetchone()
            user_id = user_id[0] if user_id is not None else None

        if user_id is not None:
            self.cache.set(f"threadid_{message.message_thread_id}_userid", user_id)
            reply_id = self._get_reply_id(message, message.message_thread_id, cursor, in_group=True)

            try:
                fwd_msgs = self._send_message_by_type(message, msg_text, msg_caption,
                                                      user_id, None, reply_id)
                self._store_forward_mappings(
                    cursor, message.message_id, fwd_msgs, message.message_thread_id, True)
                self.after_reply_sent(cursor, user_id, message.message_thread_id)
                if self.reaction_ack is not None:
                    self.reaction_ack.ack(self.group_id, message.message_id)
            except PartialSendError as e:
                logger.error(_("Failed to forward message to user {}").format(user_id))
                logger.error(e.cause)
                if e.sent:
                    self._store_forward_mappings(
                        cursor, message.message_id, e.sent, message.message_thread_id, True)
                self.bot.send_message(self.group_id,
                                      _("[Alert]") + _("Failed to forward message to user {}").format(
                                          user_id) + "\n" + str(e.cause),
                                      message_thread_id=message.message_thread_id)
            except ApiTelegramException as e:
                logger.error(_("Failed to forward message to user {}").format(user_id))
                logger.error(e)
                self.bot.send_message(self.group_id,
                                      _("[Alert]") + _("Failed to forward message to user {}").format(
                                          user_id) + "\n" + str(e),
                                      message_thread_id=message.message_thread_id)
        else:
            self.bot.send_message(self.group_id, _("Chat not found, please remove this topic manually"),
                                  message_thread_id=message.message_thread_id)
            try:
                from telebot.apihelper import close_forum_topic
                close_forum_topic(chat_id=self.group_id, message_thread_id=message.message_thread_id,
                                  token=self.bot.token)
            except ApiTelegramException:
                pass

    def _time_zone(self):
        tz_str = self.cache.get("setting_time_zone")
        try:
            return pytz.timezone(tz_str) if tz_str else pytz.UTC
        except pytz.UnknownTimeZoneError:
            return pytz.UTC

    def after_reply_sent(self, cursor, user_id: int, thread_id: int) -> None:
        """Count an admin reply sent to a user."""
        record_outgoing(cursor, self._time_zone())

    def _get_reply_id(self, message: Message, topic_id: int, cursor, in_group: bool):
        """Get the reply message ID if replying to a message."""
        if message.reply_to_message is None:
            return None

        if message.reply_to_message.from_user.id == message.from_user.id:
            cursor.execute(
                "SELECT forwarded_id FROM messages WHERE received_id = ? AND topic_id = ? AND in_group = ? LIMIT 1",
                (message.reply_to_message.message_id, topic_id, in_group))
        else:
            cursor.execute(
                "SELECT received_id FROM messages WHERE forwarded_id = ? AND topic_id = ? AND in_group = ? LIMIT 1",
                (message.reply_to_message.message_id, topic_id, not in_group))

        if (result := cursor.fetchone()) is not None:
            return int(result[0])
        return None

    @staticmethod
    def _excerpt_quote(message: Message):
        """Return a manual/partial quote excerpt, or None for a full-message reply.

        Telegram sets ``Message.quote`` (TextQuote) when a reply cites part of
        another message. ``is_manual=False`` is an automatic preview added to
        ordinary swipe-replies (typically long messages) and must keep the
        existing full-reply behavior.
        """
        quote = getattr(message, "quote", None)
        if quote is None:
            return None
        if not getattr(quote, "text", None):
            return None
        if getattr(quote, "is_manual", None) is False:
            return None
        return quote

    @staticmethod
    def _is_reply_not_found_error(exc: Exception) -> bool:
        """Return True when Telegram cannot find the mapped reply target."""
        description = getattr(exc, "description", "") or ""
        haystack = f"{exc} {description}".lower()
        markers = (
            "message to be replied not found",
            "replied message not found",
            "reply message not found",
            "message_to_be_replied_not_found",
        )
        return any(marker in haystack for marker in markers)

    @staticmethod
    def _is_quote_error(exc: Exception) -> bool:
        """Return True when Telegram rejected the quoted excerpt."""
        if MessageHandler._is_reply_not_found_error(exc):
            return False
        description = getattr(exc, "description", "") or ""
        haystack = f"{exc} {description}".lower()
        return "quote" in haystack

    @staticmethod
    def _quote_blockquote(quote) -> str:
        """Render a quoted excerpt as Telegram HTML blockquote."""
        return f"<blockquote>{to_html(quote.text, getattr(quote, 'entities', None))}</blockquote>"

    @staticmethod
    def _reply_send_kwargs(reply_id: int | None, quote=None) -> dict:
        """Build send_* kwargs for a mapped reply, including a native quote excerpt.

        ``allow_sending_without_reply`` is set so Telegram can drop the reply
        instead of failing. Cross-chat / forum-topic replies still reject a
        missing target, so callers also retry once without reply kwargs.
        """
        if reply_id is None:
            return {}
        if quote is not None:
            entities = getattr(quote, "entities", None) or None
            return {
                "reply_parameters": ReplyParameters(
                    message_id=reply_id,
                    quote=quote.text,
                    quote_entities=entities,
                    quote_position=getattr(quote, "position", None),
                    allow_sending_without_reply=True,
                )
            }
        return {
            "reply_to_message_id": reply_id,
            "allow_sending_without_reply": True,
        }

    @staticmethod
    def _embed_quote_excerpt(message: Message, msg_text: str | None, msg_caption: str | None,
                             quote) -> tuple[str | None, str | None, bool]:
        """Prepend the quoted excerpt when a native reply quote cannot be used.

        Returns (msg_text, msg_caption, needs_standalone_prefix).
        """
        block = MessageHandler._quote_blockquote(quote)
        if message.content_type == "text" or msg_text:
            joined = f"{block}\n{msg_text}" if msg_text else block
            return joined, msg_caption, False
        if message.content_type in ("photo", "video", "document", "audio", "voice", "animation"):
            joined = f"{block}\n{msg_caption}" if msg_caption else block
            return msg_text, joined, False
        return msg_text, msg_caption, True

    def _send_text_chunks(self, chat_id: int, thread_id, chunks: list[str],
                          reply_id: int | None, silent: bool, quote=None) -> list[Message]:
        """Send pre-split text chunks; only the first keeps the reply/quote."""
        first_kwargs = self._reply_send_kwargs(reply_id, quote)
        sent_messages: list[Message] = []
        for index, chunk in enumerate(chunks):
            try:
                sent_messages.append(
                    self.bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        message_thread_id=thread_id,
                        parse_mode='HTML',
                        disable_notification=silent,
                        **(first_kwargs if index == 0 else {}),
                    )
                )
            except ApiTelegramException as e:
                raise PartialSendError(e, sent_messages, chunks[index:]) from e
        return sent_messages

    def _send_media_with_caption(self, send_media, chat_id: int, thread_id,
                                 msg_caption: str | None, reply_id: int | None,
                                 silent: bool, quote=None) -> list[Message]:
        """Send media plus caption overflow follow-ups, tracking partial progress."""
        caption, extras = split_caption(msg_caption)
        reply_kwargs = self._reply_send_kwargs(reply_id, quote)
        sent: list[Message] = []
        try:
            sent.append(send_media(caption=caption, **reply_kwargs))
        except ApiTelegramException as e:
            # Media itself failed: caller must fully retry (cannot resume with text-only).
            raise PartialSendError(e, sent, extras, needs_full_retry=True) from e

        for index, chunk in enumerate(extras):
            try:
                sent.append(
                    self.bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        message_thread_id=thread_id,
                        parse_mode='HTML',
                        disable_notification=silent,
                    )
                )
            except ApiTelegramException as e:
                # Media already left the bot; topic recovery must resend the whole media.
                raise PartialSendError(
                    e, sent, extras[index:], needs_full_retry=True) from e
        return sent

    def _dispatch_send_by_type(self, message: Message, msg_text: str, msg_caption: str,
                               chat_id: int, thread_id: int | None, reply_id: int | None,
                               silent: bool, quote) -> list[Message]:
        """Send one message (or its split chunks) with the given reply/quote."""
        match message.content_type:
            case "photo":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_photo(
                        chat_id=chat_id, photo=message.photo[-1].file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "text":
                return self._send_text_chunks(
                    chat_id, thread_id, split_html_text(msg_text), reply_id, silent, quote)
            case "sticker":
                return [self.bot.send_sticker(chat_id=chat_id, sticker=message.sticker.file_id,
                                              message_thread_id=thread_id,
                                              disable_notification=silent,
                                              **self._reply_send_kwargs(reply_id, quote))]
            case "video":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_video(
                        chat_id=chat_id, video=message.video.file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "document":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_document(
                        chat_id=chat_id, document=message.document.file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "audio":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_audio(
                        chat_id=chat_id, audio=message.audio.file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "voice":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_voice(
                        chat_id=chat_id, voice=message.voice.file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "animation":
                return self._send_media_with_caption(
                    lambda caption, **reply_kwargs: self.bot.send_animation(
                        chat_id=chat_id, animation=message.animation.file_id,
                        caption=caption, message_thread_id=thread_id,
                        parse_mode='HTML', disable_notification=silent, **reply_kwargs),
                    chat_id, thread_id, msg_caption, reply_id, silent, quote)
            case "contact":
                return [self.bot.send_contact(chat_id=chat_id,
                                              phone_number=message.contact.phone_number,
                                              first_name=message.contact.first_name,
                                              last_name=message.contact.last_name,
                                              message_thread_id=thread_id,
                                              disable_notification=silent,
                                              **self._reply_send_kwargs(reply_id, quote))]
            case _:
                logger.error(_("Unsupported message type") + message.content_type)
                raise ValueError(_("Unsupported message type") + message.content_type)

    def _send_dropping_missing_reply(self, send_fn, reply_id: int | None):
        """Call ``send_fn(reply_id)``; retry once without a reply if the target is gone."""
        try:
            return send_fn(reply_id)
        except (PartialSendError, ApiTelegramException) as e:
            api_error = e.cause if isinstance(e, PartialSendError) else e
            already_sent = e.sent if isinstance(e, PartialSendError) else []
            if already_sent or reply_id is None or not self._is_reply_not_found_error(api_error):
                raise
            logger.warning(
                _("Replied-to message not found, sending without reply: {}").format(api_error))
            return send_fn(None)

    def _send_message_by_type(self, message: Message, msg_text: str, msg_caption: str,
                              chat_id: int, thread_id: int = None, reply_id: int = None,
                              silent: bool = False) -> list[Message]:
        """Send a message based on its type.

        Text messages longer than Telegram's limit are split into multiple sends.
        Oversized captions are truncated onto the media with follow-up text chunks.
        Only the first chunk keeps the reply (and a partial quote excerpt when
        the sender cited a portion of the source message).

        Raises PartialSendError when some chunks succeed before an API failure so
        callers can resume the remaining chunks after topic recovery.
        """
        replay = getattr(message, "_verification_replay", False)
        quote = self._excerpt_quote(message)
        prefix: list[Message] = []
        if quote is not None and reply_id is None and not replay:
            msg_text, msg_caption, needs_prefix = self._embed_quote_excerpt(
                message, msg_text, msg_caption, quote)
            if needs_prefix:
                prefix = self._send_text_chunks(
                    chat_id, thread_id, [self._quote_blockquote(quote)], None, silent)
            quote = None

        def dispatch(current_reply_id: int | None, current_quote=None) -> list[Message]:
            if replay:
                # Only copy a live original, even when its reply or quote is unavailable.
                return [self.bot.copy_message(
                    chat_id=chat_id, from_chat_id=message.chat.id, message_id=message.message_id,
                    message_thread_id=thread_id, disable_notification=silent,
                    **self._reply_send_kwargs(current_reply_id, current_quote),
                )]
            return self._dispatch_send_by_type(
                message, msg_text, msg_caption, chat_id, thread_id,
                current_reply_id, silent, current_quote)

        try:
            sent = self._send_dropping_missing_reply(
                lambda current_reply_id: dispatch(current_reply_id, quote), reply_id)
        except (PartialSendError, ApiTelegramException) as e:
            api_error = e.cause if isinstance(e, PartialSendError) else e
            already_sent = e.sent if isinstance(e, PartialSendError) else []
            if (
                quote is None
                or reply_id is None
                or already_sent
                or not self._is_quote_error(api_error)
            ):
                raise
            if replay:
                return self._send_dropping_missing_reply(dispatch, reply_id)
            logger.warning(
                _("Quoted excerpt could not be attached, embedding it instead: {}").format(
                    api_error))
            msg_text, msg_caption, needs_prefix = self._embed_quote_excerpt(
                message, msg_text, msg_caption, quote)
            if needs_prefix:
                prefix = self._send_dropping_missing_reply(
                    lambda current_reply_id: self._send_text_chunks(
                        chat_id, thread_id, [self._quote_blockquote(quote)],
                        current_reply_id, silent),
                    reply_id)
                reply_id = None
            sent = self._send_dropping_missing_reply(
                lambda current_reply_id: dispatch(current_reply_id, None), reply_id)
        return prefix + sent
