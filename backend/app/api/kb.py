"""Knowledge-base API: documents, chunks, FAQ, translation review,
language-miss analytics and a retrieval preview.

Indexing never happens in a request: endpoints mark documents `pending`
and the worker embeds them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embeddings import EmbeddingError
from app.models import (
    AdminUser,
    KbChunk,
    KbDocument,
    KbFaq,
    KbFaqMiss,
    KbFaqPattern,
    KbProcessingLog,
)
from app.models.enums import AnswerStatus, DocStatus, KbLanguage, SourceType
from app.schemas.kb import (
    AiGenerationResponse,
    AiLanguageRequest,
    AiPatternsRequest,
    ChunkItem,
    ChunkListResponse,
    DocumentCreateRequest,
    DocumentDetail,
    DocumentListItem,
    DocumentListResponse,
    DocumentUpdateRequest,
    FaqActivateRequest,
    FaqAnswerUpdateRequest,
    FaqCreateRequest,
    FaqItem,
    FaqListResponse,
    FaqPatternCreateRequest,
    FaqPatternItem,
    FaqUpdateRequest,
    LanguageMissResponse,
    LanguageMissRow,
    ProcessingLogItem,
    ProcessingLogResponse,
    SearchHit,
    SearchNameResponse,
    SearchRequest,
    SearchResponse,
    Section,
    TranslationReviewItem,
    TranslationReviewResponse,
)
from app.security import rate_limit
from app.security.audit import record_audit
from app.security.deps import client_ip, get_app_settings, get_db, get_redis, require_admin
from app.services.generation import GenerationDeps
from app.services.kb_ai import (
    KbAiError,
    suggest_patterns,
    suggest_search_name,
    translate_answer,
)
from app.services.kb_faq import (
    activation_blockers,
    build_pattern,
    match_faq,
    missing_pattern_languages,
    slugify_key,
)
from app.services.kb_indexing import mark_for_indexing
from app.services.kb_search import search_chunks
from app.services.kb_text import detect_language, normalize_query, token_key
from app.services.semantic_cache import bump_kb_version

router = APIRouter(prefix="/api/kb", tags=["kb"], dependencies=[Depends(require_admin)])

DOC_NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Документ не найден")
FAQ_NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Запись FAQ не найдена")

_ANSWER_FIELDS = {
    "ru": ("answer_ru", "answer_ru_status"),
    "kk": ("answer_kk", "answer_kk_status"),
    "en": ("answer_en", "answer_en_status"),
}


async def _get_document(db: AsyncSession, document_id: int) -> KbDocument:
    document = await db.get(KbDocument, document_id)
    if document is None or document.deleted_at is not None:
        raise DOC_NOT_FOUND
    return document


async def _unique_key(db: AsyncSession, base: str) -> str:
    """First free `base`, `base-2`, `base-3`… — the owner never sees it."""
    for suffix in range(1, 50):
        candidate = base if suffix == 1 else f"{base}-{suffix}"
        taken = (
            await db.execute(select(KbFaq.id).where(KbFaq.normalized_key == candidate))
        ).scalar_one_or_none()
        if taken is None:
            return candidate
    return f"{base}-{uuid4().hex[:6]}"


async def _get_faq(db: AsyncSession, faq_id: int) -> KbFaq:
    faq = await db.get(KbFaq, faq_id)
    if faq is None:
        raise FAQ_NOT_FOUND
    return faq


async def _chunk_counts(db: AsyncSession, document_ids: list[int]) -> dict[int, int]:
    if not document_ids:
        return {}
    rows = (
        await db.execute(
            select(KbChunk.document_id, func.count())
            .where(KbChunk.document_id.in_(document_ids))
            .group_by(KbChunk.document_id)
        )
    ).all()
    return {row[0]: row[1] for row in rows}


def _document_item(document: KbDocument, chunk_count: int) -> DocumentListItem:
    return DocumentListItem(
        id=document.id,
        title=document.title,
        search_name=document.search_name,
        section=cast("Section", document.section),
        category=document.category,
        language=document.language.value,
        status=document.status.value,
        version=document.version,
        is_searchable=document.is_searchable,
        valid_until=document.valid_until,
        index_state=document.index_state,
        index_error=document.index_error,
        chunk_count=chunk_count,
        updated_at=document.updated_at,
    )


# --------------------------- documents ---------------------------


@router.get("/documents", response_model=DocumentListResponse)
async def list_documents(
    db: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Annotated[DocStatus | None, Query(alias="status")] = None,
    category: Annotated[str | None, Query(max_length=60)] = None,
    section: Annotated[Section | None, Query()] = None,
) -> DocumentListResponse:
    stmt = select(KbDocument).where(KbDocument.deleted_at.is_(None))
    if status_filter:
        stmt = stmt.where(KbDocument.status == status_filter)
    if section:
        stmt = stmt.where(KbDocument.section == section)
    if category:
        stmt = stmt.where(KbDocument.category == category)
    documents = (
        (await db.execute(stmt.order_by(KbDocument.category, KbDocument.title))).scalars().all()
    )
    counts = await _chunk_counts(db, [d.id for d in documents])
    return DocumentListResponse(items=[_document_item(d, counts.get(d.id, 0)) for d in documents])


@router.post("/documents", response_model=DocumentDetail)
async def create_document(
    body: DocumentCreateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DocumentDetail:
    document = KbDocument(
        title=body.title.strip(),
        search_name=(body.search_name or "").strip() or None,
        section=body.section,
        body=body.body,
        category=body.category,
        language=KbLanguage(body.language),
        source_type=SourceType.MANUAL_TEXT,
        status=DocStatus(body.status),
        is_searchable=body.is_searchable,
        valid_until=body.valid_until,
        author_user_id=user.id,
    )
    mark_for_indexing(document)
    db.add(document)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Документ с таким названием в этой категории уже есть",
        ) from exc
    # Any knowledge mutation invalidates the semantic cache (kb_version
    # is part of the cache key).
    await bump_kb_version(db)
    await record_audit(
        db,
        action="kb.document_created",
        actor_user_id=user.id,
        entity_type="kb_document",
        entity_id=str(document.id),
        after={"title": document.title, "status": document.status.value},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return DocumentDetail(
        **_document_item(document, 0).model_dump(),
        body=document.body,
        created_at=document.created_at,
    )


@router.get("/documents/{document_id}", response_model=DocumentDetail)
async def get_document(
    document_id: int, db: Annotated[AsyncSession, Depends(get_db)]
) -> DocumentDetail:
    document = await _get_document(db, document_id)
    counts = await _chunk_counts(db, [document.id])
    return DocumentDetail(
        **_document_item(document, counts.get(document.id, 0)).model_dump(),
        body=document.body,
        created_at=document.created_at,
    )


@router.patch("/documents/{document_id}", response_model=DocumentDetail)
async def update_document(
    document_id: int,
    body: DocumentUpdateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> DocumentDetail:
    document = await _get_document(db, document_id)
    before = {
        "status": document.status.value,
        "is_searchable": document.is_searchable,
        "version": document.version,
    }
    changes = body.model_dump(exclude_unset=True)
    content_changed = False
    for field, value in changes.items():
        if field == "language" and value is not None:
            document.language = KbLanguage(value)
        elif field == "status" and value is not None:
            document.status = DocStatus(value)
        else:
            setattr(document, field, value)
        if field in {"body", "title", "category", "language"}:
            content_changed = True
    if content_changed:
        document.version += 1
    # Any of these can change eligibility or content -> reindex. Moving
    # an entry BETWEEN sections matters most: into «Вопрос — ответ» it
    # must stop being indexed (and its chunks stop being searched),
    # out of it the chunks have to be built before it can answer.
    if content_changed or {"status", "is_searchable", "section"} & changes.keys():
        mark_for_indexing(document)
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.document_updated",
        actor_user_id=user.id,
        entity_type="kb_document",
        entity_id=str(document.id),
        before=before,
        after={
            "status": document.status.value,
            "is_searchable": document.is_searchable,
            "version": document.version,
        },
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    counts = await _chunk_counts(db, [document.id])
    return DocumentDetail(
        **_document_item(document, counts.get(document.id, 0)).model_dump(),
        body=document.body,
        created_at=document.created_at,
    )


@router.delete("/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: int,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Soft delete: the row stays (restorable), chunks go so nothing
    deleted can ever surface in retrieval."""
    document = await _get_document(db, document_id)
    document.deleted_at = datetime.now(UTC)
    document.index_state = "not_indexed"
    await db.execute(delete(KbChunk).where(KbChunk.document_id == document.id))
    await bump_kb_version(db)
    await record_audit(
        db,
        action="kb.document_deleted",
        actor_user_id=user.id,
        entity_type="kb_document",
        entity_id=str(document.id),
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )


@router.post("/documents/{document_id}/reindex", response_model=DocumentDetail)
async def reindex_document(
    document_id: int, db: Annotated[AsyncSession, Depends(get_db)]
) -> DocumentDetail:
    document = await _get_document(db, document_id)
    mark_for_indexing(document)
    await db.flush()
    counts = await _chunk_counts(db, [document.id])
    return DocumentDetail(
        **_document_item(document, counts.get(document.id, 0)).model_dump(),
        body=document.body,
        created_at=document.created_at,
    )


@router.get("/documents/{document_id}/chunks", response_model=ChunkListResponse)
async def list_chunks(
    document_id: int, db: Annotated[AsyncSession, Depends(get_db)]
) -> ChunkListResponse:
    await _get_document(db, document_id)
    chunks = (
        (
            await db.execute(
                select(KbChunk)
                .where(KbChunk.document_id == document_id)
                .order_by(KbChunk.chunk_index)
            )
        )
        .scalars()
        .all()
    )
    return ChunkListResponse(
        items=[
            ChunkItem(
                id=c.id,
                chunk_index=c.chunk_index,
                content=c.content,
                token_count=c.token_count,
                embedding_model=c.embedding_model,
            )
            for c in chunks
        ]
    )


@router.get("/documents/{document_id}/log", response_model=ProcessingLogResponse)
async def document_log(
    document_id: int, db: Annotated[AsyncSession, Depends(get_db)]
) -> ProcessingLogResponse:
    await _get_document(db, document_id)
    rows = (
        (
            await db.execute(
                select(KbProcessingLog)
                .where(KbProcessingLog.document_id == document_id)
                .order_by(KbProcessingLog.id.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )
    return ProcessingLogResponse(
        items=[
            ProcessingLogItem(
                step=r.step,
                status=r.status,
                detail=r.detail,
                tokens_used=r.tokens_used,
                created_at=r.created_at,
            )
            for r in rows
        ]
    )


# ------------------------------ FAQ ------------------------------


async def _faq_patterns(db: AsyncSession, faq_id: int) -> list[KbFaqPattern]:
    return list(
        (await db.execute(select(KbFaqPattern).where(KbFaqPattern.faq_id == faq_id)))
        .scalars()
        .all()
    )


async def _faq_items(db: AsyncSession, faqs: list[KbFaq]) -> list[FaqItem]:
    if not faqs:
        return []
    patterns = (
        (
            await db.execute(
                select(KbFaqPattern)
                .where(KbFaqPattern.faq_id.in_([f.id for f in faqs]))
                .order_by(KbFaqPattern.language, KbFaqPattern.id)
            )
        )
        .scalars()
        .all()
    )
    by_faq: dict[int, list[FaqPatternItem]] = {}
    languages: dict[int, set[str]] = {}
    for pattern in patterns:
        by_faq.setdefault(pattern.faq_id, []).append(
            FaqPatternItem(
                id=pattern.id,
                language=pattern.language.value,
                pattern=pattern.pattern,
            )
        )
        languages.setdefault(pattern.faq_id, set()).add(pattern.language.value)

    # One group-by for the whole page instead of a query per row.
    miss_rows = (
        await db.execute(
            select(KbFaqMiss.faq_id, KbFaqMiss.language, func.count())
            .where(KbFaqMiss.faq_id.in_([f.id for f in faqs]))
            .group_by(KbFaqMiss.faq_id, KbFaqMiss.language)
        )
    ).all()
    misses: dict[tuple[int, str], int] = {
        (faq_id, language.value): count for faq_id, language, count in miss_rows
    }

    items: list[FaqItem] = []
    for faq in faqs:
        blockers = activation_blockers(faq, languages.get(faq.id, set()))
        items.append(
            FaqItem(
                id=faq.id,
                normalized_key=faq.normalized_key,
                category=faq.category,
                is_active=faq.is_active,
                answer_ru=faq.answer_ru,
                answer_ru_status=faq.answer_ru_status.value,
                answer_kk=faq.answer_kk,
                answer_kk_status=faq.answer_kk_status.value,
                answer_en=faq.answer_en,
                answer_en_status=faq.answer_en_status.value,
                patterns=by_faq.get(faq.id, []),
                can_activate=not blockers,
                blockers=blockers,
                misses_kk=misses.get((faq.id, "kk"), 0),
                misses_en=misses.get((faq.id, "en"), 0),
                updated_at=faq.updated_at,
            )
        )
    return items


@router.get("/faq", response_model=FaqListResponse)
async def list_faq(db: Annotated[AsyncSession, Depends(get_db)]) -> FaqListResponse:
    faqs = (await db.execute(select(KbFaq).order_by(KbFaq.normalized_key))).scalars().all()
    return FaqListResponse(items=await _faq_items(db, list(faqs)))


@router.post("/faq", response_model=FaqItem)
async def create_faq(
    body: FaqCreateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FaqItem:
    """A new entry starts inactive with an approved ru answer; kk/en
    stay absent until a human approves a translation."""
    key = body.normalized_key or await _unique_key(
        db, slugify_key(body.patterns_ru[0] if body.patterns_ru else body.answer_ru)
    )
    faq = KbFaq(
        normalized_key=key,
        category=body.category,
        answer_ru=body.answer_ru,
        answer_ru_status=AnswerStatus.APPROVED,
        is_active=False,
    )
    db.add(faq)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Запись с таким ключом уже существует",
        ) from exc

    for language, patterns in (
        (KbLanguage.RU, body.patterns_ru),
        (KbLanguage.KK, body.patterns_kk),
        (KbLanguage.EN, body.patterns_en),
    ):
        for pattern in patterns:
            db.add(build_pattern(faq.id, language, pattern))
    await bump_kb_version(db)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Такая формулировка уже ведёт к другой записи FAQ",
        ) from exc

    await record_audit(
        db,
        action="kb.faq_created",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        after={"key": faq.normalized_key},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return (await _faq_items(db, [faq]))[0]


@router.patch("/faq/{faq_id}/answer", response_model=FaqItem)
async def update_faq_answer(
    faq_id: int,
    body: FaqAnswerUpdateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FaqItem:
    """One entry, one language — deliberately not a bulk endpoint:
    the owner's policy forbids mass approval of translations."""
    faq = await _get_faq(db, faq_id)
    answer_field, status_field = _ANSWER_FIELDS[body.language]
    new_status = AnswerStatus(body.status)
    answer = (body.answer or "").strip() or None
    if new_status is AnswerStatus.ABSENT:
        answer = None
    elif answer is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Пустой ответ нельзя пометить как machine или approved",
        )
    if body.language == "ru" and new_status is not AnswerStatus.APPROVED and faq.is_active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="У активной записи русский ответ должен быть утверждён",
        )
    before = {"status": getattr(faq, status_field).value}
    text_changed = body.language == "ru" and answer != faq.answer_ru
    setattr(faq, answer_field, answer)
    setattr(faq, status_field, new_status)
    if text_changed:
        # Same rule as PATCH /faq/{id}: an approved translation describes
        # the OLD Russian text, so it stops being deliverable until a
        # human re-approves it.
        for other_status in ("answer_kk_status", "answer_en_status"):
            if getattr(faq, other_status) is AnswerStatus.APPROVED:
                setattr(faq, other_status, AnswerStatus.MACHINE)
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.faq_answer_updated",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        before=before,
        after={"language": body.language, "status": new_status.value},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return (await _faq_items(db, [faq]))[0]


@router.patch("/faq/{faq_id}", response_model=FaqItem)
async def update_faq(
    faq_id: int,
    body: FaqUpdateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FaqItem:
    """Fix the Russian answer or the category of an existing entry.

    Without this a typo meant re-creating the record, and there was no
    way to delete the old one — the answer a client sees would stay
    wrong forever.
    """
    faq = await _get_faq(db, faq_id)
    changes = body.model_dump(exclude_unset=True)
    before = {"category": faq.category}
    if "answer_ru" in changes and changes["answer_ru"] is not None:
        faq.answer_ru = changes["answer_ru"].strip()
        # The owner wrote it themselves, so it is approved by definition;
        # translations of the OLD text become stale drafts, never
        # silently kept as approved for a text that no longer exists.
        faq.answer_ru_status = AnswerStatus.APPROVED
        for status_field in ("answer_kk_status", "answer_en_status"):
            if getattr(faq, status_field) is AnswerStatus.APPROVED:
                setattr(faq, status_field, AnswerStatus.MACHINE)
    if "category" in changes:
        faq.category = changes["category"]
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.faq_updated",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        before=before,
        after={"category": faq.category, "answer_ru_changed": "answer_ru" in changes},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return (await _faq_items(db, [faq]))[0]


@router.delete("/faq/{faq_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_faq(
    faq_id: int,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    """Hard delete: patterns cascade, and an entry nobody can reach is
    worse than no entry (it keeps catching questions)."""
    faq = await _get_faq(db, faq_id)
    await db.execute(delete(KbFaqPattern).where(KbFaqPattern.faq_id == faq_id))
    await db.delete(faq)
    await bump_kb_version(db)
    await record_audit(
        db,
        action="kb.faq_deleted",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq_id),
        before={"key": faq.normalized_key},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )


# --------------------- AI assistance (paid actions) ---------------------

# Generation costs money on every click, so it is rate limited like the
# sandbox: a stuck button or an impatient double-click cannot drain the
# budget.
_AI_RATE_LIMIT = 20
_AI_RATE_WINDOW_SECONDS = 60


def _ai_deps(request: Request) -> GenerationDeps:
    return GenerationDeps(
        sessionmaker=request.app.state.sessionmaker,
        settings=get_app_settings(request),
        redis=get_redis(request),
        chat_provider=getattr(request.app.state, "chat_provider", None),
        embedding_provider=getattr(request.app.state, "embedding_provider", None),
    )


async def _check_ai_rate(redis: Redis) -> None:
    if not await rate_limit.allow(redis, "rl:kb:ai", _AI_RATE_LIMIT, _AI_RATE_WINDOW_SECONDS):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов к автогенерации — подождите минуту",
        )


def _ai_http_error(exc: KbAiError) -> HTTPException:
    return HTTPException(
        status_code=(
            status.HTTP_503_SERVICE_UNAVAILABLE
            if exc.retryable
            else status.HTTP_422_UNPROCESSABLE_ENTITY
        ),
        detail=str(exc),
    )


@router.post("/documents/{document_id}/search-name", response_model=SearchNameResponse)
async def generate_search_name(
    document_id: int,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> SearchNameResponse:
    """Paid: the model writes the English «Название для поиска».

    Automating the TYPING, not the decision — the owner sees the result
    in the field and can overwrite it. Priced like every other panel
    action and booked as «Моя работа в панели» (chat_id NULL).
    """
    await _check_ai_rate(redis)
    document = await _get_document(db, document_id)
    title, body_text = document.title, document.body
    # The request's transaction must not stay open across a network
    # call to OpenAI: on a small VPS that ties up a pool connection.
    await db.commit()
    try:
        result = await suggest_search_name(
            _ai_deps(request), document_id=document_id, title=title, body=body_text
        )
    except KbAiError as exc:
        raise _ai_http_error(exc) from exc

    document = await _get_document(db, document_id)
    document.search_name = result.text
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.search_name_generated",
        actor_user_id=user.id,
        entity_type="kb_document",
        entity_id=str(document.id),
        after={"search_name": result.text},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    counts = await _chunk_counts(db, [document.id])
    return SearchNameResponse(
        item=DocumentDetail(
            **_document_item(document, counts.get(document.id, 0)).model_dump(),
            body=document.body,
            created_at=document.created_at,
        ),
        cost_kzt=str(result.cost_kzt),
    )


@router.post("/faq/{faq_id}/translate", response_model=AiGenerationResponse)
async def translate_faq_answer(
    faq_id: int,
    body: AiLanguageRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> AiGenerationResponse:
    """Translate the Russian answer into kk/en with the model.

    The result is saved as a `machine` DRAFT: the owner's policy is that
    no machine text ever reaches a client unapproved, and this endpoint
    does not bend it — it only removes the typing.
    """
    await _check_ai_rate(redis)
    faq = await _get_faq(db, faq_id)
    if not faq.answer_ru or faq.answer_ru_status is not AnswerStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Сначала нужен русский ответ — он источник перевода",
        )
    target = KbLanguage(body.language)
    answer_field, status_field = _ANSWER_FIELDS[body.language]
    if getattr(faq, status_field) is AnswerStatus.APPROVED:
        # An approved translation is the owner's reviewed text: a click
        # must not silently demote it to a machine draft (customers in
        # that language would fall back to the paid model until re-approval).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Перевод уже утверждён — сначала снимите утверждение, если хотите заменить его",
        )
    source_ru = faq.answer_ru
    # The request's transaction must not stay open across a network call
    # to OpenAI: on a small VPS that ties up a pool connection for
    # seconds. Everything needed is read out first.
    await db.commit()
    try:
        result = await translate_answer(
            _ai_deps(request), faq_id=faq_id, source_ru=source_ru, target=target
        )
    except KbAiError as exc:
        raise _ai_http_error(exc) from exc

    faq = await _get_faq(db, faq_id)
    setattr(faq, answer_field, result.text)
    setattr(faq, status_field, AnswerStatus.MACHINE)
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.faq_translated",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        after={"language": body.language, "status": AnswerStatus.MACHINE.value},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return AiGenerationResponse(
        item=(await _faq_items(db, [faq]))[0], cost_kzt=str(result.cost_kzt)
    )


@router.post("/faq/{faq_id}/suggest-patterns", response_model=AiGenerationResponse)
async def suggest_faq_patterns(
    faq_id: int,
    body: AiPatternsRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> AiGenerationResponse:
    """Ask the model how customers actually phrase this question.

    Matching is exact, so coverage depends on having real phrasings —
    the one part of FAQ setup a human is genuinely bad at.
    """
    await _check_ai_rate(redis)
    faq = await _get_faq(db, faq_id)
    if not faq.answer_ru:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Сначала нужен русский ответ — по нему подбираются формулировки",
        )
    target = KbLanguage(body.language)
    existing = (
        (
            await db.execute(
                select(KbFaqPattern.pattern).where(
                    KbFaqPattern.faq_id == faq_id, KbFaqPattern.language == target
                )
            )
        )
        .scalars()
        .all()
    )
    try:
        # The Russian phrasing is the real question; normalized_key is a
        # database slug and makes for a much worse prompt.
        topic = next(
            (p.pattern for p in await _faq_patterns(db, faq.id) if p.language is KbLanguage.RU),
            faq.normalized_key,
        )
        result = await suggest_patterns(
            _ai_deps(request),
            faq_id=faq.id,
            topic=topic,
            answer_ru=faq.answer_ru,
            target=target,
            existing=list(existing),
        )
    except KbAiError as exc:
        raise _ai_http_error(exc) from exc

    faq = await _get_faq(db, faq_id)
    added = 0
    for phrase in result.patterns:
        candidate = build_pattern(faq.id, target, phrase)
        # A phrase already pointing at ANOTHER entry must not be stolen:
        # the unique index would 409 the whole request, so skip quietly.
        clash = (
            await db.execute(
                select(KbFaqPattern.id).where(
                    KbFaqPattern.language == target,
                    KbFaqPattern.normalized_pattern == candidate.normalized_pattern,
                )
            )
        ).scalar_one_or_none()
        if clash is not None:
            continue
        db.add(candidate)
        added += 1
    if added:
        await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.faq_patterns_suggested",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        after={"language": body.language, "added": added},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return AiGenerationResponse(
        item=(await _faq_items(db, [faq]))[0], cost_kzt=str(result.cost_kzt), added=added
    )


@router.post("/faq/{faq_id}/patterns", response_model=FaqItem)
async def add_faq_pattern(
    faq_id: int,
    body: FaqPatternCreateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FaqItem:
    faq = await _get_faq(db, faq_id)
    db.add(build_pattern(faq.id, KbLanguage(body.language), body.pattern))
    await bump_kb_version(db)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Такая формулировка уже используется",
        ) from exc
    return (await _faq_items(db, [faq]))[0]


@router.delete("/faq/{faq_id}/patterns/{pattern_id}", response_model=FaqItem)
async def delete_faq_pattern(
    faq_id: int, pattern_id: int, db: Annotated[AsyncSession, Depends(get_db)]
) -> FaqItem:
    faq = await _get_faq(db, faq_id)
    pattern = await db.get(KbFaqPattern, pattern_id)
    if pattern is None or pattern.faq_id != faq_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Формулировка не найдена")
    await db.delete(pattern)
    await bump_kb_version(db)
    await db.flush()
    return (await _faq_items(db, [faq]))[0]


@router.post("/faq/{faq_id}/activate", response_model=FaqItem)
async def activate_faq(
    faq_id: int,
    body: FaqActivateRequest,
    request: Request,
    user: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FaqItem:
    faq = await _get_faq(db, faq_id)
    if body.is_active:
        if faq.answer_ru_status is not AnswerStatus.APPROVED:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Нельзя включить запись без утверждённого русского ответа",
            )
        missing = await missing_pattern_languages(db, faq.id)
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Нужны формулировки на языках: {', '.join(missing)}",
            )
    faq.is_active = body.is_active
    await bump_kb_version(db)
    await db.flush()
    await record_audit(
        db,
        action="kb.faq_activated" if body.is_active else "kb.faq_deactivated",
        actor_user_id=user.id,
        entity_type="kb_faq",
        entity_id=str(faq.id),
        after={"is_active": body.is_active},
        ip=client_ip(request),
        correlation_id=getattr(request.state, "correlation_id", None),
    )
    return (await _faq_items(db, [faq]))[0]


@router.get("/faq/translations", response_model=TranslationReviewResponse)
async def translation_review(
    db: Annotated[AsyncSession, Depends(get_db)],
    language: Annotated[str, Query(pattern="^(kk|en)$")] = "kk",
    status_filter: Annotated[
        str, Query(alias="status", pattern="^(machine|absent|approved|all)$")
    ] = "machine",
) -> TranslationReviewResponse:
    """Review screen: the ru source next to the draft for one language.
    Approval happens one entry at a time via PATCH /faq/{id}/answer."""
    answer_field, status_field = _ANSWER_FIELDS[language]
    stmt = select(KbFaq).order_by(KbFaq.normalized_key)
    if status_filter != "all":
        stmt = stmt.where(getattr(KbFaq, status_field) == status_filter)
    faqs = (await db.execute(stmt)).scalars().all()

    miss_rows = (
        await db.execute(
            select(KbFaqMiss.faq_id, func.count())
            .where(KbFaqMiss.language == language)
            .group_by(KbFaqMiss.faq_id)
        )
    ).all()
    misses: dict[int | None, int] = {row[0]: row[1] for row in miss_rows}
    return TranslationReviewResponse(
        items=[
            TranslationReviewItem(
                faq_id=faq.id,
                normalized_key=faq.normalized_key,
                category=faq.category,
                source_ru=faq.answer_ru,
                language=language,
                draft=getattr(faq, answer_field),
                status=getattr(faq, status_field).value,
                miss_count=misses.get(faq.id, 0),
            )
            for faq in faqs
        ]
    )


@router.get("/faq/language-misses", response_model=LanguageMissResponse)
async def language_misses(
    db: Annotated[AsyncSession, Depends(get_db)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> LanguageMissResponse:
    """How often each language fell through to LLM for lack of an
    approved answer — the working list of what to translate next."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await db.execute(
            select(
                KbFaqMiss.language,
                KbFaqMiss.faq_id,
                KbFaq.normalized_key,
                KbFaqMiss.category,
                func.count().label("misses"),
            )
            .join(KbFaq, KbFaq.id == KbFaqMiss.faq_id, isouter=True)
            .where(KbFaqMiss.created_at >= since)
            .group_by(
                KbFaqMiss.language, KbFaqMiss.faq_id, KbFaq.normalized_key, KbFaqMiss.category
            )
            .order_by(func.count().desc())
        )
    ).all()
    items = [
        LanguageMissRow(
            language=language.value,
            faq_id=faq_id,
            normalized_key=key,
            category=category,
            misses=count,
        )
        for language, faq_id, key, category, count in rows
    ]
    return LanguageMissResponse(items=items, total=sum(i.misses for i in items))


# ------------------------- retrieval preview -------------------------


# The preview embeds the query — a paid call. One admin account exists,
# so the limit is per-endpoint, protecting the wallet against a runaway
# tab or script, not enforcing per-user fairness.
_SEARCH_RATE_LIMIT_PER_WINDOW = 30
_SEARCH_RATE_WINDOW_SECONDS = 60


@router.post("/search", response_model=SearchResponse)
async def search_preview(
    body: SearchRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> SearchResponse:
    """Shows exactly what the pipeline would retrieve. Embeds the query
    (cheap) but never calls the chat model — SPEC invariant 16."""
    allowed = await rate_limit.allow(
        redis, "rl:kb:search", _SEARCH_RATE_LIMIT_PER_WINDOW, _SEARCH_RATE_WINDOW_SECONDS
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много запросов к поиску — подождите минуту",
        )
    language = detect_language(body.query)
    faq = await match_faq(db, body.query, language)
    faq_miss = faq is None and await _pattern_exists(db, body.query)

    provider = getattr(request.app.state, "embedding_provider", None)
    hits: list[SearchHit] = []
    if provider is not None:
        settings = get_app_settings(request)
        try:
            found = await search_chunks(db, provider, settings, body.query, category=body.category)
        except EmbeddingError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Поиск недоступен: не настроен ключ OpenAI",
            ) from exc
        hits = [
            SearchHit(
                chunk_id=h.chunk_id,
                document_id=h.document_id,
                title=h.title,
                content=h.content,
                score=round(h.score, 4),
            )
            for h in found.hits
        ]
    return SearchResponse(
        faq_hit=faq.answer if faq else None,
        faq_language_miss=faq_miss,
        detected_language=language.value,
        hits=hits,
    )


async def _pattern_exists(db: AsyncSession, text: str) -> bool:
    normalized = normalize_query(text)
    tokens = token_key(text)
    found = (
        await db.execute(
            select(KbFaqPattern.id)
            .join(KbFaq, KbFaq.id == KbFaqPattern.faq_id)
            .where(
                KbFaq.is_active.is_(True),
                (KbFaqPattern.normalized_pattern == normalized)
                | (KbFaqPattern.token_key == tokens),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return found is not None
