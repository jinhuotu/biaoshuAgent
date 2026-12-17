"""公共模型客户端回归。用 HTTP 传输替身和内存缓存核对请求次数及输入顺序。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from api.services.ai.llm import LLMClient
from api.services.knowledge.embeddings import EmbeddingClient
from api.services.models import runtime
from common import redis_tools
from common.errors import AppError

BASE = "https://test.invalid/v1"
KEY = "fixture-private-key"
MESSAGES = [{"role": "user", "content": "问题"}]


@pytest.fixture
def http(monkeypatch):
    calls = []
    responses = []

    async def send(transport, request):
        calls.append(request)
        if not responses:
            pytest.fail("模型请求次数超过预期")
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return SimpleNamespace(calls=calls, responses=responses, sleep=sleep)


@pytest.fixture
def cache(monkeypatch):
    values = {}
    redis = Mock()
    redis.mget = AsyncMock(side_effect=lambda keys: [values.get(k) for k in keys])
    pipe = redis.pipeline.return_value
    pipe.set.side_effect = lambda key, raw, ex: values.update({key: raw})
    pipe.execute = AsyncMock()
    monkeypatch.setattr(redis_tools, "get_redis", lambda: redis)
    return SimpleNamespace(values=values, redis=redis, pipe=pipe)


def embedding(**kw):
    return EmbeddingClient(api_key=KEY, model="example", **{"api_base": BASE, "dim": 2, **kw})


def llm(model="example"):
    return LLMClient(api_base=BASE, api_key=KEY, model=model)


def vectors(*items):
    return httpx.Response(
        200, json={"data": [{"index": i, "embedding": v} for i, v in enumerate(items)]}
    )


def stream(*frames):
    return httpx.Response(
        200,
        text="".join(f"data: {frame}\n\n" for frame in frames),
        headers={"content-type": "text/event-stream"},
    )


async def test_cache_write_failure_does_not_repeat_paid_call(cache, http):
    cache.pipe.execute.side_effect = ConnectionError("redis down")
    http.responses.append(vectors([1, 2]))
    assert await embedding().embed_query("内容") == [1.0, 2.0]
    assert len(http.calls) == 1


async def test_batch_normalizes_once_and_preserves_order(cache, http):
    client = embedding(max_chars=256)
    http.responses.append(vectors([1, 2]))
    await client.embed_query("命中")
    http.responses.append(
        httpx.Response(
            200,
            json={"data": [{"index": 1, "embedding": [5, 6]}, {"index": 0, "embedding": [3, 4]}]},
        )
    )
    out = await client.embed_documents([" 命中 ", "甲" * 257, "乙", "命中", "甲" * 256])
    assert out == [[1, 2], [3, 4], [5, 6], [1, 2], [3, 4]]
    assert out[0] is not out[3] and out[1] is not out[4]
    assert json.loads(http.calls[1].content)["input"] == ["甲" * 256, "乙"]
    assert await client.embed_documents(["乙", "命中"]) == [[5, 6], [1, 2]]


async def test_cache_read_failure_and_corrupt_vectors_are_misses(cache, http):
    cache.redis.mget.side_effect = ConnectionError("offline")
    http.responses.append(vectors([1, 2]))
    assert await embedding().embed_query("问题") == [1, 2]
    cache.redis.mget.side_effect = None
    cache.redis.mget.return_value = ["[1,2]", "[NaN,2]", "[]", "[1]", "not-json", "[true,2]"]
    http.responses.append(vectors([3, 4], [5, 6], [7, 8], [9, 10], [11, 12]))
    assert await embedding().embed_documents(list("abcdef")) == [
        [1, 2],
        [3, 4],
        [5, 6],
        [7, 8],
        [9, 10],
        [11, 12],
    ]
    assert json.loads(http.calls[-1].content)["input"] == list("bcdef")


async def test_same_name_models_do_not_share_vectors_across_endpoints_or_dimensions(cache, http):
    http.responses.extend([vectors([1, 2]), vectors([3, 4]), vectors([5, 6, 7])])
    assert await embedding().embed_query("测试") == [1, 2]
    assert await embedding(api_base="https://other.invalid/v1").embed_query("测试") == [3, 4]
    assert await embedding(dim=3).embed_query("测试") == [5, 6, 7]
    assert len(cache.values) == 3
    assert all(KEY not in key and "测试" not in key for key in cache.values)


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
async def test_embedding_http_error_never_replays_or_changes_dimensions(cache, http, status):
    http.responses.extend([httpx.Response(status, text="request 400 " + KEY)] * 4)
    client = embedding()
    with pytest.raises(AppError) as caught:
        await client.embed_documents(["甲", "乙"])
    assert len(http.calls) == 1
    assert KEY not in caught.value.msg
    assert not cache.values
    http.responses[:] = [vectors([1, 2])]
    await client.embed_query("丙")
    assert json.loads(http.calls[-1].content)["dimensions"] == 2


async def test_dimensions_and_single_input_fallback_is_bounded(cache, http):
    http.responses.extend(
        [
            httpx.Response(400, json={"error": {"message": "unsupported dimensions"}}),
            httpx.Response(400, text="batch unsupported"),
            vectors([1, 2]),
            vectors([3, 4]),
            vectors([5, 6]),
        ]
    )
    client = embedding()
    assert await client.embed_documents(["a", "b"]) == [[1, 2], [3, 4]]
    assert await client.embed_query("c") == [5, 6]
    bodies = [json.loads(r.content) for r in http.calls]
    assert [p.get("dimensions") for p in bodies] == [2, None, None, None, None]
    assert [p["input"] for p in bodies] == [["a", "b"], ["a", "b"], ["a"], ["b"], ["c"]]


@pytest.mark.parametrize(
    "data",
    [
        [{"index": 0, "embedding": [1, 2]}, {"index": 0, "embedding": [3, 4]}],
        [{"index": 0, "embedding": [1, 2]}, {"index": 2, "embedding": [3, 4]}],
        [{"embedding": []}, {"embedding": []}],
        [{"embedding": [1, 2]}, {"embedding": [3]}],
        [{"embedding": [1, 2]}, {"embedding": ["NaN", 1]}],
        [{"embedding": [1, 2]}, {}],
        [None, None],
    ],
)
async def test_invalid_vectors_never_reach_cache_or_trigger_new_calls(cache, http, data):
    http.responses.append(httpx.Response(200, json={"data": data}))
    with pytest.raises(AppError) as caught:
        await embedding().embed_documents(["甲", "乙"])
    assert caught.value.status_code == 502 and len(http.calls) == 1
    assert not cache.values


async def test_gateway_native_dimension_is_not_cached_as_requested_dimension(cache, http):
    client = embedding(dim=2)
    http.responses.append(vectors([1, 2, 3]))
    assert await client.embed_query("甲") == [1, 2, 3]
    assert client.dim == 3 and not cache.values


async def test_cached_and_fresh_dimensions_must_match(cache, http):
    client = embedding()
    http.responses.extend([vectors([1, 2]), vectors([3, 4, 5])])
    await client.embed_query("甲")
    with pytest.raises(AppError) as caught:
        await client.embed_documents(["甲", "乙"])
    assert caught.value.status_code == 502 and len(cache.values) == 1
    assert client.dim == 2


async def test_inconsistent_dimensions_across_batches_do_not_pollute_cache(cache, http):
    http.responses.extend([vectors([1, 2]), vectors([1, 2, 3])])
    with pytest.raises(AppError):
        await embedding(batch_size=1).embed_documents(["a", "b"])
    assert not cache.values


@pytest.mark.parametrize("action", ["tools", "embed", "stream", "image"])
@pytest.mark.parametrize(
    ("error", "status", "attempts"),
    [(httpx.ConnectTimeout, 503, 3), (httpx.ReadTimeout, 504, 1), (httpx.PoolTimeout, 503, 1)],
)
async def test_only_connection_setup_is_retried(cache, http, action, error, status, attempts):
    http.responses.extend(error("timeout") for _ in range(3))
    client = llm()
    with pytest.raises(AppError) as caught:
        if action == "tools":
            await client.complete_message(MESSAGES, tools=[{"type": "function"}])
        elif action == "embed":
            await embedding().embed_query("question")
        elif action == "image":
            await client.generate_image("question")
        else:
            await client.complete(MESSAGES)
    assert caught.value.status_code == status
    assert len(http.calls) == attempts and http.sleep.await_count == attempts - 1


@pytest.mark.parametrize("last", ['{"error":{"message":"gateway"}}', "bad json", ""])
async def test_interrupted_sse_cannot_finish_or_replay(http, last):
    http.responses.append(stream('{"choices":[{"delta":{"content":"片段"}}]}', last))
    received = []
    with pytest.raises(AppError) as caught:
        async for delta in llm().stream_chat(MESSAGES):
            received.append(delta)
    assert caught.value.status_code == 502 and received == ["片段"] and len(http.calls) == 1


@pytest.mark.parametrize("end", ["[DONE]", '{"choices":[{"finish_reason":"stop","delta":{}}]}'])
async def test_stream_options_and_compatible_end_markers(http, end):
    http.responses.extend(
        [
            httpx.Response(400, text="thinking unsupported"),
            stream('{"choices":[{"delta":{"content":"回答"}}]}', end),
        ]
    )
    assert await llm("qwen").complete(MESSAGES, response_format={"type": "json_object"}) == "回答"
    one, two = [json.loads(r.content) for r in http.calls]
    assert one["thinking"] == {"type": "disabled"}
    assert two == {
        key: value
        for key, value in one.items()
        if key not in {"thinking", "enable_thinking", "chat_template_kwargs"}
    }


async def test_tool_response_stays_compatible(http):
    tool = {"type": "function", "function": {"name": "lookup"}}
    http.responses.append(
        httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": None, "tool_calls": [{"id": "t1", **tool}]}}]
            },
        )
    )
    result = await llm().complete_message(MESSAGES, tools=[tool])
    assert result == {
        "content": "",
        "reasoning": "",
        "tool_calls": [{"id": "t1", "name": "lookup", "arguments": "{}"}],
    }
    assert json.loads(http.calls[0].content)["tool_choice"] == "auto"


@pytest.mark.parametrize(
    "body", [{"error": {"message": "bad"}}, {"choices": []}, {"choices": [None]}]
)
async def test_invalid_tool_reply_is_a_model_error(http, body):
    http.responses.append(httpx.Response(200, json=body))
    with pytest.raises(AppError) as caught:
        await llm().complete_message(MESSAGES)
    assert caught.value.status_code == 502 and len(http.calls) == 1


async def test_model_settings_supply_embedding_timeout(monkeypatch, http, cache):
    cfg = SimpleNamespace(
        public_id="emb1",
        api_base=BASE,
        api_key=KEY,
        model_name="example",
        timeout_seconds=47,
        embedding_dim=2,
    )
    monkeypatch.setattr(
        runtime.model_configs, "resolve_active_embedding", AsyncMock(return_value=cfg)
    )
    http.responses.append(vectors([1, 2]))
    client = await runtime.build_embedding_client(Mock())
    await client.embed_query("query")
    assert http.calls[0].extensions["timeout"]["read"] == 47


async def test_explicit_model_avoids_unneeded_database_lookups(monkeypatch):
    cfg = SimpleNamespace(enabled=True, kind="llm", model_name="example", model_type="text_chat")
    monkeypatch.setattr(runtime.model_configs, "get_by_public_id", AsyncMock(return_value=cfg))
    active = AsyncMock(return_value=None)
    first = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime.model_configs, "resolve_active_llm", active)
    monkeypatch.setattr(runtime.model_configs, "resolve_first_enabled_llm", first)
    assert await runtime.resolve_chat_model_config(Mock(), "fast", model_id="selected") == cfg
    active.assert_not_awaited()
    first.assert_not_awaited()


@pytest.mark.parametrize("args", [{"城市": "北京"}, '{"城市":"北京"}'])
async def test_standard_tool_arguments_are_json_objects(http, args):
    call = {"id": "t1", "function": {"name": "lookup", "arguments": args}}
    message = {"tool_calls": [call]}
    http.responses.append(httpx.Response(200, json={"choices": [{"message": message}]}))
    result = await llm().complete_message(MESSAGES)
    assert json.loads(result["tool_calls"][0]["arguments"]) == {"城市": "北京"}
    if isinstance(args, str):
        assert result["tool_calls"][0]["arguments"] == args


@pytest.mark.parametrize(
    "calls",
    [
        {},
        [None],
        [{"function": {"name": " "}}],
        [{"function": {"name": "lookup", "arguments": KEY}}],
        [{"function": {"name": "lookup", "arguments": "[]"}}],
        [{"function": {"name": "lookup", "arguments": '{"count": NaN}'}}],
    ],
)
async def test_malformed_tool_calls_fail_before_execution(http, calls):
    message = {"tool_calls": calls}
    http.responses.append(httpx.Response(200, json={"choices": [{"message": message}]}))
    with pytest.raises(AppError) as caught:
        await llm().complete_message(MESSAGES)
    assert caught.value.status_code == 502 and KEY not in caught.value.msg
    assert len(http.calls) == 1


async def test_json_instead_of_sse_does_not_repeat_successful_request(http):
    message = {"content": "回答"}
    http.responses.append(httpx.Response(200, json={"choices": [{"message": message}]}))
    assert await llm().complete(MESSAGES) == "回答"
    assert len(http.calls) == 1


async def test_empty_finished_stream_falls_back_once_with_same_output_format(http):
    message = {"content": '{"ok":true}'}
    http.responses.extend(
        [
            stream("[DONE]"),
            httpx.Response(200, json={"choices": [{"message": message}]}),
        ]
    )
    fmt = {"type": "json_object"}
    assert await llm().complete(MESSAGES, response_format=fmt) == '{"ok":true}'
    first, second = [json.loads(r.content) for r in http.calls]
    assert first["stream"] is True and first["response_format"] == fmt
    assert second == {**first, "stream": False}


async def test_cancelled_request_is_not_retried(http):
    http.responses.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await llm().complete(MESSAGES)
    assert len(http.calls) == 1
    http.sleep.assert_not_awaited()


async def test_chat_gateway_error_keeps_status_without_echoing_key(http):
    http.responses.append(httpx.Response(429, text="limit reached for " + KEY))
    with pytest.raises(AppError) as caught:
        await llm().complete(MESSAGES)
    assert "429" in caught.value.msg and KEY not in caught.value.msg
    assert len(http.calls) == 1


async def test_redis_lock_checks_ownership_on_renew_and_release(cache):
    cache.redis.set = AsyncMock(return_value=True)
    cache.redis.eval = AsyncMock(side_effect=[0, 0])
    lock = redis_tools.SessionLock("s1", ttl_seconds=23)
    assert await lock.acquire()
    cache.redis.set.assert_awaited_once_with("lock:chat:session:s1", lock.token, nx=True, ex=23)
    assert not await lock.renew()
    await lock.release()
    await lock.release()
    renew, release = cache.redis.eval.await_args_list
    assert renew.args[1:] == (1, "lock:chat:session:s1", lock.token, "23")
    assert release.args[1:] == (1, "lock:chat:session:s1", lock.token)
    cache.redis.delete.assert_not_called()


async def test_missing_model_uses_vision_before_generic_fallback(monkeypatch):
    db = Mock()
    missing = AsyncMock(side_effect=AppError(status_code=404))
    text = SimpleNamespace(enabled=True, kind="llm", model_name="text", model_type="text_chat")
    vision = SimpleNamespace(
        enabled=True, kind="llm", model_name="vl", model_type="multimodal_vision"
    )
    first = AsyncMock(return_value=vision)
    monkeypatch.setattr(runtime.model_configs, "get_by_public_id", missing)
    monkeypatch.setattr(runtime.model_configs, "resolve_active_llm", AsyncMock(return_value=text))
    monkeypatch.setattr(runtime.model_configs, "resolve_first_enabled_llm", first)
    chosen = await runtime.resolve_chat_model_config(db, model_id="gone", require_vision=True)
    assert chosen is vision
    first.assert_awaited_once_with(db, model_type="multimodal_vision")


async def test_model_lookup_failure_does_not_silently_switch_models(monkeypatch):
    failed = AsyncMock(side_effect=AppError(status_code=503))
    active = AsyncMock()
    monkeypatch.setattr(runtime.model_configs, "get_by_public_id", failed)
    monkeypatch.setattr(runtime.model_configs, "resolve_active_llm", active)
    with pytest.raises(AppError) as caught:
        await runtime.resolve_chat_model_config(Mock(), model_id="preferred")
    assert caught.value.status_code == 503
    active.assert_not_awaited()
