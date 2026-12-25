"""Tell the managers' WhatsApp group that a customer needs a person.

Owner decision 2026-12-25: the managers do not use the panel, so the
`needs_attention` flag alone reaches nobody. One group — chosen by the
owner in «Лимиты» — receives a short message: who, why, what they wrote.

Rules, each of them there for a reason:

1. **Not driven by the flag.** `needs_attention` is raised once and stays
   up until a manager answers; a second question would announce nothing.
   Every message that needs a person records its own row.
2. **Composed by code, not by the model.** The cases that need a person
   include «the budget is spent» and «OpenAI is down», where a model call
   is exactly what is unavailable. It is also free.
3. **One customer = one message.** Requests that pile up while the
   customer is still typing are merged, and a chat is announced no more
   often than the gap below. Nothing is lost: held rows stay pending,
   and a message the group did not receive is announced again.
4. **A manager who already answered is not disturbed.** An operator
   message newer than the request retires it.
5. **The group is write-only.** Nothing written there is read or answered
   (`classify` drops group messages), so a reply in the group never
   reaches the customer.
6. **The channel has a ceiling.** After an outage a hundred customers
   can need a person at once, and a hundred near-identical messages to
   one chat is what gets a WhatsApp number restricted. Several waiting
   customers become one list; the spacing is counted on the wire.
7. **Customer text is data.** It is flattened to one line and cut, so it
   cannot imitate the fields of the notification around it.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import Chat, ManagerRequest, Message, WaOutbox, WhatsappInstance
from app.models.enums import MediaType, MsgDirection, MsgSource
from app.services import app_settings
from app.services.alerts import hour_bucket, record_alert
from app.services.app_settings import get_setting
from app.whatsapp.outbox import MANAGER_PURPOSE, enqueue_text

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)

# --- why a person is needed ----------------------------------------------
HUMAN_REQUESTED = "human_requested"
BOOKING = "booking"
NO_ANSWER = "no_answer"
PROMISED = "promised"
FILE = "file"
UNSUPPORTED = "unsupported"
VOICE_UNCLEAR = "voice_unclear"
LIMIT = "limit"
FAILED = "failed"
MISSED = "missed"
UNDELIVERED = "undelivered"
SPAM = "spam"
BOT_OFF = "bot_off"

REASON_TEXT: dict[str, str] = {
    HUMAN_REQUESTED: "просит позвать администратора",
    BOOKING: "хочет забронировать или записаться",
    NO_ANSWER: "бот не нашёл точного ответа",
    PROMISED: "нужен ответ администратора, сам бот решить не может",
    FILE: "прислал файл или голосовое, которое бот не читает",
    UNSUPPORTED: "прислал геолокацию, контакт или опрос",
    VOICE_UNCLEAR: "голосовое не удалось разобрать",
    LIMIT: "бот остановлен лимитом расходов и больше не отвечает",
    FAILED: "у бота произошёл сбой, клиент остался без ответа",
    MISSED: "написал, пока бот не работал, и остался без ответа",
    UNDELIVERED: "ответ бота не дошёл до клиента",
    SPAM: "повторяет одно и то же, бот замолчал",
    BOT_OFF: "бот выключен, клиент ждёт ответа",
}

#: The customer said they want to book, and the bot is still collecting
#: the details. Announcing now would send half a request; never
#: announcing would lose the customer who stopped replying halfway.
BOOKING_DELAY = timedelta(minutes=10)
#: After an outage old messages and the managers' answers to them arrive
#: together; the pause lets the answer land first.
MISSED_DELAY = timedelta(minutes=2)

#: A chat is announced at most once per gap; the rest is merged into the
#: next message. A chat that has already been announced often is slowed
#: down further, so one person cannot flood the group.
_CHAT_GAP = timedelta(minutes=3)
_CHATTY_AFTER = 5
_CHATTY_GAP = timedelta(minutes=60)
#: A request nobody could deliver for this long is history.
_MAX_AGE = timedelta(hours=24)
#: How long to wait before repeating what the group did not receive.
_REDELIVERY_DELAY = timedelta(minutes=30)
_CANDIDATES = 50

#: Counted over `wa_outbox`, i.e. on the wire, so a restart or a second
#: worker cannot get around it.
_MIN_GAP_ON_WIRE = timedelta(seconds=20)
_MAX_PER_HOUR = 30
#: With more customers than this waiting, one list replaces the messages.
_DIGEST_FROM = 4
_DIGEST_SIZE = 10
_DIGEST_QUOTE_CHARS = 200

_MAX_QUOTES = 6
_QUOTE_CHARS = 300
_REPLY_CHARS = 300
_NAME_CHARS = 60

_NAMESPACE = uuid.UUID("0a7d2c54-6d0f-4f3b-9b6e-2f6a5a1f7c13")

_OPERATOR_SOURCES = (MsgSource.OPERATOR_PHONE, MsgSource.OPERATOR_PANEL)
#: Rows that are not something the customer is saying to us.
_NOT_SPEECH = ("reaction", "deleted_by_customer", "superseded_by_edit")

_MEDIA_LABELS: dict[MediaType, str] = {
    MediaType.VOICE: "голосовое сообщение",
    MediaType.IMAGE: "фото",
    MediaType.VIDEO: "видео",
    MediaType.GIF: "GIF",
    MediaType.STICKER: "стикер",
    MediaType.DOCUMENT: "документ",
}

GROUP_ID_RE = re.compile(r"^\d{5,32}(-\d{5,20})?@g\.us$")

TEST_TEXT = (
    "✅ Проверка связи. Сюда бот будет писать, когда клиенту нужен администратор: "
    "кто пишет, что спрашивает и почему бот не справился сам.\n\n"
    "Отвечайте клиенту в его личном чате WhatsApp — сообщения из этой группы бот не читает."
)


async def request_manager(
    db: AsyncSession,
    chat_id: int,
    reason: str,
    trigger_message_id: int,
    *,
    delay: timedelta | None = None,
) -> None:
    """Record that this message needs a person. Runs in the caller's
    transaction, so the request exists exactly when its cause does.

    With no group chosen nothing is recorded: turning the group on later
    must not release a backlog into it.
    """
    if not await get_setting(db, app_settings.MANAGER_GROUP_ID):
        return
    await db.execute(
        pg_insert(ManagerRequest)
        .values(
            chat_id=chat_id,
            trigger_message_id=trigger_message_id,
            reason=reason,
            not_before=datetime.now(UTC) + (delay or timedelta(0)),
        )
        .on_conflict_do_nothing(constraint="uq_manager_requests_trigger")
    )


# --------------------------- composing text ------------------------------


def _one_line(value: str, limit: int) -> str:
    """Flatten untrusted text: no line breaks to fake a field with, no
    control or bidi characters to hide behind."""
    printable = "".join(ch if ch.isprintable() else " " for ch in value)
    flat = " ".join(printable.split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1].rstrip()}…"


def _phone(value: str) -> str:
    match = re.fullmatch(r"\+7(\d{3})(\d{3})(\d{2})(\d{2})", value)
    return "+7 {} {} {} {}".format(*match.groups()) if match else value


def describe_message(message: Message) -> str:
    """One customer message as the managers should read it."""
    said = " ".join(
        p for p in ((message.body or "").strip(), (message.transcript or "").strip()) if p
    )
    label = _MEDIA_LABELS.get(message.media_type) if message.media_type else None
    if label and said:
        return f"[{label}] {_one_line(said, _QUOTE_CHARS)}"
    if label:
        return f"[{label}]"
    return _one_line(said, _QUOTE_CHARS)


@dataclass(frozen=True)
class Case:
    """One customer who needs a person."""

    name: str | None
    phone: str
    reasons: Sequence[str]
    quotes: Sequence[str]
    bot_reply: str | None = None
    #: Customer messages that did not fit into `quotes`.
    omitted: int = 0


def _who(case: Case) -> str:
    name = _one_line(case.name or "", _NAME_CHARS)
    return f"👤 {name}, {_phone(case.phone)}" if name else f"👤 {_phone(case.phone)}"


def _why(case: Case) -> str:
    unique = list(dict.fromkeys(case.reasons))
    if len(unique) > 1:
        # «нужен ответ администратора» says nothing next to a concrete reason.
        unique = [r for r in unique if r != PROMISED]
    return "; ".join(REASON_TEXT.get(r, r) for r in unique)


def compose_text(case: Case) -> str:
    lines = ["🔔 *Нужен администратор*", _who(case), f"❓ Почему: {_why(case)}"]
    if case.quotes:
        lines += ["", "💬 Клиент пишет:", *(f"• {quote}" for quote in case.quotes)]
        if case.omitted:
            lines.append(f"(и ещё сообщений: {case.omitted})")
    if case.bot_reply:
        lines += ["", f"🤖 Бот ответил: {_one_line(case.bot_reply, _REPLY_CHARS)}"]
    return "\n".join(lines)


def compose_digest(cases: Sequence[Case]) -> str:
    lines = [f"🔔 *Ждут администратора: {len(cases)}*"]
    for case in cases:
        lines += ["", _who(case), f"❓ {_why(case)}"]
        if case.quotes:
            lines.append(f"💬 {_one_line(' / '.join(case.quotes), _DIGEST_QUOTE_CHARS)}")
    return "\n".join(lines)


# ------------------------------ delivery ----------------------------------


class ManagerNotifier:
    """Turns due requests into group messages, at most one per pass."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def dispatch_once(self) -> bool:
        """Returns True if a message was queued."""
        now = datetime.now(UTC)
        async with self._sessionmaker() as db:
            await self._settle(db)
            group_id = str(await get_setting(db, app_settings.MANAGER_GROUP_ID) or "")
            if not group_id:
                await self._retire(db, ManagerRequest.status == "pending", "group_off", now)
                await db.commit()
                return False
            await self._retire(
                db,
                (ManagerRequest.status == "pending") & (ManagerRequest.created_at < now - _MAX_AGE),
                "expired",
                now,
            )
            instance_pk = (
                await db.execute(
                    select(WhatsappInstance.id)
                    .where(WhatsappInstance.is_active.is_(True))
                    .order_by(WhatsappInstance.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            queued = False
            if instance_pk is not None and await self._wire_is_free(db, group_id, now):
                queued = await self._announce(db, instance_pk, group_id, now)
            await db.commit()
        return queued

    async def _wire_is_free(self, db: AsyncSession, group_id: str, now: datetime) -> bool:
        in_the_hour, last_at = (
            await db.execute(
                select(func.count(WaOutbox.id), func.max(WaOutbox.created_at)).where(
                    WaOutbox.purpose == MANAGER_PURPOSE,
                    WaOutbox.wa_chat_id == group_id,
                    WaOutbox.created_at >= now - timedelta(hours=1),
                )
            )
        ).one()
        return in_the_hour < _MAX_PER_HOUR and (
            last_at is None or now - last_at >= _MIN_GAP_ON_WIRE
        )

    async def _due_chats(self, db: AsyncSession, now: datetime) -> list[int]:
        due = (
            (
                await db.execute(
                    select(ManagerRequest.chat_id)
                    .where(ManagerRequest.status == "pending")
                    .group_by(ManagerRequest.chat_id)
                    .having(func.min(ManagerRequest.not_before) <= now)
                    .order_by(func.min(ManagerRequest.not_before))
                    .limit(_CANDIDATES)
                )
            )
            .scalars()
            .all()
        )
        if not due:
            return []
        # Distinct messages, not rows: several merged requests share one.
        recent = (
            await db.execute(
                select(
                    ManagerRequest.chat_id,
                    func.count(ManagerRequest.outbound_message_id.distinct()),
                    func.max(ManagerRequest.handled_at),
                )
                .where(
                    ManagerRequest.chat_id.in_(due),
                    ManagerRequest.outbound_message_id.is_not(None),
                    ManagerRequest.handled_at >= now - timedelta(hours=24),
                )
                .group_by(ManagerRequest.chat_id)
            )
        ).all()
        held = {
            chat_id
            for chat_id, count, last_at in recent
            if now - last_at < (_CHATTY_GAP if count >= _CHATTY_AFTER else _CHAT_GAP)
        }
        return [chat_id for chat_id in due if chat_id not in held]

    async def _announce(
        self, db: AsyncSession, instance_pk: int, group_id: str, now: datetime
    ) -> bool:
        due = await self._due_chats(db, now)
        wanted = _DIGEST_SIZE if len(due) >= _DIGEST_FROM else 1
        cases: list[Case] = []
        announced: list[ManagerRequest] = []
        for chat_id in due:
            rows, case = await self._collect(db, chat_id, now)
            if case is None:
                continue
            cases.append(case)
            announced += rows
            if len(cases) == wanted:
                break
        if not cases:
            return False
        # `not_before` moves when a request is sent again, so a repeat is a
        # new message, while a retried pass finds the same id.
        key = f"manager-request:{announced[-1].id}:{int(announced[-1].not_before.timestamp())}"
        outbound_id = uuid.uuid5(_NAMESPACE, key)
        await enqueue_text(
            db,
            instance_pk,
            group_id,
            compose_text(cases[0]) if len(cases) == 1 else compose_digest(cases),
            outbound_id,
            key,
            purpose=MANAGER_PURPOSE,
        )
        for row in announced:
            row.status = "queued"
            row.outbound_message_id = outbound_id
            row.handled_at = now
        logger.info("manager_request_queued", chats=len(cases), requests=len(announced))
        return True

    async def _collect(
        self, db: AsyncSession, chat_id: int, now: datetime
    ) -> tuple[list[ManagerRequest], Case | None]:
        """The open requests of one chat, and what to say about them."""
        chat = await db.get(Chat, chat_id)
        rows = (
            (
                await db.execute(
                    select(ManagerRequest)
                    .where(
                        ManagerRequest.chat_id == chat_id,
                        ManagerRequest.status == "pending",
                    )
                    .order_by(ManagerRequest.id)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if chat is None or not rows:
            return [], None
        answered_up_to = int(
            (
                await db.execute(
                    select(func.max(Message.id)).where(
                        Message.chat_id == chat_id, Message.source.in_(_OPERATOR_SOURCES)
                    )
                )
            ).scalar_one_or_none()
            or 0
        )
        open_rows = []
        for row in rows:
            if row.trigger_message_id <= answered_up_to:
                row.status = "skipped"
                row.last_error = "answered"
                row.handled_at = now
            else:
                open_rows.append(row)
        if not open_rows:
            return [], None
        quotes, omitted, bot_reply = await self._conversation(
            db, chat_id, answered_up_to, open_rows
        )
        return open_rows, Case(
            name=chat.display_name,
            phone=chat.phone,
            reasons=[row.reason for row in open_rows],
            quotes=quotes,
            bot_reply=bot_reply,
            omitted=omitted,
        )

    async def _conversation(
        self, db: AsyncSession, chat_id: int, answered_up_to: int, rows: Sequence[ManagerRequest]
    ) -> tuple[list[str], int, str | None]:
        """What the customer wrote since a manager (or the previous
        announcement) last covered it, and the bot's latest reply."""
        announced_up_to = int(
            (
                await db.execute(
                    select(func.max(ManagerRequest.trigger_message_id)).where(
                        ManagerRequest.chat_id == chat_id,
                        ManagerRequest.outbound_message_id.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            or 0
        )
        first_trigger = min(row.trigger_message_id for row in rows)
        # The floor never hides the message that raised the request.
        floor = min(max(answered_up_to, announced_up_to), first_trigger - 1)
        speech = (
            select(Message)
            .where(
                Message.chat_id == chat_id,
                Message.source == MsgSource.CUSTOMER,
                Message.direction == MsgDirection.IN,
                or_(Message.error_code.is_(None), Message.error_code.notin_(_NOT_SPEECH)),
            )
            .order_by(Message.id.desc())
        )
        messages = list(
            (
                await db.execute(
                    speech.where(
                        Message.id > floor,
                        Message.created_at >= datetime.now(UTC) - _MAX_AGE,
                    ).limit(_CANDIDATES)
                )
            )
            .scalars()
            .all()
        )
        if not messages:
            # E.g. the bot's reply was not delivered: the trigger is ours.
            messages = list((await db.execute(speech.limit(1))).scalars().all())
        messages.reverse()
        omitted = max(0, len(messages) - _MAX_QUOTES)
        if omitted:
            # The newest ones, but never without what it all started with:
            # «на 19:00», «20 человек» mean nothing without «хочу зал».
            start = next((m for m in messages if m.id >= first_trigger), messages[0])
            tail = messages[-_MAX_QUOTES:]
            messages = tail if start in tail else [start, *tail[1:]]
        quotes = [text for text in dict.fromkeys(describe_message(m) for m in messages) if text]
        reply = None
        if messages:
            reply = (
                await db.execute(
                    select(Message.body)
                    .where(
                        Message.chat_id == chat_id,
                        Message.source == MsgSource.AI,
                        Message.id > messages[0].id,
                        Message.body.is_not(None),
                    )
                    .order_by(Message.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        return quotes, omitted, reply

    async def _retire(
        self, db: AsyncSession, where: ColumnElement[bool], reason: str, now: datetime
    ) -> None:
        await db.execute(
            update(ManagerRequest)
            .where(where)
            .values(status="skipped", last_error=reason, handled_at=now)
            .execution_options(synchronize_session=False)
        )

    async def _settle(self, db: AsyncSession) -> None:
        """Copy the transport's verdict back; a group the bot cannot
        write to is told to the owner — silence here is the very problem
        this module exists to remove."""
        rows = (
            await db.execute(
                select(ManagerRequest, WaOutbox)
                .join(WaOutbox, WaOutbox.outbound_message_id == ManagerRequest.outbound_message_id)
                .where(
                    ManagerRequest.status == "queued",
                    WaOutbox.state.in_(("SENT", "FAILED_FINAL", "SKIPPED_DRY_RUN")),
                )
            )
        ).all()
        undelivered: list[ManagerRequest] = []
        for request, outbox_row in rows:
            if outbox_row.state == "SENT":
                request.status = "sent"
            elif outbox_row.state == "SKIPPED_DRY_RUN":
                request.status = "skipped"
                request.last_error = "dry_run"
            else:
                request.last_error = outbox_row.error_code
                undelivered.append(request)
        if undelivered:
            await _repeat_later(db, undelivered)


async def _repeat_later(db: AsyncSession, requests: Sequence[ManagerRequest]) -> None:
    """The managers have not seen these: queue them again (until the
    request itself expires) and tell the owner the group is unreachable."""
    for request in requests:
        request.status = "pending"
        request.outbound_message_id = None
        request.handled_at = None
        request.not_before = datetime.now(UTC) + _REDELIVERY_DELAY
    await record_alert(db, kind="system", event_key="manager_group", period_key=hour_bucket())
    logger.error("manager_group_delivery_failed", requests=len(requests))


async def group_message_undelivered(db: AsyncSession, provider_message_id: str) -> bool:
    """A delivery status said the group never got a message the provider
    had accepted (the bot was removed from the group, for one).

    Returns False when the message was not one of ours to the group.
    """
    outbound_id = (
        await db.execute(
            select(WaOutbox.outbound_message_id)
            .where(
                WaOutbox.provider_message_id == provider_message_id,
                WaOutbox.purpose == MANAGER_PURPOSE,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if outbound_id is None:
        return False
    rows = (
        (
            await db.execute(
                select(ManagerRequest)
                .where(ManagerRequest.outbound_message_id == outbound_id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    await _repeat_later(db, rows)
    return True
