"""WhatsApp alerts to the owner (owner decision §4.7: no Telegram).

Four rules, each of them learned the hard way somewhere else:

1. **An alert is not a customer reply.** It travels down the same
   transport (`wa_outbox`, so it inherits idempotency and retries) but
   carries `purpose='alert'`, and DRY_RUN mutes only the customer
   channel. "The daily budget is spent, the bot went quiet" is exactly
   the message that must arrive during acceptance — that is the point of
   watching a bot that is not sending anything yet.
2. **Nothing is sent until the owner asks for it.** `alert_phone` is
   empty by default, and while it is empty alerts are only recorded and
   shown in «Система». Filling it in is the owner's explicit consent to
   receive WhatsApp messages from the bot on that number.
3. **Once per thing per period.** The UNIQUE index on
   (kind, event_key, period_key) is the dedup, not a variable in this
   process: a restart must not re-alert, and two workers must not both.
4. **The owner's own number never becomes a customer.** Alerts do not
   create chats, and incoming messages from that number are ignored by
   the inbox (see `is_alert_chat`).
5. **The channel is rate limited, and a backlog is never replayed.**
   Rules 1 and 2 together built a trap: alerts kept accumulating while
   no number was set, and the day a number was entered they drained at
   five messages per twenty seconds. The owner received fifteen
   WhatsApp messages in forty seconds from their own bot — the exact
   pattern WhatsApp limits numbers for. So: at most
   `_MAX_ALERTS_PER_HOUR`, never closer than `_MIN_GAP_BETWEEN_ALERTS`,
   and anything older than `_FRESHNESS_WINDOW` is folded into one
   summary message instead of being sent one by one. Held alerts stay
   PENDING and are visible in «Система» — the ceiling delays, it never
   silently drops.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import AlertNotification, SystemEvent, WaOutbox, WhatsappInstance
from app.services import app_settings
from app.services.app_settings import get_setting
from app.services.phone import normalize_phone
from app.whatsapp.outbox import ALERT_PURPOSE, enqueue_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


logger = structlog.get_logger(__name__)

#: Alerts queued per pass. The retry schedule itself belongs to the
#: outbox (bounded attempts with backoff), not to a second mechanism here.
_SEND_BATCH = 5
#: How long an alert waits for a destination before it is retired. Long
#: enough that filling in the number later still delivers what happened
#: today; short enough that a permanently empty setting does not build a
#: queue of ancient news.
_UNDELIVERABLE_GRACE = timedelta(days=3)

#: Past this age an alert is history, not news, and it is reported in a
#: single summary message instead of being replayed as its own WhatsApp
#: message.
#:
#: This window exists because the honest-looking alternative bit hard.
#: Alerts raised while `alert_phone` was empty stayed PENDING on purpose
#: (so that filling the number in later would still tell the owner what
#: had happened), and the dispatcher queues `_SEND_BATCH` of them every
#: `_ALERT_INTERVAL_SECONDS`. The moment a number was entered, days of
#: hour-bucketed technical alerts drained at five messages per twenty
#: seconds — fifteen WhatsApp messages in forty seconds, all to one
#: number, which is indistinguishable from a bulk sender. The bot was
#: about to get the owner's number limited by the very mechanism whose
#: job is to warn them about a `yellowCard`.
_FRESHNESS_WINDOW = timedelta(minutes=15)

#: Hard ceiling on the owner's channel: never more than this many alert
#: messages per hour, never two closer together than the gap. Anything
#: over the ceiling waits as PENDING and is folded into a summary once
#: it goes stale — nothing is lost, it is only slowed down. This is a
#: property of the channel, not of any one alert kind: whatever storm a
#: future caller invents, the number cannot be flooded.
_MAX_ALERTS_PER_HOUR = 6
_MIN_GAP_BETWEEN_ALERTS = timedelta(seconds=90)


def wa_chat_id_for(phone: str) -> str:
    """`+7 701 123-45-67` -> `77011234567@c.us` (GREEN-API addressing)."""
    return f"{normalize_phone(phone).lstrip('+')}@c.us"


def is_alert_chat(wa_chat_id: str, alert_phone: str | None) -> bool:
    """True when this WhatsApp chat is the owner's alert channel.

    Used by the inbox: without it, our own alert echoes back as an
    outgoing notification and creates a "customer" chat with the owner,
    and the owner's reply to an alert would be answered by the AI — paid
    for, and counted as a customer conversation.
    """
    if not alert_phone:
        return False
    return wa_chat_id.strip().lower() == wa_chat_id_for(alert_phone).lower()


# --------------------------- composing text ------------------------------

#: Owner-facing wording. White-label: no company name, no customer text,
#: no phone numbers of customers — an alert is about the SYSTEM.
_TEXTS: dict[str, str] = {
    "budget_day_50pct": "Израсходовано 50% дневного бюджета ИИ.",
    "budget_day_80pct": "Израсходовано 80% дневного бюджета ИИ.",
    "budget_day_90pct": "Израсходовано 90% дневного бюджета ИИ. Скоро бот перестанет отвечать сам.",
    "budget_day_100pct": (
        "Дневной бюджет ИИ исчерпан. Бот больше не отвечает сам до конца суток (UTC) — "
        "диалоги уходят менеджеру."
    ),
    "budget_month_50pct": "Израсходовано 50% месячного бюджета ИИ.",
    "budget_month_80pct": "Израсходовано 80% месячного бюджета ИИ.",
    "budget_month_90pct": "Израсходовано 90% месячного бюджета ИИ.",
    "budget_month_100pct": (
        "Месячный бюджет ИИ исчерпан. Бот больше не отвечает сам до конца месяца — "
        "диалоги уходят менеджеру."
    ),
    # Raised when a RESERVATION is refused — the moment the bot actually
    # stops answering, which can happen before any percentage threshold
    # (the next estimate simply no longer fits under the limit).
    "budget_block_global_day": (
        "Дневной лимит расходов ИИ достигнут — бот перестал отвечать сам, диалоги уходят менеджеру."
    ),
    "budget_block_global_month": (
        "Месячный лимит расходов ИИ достигнут — бот перестал отвечать сам, "
        "диалоги уходят менеджеру."
    ),
    "budget_block_chat": (
        "Достигнут лимит расходов на один диалог: этот диалог передан менеджеру. "
        "Лимит меняется в разделе «Лимиты»."
    ),
    "budget_block_user_day": (
        "Клиент исчерпал дневной лимит расходов на одного человека — его диалог передан менеджеру."
    ),
    "system_circuit_breaker": (
        "ИИ временно отключён: подряд несколько ошибок OpenAI. Бот передаёт диалоги менеджеру "
        "и сам попробует снова через несколько минут."
    ),
    "system_poll_failed": (
        "Нет связи с WhatsApp (GREEN-API): входящие сообщения сейчас не забираются. "
        "Проверьте статус инстанса в панели GREEN-API."
    ),
    "system_disk": "На сервере заканчивается место на диске.",
    "system_instance_misconfigured": (
        "Бот не получает сообщения из-за настроек инстанса WhatsApp. Откройте раздел "
        "«Система» — там написано, что именно исправить в панели GREEN-API."
    ),
    "system_provider_incoming_queue": (
        "У провайдера накопились непрочитанные уведомления — бот не успевает их "
        "забирать или не получает их вовсе."
    ),
    "system_provider_outgoing_queue": (
        "Ответы клиентам зависли в очереди у провайдера и не доставлены. Обычно это "
        "значит, что номер WhatsApp разлогинился."
    ),
    "system_quota_exceeded": (
        "Исчерпан лимит тарифа GREEN-API: сообщения клиентам перестали доставляться. "
        "Проверьте тариф в панели GREEN-API."
    ),
    "system_yellow_card": (
        "WhatsApp ограничил номер за подозрительную активность (yellow card). Есть "
        "риск блокировки номера — остановите рассылки и проверьте переписку."
    ),
    "system_queue": "Очередь необработанных сообщений растёт — бот не успевает отвечать.",
    "system_backup_stale": "Резервная копия базы давно не создавалась.",
    "system_not_configured": (
        "Бот не может отвечать: не хватает настройки (ключ, инструкция или цены)."
    ),
    "system_send_failed": (
        "Ответ клиенту не удалось отправить (провайдер отказал). Диалог помечен для "
        "менеджера — проверьте страницу «Система»."
    ),
    "system_instance_state": (
        "Номер WhatsApp не подключён (инстанс GREEN-API не авторизован). Бот не "
        "получает и не отправляет сообщения — проверьте телефон и панель GREEN-API."
    ),
    "system_manager_group": (
        "Не удалось написать в группу администраторов. Проверьте, что номер бота состоит в "
        "группе, и выберите её заново в разделе «Лимиты»."
    ),
    "system_test": "Проверочное сообщение из админ-панели. Алерты настроены верно.",
}


def alert_text(kind: str, event_key: str, detail: dict[str, Any] | None) -> str:
    """The sentence the owner receives. Falls back to a plain statement
    rather than a code, so an unforeseen alert is still readable."""
    key = f"{kind}_{event_key}" if kind.startswith("budget") else f"system_{event_key}"
    base = _TEXTS.get(key) or _TEXTS.get(f"system_{event_key}") or f"Событие системы: {event_key}."
    extra = _detail_suffix(kind, detail or {})
    return f"{base}{extra}" if extra else base


def _detail_suffix(kind: str, detail: dict[str, Any]) -> str:
    if kind.startswith("budget"):
        spent, limit = detail.get("spent_kzt"), detail.get("limit_kzt")
        if spent is not None and limit is not None:
            return f" Потрачено {_money(spent)} ₸ из {_money(limit)} ₸."
        return ""
    if "free_percent" in detail:
        return f" Свободно {detail['free_percent']}%."
    if "depth" in detail:
        return f" В очереди {detail['depth']}."
    if "hours" in detail:
        return f" Последняя копия: {detail['hours']} ч назад."
    return ""


#: Short handles for the summary line. The full sentences in `_TEXTS`
#: are written to stand alone; fifteen of them in one message would be a
#: wall of text, so the summary names the SUBJECTS and points at
#: «Система» for the detail.
_SHORT_LABELS: dict[str, str] = {
    "poll_failed": "нет связи с WhatsApp",
    "instance_misconfigured": "настройки инстанса WhatsApp",
    "instance_state": "номер не подключён",
    "provider_incoming_queue": "очередь уведомлений у провайдера",
    "provider_outgoing_queue": "ответы зависли у провайдера",
    "quota_exceeded": "лимит тарифа GREEN-API",
    "yellow_card": "ограничение WhatsApp",
    "circuit_breaker": "ошибки OpenAI",
    "disk": "мало места на диске",
    "queue": "растёт очередь сообщений",
    "backup_stale": "давно не было резервной копии",
    "not_configured": "не хватает настройки",
    "send_failed": "ответ клиенту не отправлен",
    "manager_group": "группа администраторов недоступна",
    "test": "проверочное сообщение",
}

#: How many distinct subjects the summary names before it stops listing.
_SUMMARY_LABEL_LIMIT = 5


def summary_label(kind: str, event_key: str) -> str:
    if kind.startswith("budget"):
        return "бюджет ИИ"
    return _SHORT_LABELS.get(event_key, event_key)


def _plural(count: int, one: str, few: str, many: str) -> str:
    """Russian agreement: 1 оповещение, 2 оповещения, 5 оповещений."""
    tail, hundred = count % 10, count % 100
    if 11 <= hundred <= 14:  # noqa: PLR2004 - 11..14 always take the «many» form
        return many
    if tail == 1:
        return one
    if 2 <= tail <= 4:  # noqa: PLR2004 - 2..4 take the «few» form
        return few
    return many


def summary_text(labels: list[str], total: int) -> str:
    """One message in place of a backlog.

    Says the count, names the subjects, and states plainly why it is one
    message — otherwise the owner reads the collapse as alerts going
    missing and goes looking for a fault that is not there.
    """
    unique = list(dict.fromkeys(labels))
    shown = ", ".join(unique[:_SUMMARY_LABEL_LIMIT])
    hidden = len(unique) - _SUMMARY_LABEL_LIMIT
    more = f" и ещё {hidden}" if hidden > 0 else ""
    noun = _plural(total, "оповещение", "оповещения", "оповещений")
    return (
        f"Накопилось {total} {noun} за время, пока их некому было отправить: {shown}{more}. "
        "Отправляю одним сообщением, а не по одному: WhatsApp ограничивает номера "
        "за частые однотипные отправки. Подробности — в разделе «Система»."
    )


def _money(value: Any) -> str:  # noqa: ANN401 - JSONB detail values
    try:
        amount = Decimal(str(value))
    except (ValueError, ArithmeticError):
        return str(value)
    quantized = amount.quantize(Decimal("0.01")) if amount < 100 else amount.quantize(Decimal("1"))  # noqa: PLR2004
    return f"{quantized:,}".replace(",", " ")


# --------------------------- recording alerts ----------------------------


async def record_alert(
    db: AsyncSession,
    *,
    kind: str,
    event_key: str,
    period_key: str,
    detail: dict[str, Any] | None = None,
) -> bool:
    """Queue an alert once. Returns True if THIS call created it.

    `period_key` is what "once" means: a date for a daily budget, a month
    for a monthly one, an hour bucket for a recurring technical failure
    (a broken WhatsApp connection retries every few seconds — without a
    bucket the owner would get a message per retry).
    """
    inserted = (
        await db.execute(
            pg_insert(AlertNotification)
            .values(
                kind=kind,
                event_key=event_key,
                period_key=period_key,
                detail=detail,
                body=alert_text(kind, event_key, detail),
                status="pending",
            )
            .on_conflict_do_nothing(constraint="uq_alert_notifications_dedupe")
            .returning(AlertNotification.id)
        )
    ).scalar_one_or_none()
    return inserted is not None


def hour_bucket(now: datetime | None = None) -> str:
    """Period key for technical alerts: at most one per hour per kind."""
    moment = now or datetime.now(UTC)
    return moment.strftime("%Y-%m-%dT%H")


# --------------------------- sending alerts ------------------------------

#: Deterministic outbound id per alert: a retry of the queueing step can
#: never produce a second WhatsApp message for the same alert.
_ALERT_NAMESPACE = uuid.UUID("5f3b0b2e-8a1c-4f6e-9c2a-9a1d4c7e0b11")


def alert_outbound_id(alert_id: int) -> uuid.UUID:
    return uuid.uuid5(_ALERT_NAMESPACE, f"alert:{alert_id}")


def summary_outbound_id(last_alert_id: int) -> uuid.UUID:
    """Deterministic id for a backlog summary, keyed by the newest alert
    it covers: a crash between the enqueue and the status update cannot
    produce a second summary message."""
    return uuid.uuid5(_ALERT_NAMESPACE, f"alert-summary:{last_alert_id}")


@dataclass(slots=True)
class AlertDeliveryResult:
    queued: int = 0
    settled: int = 0
    skipped: int = 0
    #: Alerts folded into one summary message instead of being sent
    #: individually.
    summarised: int = 0
    #: True when the hourly ceiling or the minimum gap held messages
    #: back this pass. They stay PENDING and go out later.
    throttled: bool = False


class AlertDispatcher:
    """Moves pending alerts onto the transport and reads back the result.

    Delivery itself is the outbox's job — it already has the idempotency
    barrier, the retry schedule and the single place that talks to the
    provider. This class owns only the two edges: what to queue, and what
    the outcome means for the alert row the owner sees in «Система».
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def dispatch_pending(self) -> AlertDeliveryResult:
        result = AlertDeliveryResult()
        now = datetime.now(UTC)
        async with self._sessionmaker() as db:
            enabled = bool(await get_setting(db, app_settings.ALERTS_ENABLED))
            phone = str(await get_setting(db, app_settings.ALERT_PHONE) or "").strip()
            instance = (
                await db.execute(
                    select(WhatsappInstance.id)
                    .where(WhatsappInstance.is_active.is_(True))
                    .order_by(WhatsappInstance.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            pending = (
                (
                    await db.execute(
                        select(AlertNotification)
                        .where(AlertNotification.status == "pending")
                        .order_by(AlertNotification.id)
                        .limit(_SEND_BATCH)
                    )
                )
                .scalars()
                .all()
            )
            if not pending:
                await self._settle_queued(db)
                await db.commit()
                return result

            if not enabled or not phone or instance is None:
                # Recorded and visible in «Система», deliberately not
                # sent: no number given (the owner has not opted in), or
                # alerts switched off, or no transport configured at all.
                #
                # They stay PENDING rather than being marked skipped: the
                # dedup is a UNIQUE constraint, so a burned alert could
                # never be raised again for that period — the owner would
                # fill in their number and never hear about the budget
                # that was already spent. Only alerts older than the
                # grace window are retired, and they say why.
                reason = (
                    "alerts_off" if not enabled else ("no_phone" if not phone else "no_instance")
                )
                cutoff = now - _UNDELIVERABLE_GRACE
                for row in pending:
                    row.last_error = reason
                    if row.created_at < cutoff:
                        row.status = "skipped"
                        row.next_attempt_at = None
                        result.skipped += 1
                await db.commit()
                return result

            chat_id = wa_chat_id_for(phone)
            allowance = await self._allowance(db, now)
            if allowance <= 0:
                # The ceiling is doing its job. Everything stays PENDING:
                # a held alert is late, a burst is a limited number.
                result.throttled = True
                result.settled = await self._settle_queued(db)
                await db.commit()
                return result

            # History first, and as ONE message: the backlog is the case
            # that produced a burst, so it must never be replayed.
            summarised, spent = await self._summarise_backlog(db, instance, chat_id, now)
            result.summarised = summarised
            allowance -= spent

            fresh = [row for row in pending if row.created_at >= now - _FRESHNESS_WINDOW]
            for row in fresh[:allowance]:
                outbound_id = alert_outbound_id(row.id)
                await enqueue_text(
                    db,
                    instance,
                    chat_id,
                    row.body or alert_text(row.kind, row.event_key, row.detail),
                    outbound_id,
                    f"alert:{row.id}",
                    purpose=ALERT_PURPOSE,
                )
                row.status = "queued"
                row.outbound_message_id = outbound_id
                row.attempts = row.attempts + 1
                result.queued += 1
            result.throttled = len(fresh) > allowance
            result.settled = await self._settle_queued(db)
            await db.commit()
        return result

    async def _allowance(self, db: AsyncSession, now: datetime) -> int:
        """How many alert messages may go out right now.

        Counted from `wa_outbox`, which is the wire itself — not from a
        variable in this process and not from the alert rows, so a
        restart, a second worker and a hand-queued message all count
        the same.
        """
        used, last_at = (
            await db.execute(
                select(func.count(), func.max(WaOutbox.created_at)).where(
                    WaOutbox.purpose == ALERT_PURPOSE,
                    WaOutbox.created_at >= now - timedelta(hours=1),
                )
            )
        ).one()
        if last_at is not None:
            if last_at.tzinfo is None:
                last_at = last_at.replace(tzinfo=UTC)
            if now - last_at < _MIN_GAP_BETWEEN_ALERTS:
                return 0
        return max(0, _MAX_ALERTS_PER_HOUR - int(used or 0))

    async def _summarise_backlog(
        self, db: AsyncSession, instance: int, chat_id: str, now: datetime
    ) -> tuple[int, int]:
        """Collapse stale pending alerts into one message.

        Returns (how many alerts were covered, how many messages that
        cost) — the second number is 0 or 1 and is subtracted from the
        pass's allowance like any other send.
        """
        rows = (
            await db.execute(
                select(
                    AlertNotification.id,
                    AlertNotification.kind,
                    AlertNotification.event_key,
                )
                .where(
                    AlertNotification.status == "pending",
                    AlertNotification.created_at < now - _FRESHNESS_WINDOW,
                )
                .order_by(AlertNotification.id)
            )
        ).all()
        if not rows:
            return 0, 0
        outbound_id = summary_outbound_id(rows[-1].id)
        await enqueue_text(
            db,
            instance,
            chat_id,
            summary_text([summary_label(r.kind, r.event_key) for r in rows], len(rows)),
            outbound_id,
            f"alert-summary:{rows[-1].id}",
            purpose=ALERT_PURPOSE,
        )
        await db.execute(
            update(AlertNotification)
            .where(AlertNotification.id.in_([r.id for r in rows]))
            .values(
                status="summarised",
                outbound_message_id=outbound_id,
                next_attempt_at=None,
                last_error=None,
            )
            .execution_options(synchronize_session=False),
        )
        logger.info("alert_backlog_summarised", covered=len(rows))
        return len(rows), 1

    async def _settle_queued(self, db: AsyncSession) -> int:
        """Copy terminal transport states onto the alerts themselves."""
        rows = (
            await db.execute(
                select(AlertNotification, WaOutbox)
                .join(
                    WaOutbox,
                    WaOutbox.outbound_message_id == AlertNotification.outbound_message_id,
                )
                .where(
                    AlertNotification.status == "queued",
                    WaOutbox.state.in_(("SENT", "FAILED_FINAL", "SKIPPED_DRY_RUN")),
                )
            )
        ).all()
        for alert, outbox_row in rows:
            if outbox_row.state == "SENT":
                alert.status = "sent"
                alert.sent_at = outbox_row.sent_at
                alert.last_error = None
            elif outbox_row.state == "SKIPPED_DRY_RUN":
                # Only possible if the purpose was rewritten by hand;
                # recorded honestly rather than shown as delivered.
                alert.status = "skipped"
                alert.last_error = "dry_run"
            else:
                alert.status = "failed"
                alert.last_error = outbox_row.error_code
                db.add(
                    SystemEvent(
                        level="error",
                        component="alerts",
                        event="alert_delivery_failed",
                        detail={"kind": alert.kind, "event_key": alert.event_key},
                    )
                )
            alert.next_attempt_at = None
        return len(rows)
