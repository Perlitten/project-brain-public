"""Switching to a local embedding model: prompts, caches, vector columns, memory rows."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import text

from brain.config.settings import settings
from brain.llm.presets import resolve_embedding_endpoint
from brain.llm.providers.openai_compatible import OpenAICompatibleEmbeddingProvider


@pytest.fixture
def gemma(monkeypatch):
    for name, value in {
        "DEFAULT_EMBEDDING_PROVIDER": "openai_compatible", "EMBEDDING_BASE_URL": "http://embed.test/v1",
        "EMBEDDING_MODEL": "gemma", "EMBEDDING_DIMENSION": 3, "EMBEDDING_MAX_INPUT_CHARS": 5,
        "EMBEDDING_QUERY_PREFIX": "query: ", "EMBEDDING_PASSAGE_PREFIX": "text: ",
    }.items():
        monkeypatch.setattr(settings, name, value)
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [1.0, 0.0, 0.0]} for i in range(len(body["input"]))]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(handler)))
    return sent


def test_prompts_follow_the_side_and_survive_truncation(gemma):
    provider = OpenAICompatibleEmbeddingProvider.from_endpoint(resolve_embedding_endpoint("openai_compatible"))
    asyncio.run(provider.embed_batch(["abcdefgh"], input_type="passage"))
    asyncio.run(provider.embed("abc", input_type="query"))
    asyncio.run(provider.embed("abc"))
    assert [body["input"] for body in gemma] == [["text: abcde"], ["query: abc"], ["query: abc"]]
    assert all("input_type" not in body for body in gemma)


def test_prompts_do_not_leak_to_an_inactive_provider(gemma):
    endpoint = resolve_embedding_endpoint("nvidia")
    assert (endpoint.query_prefix, endpoint.passage_prefix) == ("", "")


def test_query_cache_is_separate_per_model(gemma, monkeypatch):
    from brain.search.embedding_cache import _cache_key

    first = _cache_key("q", "query")
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "other")
    second = _cache_key("q", "query")
    monkeypatch.setattr(settings, "EMBEDDING_QUERY_PREFIX", "ask: ")
    assert len({first, second, _cache_key("q", "query")}) == 3


@pytest.mark.asyncio
async def test_memory_column_follows_the_configured_width():
    from brain.database.migrations import _embeddings as migrations
    from brain.database.session import async_engine

    try:
        async with async_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {type(exc).__name__}")
    async with async_engine.connect() as conn:
        outer = await conn.begin()
        try:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.execute(text("CREATE TABLE width_probe (id int, note text)"))
            with patch.object(migrations, "EMBEDDING_DIMENSION", 2048):
                await migrations._ensure_embedding_column(conn, "width_probe")
                assert (await migrations._current_vector_column_type(conn, "width_probe"))[0] == "halfvec(2048)"
                await conn.execute(text("INSERT INTO width_probe (id, note) VALUES (1, 'kept')"))
            with patch.object(migrations, "EMBEDDING_DIMENSION", 3):
                await migrations._ensure_embedding_column(conn, "width_probe")
                assert (await migrations._current_vector_column_type(conn, "width_probe"))[0] == "vector(3)"
                await conn.execute(text("UPDATE width_probe SET embedding = '[1,2,3]'"))
                await migrations._ensure_embedding_column(conn, "width_probe")  # unchanged width keeps vectors
            row = (await conn.execute(text("SELECT note, embedding::text FROM width_probe"))).one()
            assert tuple(row) == ("kept", "[1,2,3]")
        finally:
            await outer.rollback()


@pytest.mark.asyncio
async def test_memory_rows_get_vectors_of_the_new_model_once():
    from sqlalchemy import delete, select

    from brain.database.models import Learning
    from brain.database.session import async_session_factory, init_db
    from brain.embeddings.constants import EMBEDDING_DIMENSION
    from brain.memory.embedding_refresh import refresh_memory_embeddings

    try:
        await init_db()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {type(exc).__name__}")
    provider = SimpleNamespace(model="refresh-test", embed=AsyncMock(return_value=[0.5] * EMBEDDING_DIMENSION))
    async with async_session_factory() as session:
        async with session.begin():
            row = Learning(statement="refresh probe", status="active", embedding_model="retired")
            session.add(row)
            await session.flush()
            row_id, before = row.id, await session.scalar(select(Learning.updated_at).where(Learning.id == row.id))
    try:
        with patch("brain.memory.embedding_refresh.get_embedding_provider", return_value=provider):
            assert await refresh_memory_embeddings(limit=100_000) >= 1
            assert "refresh probe" in [call.args[0] for call in provider.embed.await_args_list]
            assert await refresh_memory_embeddings(limit=100_000) == 0
        async with async_session_factory() as session:
            row = await session.get(Learning, row_id)
            assert row.embedding_model == "refresh-test" and row.updated_at == before
    finally:
        async with async_session_factory() as session:
            async with session.begin():
                await session.execute(delete(Learning).where(Learning.id == row_id))
