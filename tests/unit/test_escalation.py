"""A manager must see the chat when the customer asks for a person or
wants to book — recognised from words, since the model has no tools."""

from __future__ import annotations

import pytest

from app.services.escalation import BOOKING, HUMAN_REQUESTED, escalation_reason, promises_manager


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Позовите администратора, пожалуйста", HUMAN_REQUESTED),
        ("нужен менеджер", HUMAN_REQUESTED),
        ("Соедините с оператором", HUMAN_REQUESTED),
        ("Хочу поговорить с живым человеком", HUMAN_REQUESTED),
        ("Менеджер керек", HUMAN_REQUESTED),
        ("Әкімшіні шақырыңыз", HUMAN_REQUESTED),
        ("I want to talk to a human", HUMAN_REQUESTED),
        ("Хочу забронировать игровой зал на субботу", BOOKING),
        ("Можно бронь на 18:00?", BOOKING),
        ("Запишите меня на бокс", BOOKING),
        ("Оставлю заявку на аренду поля", BOOKING),
        ("Брондау жасағым келеді", BOOKING),
        ("I want to book the football field", BOOKING),
        ("Please sign me up for volleyball", BOOKING),
    ],
)
def test_requests_for_a_person_or_a_booking_are_recognised(text: str, reason: str) -> None:
    assert escalation_reason(text) == reason


@pytest.mark.parametrize(
    "text",
    [
        "Сколько стоит абонемент в зал?",
        "Зал на 20 человек подойдёт для тренировки?",
        "Подготовка сотрудников охраны — есть ли курс?",
        "Есть ли у вас парковка?",
        "I lost my notebook at the gym",
        "",
        "👍",
        # Whole words, not prefixes: everyday words of a guard-training
        # centre with a sports hall must not summon a manager.
        "Есть ли у вас бронежилеты для тренировок?",
        "Где административное здание?",
        "Взял бронзовую медаль на соревнованиях",
        "Резервуар для воды в зале есть?",
        "Можно записывать лекции на телефон?",
        "Оператор связи не ловит в зале",
    ],
)
def test_ordinary_questions_are_not_escalated(text: str) -> None:
    assert escalation_reason(text) is None


@pytest.mark.parametrize(
    "reply",
    [
        # The bot's own wording, taken from the live installation.
        "Я передал(а) ваш вопрос менеджеру.",
        "Файл получен и передан менеджеру на рассмотрение.",
        "Заявка передана менеджеру:\n• зал, суббота",
        "Менеджер свяжется с вами в ближайшее время.",
        "Уточню у администратора.",
        "Менеджер уточнит наличие поля и свяжется с вами.",
        "Свободное время нужно уточнить у менеджера.",
        "Бронирование оформляется по предоплате, наличие проверит менеджер.",
        "Абонемент стоит 9 000 тенге. Итоговую стоимость уточню у администратора.",
        "Өтінішіңізді менеджерге жеткіздім — жақын арада сізбен хабарласады.",
        "Сұрағыңызды менеджерге жолдадым, сізбен байланысады.",
        "I've passed your message to a manager — they will contact you shortly.",
        # A condition or a purpose AFTER the promise does not undo it.
        "Передал(а) ваш вопрос менеджеру, чтобы он уточнил наличие.",
        "Менеджер свяжется с вами, чтобы подтвердить бронь.",
        "Чтобы подтвердить бронь, менеджер свяжется с вами.",
        "Менеджер ответит, если останутся вопросы.",
        "Передаём ваш вопрос менеджеру.",
        "Ваш вопрос направлен менеджеру.",
        "Отправил вашу заявку администратору.",
        "Свяжусь с менеджером и вернусь к вам.",
        "Передам ваш вопрос администрации.",
        "Сұрағыңызды менеджерге жібердім.",
    ],
)
def test_a_promise_to_involve_a_manager_is_recognised(reply: str) -> None:
    assert promises_manager(reply)


@pytest.mark.parametrize(
    "reply",
    [
        # Offers, conditions and plain information: nobody is waiting yet.
        "Передать заявку менеджеру?",
        "Передать эти данные менеджеру после уточнения?",
        "Для передачи заявки менеджеру уточните, пожалуйста:\n• дату\n• время",
        "Чтобы передать заявку менеджеру, уточните, пожалуйста: дату и время.",
        "После этого передам заявку менеджеру.",
        "Если вопрос срочный, вы можете позвонить администратору.",
        "Осы ақпаратты менеджерге жіберейін бе?",
        "Мы работаем с 8:00 до 22:00.",
        "Наш менеджер работает с 9:00.",
        "При входе сообщите администратору ваше имя.",
        "Вы можете уточнить у администратора по телефону.",
        "Можно уточнить у менеджера.",
        "Перезвоните администратору после 9:00.",
        "Чтобы подтвердить бронь у администратора, напишите дату.",
        "Менеджермен хабарласыңыз.",
        "Сұрағыңызды менеджерге жіберіңіз.",
        "",
    ],
)
def test_an_offer_or_information_is_not_a_promise(reply: str) -> None:
    assert not promises_manager(reply)
