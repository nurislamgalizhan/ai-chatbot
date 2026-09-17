"""The «Вопрос — ответ» / «Документы» split, tested in both directions.

Two failure modes here are silent, and both were predicted before the
code was written:

* a «Вопрос — ответ» entry missing from the CATALOGUE — the model then
  never has anything to choose, routing always reports "unavailable",
  every question quietly falls back to the vector search the rework
  exists to replace, and every process stays healthy and every other
  test stays green;
* a «Вопрос — ответ» entry leaking INTO the vector search — its text
  reaches the customer twice, and switching it on buys embeddings for
  content that must never be embedded.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.ai.tokens import count_tokens
from app.models import KbDocument
from app.models.enums import DocStatus, KbLanguage, SourceType
from app.services.kb_indexing import is_indexable, mark_for_indexing
from app.services.kb_routing import (
    CONTENT_TOKEN_BUDGET,
    MAX_CATALOGUE_ENTRIES,
    load_catalogue,
    load_sections,
    render_catalogue,
)
from app.services.kb_search import search_chunks
from tests.integration.test_kb_rag import ScriptedEmbeddings, unit_vector

QA_BODY = "Гостиница: сутки 12 000 тенге, заезд с 14:00."
DOC_BODY = "Регламент соревнований. Заявки подаются за 10 дней."


@pytest.fixture
async def kb(db_engine, settings):
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as db, db.begin():
        db.add(
            KbDocument(
                title="Гостиница",
                search_name="Hotel",
                section=KbDocument.SECTION_QA,
                language=KbLanguage.RU,
                source_type=SourceType.MANUAL_TEXT,
                status=DocStatus.ACTIVE,
                body=QA_BODY,
                # Never learned, by definition — and that is exactly
                # what used to drop it out of the catalogue.
                index_state="not_indexed",
            )
        )
        document = KbDocument(
            title="Регламент соревнований",
            section=KbDocument.SECTION_DOCUMENT,
            language=KbLanguage.RU,
            source_type=SourceType.MANUAL_TEXT,
            status=DocStatus.ACTIVE,
            body=DOC_BODY,
            index_state="pending",
        )
        db.add(document)
        await db.flush()
        from app.services.kb_indexing import index_document

        await index_document(
            db,
            document,
            ScriptedEmbeddings({DOC_BODY: unit_vector(0.0), "заявки": unit_vector(0.0)}),
            settings,
        )
    return {"maker": maker, "settings": settings}


async def test_an_unlearned_qa_entry_is_still_in_the_catalogue(kb) -> None:
    async with kb["maker"]() as db:
        entries = await load_catalogue(db, datetime.now(UTC))
    titles = {e.title for e in entries}
    assert "Гостиница" in titles, "requiring index_state='indexed' empties the catalogue"
    assert "Регламент соревнований" in titles


async def test_the_english_name_rides_in_the_catalogue(kb) -> None:
    """«Hotel» is the second handle a Kazakh «қонақүй» can match on."""
    async with kb["maker"]() as db:
        entries = await load_catalogue(db, datetime.now(UTC))
    rendered = render_catalogue(entries)
    assert "Гостиница / Hotel" in rendered
    # The bodies stay out: the catalogue is names only (invariant 1).
    assert "12 000" not in rendered


async def test_a_qa_entry_is_handed_over_whole(kb) -> None:
    async with kb["maker"]() as db:
        entries = await load_catalogue(db, datetime.now(UTC))
        hotel = next(e for e in entries if e.title == "Гостиница")
        chunks = await load_sections(db, [hotel.document_id])
    assert [c.content for c in chunks] == [QA_BODY]
    # No chunk row exists for it, and none is invented.
    assert chunks[0].chunk_id is None
    assert chunks[0].score == 1.0


async def test_a_qa_entry_never_reaches_the_vector_search(kb) -> None:
    """Otherwise the same fact is served twice — whole from the
    catalogue and in fragments from here."""
    embeddings = ScriptedEmbeddings({QA_BODY: unit_vector(0.0), "гостиница": unit_vector(0.0)})
    async with kb["maker"]() as db:
        found = await search_chunks(db, embeddings, kb["settings"], "гостиница", min_score=-1.0)
    assert all(hit.content != QA_BODY for hit in found.hits)


async def test_switching_on_a_qa_entry_buys_no_embeddings(kb) -> None:
    """`mark_for_indexing` runs on every edit from the panel. Left
    unaware of the section, it would queue a «Вопрос — ответ» entry and
    the worker would pay to vectorise text that must not be vectorised
    — and the resulting chunks would then compete with the entry
    itself in the prompt."""
    entry = KbDocument(
        title="Акции",
        section=KbDocument.SECTION_QA,
        language=KbLanguage.RU,
        source_type=SourceType.MANUAL_TEXT,
        status=DocStatus.ACTIVE,
        body="Скидка 20% на первый месяц.",
        is_searchable=True,
    )
    assert not is_indexable(entry)
    mark_for_indexing(entry)
    assert entry.index_state == "not_indexed"

    # …and a real document still is queued.
    entry.section = KbDocument.SECTION_DOCUMENT
    assert is_indexable(entry)
    mark_for_indexing(entry)
    assert entry.index_state == "pending"


async def test_the_catalogue_is_truncated_not_abandoned(kb) -> None:
    """Adding the 61st entry must not switch the bot off.

    Falling back to vector search used to be the safe answer when the
    catalogue grew too big. It stopped being one the moment «Вопрос —
    ответ» became unvectorised: the fallback then searches an empty
    corpus, every question becomes «передал менеджеру», and the owner
    sees healthy processes and no errors anywhere.
    """
    maker = kb["maker"]
    async with maker() as db, db.begin():
        for i in range(70):
            db.add(
                KbDocument(
                    title=f"Раздел {i}",
                    section=KbDocument.SECTION_QA,
                    language=KbLanguage.RU,
                    source_type=SourceType.MANUAL_TEXT,
                    status=DocStatus.ACTIVE,
                    body=f"Содержимое раздела {i}.",
                    index_state="not_indexed",
                )
            )
    async with maker() as db:
        entries = await load_catalogue(db, datetime.now(UTC))
    assert len(entries) == MAX_CATALOGUE_ENTRIES
    # «Вопрос — ответ» survives the cut: vector search cannot reach it
    # at all, while a «Документы» entry at least stays findable.
    assert all(e.section == KbDocument.SECTION_QA for e in entries)


async def test_an_oversized_entry_is_clipped_not_waved_through(kb) -> None:
    """Otherwise the context trimmer drops it WHOLE and the model
    answers «уточню у администратора» with no data and no handoff."""
    maker = kb["maker"]
    async with maker() as db, db.begin():
        huge = KbDocument(
            title="Огромный раздел",
            section=KbDocument.SECTION_QA,
            language=KbLanguage.RU,
            source_type=SourceType.MANUAL_TEXT,
            status=DocStatus.ACTIVE,
            body="Цена 15 000 тенге. " * 4000,
            index_state="not_indexed",
        )
        db.add(huge)
        await db.flush()
        huge_id = huge.id
    async with maker() as db:
        chunks = await load_sections(db, [huge_id])
    assert chunks, "клиппинг не должен превращать раздел в «пусто»"
    assert count_tokens(chunks[0].content) <= CONTENT_TOKEN_BUDGET
