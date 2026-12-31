"""A retired embedding model must stop repair work instead of being retried per chunk."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import brain.workers.tasks.jobs as worker_tasks
from brain.embeddings import backfill
from brain.indexers.reliability import embed_chunks
from brain.llm.providers.base import EmbeddingProviderUnavailableError
from brain.llm.providers.openai_compatible import OpenAICompatibleEmbeddingProvider


def _pending(count):
    return [backfill.PendingChunk(i, "x" * 4000, f"f{i}.py", None) for i in range(count)]


def _regenerate(provider, count=40):
    with (
        patch.object(backfill, "get_embedding_config", return_value=SimpleNamespace()),
        patch.object(backfill, "get_embedding_provider", return_value=provider),
        patch.object(backfill, "_chunks_needing_regeneration", AsyncMock(return_value=_pending(count))),
        patch.object(backfill, "_chunks_by_content", AsyncMock(return_value={})),
        patch.object(backfill, "_replace_chunk_embedding", AsyncMock(return_value=True)),
    ):
        return asyncio.run(backfill.regenerate_embeddings(1))


@pytest.mark.parametrize("status,unavailable", [(401, True), (404, True), (410, True), (400, False), (422, False)])
def test_provider_separates_dead_endpoint_from_bad_input(monkeypatch, status, unavailable):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": "no"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda: client(transport=httpx.MockTransport(handler)))
    provider = OpenAICompatibleEmbeddingProvider(
        base_url="http://embed.test/v1", api_key="k", model="retired", dimension=4)
    with pytest.raises(EmbeddingProviderUnavailableError if unavailable else httpx.HTTPStatusError):
        asyncio.run(provider.embed("text"))
    assert len(calls) == 1


def test_backfill_stops_after_one_call_when_model_is_retired():
    gone = EmbeddingProviderUnavailableError("HTTP 410")
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=gone), embed=AsyncMock(side_effect=gone))
    result = _regenerate(provider)
    assert provider.embed_batch.await_count == 1
    provider.embed.assert_not_awaited()
    assert (result.failed, result.unattempted) == (0, 40)
    assert result.to_dict()["provider_error"] == "HTTP 410"


def test_backfill_stops_when_every_chunk_keeps_failing():
    broken = RuntimeError("400 DEGRADED function cannot be invoked")
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=broken), embed=AsyncMock(side_effect=broken))
    result = _regenerate(provider)
    assert provider.embed_batch.await_count == 1
    assert (result.failed, result.unattempted) == (8, 32)
    assert "DEGRADED" in result.provider_error


def test_one_bad_chunk_still_uses_shorter_text_and_does_not_stop():
    async def embed(text, **_):
        if len(text) > 1024:
            raise RuntimeError("500")
        return [0.1]

    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=RuntimeError("500")), embed=embed)
    result = _regenerate(provider, count=20)
    assert (result.regenerated, result.failed, result.provider_error) == (20, 0, None)
    assert "provider_error" not in result.to_dict()


def test_silent_timeout_is_still_reported_as_an_outage():
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=TimeoutError()), embed=AsyncMock(side_effect=TimeoutError()))
    report = _regenerate(provider).to_dict()
    assert (report["provider_error"], report["failed"], report["unattempted"]) == ("TimeoutError", 8, 32)


def test_chunk_that_hits_the_outage_counts_as_failed():
    provider = SimpleNamespace(
        embed_batch=AsyncMock(side_effect=RuntimeError("500")),
        embed=AsyncMock(side_effect=[[0.1], EmbeddingProviderUnavailableError("HTTP 410")]))
    result = _regenerate(provider, count=3)
    assert (result.regenerated, result.failed, result.unattempted) == (1, 1, 1)


def test_failed_single_chunk_is_reported_once():
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=RuntimeError("500")),
                               embed=AsyncMock(side_effect=[RuntimeError("bad"), [1.0]]))
    failures = []

    async def run():
        chunks = [{"content": "a", "chunk_index": i} for i in range(2)]
        return await embed_chunks(provider, chunks, asyncio.Semaphore(1), lambda *a: failures.append(a[::2]))

    assert asyncio.run(run()) == [[], [1.0]]
    assert failures == [("embedding_batch", None), ("embedding", 0)]


def test_run_of_bad_inputs_does_not_stop_a_healthy_provider():
    calls = []

    async def embed(text, **_):
        calls.append(text)
        if text.startswith("x"):
            raise RuntimeError("400 bad input")
        return [0.1]

    async def embed_batch(texts, **_):
        return [await embed(text) for text in texts]

    pending = _pending(8) + [backfill.PendingChunk(8, "good", "g.py", None)]
    with patch(f"{__name__}._pending", return_value=pending):
        result = _regenerate(SimpleNamespace(embed=embed, embed_batch=embed_batch))
    assert (result.regenerated, result.failed, result.unattempted) == (1, 8, 0)
    assert result.provider_error is None and "health check" in calls


def test_provider_dying_during_single_fallback_keeps_earlier_vectors():
    provider = SimpleNamespace(
        embed_batch=AsyncMock(side_effect=[[[1.0], [2.0]], TimeoutError()]),
        embed=AsyncMock(side_effect=[[3.0], EmbeddingProviderUnavailableError("HTTP 410")]))
    failures = []

    async def run():
        chunks = [{"content": "a", "chunk_index": i} for i in range(6)]
        with patch("brain.indexers.reliability.settings", SimpleNamespace(INDEX_EMBEDDING_BATCH_SIZE=2)):
            return await embed_chunks(provider, chunks, asyncio.Semaphore(1), lambda *a: failures.append(a))

    assert asyncio.run(run()) == [[1.0], [2.0], [3.0], [], [], []]
    assert provider.embed.await_count == 2
    assert [f[0] for f in failures] == ["embedding_batch", "embedding"]


def test_indexing_keeps_text_without_per_chunk_retries():
    gone = EmbeddingProviderUnavailableError("HTTP 410")
    provider = SimpleNamespace(embed_batch=AsyncMock(side_effect=gone), embed=AsyncMock())
    failures = []

    async def run():
        chunks = [{"content": "a", "chunk_index": i} for i in range(200)]
        return await embed_chunks(provider, chunks, asyncio.Semaphore(1), lambda *a: failures.append(a))

    assert asyncio.run(run()) == [[] for _ in range(200)]
    assert provider.embed_batch.await_count == 1 and len(failures) == 1
    provider.embed.assert_not_awaited()


def test_self_healing_does_not_reindex_the_rest_when_provider_is_down(tmp_path):
    repos = [SimpleNamespace(id=i, path=str(tmp_path)) for i in range(3)]
    states = [{"status": "current"}, {"status": "current"}, {"status": "behind"}]
    indexer = SimpleNamespace(index_repository=AsyncMock(side_effect=[repos[0], repos[2]]))
    inventory = SimpleNamespace(to_dict=lambda: {"missing_embeddings": 5})
    repair = backfill.BackfillResult(failed=5, provider_error="HTTP 410")
    with (
        patch.object(worker_tasks, "FileIndexer", return_value=indexer),
        patch.object(worker_tasks, "list_all_repositories", AsyncMock(return_value=repos)),
        patch.object(worker_tasks, "assess_repository_freshness", AsyncMock(side_effect=states)),
        patch.object(worker_tasks, "collect_embedding_inventory", AsyncMock(return_value=inventory)),
        patch.object(worker_tasks, "backfill_embeddings", AsyncMock(return_value=repair)),
    ):
        result = asyncio.run(worker_tasks.auto_heal_stale_repositories())
    assert indexer.index_repository.await_count == 2  # changed source is still indexed
    assert result["skipped"] == [{"path": str(tmp_path), "reason": "embedding_provider_unavailable"}]


def test_self_healing_resumes_after_the_provider_recovers(tmp_path):
    repos = [SimpleNamespace(id=i, path=str(tmp_path)) for i in range(3)]
    states = [{"status": "current"}, {"status": "behind"}, {"status": "current"}]
    indexer = SimpleNamespace(index_repository=AsyncMock(side_effect=repos))
    inventory = SimpleNamespace(to_dict=lambda: {"missing_embeddings": 5})
    repairs = [backfill.BackfillResult(provider_error="HTTP 503"), backfill.BackfillResult(regenerated=5),
               backfill.BackfillResult(regenerated=5)]
    with (
        patch.object(worker_tasks, "FileIndexer", return_value=indexer),
        patch.object(worker_tasks, "list_all_repositories", AsyncMock(return_value=repos)),
        patch.object(worker_tasks, "assess_repository_freshness", AsyncMock(side_effect=states)),
        patch.object(worker_tasks, "collect_embedding_inventory", AsyncMock(return_value=inventory)),
        patch.object(worker_tasks, "backfill_embeddings", AsyncMock(side_effect=repairs)),
    ):
        result = asyncio.run(worker_tasks.auto_heal_stale_repositories())
    assert len(result["healed"]) == 3 and result["skipped"] == []
