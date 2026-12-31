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
from brain.embeddings import backfill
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


def _regenerate(contents, known, vectors, provider):
    pending = [backfill.PendingChunk(i, text, f"f{i}.py", None) for i, text in enumerate(contents)]
    saved = {}

    async def replace(item, vector, _config):
        saved[item.chunk_id] = vector
        return True

    async def known_vector(chunk_id, _digest, _config):
        return vectors.get(chunk_id) or saved.get(chunk_id)

    with (
        patch.object(backfill, "get_embedding_config", return_value=SimpleNamespace()),
        patch.object(backfill, "get_embedding_provider", return_value=provider),
        patch.object(backfill, "_chunks_needing_regeneration", AsyncMock(return_value=pending)),
        patch.object(backfill, "_chunks_by_content", AsyncMock(return_value=known)),
        patch.object(backfill, "_known_vector", known_vector),
        patch.object(backfill, "_replace_chunk_embedding", replace),
    ):
        return asyncio.run(backfill.regenerate_embeddings(1, batch_size=2)), saved


def test_same_content_is_embedded_once():
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=lambda texts, **_: [[len(t)] for t in texts]))
    result, saved = _regenerate(["a", "bb", "a", "a", "ccc"], {}, {}, provider)
    assert [call.args[0] for call in provider.embed_batch.await_args_list] == [["a", "bb"], ["ccc"]]
    assert (result.regenerated, result.reused, result.failed) == (5, 2, 0)
    assert saved == {0: [1], 1: [2], 2: [1], 3: [1], 4: [3]}


def test_vector_that_vanished_is_embedded_again():
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=lambda texts, **_: [[9] for _ in texts]))
    known = {backfill.content_hash("a"): 70, backfill.content_hash("b"): 71}
    result, saved = _regenerate(["a", "b"], known, {70: [5]}, provider)
    assert saved == {0: [5], 1: [9]}
    assert (result.regenerated, result.reused) == (2, 1)


@pytest.mark.asyncio
async def test_second_repository_copies_vectors_from_the_first():
    from sqlalchemy import delete, select

    from brain.database.models import Embedding, File, FileChunk, Repository
    from brain.database.session import async_session_factory, init_db
    from brain.embeddings.config import EmbeddingConfig
    from brain.embeddings.constants import EMBEDDING_DIMENSION

    try:
        await init_db()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {type(exc).__name__}")
    config = EmbeddingConfig(provider="reuse", model="reuse-test", dimension=EMBEDDING_DIMENSION)
    provider = SimpleNamespace(
        embed_batch=AsyncMock(side_effect=lambda texts, **_: [[0.25] * EMBEDDING_DIMENSION for _ in texts]))
    repos = []
    try:
        async with async_session_factory() as session:
            async with session.begin():
                for name in ("one", "two"):
                    repo = Repository(name=f"reuse-{name}", path=f"/reuse/{name}")
                    session.add(repo)
                    await session.flush()
                    repos.append(repo.id)
                    file = File(repository_id=repo.id, path="src/a.py", hash="h", size_bytes=1)
                    session.add(file)
                    await session.flush()
                    session.add(FileChunk(file_id=file.id, chunk_index=0, content="def reuse(): pass",
                                          start_line=1, end_line=1))
        with (
            patch.object(backfill, "get_embedding_config", return_value=config),
            patch.object(backfill, "get_embedding_provider", return_value=provider),
        ):
            first = await backfill.regenerate_embeddings(repos[0])
            second = await backfill.regenerate_embeddings(repos[1])
            third = await backfill.regenerate_embeddings(repos[1])
        assert (first.regenerated, first.reused) == (1, 0)
        assert (second.regenerated, second.reused) == (1, 1)
        assert third.regenerated == 0
        assert provider.embed_batch.await_count == 1
        async with async_session_factory() as session:
            rows = (await session.execute(
                select(Embedding.entity_id, FileChunk.id)
                .join(FileChunk, FileChunk.embedding_id == Embedding.id)
                .where(Embedding.model == "reuse-test"))).all()
        assert len(rows) == 2 and all(owner == chunk for owner, chunk in rows)
    finally:
        async with async_session_factory() as session:
            async with session.begin():
                await session.execute(delete(Repository).where(Repository.path.like("/reuse/%")))
                await session.execute(delete(Embedding).where(Embedding.model == "reuse-test"))


@pytest.mark.asyncio
async def test_small_vectors_get_an_index_that_works_when_built_empty():
    from brain.database import migrations
    from brain.database.session import async_engine, init_db

    try:
        await init_db()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {type(exc).__name__}")
    async with async_engine.connect() as conn:
        outer = await conn.begin()
        try:
            await conn.execute(text("CREATE TEMP TABLE embeddings (embedding vector(3), dimension int)"))
            await conn.execute(text(
                "CREATE INDEX idx_embeddings_vector_cosine ON embeddings USING ivfflat (embedding vector_cosine_ops)"))
            await migrations._create_pgvector_index(conn, 3, "vector_cosine_ops")
            await conn.execute(text(
                "INSERT INTO embeddings SELECT ARRAY[cos(i/50.0), sin(i/50.0), 0.1]::vector, 3 "
                "FROM generate_series(1, 300) i"))
            indexes = (await conn.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname LIKE 'pg_temp%' "
                "AND tablename = 'embeddings'"))).all()
            assert [row.indexname for row in indexes] == ["idx_embeddings_vector_hnsw"]
            assert "USING hnsw" in indexes[0].indexdef
            await conn.execute(text("SET LOCAL enable_seqscan = off"))
            query = ("SELECT dimension FROM embeddings WHERE embedding IS NOT NULL AND dimension = 3 "
                     "ORDER BY embedding <=> '[1,0,0.1]' LIMIT 10")
            plan = "\n".join((await conn.execute(text("EXPLAIN " + query))).scalars())
            assert "idx_embeddings_vector_hnsw" in plan
            assert len((await conn.execute(text(query))).all()) == 10
        finally:
            await outer.rollback()
