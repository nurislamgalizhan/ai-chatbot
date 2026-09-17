"""Migration 0012 against data shaped like the owner's database.

This migration runs once, on his production data, and a failure halfway
through leaves the knowledge base in a state nobody designed. The only
honest way to test that without owning his database is to stop at 0011,
seed rows the way his hold them, and step forward.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.eval.scratch import create_scratch_database, drop_scratch_database, migrate


@pytest.fixture
async def at_0011(database_url: str):
    """A database stopped one revision before the rework."""
    scratch = await create_scratch_database(database_url, prefix="wabot_mig")
    await migrate(scratch.url, revision="0011")
    engine = create_async_engine(scratch.url)
    try:
        yield engine, scratch
    finally:
        await engine.dispose()
        await drop_scratch_database(scratch)


async def test_faq_entries_become_qa_sections(at_0011) -> None:
    engine, scratch = at_0011
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO kb_documents
                (title, category, language, source_type, status, version,
                 is_searchable, body, index_state)
            VALUES ('Абонементы', 'gym', 'ru', 'manual_text', 'active', 1,
                    true, 'Абонемент 15 000 тенге.', 'indexed')
            """)
        )
        await conn.execute(
            text("""
            INSERT INTO kb_faq
                (normalized_key, category, answer_ru, answer_ru_status,
                 answer_kk, answer_kk_status, answer_en, answer_en_status, is_active)
            VALUES
                ('address', NULL, 'Адрес: Коперника 130.', 'approved',
                 'Мекенжай: Коперника 130.', 'approved', NULL, 'absent', true),
                ('hours', NULL, 'Работаем 07:00-23:00.', 'approved',
                 'Черновик', 'machine', NULL, 'absent', false)
            """)
        )
        faq_ids = list((await conn.execute(text("SELECT id FROM kb_faq ORDER BY id"))).scalars())
        await conn.execute(
            text(
                "INSERT INTO kb_faq_patterns (faq_id, language, pattern, normalized_pattern,"
                " token_key) VALUES (:i, 'ru', 'какой у вас адрес', 'какой у вас адрес',"
                " ARRAY['адрес','вас','какой'])"
            ),
            {"i": faq_ids[0]},
        )

    await migrate(scratch.url, revision="head")

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT title, section, status, body, source_type FROM kb_documents ORDER BY id"
                )
            )
        ).all()
    by_title = {r[0]: r for r in rows}

    # The entry the owner already had moves into «Вопрос — ответ»: it is
    # the kind of block that lives there in his previous system, and
    # leaving it under the vector search would leave his content on the
    # mechanism measured not to find it.
    assert by_title["Абонементы"][1] == "qa"

    # The FAQ row is named by the owner's own phrasing, not by the
    # machine slug, and carries the marker the downgrade looks for.
    address = by_title["какой у вас адрес"]
    assert address[1] == "qa"
    assert address[2] == "active"
    assert address[4] == "faq"
    # An APPROVED translation travels with it — the model composes from
    # it now instead of quoting it.
    assert "Мекенжай: Коперника 130." in address[3]

    # A `machine` draft does NOT: it was never allowed to reach a
    # customer, and inside the body it would silently become fact.
    hours = by_title["hours"]  # no ru pattern -> falls back to the key
    assert hours[2] == "draft"  # switched off stays switched off
    assert "Черновик" not in hours[3]

    # Nothing was destroyed: rollback has to stay possible.
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM kb_faq"))).scalar_one() == 2
        assert (await conn.execute(text("SELECT count(*) FROM kb_faq_patterns"))).scalar_one() == 1


async def test_a_title_clash_does_not_abort_the_migration(at_0011) -> None:
    """`uq_kb_documents_title_category` is UNIQUE on (title, category).
    A FAQ phrased exactly like an existing document would otherwise
    abort the upgrade halfway through the owner's database."""
    engine, scratch = at_0011
    async with engine.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO kb_documents
                (title, category, language, source_type, status, version,
                 is_searchable, body, index_state)
            VALUES ('какой у вас адрес', NULL, 'ru', 'manual_text', 'active', 1,
                    true, 'Документ с тем же названием.', 'indexed')
            """)
        )
        await conn.execute(
            text("""
            INSERT INTO kb_faq (normalized_key, answer_ru, answer_ru_status, is_active)
            VALUES ('address', 'Адрес: Коперника 130.', 'approved', true)
            """)
        )
        faq_id = (await conn.execute(text("SELECT id FROM kb_faq"))).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO kb_faq_patterns (faq_id, language, pattern, normalized_pattern,"
                " token_key) VALUES (:i, 'ru', 'какой у вас адрес', 'какой у вас адрес',"
                " ARRAY['адрес','вас','какой'])"
            ),
            {"i": faq_id},
        )

    await migrate(scratch.url, revision="head")  # must not raise

    async with engine.connect() as conn:
        titles = list(
            (await conn.execute(text("SELECT title FROM kb_documents ORDER BY id"))).scalars()
        )
    assert titles[0] == "какой у вас адрес"
    # Disambiguated deterministically, by the key rather than by an id.
    assert titles[1] == "какой у вас адрес [address]"
