"""The barrier that refuses numbers the model invented.

The failure it exists for is concrete: the customer is quoted a price
in WhatsApp and hears a different one at the desk. The barrier must
catch that — and must NOT trip on the ordinary numbers an answer is
full of, because every false positive sends a working dialogue to a
human.
"""

from __future__ import annotations

from app.ai.numbers import (
    MIN_BARE_FIGURE,
    correction_hint,
    extract_claims,
    same_numbers,
    unsupported_numbers,
)

# Shaped after the owner's real entry (docs/ui-reference/img/kb-record-editor.png).
SOURCE = """Спортивный комплекс
Адрес: г. Алматы, Медеуский район, ул Коперника 130
Рабочее время: Пн-Вс: 07:00-23:00 без выходных
WhatsApp: +7 747 355 5903
Абонемент на месяц 15 000 тенге, разовое посещение 2500 тенге.
Аренда зала 26 000 тенге/час."""


def _missing(answer: str, sources: list[str] | None = None) -> list[str]:
    return [claim.value for claim in unsupported_numbers(answer, sources or [SOURCE])]


# --------------------------- what must pass ----------------------------


def test_prices_from_the_source_pass_in_any_formatting() -> None:
    assert _missing("Абонемент 15000 тенге, разовое — 2 500 тг.") == []
    assert _missing("Аренда зала стоит 26 000 ₸ в час.") == []
    # A thousands separator is formatting, not a different number.
    assert same_numbers("15 000") == same_numbers("15000") == "15000"


def test_the_same_phone_written_four_ways_passes() -> None:
    for phone in (
        "+7 747 355 5903",
        "8 (747) 355-59-03",
        "87473555903",
        "+7-747-355-59-03",
    ):
        assert _missing(f"Звоните {phone}") == [], phone


def test_opening_hours_pass_with_or_without_a_leading_zero() -> None:
    assert _missing("Мы работаем с 7:00 до 23:00.") == []
    assert _missing("Открыты 07:00-23:00 ежедневно.") == []


def test_bare_numbers_below_a_thousand_are_never_checked() -> None:
    """Where the false positives live: counts, ordinals, durations. Each
    one would buy a second model call and then hand a correctly
    answered dialogue to a human."""
    assert _missing("Во-первых, у нас 2 зала и 5 секций. Скидка на 3 месяца.") == []
    assert _missing("Абонемент даёт 12 посещений, группа до 20 человек.") == []
    assert MIN_BARE_FIGURE == 1000


def test_a_number_with_money_attached_is_checked_at_any_size() -> None:
    """«500 тенге» is a claim the customer acts on even though a bare
    500 would be ignored."""
    assert _missing("Разовое посещение 500 тенге.") == ["500"]
    assert _missing("Скидка 40%.") == ["40"]
    # …and the real prices still pass, unit or no unit.
    assert _missing("Разовое посещение 2500 тенге, абонемент 15 000 ₸.") == []


def test_digits_glued_to_letters_are_names_not_claims() -> None:
    assert _missing("Есть Wi-Fi 5 и защита COVID-19.") == []


def test_the_instruction_counts_as_a_source_too() -> None:
    answer = "Оплата до 25 числа, расчётный счёт 400 500 600."
    assert _missing(answer) != []
    assert _missing(answer, [SOURCE, "Оплата до 25 числа. Счёт 400500600."]) == []


# --------------------------- what must fail ----------------------------


def test_an_invented_price_is_caught() -> None:
    assert _missing("Абонемент стоит 18000 тенге.") == ["18000"]


def test_an_invented_opening_hour_is_caught() -> None:
    assert _missing("Мы открыты с 9:00 до 23:00.") == ["9:00"]


def test_an_invented_phone_is_caught() -> None:
    assert _missing("Наш номер +7 700 111 2233") == ["7001112233"]


def test_arithmetic_is_caught_because_a_computed_total_cannot_be_verified() -> None:
    assert _missing("Три месяца по 15000 — это 45000 тенге.") == ["45000"]


def test_every_offending_number_is_reported_once() -> None:
    missing = _missing("Абонемент 18000, аренда 31000, снова 18000.")
    assert missing == ["18000", "31000"]


# --------------------------- the retry hint -----------------------------


def test_the_hint_names_the_numbers_and_forbids_arithmetic() -> None:
    hint = correction_hint(unsupported_numbers("Итого 45000 тенге.", [SOURCE]), "ru")
    # Naming them matters: told only "не выдумывай", a model rewrites
    # the whole answer and loses the correct figures with the wrong one.
    assert "45000" in hint
    assert "не складывай" in hint.lower()
    assert "администратора" in hint


def test_the_hint_repeats_the_language_so_the_retry_does_not_drift() -> None:
    """A Russian correction dropped into a Kazakh dialogue drags the
    answer back into Russian — the drift the explicit «Язык клиента»
    line was added to stop in phase 10. The retry must not undo it."""
    hint = correction_hint(unsupported_numbers("Абонемент 18000 ₸.", [SOURCE]), "kk")
    assert "Язык ответа: kk" in hint


# --------------------------- extraction ---------------------------------


def test_a_phone_is_read_as_one_number_not_three_prices() -> None:
    kinds = [(c.kind, c.value) for c in extract_claims("Тел. +7 747 355 5903")]
    assert kinds == [("phone", "7473555903")]


def test_a_price_list_is_not_mistaken_for_a_phone_number() -> None:
    claims = extract_claims("Цены: 9 000, 15 000, 20 000 тенге")
    assert [c.kind for c in claims] == ["figure", "figure", "figure"]
    assert [c.value for c in claims] == ["9000", "15000", "20000"]


def test_a_decimal_comma_is_not_a_thousands_separator() -> None:
    # «1,5 часа» must stay 1.5 and must not become the figure 15.
    assert same_numbers("1,5 часа") == "1,5 часа"
    assert extract_claims("Занятие длится 1,5 часа") == []


# ------------------- reports must know every call type ------------------


def test_every_call_type_and_answer_source_has_an_owner_facing_name() -> None:
    """A new enum value with no label is invisible, not obviously broken.

    `CallType.ROUTING` shipped without one: «Расходы» summed it into
    the total and then drew a chart without it, so the bars stopped
    adding up to the number above them — with no error anywhere.
    """
    from app.models.enums import CallType
    from app.services.analytics import call_type_labels

    labels = call_type_labels()
    missing = {c.value for c in CallType} - labels.keys()
    assert not missing, f"типы вызовов без подписи для владельца: {sorted(missing)}"
