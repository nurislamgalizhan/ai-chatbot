"""When a human must see the chat even though the bot answered.

The model has no tools (SPEC invariant 6), so it cannot raise a flag
itself; and an FAQ answer never reaches the model at all. Two things a
customer says therefore have to be recognised by the pipeline from plain
word lists:

* they ask for a person («позовите администратора», «менеджер керек»,
  "I want to talk to a human");
* they want to book or sign up («забронировать зал на субботу»,
  «брондау», "book the field") — the owner's rule is that every booking
  goes to a manager (prepayment), the bot only explains.

The answer still goes out (the FAQ text or the model's reply); the
dialog additionally gets `needs_attention`, which is how the manager
finds it.

Matching is by WHOLE normalized words, never by prefix: the first
version used prefixes and fired on «бронежилет», «бронзовая медаль»,
«резервуар» and «административное здание» — everyday words for a
guard-training centre with a sports hall.
"""

from __future__ import annotations

import re

from app.services.kb_text import normalize_query

HUMAN_REQUESTED = "human_requested"
BOOKING = "booking"

_HUMAN_WORDS = frozenset(
    {
        # ru — a person, in the cases a customer actually uses
        "администратор",
        "администратора",
        "администратору",
        "администратором",
        "администраторы",
        "менеджер",
        "менеджера",
        "менеджеру",
        "менеджером",
        "менеджеры",
        # nominative «оператор» is left out: «оператор связи не ловит»
        "оператора",
        "оператору",
        "оператором",
        # kk
        "әкімші",
        "әкімшіні",
        "әкімшіге",
        "әкімшімен",
        "менеджерге",
        "менеджермен",
        "операторға",
        # en
        "manager",
        "administrator",
    }
)
#: Whole phrases matched inside the normalized text («человек» alone
#: would fire on «зал на 20 человек»).
_HUMAN_PHRASES = (
    "живой человек",
    "живым человеком",
    "с человеком",
    "адаммен сөйлес",
    "talk to a human",
    "talk to a person",
    "real person",
    "speak to someone",
)

_BOOKING_WORDS = frozenset(
    {
        # ru — бронь / бронирование / записаться / заявка
        "бронь",
        "брони",
        "бронью",
        "бронирование",
        "бронирования",
        "бронировать",
        "забронировать",
        "забронируйте",
        "забронирую",
        "забронируем",
        "перебронировать",
        "зарезервировать",
        "зарезервируйте",
        "заявка",
        "заявку",
        "заявки",
        "записаться",
        "запишите",
        "запиши",
        "записать",
        "запишусь",
        # kk
        "брондау",
        "брондаңыз",
        "брондап",
        "тапсырыс",
        "жазылу",
        "жазылғым",
        "жазылайын",
        "жазыңыз",
        "тіркелу",
        "тіркеңіз",
        # en
        "book",
        "booking",
        "reserve",
        "reservation",
        "appointment",
        "enroll",
        "enrol",
        "register",
    }
)
_BOOKING_PHRASES = ("sign up", "sign me up")


def escalation_reason(text: str) -> str | None:
    """Why a manager should look at this message, or None."""
    normalized = normalize_query(text)
    if not normalized:
        return None
    words = set(normalized.split())
    if words & _HUMAN_WORDS or any(phrase in normalized for phrase in _HUMAN_PHRASES):
        return HUMAN_REQUESTED
    if words & _BOOKING_WORDS or any(phrase in normalized for phrase in _BOOKING_PHRASES):
        return BOOKING
    return None


# --------------------- what the BOT promised ------------------------------
#
# The model has no tools, but it does write «передал ваш вопрос
# менеджеру» — on the live installation in most of the answers that
# mention a manager. Nobody was told: the customer waited for a person
# who had never heard of them. The promise is recognised in the text that
# is actually sent, so it is kept whoever wrote it.

_MANAGER_STEM_RE = re.compile(
    r"\b(?:менеджер|администратор|администраци|әкімші|manager|administrator)", re.I
)
_PROMISE_RE = re.compile(
    # ru: «передал(а)/передан/передаём», «отправлю», «свяжется», «уточню»…
    r"\b(?:переда(?:л|н|м\b|ю|ст\b|дим|ём|ем\b)|(?:отправ|направ)(?:ил|лен|лю|ляю|ляем|им\b)"
    r"|свяж(?:[еу]тся|усь|емся)\b|уточн(?:ю|им|ит|ят|ить|яю|яем)\b|сообщ(?:ит|ат|у|им)\b"
    r"|подтверд(?:ит|ят|им)\b|провер(?:ит|ят|ю|им)\b|ответ(?:ит|ят)\b"
    r"|перезвон(?:ит|ят|им|ю)\b|напиш(?:ет|ут)\b|да(?:ст|дут)\b|рассмотр(?:ит|ят)\b"
    # kk: «жеткіздім», «жолдадым», «хабарласады», «нақтылайды»… but not
    # the polite imperative «хабарласыңыз» — that is advice.
    r"|(?:жеткіз|жолда|жібер|хабарлас|хабарлай|нақтыла|растай|тексер)(?!\w*[ыі]?ңі?ы?з\b)"
    # en
    r"|passed|forwarded|will (?:contact|confirm|check|get back|reply))",
    re.I,
)
#: A condition or an offer when it comes BEFORE the verb: «если срочно…»,
#: «после этого передам». After it, the promise is already made:
#: «передал менеджеру, чтобы он уточнил».
_CONDITION_RE = re.compile(
    r"\b(?:для передачи|после этого|после уточнения|после получения|если|егер|if|once)\b", re.I
)
#: The purpose clause itself promises nothing: «чтобы передать заявку,
#: уточните дату». What follows it may: «чтобы подтвердить бронь,
#: менеджер свяжется с вами».
_PURPOSE_RE = re.compile(r"\bчтобы\b[^,:]*", re.I)
#: The customer is told to do it themselves.
_ADVICE_RE = re.compile(
    r"\b(?:можете|можно|лучше|рекомендую|советую)\s+(?:\w+\s+)?уточнить\b", re.I
)
_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]*")


def promises_manager(reply: str) -> bool:
    """Did the bot tell the customer that a manager will deal with it?"""
    for match in _SENTENCE_RE.finditer(reply):
        sentence = match.group()
        if "?" in sentence or not _MANAGER_STEM_RE.search(sentence):
            continue
        clause = _ADVICE_RE.sub(" ", _PURPOSE_RE.sub(" ", sentence))
        if not _MANAGER_STEM_RE.search(clause):
            continue
        promise = _PROMISE_RE.search(clause)
        if promise and not _CONDITION_RE.search(clause[: promise.start()]):
            return True
    return False
