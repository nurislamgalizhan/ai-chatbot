"""Numbers a customer acts on must come from the owner's own data.

The one class of model error that costs real money here is an invented
figure: the customer is told 9 000 ₸ in WhatsApp and hears 15 000 ₸ at
the desk. Savvi solve this with a second model call ("Числа только из
источников"); at their tariff that doubles the price of every answer.
The same guarantee is reachable deterministically and for free — pull
the factual numbers out of the answer, normalise them, and check each
one appears in what we actually handed the model.

Deliberately narrow. Checked:

* any number carrying money or a percent — «2500 ₸», «50%» — whatever
  its size, because that is a claim the customer acts on,
* bare integers of 1000 and up (prices written without a unit, years),
* times of day written with a colon,
* phone numbers, compared by their last ten digits.

NOT checked: bare integers below 1000, and digits glued to letters
(Wi-Fi 5, COVID-19). That is exactly where the legitimate numbers live
— «во-первых», «2 зала», «на 3 месяца», «12 посещений» — and a barrier
that tripped on them would buy a second model call, then send a
correctly answered dialogue to a human. The cheapest thing this
organization sells costs four digits, so nothing checkable is lost.

The barrier judges FORM, never meaning: it cannot tell whether the
model attached the right price to the right service. It closes the
"number out of thin air" hole, and the answer still passes the security
block and `guardrails.check_output` on top of it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Formatting only: «9 000» and «9000» are one price. A comma counts as
#: a thousands separator ONLY in front of exactly three digits, which is
#: how a model writes «9,000» and never how it writes «1,5 часа».
_THOUSANDS_SEPARATOR = re.compile(r"(?<=\d)[\s    ,'](?=\d{3}(?!\d))")

#: A bare integer below this is not a fact the customer acts on. See
#: the module docstring: this single rule removes the whole
#: false-positive class. A number with money or a percent attached is
#: checked whatever its size.
MIN_BARE_FIGURE = 1000

#: Money and percent, in the three languages the bot speaks. Looked for
#: immediately after the number, so «2500 тенге» is a claim and «2500»
#: inside an address is not.
_UNIT_RE = re.compile(
    r"\s{0,2}(?:₸|%|тг\b|тенге|теңге|тнг\b|KZT|руб\b|₽|\$|USD|долл)",
    re.IGNORECASE,
)

#: Kazakh and Russian numbers are ten digits after the country code, so
#: comparing by the tail makes «+7 747 355 5903», «8 747 355 59 03» and
#: «87473555903» the same phone.
PHONE_TAIL_DIGITS = 10

#: Anchored on a country code or a full contiguous run on purpose. A
#: loose «digits and spaces» pattern swallows a price list — «9 000
#: 15 000 20 000» looks exactly like a phone number to it.
_PHONE_RE = re.compile(
    r"(?:\+7|\+|\b8)[\s \-(]*\d{3}[\s \-)]*\d{3}[\s \-]*\d{2}[\s \-]*\d{2}\b"
    r"|\b\d{10,11}\b"
)
_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b")
#: Not glued to letters on either side: «Wi-Fi 5» and «COVID-19» are
#: names, not claims, and the model writes them from its own knowledge.
_FIGURE_RE = re.compile(r"(?<![\w])\d+(?:[.,]\d+)?(?![\w])")
_NON_DIGITS = re.compile(r"\D")


@dataclass(frozen=True)
class Claim:
    """One checkable number, in a form that ignores formatting."""

    kind: str  # "phone" | "time" | "figure"
    value: str
    #: How it was written, for the log and the corrective hint.
    raw: str


def same_numbers(text: str) -> str:
    """Compare figures by value, not by formatting.

    Shared with the acceptance judge (`app.eval.runner`): a criterion
    and a production barrier disagreeing about what «9 000» means would
    be the worst possible kind of bug to chase.
    """
    return _THOUSANDS_SEPARATOR.sub("", text)


def _phone_value(raw: str) -> str | None:
    digits = _NON_DIGITS.sub("", raw)
    if len(digits) < PHONE_TAIL_DIGITS:
        return None
    return digits[-PHONE_TAIL_DIGITS:]


def _time_value(hour: str, minute: str) -> str | None:
    if int(hour) > 23 or int(minute) > 59:  # noqa: PLR2004 - a clock, not a magic number
        return None
    return f"{int(hour)}:{minute}"


def extract_claims(text: str) -> list[Claim]:
    """Every number in `text` worth checking, most specific kind first.

    Phones are taken out before anything else, and before thousands
    separators are stripped: their digit groups would otherwise be read
    as three separate prices, and the number quoted back to the model in
    the corrective hint would be mangled into «+7700111 2233».
    """
    if not text:
        return []
    claims: list[Claim] = []

    for match in _PHONE_RE.finditer(text):
        value = _phone_value(match.group(0))
        if value is not None:
            claims.append(Claim(kind="phone", value=value, raw=match.group(0).strip()))
    rest = same_numbers(_PHONE_RE.sub(" ", text))

    for match in _TIME_RE.finditer(rest):
        value = _time_value(match.group(1), match.group(2))
        if value is not None:
            claims.append(Claim(kind="time", value=value, raw=match.group(0)))
    rest = _TIME_RE.sub(" ", rest)

    for match in _FIGURE_RE.finditer(rest):
        raw = match.group(0)
        priced = _UNIT_RE.match(rest, match.end()) is not None
        if not priced and not _is_large(raw):
            continue
        claims.append(Claim(kind="figure", value=raw.replace(",", "."), raw=raw))
    return claims


def _is_large(raw: str) -> bool:
    try:
        return abs(float(raw.replace(",", "."))) >= MIN_BARE_FIGURE
    except ValueError:  # pragma: no cover - the regex only yields numbers
        return False


def _supported_values(sources: list[str]) -> dict[str, set[str]]:
    supported: dict[str, set[str]] = {"phone": set(), "time": set(), "figure": set()}
    for source in sources:
        for claim in extract_claims(source):
            supported[claim.kind].add(claim.value)
    return supported


def unsupported_numbers(answer: str, sources: list[str]) -> list[Claim]:
    """Numbers the answer states that the sources do not contain.

    Matching is exact per kind, never by substring. An earlier version
    let a figure through when it appeared inside a longer supported one
    — and «500 тенге» then passed unnoticed because the price list
    happened to contain «2500». Digit groups of a phone cannot leak in
    the other direction either: a phone is consumed as a phone before
    figures are looked for at all.
    """
    supported = _supported_values(sources)
    missing: list[Claim] = []
    seen: set[tuple[str, str]] = set()
    for claim in extract_claims(answer):
        if claim.value in supported[claim.kind]:
            continue
        key = (claim.kind, claim.value)
        if key not in seen:
            seen.add(key)
            missing.append(claim)
    return missing


def correction_hint(missing: list[Claim], language: str) -> str:
    """What the model is told on the one retry it gets.

    Three things this text has to do, each learned the hard way:

    * name the offending numbers. Told only «не выдумывай цифры», a
      model rewrites the whole answer and loses the correct figures
      along with the invented one;
    * ban arithmetic outright. A total the model computed is
      unverifiable by definition, and the customer needs the unit price
      anyway. The owner's own data already carries the totals;
    * repeat the customer's language. A Russian instruction dropped
      into a Kazakh dialogue drags the answer back into Russian — the
      exact drift the explicit «Язык клиента» line was added to stop
      (phase 10).

    Appended to the END of the message list, never spliced into the
    prefix: the retry then reuses whatever the provider already cached.
    """
    listed = ", ".join(f"«{claim.raw}»" for claim in missing[:6])
    return (
        "Предыдущий ответ отклонён: в нём есть числа, которых нет в предоставленных "
        f"справочных данных — {listed}. Напиши ответ заново так, чтобы каждое число "
        "(цена, время, телефон, процент) дословно встречалось в справочных данных "
        "выше. Не складывай, не умножай, не округляй и не пересчитывай цены и сроки: "
        "называй их так, как они записаны. Если нужного числа в данных нет — не "
        "подставляй похожее, а скажи, что уточнишь у администратора. "
        f"Язык ответа: {language}. Верни только текст сообщения клиенту."
    )
