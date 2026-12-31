"""Give memory rows a vector of the current embedding model after a model change."""

from __future__ import annotations

from typing import Any

from loguru import logger
from sqlalchemy import or_, select, update

from brain.database.models import Learning, MemorySkill
from brain.database.session import async_session_factory
from brain.llm import get_embedding_provider


async def refresh_memory_embeddings(limit: int = 200) -> int:
    """Embed active learnings and skills that have no usable vector; at most ``limit`` of each.

    Lexical retrieval works without vectors, so a failing provider only delays this.
    """
    provider = get_embedding_provider()
    model = getattr(provider, "model", None) or getattr(provider, "provider", "unknown")
    refreshed = 0
    try:
        async with async_session_factory() as session:
            learnings = (await session.execute(
                select(Learning.id, Learning.statement).where(
                    Learning.status == "active",
                    or_(Learning.embedding.is_(None), Learning.embedding_model.is_distinct_from(model)),
                ).order_by(Learning.id).limit(limit))).all()
            skills = (await session.execute(
                select(MemorySkill.id, MemorySkill.name, MemorySkill.description).where(
                    MemorySkill.status == "active", MemorySkill.embedding.is_(None),
                ).order_by(MemorySkill.id).limit(limit))).all()
        work: list[tuple[Any, int, str, dict[str, Any]]] = [
            (Learning, row.id, row.statement, {"embedding_model": model}) for row in learnings]
        work += [(MemorySkill, row.id, f"{row.name}: {row.description}", {}) for row in skills]
        for table, row_id, source, extra in work:
            vector = await provider.embed(source)
            async with async_session_factory() as session:
                async with session.begin():
                    # updated_at is left alone: the content did not change.
                    await session.execute(update(table).where(table.id == row_id).values(
                        embedding=vector, updated_at=table.updated_at, **extra))
            refreshed += 1
    except Exception as exc:
        logger.warning(f"Memory embedding refresh stopped after {refreshed} row(s): {type(exc).__name__}: {exc}")
    return refreshed
