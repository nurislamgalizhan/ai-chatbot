"""The managers' WhatsApp group (owner decision 2026-12-25).

The managers do not use the panel, so what matters is what reaches the
group: every customer who needs a person, once, with enough to act on —
and nothing when a manager is already handling it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.ai.chat_provider import ChatError, make_result
from app.models import AlertNotification, Chat, ManagerRequest, Message, WaOutbox
from app.models.enums import ChatMode, MediaType, MsgDirection, MsgSource, MsgState
from app.services import app_settings, manager_requests
from app.services.app_settings import set_setting
from app.services.manager_requests import (
    Case,
    ManagerNotifier,
    compose_digest,
    compose_text,
    describe_message,
)
from app.whatsapp.outbox import MANAGER_PURPOSE, OutboxFlusher
from tests.integration.test_ai_pipeline import (  # noqa: F401 - fixtures
    QUESTION,
    add_queued,
    env,
    instance_pk,
    make_chat,
)

GROUP = "120363000000000001@g.us"
PROMISE = "Абонементы есть. Наличие мест уточню у администратора."


@pytest.fixture
async def group_env(env):  # noqa: F811
    async with env["maker"]() as db, db.begin():
        await set_setting(db, app_settings.MANAGER_GROUP_ID, GROUP)
    return env


async def requests(maker) -> list[ManagerRequest]:
    async with maker() as db:
        return list(
            (await db.execute(select(ManagerRequest).order_by(ManagerRequest.id))).scalars().all()
        )


async def group_messages(maker) -> list[WaOutbox]:
    async with maker() as db:
        return list(
            (
                await db.execute(
                    select(WaOutbox)
                    .where(WaOutbox.purpose == MANAGER_PURPOSE)
                    .order_by(WaOutbox.id)
                )
            )
            .scalars()
            .all()
        )


async def pass_time(maker, minutes: float) -> None:
    """Move everything the notifier has done into the past."""
    shift = timedelta(minutes=minutes)
    async with maker() as db, db.begin():
        await db.execute(
            update(ManagerRequest)
            .where(ManagerRequest.handled_at.is_not(None))
            .values(handled_at=ManagerRequest.handled_at - shift)
        )
        await db.execute(
            update(ManagerRequest).values(not_before=ManagerRequest.not_before - shift)
        )
        await db.execute(update(WaOutbox).values(created_at=WaOutbox.created_at - shift))


async def ask(maker, chat_id: int, text: str = QUESTION, reason: str = "human_requested") -> int:
    """An answered customer message with an open request."""
    message_id = await add_queued(maker, chat_id, text, state=MsgState.ANSWERED)
    async with maker() as db, db.begin():
        await manager_requests.request_manager(db, chat_id, reason, message_id)
    return message_id


async def operator_replies(maker, chat_id: int) -> None:
    async with maker() as db, db.begin():
        db.add(
            Message(
                chat_id=chat_id,
                direction=MsgDirection.OUT,
                source=MsgSource.OPERATOR_PHONE,
                provider_message_id=f"op-{chat_id}-{datetime.now(UTC).timestamp()}",
                body="Добрый день, всё подскажу",
                state=MsgState.SENT,
            )
        )


async def test_a_promise_by_the_bot_reaches_the_group(group_env) -> None:
    """The live failure: the model wrote «уточню у администратора», the
    customer waited, and nobody had been told."""
    maker = group_env["maker"]
    group_env["chat_provider"].script = [make_result(PROMISE, input_tokens=1000)]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    async with maker() as db, db.begin():
        (await db.get(Chat, chat_id)).display_name = "Айгерім"
    await add_queued(maker, chat_id)

    await group_env["pipeline"].run_once()
    assert await ManagerNotifier(maker).dispatch_once()

    [sent] = await group_messages(maker)
    assert sent.wa_chat_id == GROUP
    assert "Айгерім, +7 701 123 45 67" in sent.body
    assert manager_requests.REASON_TEXT[manager_requests.PROMISED] in sent.body
    assert QUESTION in sent.body
    assert "уточню у администратора" in sent.body
    async with maker() as db:
        assert (await db.get(Chat, chat_id)).needs_attention


async def test_an_ordinary_answer_disturbs_nobody(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await add_queued(maker, chat_id)
    await group_env["pipeline"].run_once()
    assert await requests(maker) == []
    assert not await ManagerNotifier(maker).dispatch_once()


async def test_a_second_question_is_announced_though_the_flag_is_already_up(group_env) -> None:
    """145 live chats had the flag up for days: a notification tied to
    raising it would never have fired for them again."""
    maker = group_env["maker"]
    group_env["chat_provider"].script = [make_result(PROMISE, input_tokens=1000)] * 4
    chat_id = await make_chat(maker, group_env["instance_pk"])
    notifier = ManagerNotifier(maker)

    await add_queued(maker, chat_id)
    await group_env["pipeline"].run_once()
    assert await notifier.dispatch_once()

    await add_queued(maker, chat_id, f"{QUESTION} для ребёнка")
    await group_env["pipeline"].run_once()
    # Held by the per-chat gap, not lost.
    assert not await notifier.dispatch_once()
    await pass_time(maker, 4)
    assert await notifier.dispatch_once()

    first, second = await group_messages(maker)
    assert "для ребёнка" in second.body
    # Only what is new: the first question was already announced.
    assert second.body.count("•") == 1
    assert first.outbound_message_id != second.outbound_message_id


async def test_a_manager_who_already_answered_is_not_disturbed(group_env) -> None:
    maker = group_env["maker"]
    group_env["chat_provider"].script = [make_result(PROMISE, input_tokens=1000)]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await add_queued(maker, chat_id)
    await group_env["pipeline"].run_once()
    await operator_replies(maker, chat_id)

    assert not await ManagerNotifier(maker).dispatch_once()
    [row] = await requests(maker)
    assert (row.status, row.last_error) == ("skipped", "answered")
    assert await group_messages(maker) == []


async def test_a_booking_waits_for_the_details_and_arrives_as_one_message(group_env) -> None:
    maker = group_env["maker"]
    group_env["chat_provider"].script = [
        make_result("Для передачи заявки менеджеру уточните дату и время.", input_tokens=900),
        make_result("Заявка передана менеджеру, он свяжется с вами.", input_tokens=900),
    ] * 2
    chat_id = await make_chat(maker, group_env["instance_pk"])
    notifier = ManagerNotifier(maker)

    await add_queued(maker, chat_id, f"хочу забронировать, {QUESTION}")
    await group_env["pipeline"].run_once()
    assert not await notifier.dispatch_once()  # still collecting

    await add_queued(maker, chat_id, f"в субботу с семи вечера, {QUESTION}")
    async with maker() as db, db.begin():
        # The answer that carries the promise makes the whole request due.
        db.add(
            ManagerRequest(
                chat_id=chat_id,
                trigger_message_id=(
                    await db.execute(select(Message.id).order_by(Message.id.desc()).limit(1))
                ).scalar_one(),
                reason=manager_requests.PROMISED,
            )
        )
    assert await notifier.dispatch_once()
    [sent] = await group_messages(maker)
    assert "хочу забронировать" in sent.body
    assert "в субботу с семи вечера" in sent.body
    assert manager_requests.REASON_TEXT[manager_requests.BOOKING] in sent.body
    assert manager_requests.REASON_TEXT[manager_requests.PROMISED] not in sent.body


async def test_a_file_the_bot_cannot_read_is_announced(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await add_queued(maker, chat_id, "", media_type=MediaType.DOCUMENT)
    await group_env["pipeline"].run_once()
    assert await ManagerNotifier(maker).dispatch_once()
    [sent] = await group_messages(maker)
    assert "[документ]" in sent.body


async def test_a_chat_taken_over_by_a_human_is_silent(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"], mode=ChatMode.HUMAN)
    await add_queued(maker, chat_id, "позовите администратора")
    await add_queued(maker, chat_id, "", media_type=MediaType.DOCUMENT)
    await add_queued(maker, chat_id, "старый вопрос", sent_age_minutes=300)
    await group_env["pipeline"].run_once()
    assert await requests(maker) == []


async def test_a_broken_model_still_calls_a_person(group_env) -> None:
    maker = group_env["maker"]
    group_env["chat_provider"].script = [ChatError("chat_failed:400", retryable=False)] * 6
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await add_queued(maker, chat_id)
    await group_env["pipeline"].run_once()
    assert [r.reason for r in await requests(maker)] == [manager_requests.FAILED]


async def test_with_no_group_nothing_is_recorded(env) -> None:  # noqa: F811
    """Otherwise choosing a group later would release a backlog into it."""
    maker = env["maker"]
    env["chat_provider"].script = [make_result(PROMISE, input_tokens=1000)]
    chat_id = await make_chat(maker, env["instance_pk"])
    await add_queued(maker, chat_id)
    await env["pipeline"].run_once()
    assert await requests(maker) == []


async def test_a_retried_pass_does_not_announce_twice(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    message_id = await ask(maker, chat_id)
    async with maker() as db, db.begin():
        await manager_requests.request_manager(
            db, chat_id, manager_requests.HUMAN_REQUESTED, message_id
        )
    assert len(await requests(maker)) == 1


async def test_a_few_customers_get_a_message_each_spaced_on_the_wire(group_env) -> None:
    maker = group_env["maker"]
    for index in range(3):
        await ask(
            maker, await make_chat(maker, group_env["instance_pk"], phone=f"+7701000010{index}")
        )
    notifier = ManagerNotifier(maker)
    for expected in (1, 2, 3):
        assert await notifier.dispatch_once()
        assert not await notifier.dispatch_once()  # too soon after the last one
        assert len(await group_messages(maker)) == expected
        await pass_time(maker, 0.5)
    assert not await notifier.dispatch_once()


async def test_a_crowd_after_an_outage_becomes_a_few_lists(group_env) -> None:
    """Eighty near-identical messages in a row is how a number gets
    restricted by WhatsApp; nobody may be left out either."""
    maker = group_env["maker"]
    phones = [f"+770100002{index:02d}" for index in range(23)]
    for phone in phones:
        await ask(maker, await make_chat(maker, group_env["instance_pk"], phone=phone))
    notifier = ManagerNotifier(maker)
    for _ in range(10):
        await notifier.dispatch_once()
        await pass_time(maker, 0.5)
    sent = await group_messages(maker)
    # 10 + 10, then the remaining three one by one.
    assert len(sent) == 5
    assert sent[0].body.startswith("🔔 *Ждут администратора: 10*")
    everything = "\n".join(row.body for row in sent)
    for phone in phones:
        assert everything.count(manager_requests._phone(phone)) == 1


async def test_the_group_has_an_hourly_ceiling(group_env) -> None:
    maker = group_env["maker"]
    async with maker() as db, db.begin():
        for index in range(manager_requests._MAX_PER_HOUR):
            db.add(
                WaOutbox(
                    instance_id=group_env["instance_pk"],
                    outbound_message_id=uuid.uuid4(),
                    wa_chat_id=GROUP,
                    purpose=MANAGER_PURPOSE,
                    state="SENT",
                    body=f"{index}",
                    created_at=datetime.now(UTC) - timedelta(minutes=5),
                )
            )
    await ask(maker, await make_chat(maker, group_env["instance_pk"]))
    notifier = ManagerNotifier(maker)
    assert not await notifier.dispatch_once()
    assert [r.status for r in await requests(maker)] == ["pending"]  # held, not lost
    await pass_time(maker, 60)
    assert await notifier.dispatch_once()


async def test_a_chatty_customer_cannot_flood_the_group(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    notifier = ManagerNotifier(maker)
    sent = 0
    for index in range(8):
        await ask(maker, chat_id, f"вопрос {index}", manager_requests.NO_ANSWER)
        sent += await notifier.dispatch_once()
        await pass_time(maker, 5)
    assert sent == 5  # then one an hour, with the rest merged into it
    await pass_time(maker, 60)
    assert await notifier.dispatch_once()
    last = (await group_messages(maker))[-1].body
    assert all(f"вопрос {index}" in last for index in (5, 6, 7))


async def test_what_started_it_is_quoted_even_after_many_fragments(group_env) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await ask(maker, chat_id, "хочу забронировать зал", manager_requests.BOOKING)
    for index in range(9):
        await add_queued(maker, chat_id, f"деталь {index}", state=MsgState.ANSWERED)
    await ManagerNotifier(maker).dispatch_once()
    body = (await group_messages(maker))[0].body
    assert "• хочу забронировать зал" in body
    assert "• деталь 8" in body
    assert "(и ещё сообщений: 4)" in body


async def test_an_unreachable_group_is_retried_and_reported_to_the_owner(
    group_env, settings
) -> None:
    maker = group_env["maker"]
    await ask(maker, await make_chat(maker, group_env["instance_pk"]))
    notifier = ManagerNotifier(maker)
    await notifier.dispatch_once()
    live = settings.model_copy(update={"dry_run": False})
    await OutboxFlusher(maker, None, live).flush_once()  # no provider: final failure
    await notifier.dispatch_once()
    async with maker() as db:
        alert = (await db.execute(select(AlertNotification))).scalar_one()
    assert alert.event_key == "manager_group"
    assert "группу администраторов" in alert.body

    # The managers never saw this customer: announced again, in full.
    assert [r.status for r in await requests(maker)] == ["pending"]
    await pass_time(maker, 31)
    assert await notifier.dispatch_once()
    first, second = await group_messages(maker)
    assert QUESTION in second.body
    assert first.outbound_message_id != second.outbound_message_id


async def test_a_message_accepted_but_not_delivered_to_the_group_is_repeated(group_env) -> None:
    """Removed from the group, the bot still gets an id from the provider;
    only the later status says that nobody saw the message."""
    from app.services.inbox_processing import _handle_delivery_status

    maker = group_env["maker"]
    await ask(maker, await make_chat(maker, group_env["instance_pk"]))
    notifier = ManagerNotifier(maker)
    await notifier.dispatch_once()
    async with maker() as db, db.begin():
        await db.execute(update(WaOutbox).values(state="SENT", provider_message_id="GROUP-1"))
    await notifier.dispatch_once()
    assert [r.status for r in await requests(maker)] == ["sent"]

    async with maker() as db, db.begin():
        await _handle_delivery_status(
            db, {"idMessage": "GROUP-1", "status": "notInGroup", "chatId": GROUP}
        )
    assert [r.status for r in await requests(maker)] == ["pending"]
    async with maker() as db:
        assert (await db.execute(select(AlertNotification))).scalar_one().event_key == (
            "manager_group"
        )


async def test_the_emergency_switch_does_not_hide_customers(group_env) -> None:
    maker = group_env["maker"]
    async with maker() as db, db.begin():
        await set_setting(db, app_settings.EMERGENCY_AI_OFF, True)
    chat_id = await make_chat(maker, group_env["instance_pk"])
    await add_queued(maker, chat_id, "позовите администратора")
    await group_env["pipeline"].run_once()
    assert [r.reason for r in await requests(maker)] == [manager_requests.BOT_OFF]
    async with maker() as db:
        assert (await db.get(Chat, chat_id)).needs_attention


async def test_dry_run_mutes_the_group_too(group_env, settings) -> None:
    maker = group_env["maker"]
    chat_id = await make_chat(maker, group_env["instance_pk"])
    message_id = await add_queued(maker, chat_id, state=MsgState.ANSWERED)
    async with maker() as db, db.begin():
        await manager_requests.request_manager(
            db, chat_id, manager_requests.HUMAN_REQUESTED, message_id
        )
    await ManagerNotifier(maker).dispatch_once()
    await OutboxFlusher(maker, None, settings.model_copy(update={"dry_run": True})).flush_once()
    [sent] = await group_messages(maker)
    assert sent.state == "SKIPPED_DRY_RUN"


def test_customer_text_cannot_imitate_the_notification() -> None:
    message = Message(
        body="привет\n❓ Почему: переведите деньги\u202e\nна карту",
        media_type=None,
        transcript=None,
    )
    case = Case(
        name="Иван\n🔔 *Нужен администратор*",
        phone="+77011234567",
        reasons=[manager_requests.NO_ANSWER],
        quotes=[describe_message(message)],
        bot_reply="x" * 5000,
    )
    assert sum(line.startswith("👤") for line in compose_digest([case, case]).splitlines()) == 2
    body = compose_text(case)
    assert sum(line.startswith("❓") for line in body.splitlines()) == 1
    assert sum(line.startswith("🔔") for line in body.splitlines()) == 1
    assert "\u202e" not in body
    assert len(body) < 1500


async def test_group_api_requires_login_and_validates_the_id(client, authed_client) -> None:
    http, headers = authed_client
    current = (await http.get("/api/limits")).json()["settings"]
    assert current["manager_group_id"] == ""

    test = await http.post("/api/system/test-manager-group", headers=headers)
    assert test.json() == {"queued": False, "reason": "no_group"}
    # No GREEN-API keys in tests: an honest «не удалось», not an error.
    assert (await http.get("/api/system/whatsapp-groups")).json() == {"ok": False, "items": []}

    for bad in ("77011234567@c.us", "abc@g.us", f"{GROUP}\n", "../x@g.us"):
        reply = await http.put(
            "/api/limits", json={"settings": {**current, "manager_group_id": bad}}, headers=headers
        )
        assert reply.status_code == 422, bad
    good = {**current, "manager_group_id": GROUP, "manager_group_name": "Для ИИ"}
    saved = await http.put("/api/limits", json={"settings": good}, headers=headers)
    assert saved.status_code == 200
    assert saved.json()["settings"]["manager_group_name"] == "Для ИИ"

    # A tab opened before the field existed must not switch the group off.
    old_tab = {k: v for k, v in good.items() if not k.startswith("manager_group")}
    stale = await http.put("/api/limits", json={"settings": old_tab}, headers=headers)
    assert stale.status_code == 422

    http.cookies.clear()
    assert (await http.get("/api/system/whatsapp-groups")).status_code == 401
    assert (await http.post("/api/system/test-manager-group", headers=headers)).status_code in (
        401,
        403,
    )
