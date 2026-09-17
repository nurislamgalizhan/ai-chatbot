"""«Вопрос — ответ»: the model picks a named section instead of matching strings

Revision ID: 0012
Revises: 0011
Create Date: 2026-09-17

The knowledge base gains the split the owner's previous system had, and
for the same reason: string matching could not find answers that were
sitting right there. Measured on the owner's own content, a correct
vector match scores 0.25–0.45 and a question with NO answer scores
0.22–0.29 — no threshold separates them, and the exact-match FAQ only
fired on phrasings someone had written down in advance.

1. `kb_documents.section` — 'qa' or 'document'.
   * 'qa' («Вопрос — ответ») is never vectorised. The model reads a
     catalogue of names and says which entry answers the question; we
     validate the number against the list we sent and read the row
     ourselves (the model still has no tools — invariant 6).
   * 'document' («Документы») keeps the chunking and the vector search
     for material too long to hand over whole.
   Existing entries become 'qa'. That is not a cosmetic default: they
   are the very blocks that sit in «Вопрос — ответ» in the owner's
   previous system, and leaving them under the vector search would
   leave his content on exactly the mechanism measured not to find it.
   Their chunks are NOT deleted — they were paid for, nothing reads
   them while the entry is 'qa', and moving an entry back is free.

2. `kb_documents.search_name` — the English name Savvi calls «Название
   для поиска». It rides in the catalogue next to the Russian one, so a
   Kazakh question has a second handle to match on.

3. `ai_call_type` gains 'routing'. Not cosmetic: `_already_charged`
   filters on `call_type = 'chat'`, so a routing row recorded as a chat
   call would make every retry after a timeout hand the dialogue to a
   human with «уже оплачено» — and the reports would count two calls
   per answer and show the price of an answer as doubled.

4. `answer_source` gains 'qa', so the owner can see how often the
   catalogue alone was enough. 'faq' stays in the enum forever: old
   rows carry it.

5. The rows of `kb_faq` become 'qa' entries of `kb_documents`, marked
   `source_type = 'faq'` so the downgrade can find exactly them. The
   `kb_faq` and `kb_faq_patterns` tables are NOT dropped here: the
   phrasings in them were typed by the owner and partly paid for, and a
   release that can be rolled back is worth more than a tidy schema.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

#: Marks rows this migration moved out of kb_faq, so downgrade removes
#: exactly those and nothing the owner created afterwards.
_MOVED = "faq"


def upgrade() -> None:
    # PostgreSQL 12+ allows ADD VALUE inside a transaction as long as the
    # value is not used in the same one; nothing below writes it.
    op.execute("ALTER TYPE ai_call_type ADD VALUE IF NOT EXISTS 'routing'")
    op.execute("ALTER TYPE answer_source ADD VALUE IF NOT EXISTS 'qa'")

    op.add_column(
        "kb_documents",
        sa.Column("section", sa.Text(), nullable=False, server_default="document"),
    )
    op.add_column("kb_documents", sa.Column("search_name", sa.Text(), nullable=True))
    op.create_check_constraint(
        "section_is_known",
        "kb_documents",
        "section IN ('qa', 'document')",
    )
    # The catalogue is read on every customer message; the vector path
    # and the indexer both filter on section too.
    op.create_index(
        "ix_kb_documents_section",
        "kb_documents",
        ["section", "status"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.execute("UPDATE kb_documents SET section = 'qa' WHERE deleted_at IS NULL")

    _move_faq_entries()


def _move_faq_entries() -> None:
    """Carry kb_faq across row by row.

    Done in Python rather than one INSERT…SELECT because the title has
    to be deduplicated: `uq_kb_documents_title_category` is UNIQUE on
    (title, coalesce(category,'')) and a collision would abort the
    migration halfway through the owner's production database.
    """
    bind = op.get_bind()
    rows = (
        bind.execute(
            sa.text(
                """
            SELECT f.id,
                   f.normalized_key,
                   f.category,
                   f.answer_ru,
                   CASE WHEN f.answer_kk_status = 'approved' THEN f.answer_kk END AS answer_kk,
                   CASE WHEN f.answer_en_status = 'approved' THEN f.answer_en END AS answer_en,
                   f.is_active,
                   (SELECT p.pattern
                      FROM kb_faq_patterns p
                     WHERE p.faq_id = f.id AND p.language = 'ru'
                     ORDER BY p.id
                     LIMIT 1) AS first_pattern
              FROM kb_faq f
             WHERE f.answer_ru IS NOT NULL AND f.answer_ru <> ''
             ORDER BY f.id
            """
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return

    taken = {
        (title, category or "")
        for title, category in bind.execute(
            sa.text("SELECT title, category FROM kb_documents WHERE deleted_at IS NULL")
        ).all()
    }
    for row in rows:
        # The owner's own phrasing makes a far better name than the
        # machine slug; the slug is only a fallback and only ever
        # appears when an entry had no Russian phrasing at all.
        base = (row["first_pattern"] or row["normalized_key"]).strip()
        title = base[:200]
        category = row["category"] or ""
        if (title, category) in taken:
            title = f"{title[:150]} [{row['normalized_key']}]"
        taken.add((title, category))
        # APPROVED translations travel with the entry. The owner wrote
        # or signed off on them, and the model now composes the answer
        # instead of quoting it — so his Kazakh wording becomes the
        # material it composes from rather than being thrown away.
        # `machine` drafts are excluded by the query: they were never
        # allowed to reach a customer, and inside the body they would
        # silently become fact.
        body = row["answer_ru"]
        for label, translation in (("Казахский", row["answer_kk"]), ("English", row["answer_en"])):
            if translation:
                body = f"{body}\n\n[{label}]\n{translation}"
        bind.execute(
            sa.text(
                """
                INSERT INTO kb_documents
                    (title, search_name, category, language, source_type, status,
                     version, is_searchable, body, section, index_state)
                VALUES
                    (:title, NULL, :category, 'ru', 'faq', :status,
                     1, true, :body, 'qa', 'not_indexed')
                """
            ),
            {
                "title": title,
                "category": row["category"],
                # An entry the owner had switched off stays switched off.
                "status": "active" if row["is_active"] else "draft",
                "body": body,
            },
        )


def downgrade() -> None:
    # Only the rows this migration created: anything the owner added to
    # «Вопрос — ответ» afterwards is his and is left alone… which means
    # it reverts to being a vector-searched document, not deleted.
    op.execute("DELETE FROM kb_documents WHERE source_type = 'faq' AND section = 'qa'")
    op.drop_index("ix_kb_documents_section", table_name="kb_documents")
    op.drop_constraint("section_is_known", "kb_documents", type_="check")
    op.drop_column("kb_documents", "search_name")
    op.drop_column("kb_documents", "section")
    # 'routing' and 'qa' stay in their enums on purpose: removing a
    # value means recreating the type, and `ai_calls.call_type` carries
    # rows for money that was really spent. An unused enum value is
    # harmless; deleting a paid call is not.
