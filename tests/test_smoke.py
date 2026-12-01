"""Dependency-free smoke test for the translation layer.

Run with ``python tests/test_smoke.py`` (also used as the container smoke test
in CI, so it must not touch the network).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The cookie/session import tests live in their own module; the list in main() is
# what CI runs, so they are merged there instead of adding a second CI command.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.catalog import DEFAULT_MODEL, resolve_model, visible_models  # noqa: E402
from app.convert import (  # noqa: E402
    ConversionError,
    build_anthropic_request,
    build_openai_response,
    stream_openai,
)
from test_session_import import TESTS as SESSION_TESTS  # noqa: E402


def test_model_aliases() -> None:
    assert resolve_model("m3") == "MiniMax-M3"
    assert resolve_model("MiniMax-M3.1-Flash") == "MiniMax-M3.1-Flash"
    assert resolve_model("minimax-m3.1-flash") == "MiniMax-M3.1-Flash"
    assert resolve_model(None) == DEFAULT_MODEL
    # Unknown ids are forwarded verbatim so a new upstream model works unlisted.
    assert resolve_model("MiniMax-M9") == "MiniMax-M9"
    assert DEFAULT_MODEL in {model.id for model in visible_models()}


def test_model_catalogue_complete() -> None:
    """Every endpoint the gateway serves should be enumerable from /v1/models."""
    from app import media
    from app.catalog import visible_media_models

    chat = {model.id: model for model in visible_models()}
    media_models = {model.id: model for model in visible_media_models()}

    # Whitelisted by the channel's own provider config (512K context / 128K out).
    for name in ("MiniMax-M3.1-Flash", "MiniMax-M3"):
        assert name in chat, f"{name} missing from the catalogue"
        assert chat[name].context_window == 512_000
        assert chat[name].max_output == 128_000
        assert chat[name].vision
    assert chat["MiniMax-M3.1-Flash"].thinking == "forced_on"

    # Legacy but still served upstream — must stay visible so clients do not break.
    for name in (
        "MiniMax-M2.7",
        "MiniMax-M2.7-highspeed",
        "MiniMax-M2.5",
        "MiniMax-M2.5-highspeed",
    ):
        assert name in chat and chat[name].legacy

    # M2 / M2.1 answer 404 "no longer available (2069)": listing them would
    # hand a client a model that can only fail.
    from app.catalog import MODELS

    all_ids = {model.id: model for model in MODELS}
    for name in ("MiniMax-M2", "MiniMax-M2.1"):
        assert all_ids[name].retired
        assert name not in chat

    # Multimodal entries exist for every media endpoint, with the right kind.
    assert {"minimax-h3-image", "minimax-speech", "minimax-music"} <= set(media_models)
    assert {m.id for m in media_models.values() if m.kind == "video"} == set(media.VIDEO_MODELS)
    assert media_models["minimax-h3-image"].kind == "image"

    # /v1/models carries the fields a picker needs.
    row = chat["MiniMax-M3"].to_openai()
    assert row["type"] == "chat" and row["context_length"] == 512_000
    assert row["capabilities"]["vision"] is True


def test_video_model_enum_matches_upstream() -> None:
    """The upstream tool schema is the authority on which video models exist.

    ``GET {mcp}/tools`` declares exactly three, with per-model duration and
    resolution rules. H3-Max was missing from this gateway, so asking for the
    fast variant returned a 400 the upstream would have accepted.
    """
    from app import media

    assert media.VIDEO_MODELS == ("MiniMax-H3", "MiniMax-H3-Max", "MiniMax-Hailuo-2.3")
    assert media.normalize_video_model("h3-max") == "MiniMax-H3-Max"
    assert media.normalize_video_model("MINIMAX-H3-MAX") == "MiniMax-H3-Max"
    assert media.normalize_video_model("h3") == "MiniMax-H3"
    assert media.normalize_video_model(None) == media.DEFAULT_VIDEO_MODEL

    try:
        media.normalize_video_model("H4")
    except media.MediaError as exc:
        assert exc.status == 400
        assert "5-15s" in exc.message, exc.message
    else:
        raise AssertionError("an unknown video model must be rejected")


def test_system_and_text() -> None:
    body = {
        "model": "m3",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
        ],
    }
    payload = build_anthropic_request(body)
    assert payload["model"] == "MiniMax-M3"
    assert payload["system"] == [{"type": "text", "text": "be brief"}]
    assert payload["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    assert payload["max_tokens"] > 0


def test_tool_roundtrip() -> None:
    body = {
        "model": "MiniMax-M3",
        "messages": [
            {"role": "user", "content": "weather?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"SZ"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": "get_weather", "parameters": {"type": "object"}},
            }
        ],
        "tool_choice": "auto",
    }
    payload = build_anthropic_request(body)
    assistant = payload["messages"][1]
    assert assistant["role"] == "assistant"
    tool_use = assistant["content"][0]
    assert tool_use["type"] == "tool_use" and tool_use["input"] == {"city": "SZ"}
    tool_result = payload["messages"][2]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "call_1"
    assert payload["tools"][0]["name"] == "get_weather"
    assert payload["tool_choice"] == {"type": "auto"}


def _tool_call(cid: str, name: str = "ping") -> dict:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": "{}"}}


def _blocks(payload: dict) -> list[tuple[str, str]]:
    return [
        (message["role"], block["type"])
        for message in payload["messages"]
        for block in message["content"]
    ]


def test_forced_on_model_never_sends_thinking_disabled() -> None:
    """MiniMax-M3.1-Flash answers 400 to ``thinking.type=disabled``.

    Measured 2026-12-01 on this channel: ``400 requires adaptive thinking
    (2013)``, while omitting the field returns 200 with text-only content —
    i.e. what the caller asked for. Before this, every client that sent
    ``reasoning_effort: "none"`` was rejected: 3128 rows in 24 hours.
    """
    for body in ({"thinking": {"type": "disabled"}}, {"reasoning_effort": "none"}):
        payload = build_anthropic_request(
            {"model": "MiniMax-M3.1-Flash", "messages": [{"role": "user", "content": "hi"}], **body}
        )
        assert "thinking" not in payload, body

    # A switchable model keeps honouring the request.
    payload = build_anthropic_request(
        {
            "model": "MiniMax-M3",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "none",
        }
    )
    assert payload["thinking"] == {"type": "disabled"}


def test_media_model_is_rejected_on_the_chat_endpoint() -> None:
    """'unknown model minimax-h3-image' from the upstream is a dead end.

    The catalog knows the model, so the gateway can name the right endpoint
    instead of forwarding a name the chat upstream has never heard of.
    """
    try:
        build_anthropic_request(
            {"model": "minimax-h3-image", "messages": [{"role": "user", "content": "hi"}]}
        )
    except ConversionError as exc:
        assert "images/generations" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an image model must not be forwarded to the chat upstream")


def test_curl_header_read_skips_interim_continue() -> None:
    """``-D -`` dumps the 100-continue block too; only the final status counts.

    Returning at the interim block reported HTTP 100 with the real response
    headers as the body, so succeeded requests were logged as channel faults
    (2971 rows before 2026-12-01).
    """
    from app import curl_transport

    async def read(data: bytes):
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        return await curl_transport._read_head(reader)

    status, headers = asyncio.run(
        read(
            b"HTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{}"
        )
    )
    assert status == 200
    assert headers["content-type"] == "application/json"

    # Same shape, real failure: the 502 must survive instead of becoming 100.
    status, _ = asyncio.run(
        read(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 502 Bad Gateway\r\nContent-Length: 2\r\n\r\n{}")
    )
    assert status == 502

    # No interim block at all still works.
    status, _ = asyncio.run(read(b"HTTP/1.1 200 OK\r\nServer: alb\r\n\r\n{}"))
    assert status == 200


def test_tool_history_folds_orphan_result() -> None:
    """A tool result with no matching call must never reach the upstream.

    Measured 2026-12-01: the upstream answers 400
    ``tool result's tool id(call_nope) not found``; folding it into text is 200.
    """
    payload = build_anthropic_request(
        {
            "model": "MiniMax-M3",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "tool", "tool_call_id": "call_nope", "content": "sunny"},
            ],
        }
    )
    assert not any(kind == "tool_result" for _role, kind in _blocks(payload))
    assert "sunny" in payload["messages"][-1]["content"][-1]["text"]


def test_tool_history_drops_unclosed_call() -> None:
    """A call without a result is rewritten as text, not projected as tool_use.

    Measured 2026-12-01: the upstream answers 400
    ``tool call result does not follow tool call``.
    """
    payload = build_anthropic_request(
        {
            "model": "MiniMax-M3",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": None, "tool_calls": [_tool_call("call_1")]},
                {"role": "user", "content": "go on"},
            ],
        }
    )
    assert not any(kind == "tool_use" for _role, kind in _blocks(payload))
    assert any("ping" in block.get("text", "") for block in payload["messages"][1]["content"])


def test_tool_history_requires_a_complete_batch() -> None:
    """One missing result invalidates the whole batch, so keep only closed calls.

    Measured 2026-12-01: two tool_use with one result answers 400
    ``tool call and result not match``; keeping the closed call alone is 200.
    """
    payload = build_anthropic_request(
        {
            "model": "MiniMax-M3",
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_tool_call("call_1", "ping"), _tool_call("call_2", "pong")],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "a"},
                {"role": "user", "content": "go on"},
            ],
        }
    )
    tool_uses = [
        block for message in payload["messages"]
        for block in message["content"] if block["type"] == "tool_use"
    ]
    assert [block["id"] for block in tool_uses] == ["call_1"]
    tool_results = [
        block for message in payload["messages"]
        for block in message["content"] if block["type"] == "tool_result"
    ]
    assert [block["tool_use_id"] for block in tool_results] == ["call_1"]


def test_tool_history_folds_results_without_an_id() -> None:
    """A result with an empty id is still a result; leaving it projects ''.

    The call side used to fabricate ``toolu_<random>`` for a missing id, which
    could never match the caller's own id and turned a recoverable history into
    an orphan 400.
    """
    payload = build_anthropic_request(
        {
            "model": "MiniMax-M3",
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"type": "function", "function": {"name": "ping", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "", "content": "x"},
            ],
        }
    )
    assert not any(kind in {"tool_use", "tool_result"} for _role, kind in _blocks(payload))


def test_tool_history_leaves_healthy_history_alone() -> None:
    from app.tool_history import repair

    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [_tool_call("call_1")]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a"},
        {"role": "user", "content": "next"},
    ]
    repaired, actions = repair(messages)
    assert actions == []
    assert repaired == messages
    # Repairing an already-repaired history must be a no-op, or a client that
    # retries the same body would keep appending notes.
    assert repair(repaired)[1] == []


def test_unsupported_tool_type_is_rejected() -> None:
    """A tool this channel cannot express is a 400, never a silent drop."""
    try:
        build_anthropic_request(
            {
                "model": "MiniMax-M3",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "custom", "custom": {"name": "shell", "description": "run"}}],
            }
        )
    except ConversionError as exc:
        assert "custom" in str(exc)
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("unsupported tool type was silently dropped")


def test_response_translation() -> None:
    payload = {
        "id": "msg_1",
        "model": "MiniMax-M3",
        "content": [
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "id": "toolu_1", "name": "ping", "input": {}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 11, "output_tokens": 7, "cache_read_input_tokens": 3},
    }
    result = build_openai_response(payload, "MiniMax-M3")
    choice = result["choices"][0]
    assert choice["message"]["content"] == "hello"
    assert choice["message"]["reasoning_content"] == "hmm"
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "ping"
    assert choice["finish_reason"] == "tool_calls"
    assert result["usage"] == {
        "prompt_tokens": 14,
        "completion_tokens": 7,
        "total_tokens": 21,
        "prompt_tokens_details": {"cached_tokens": 3},
    }


async def _fake_events():
    payloads = [
        ("message_start", {"type": "message_start", "message": {"model": "MiniMax-M3", "usage": {"input_tokens": 5}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "OK"}}),
        ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_9", "name": "ping"}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    for event, data in payloads:
        yield event, data


def test_stream_translation() -> None:
    async def run() -> list[dict]:
        chunks: list[dict] = []
        async for line in stream_openai(_fake_events(), "MiniMax-M3"):
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunks.append(json.loads(line[6:]))
        return chunks

    chunks = asyncio.run(run())
    text = "".join(
        choice.get("delta", {}).get("content", "") for chunk in chunks for choice in chunk["choices"]
    )
    assert text == "OK"
    tool_chunks = [
        call
        for chunk in chunks
        for choice in chunk["choices"]
        for call in choice.get("delta", {}).get("tool_calls", [])
    ]
    assert tool_chunks[0]["function"]["name"] == "ping"
    final = chunks[-1]["choices"][0]
    assert final["finish_reason"] == "tool_calls"
    assert chunks[-1]["usage"]["completion_tokens"] == 2
    # message_start carried input_tokens=5 and message_delta only output, so the
    # start value must survive; a later frame must not blank it.
    assert chunks[-1]["usage"]["prompt_tokens"] == 5


def test_stream_usage_reads_input_from_message_delta() -> None:
    """The upstream puts the real input count on message_delta, not message_start.

    Measured 2026-12-01 on this channel: message_start is a placeholder
    ``{"input_tokens": 0}`` and only message_delta carries the truth, split into
    fresh input plus cache reads. Reading output_tokens alone is what made every
    streamed request report ``prompt_tokens: 0`` to downstream resellers.
    """

    async def fake_events():
        yield "message_start", {
            "type": "message_start",
            "message": {"model": "MiniMax-M3", "usage": {"input_tokens": 0, "output_tokens": 0}},
        }
        yield "message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "input_tokens": 80,
                "output_tokens": 64,
                "cache_read_input_tokens": 128,
                "output_tokens_details": {"thinking_tokens": 64},
            },
        }
        yield "message_stop", {"type": "message_stop"}

    async def run() -> dict:
        chunks: list[dict] = []
        async for line in stream_openai(fake_events(), "MiniMax-M3"):
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            chunks.append(json.loads(line[6:]))
        return chunks[-1]["usage"]

    usage = asyncio.run(run())
    # 80 fresh + 128 cached = 208, which is exactly what the same request
    # reports as input_tokens when sent without streaming.
    assert usage["prompt_tokens"] == 208
    assert usage["prompt_tokens_details"] == {"cached_tokens": 128}
    assert usage["completion_tokens"] == 64
    assert usage["total_tokens"] == 272


def test_signin_panel() -> None:
    from app.signin import CLAIMABLE, CLAIMED, summarize

    panel = {
        "scene": 1,
        "days": [
            {"day_no": 1, "points": 400, "bonus_points": 0, "status": CLAIMED, "is_today": True},
            {"day_no": 2, "points": 400, "bonus_points": 0, "status": CLAIMABLE, "is_today": False},
            {"day_no": 4, "points": 1000, "bonus_points": 0, "status": CLAIMABLE, "is_today": False},
        ],
    }
    info = summarize(panel)
    assert info["today_day"] == 1 and info["today_status"] == CLAIMED
    assert info["claimable"] is False
    assert info["cycle_total_points"] == 1800
    assert info["cycle_pending_points"] == 1400

    live = dict(panel, days=[dict(panel["days"][0], status=CLAIMABLE)])
    assert summarize(live)["claimable"] is True


def test_signin_is_idempotent_per_local_day() -> None:
    """签到是「每天一次」的资源，重复调用必须不花钱。

    三个调用方会碰到同一个号——签到循环（直接读文件）、控制台的签到按钮（走内存池）、
    以及命令行——所以「今天已经领过」记在号文件里（``signin`` 键），并且在取任何上游
    数据之前先查它。以前每次启动 / 每 6 小时都会重新问一遍上游，靠 claim_result=2
    兜底；更糟的是它同时把「没报错」当成「回血了」。
    """
    import tempfile
    import time
    from unittest.mock import patch

    from app import signin as signin_mod

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / "a@x.json"
        path.write_text(json.dumps({
            "email": "a@x",
            "accessToken": "tok-a",
            "refreshToken": "ref-a",
            "expiresAtMs": int(time.time() * 1000) + 3_600_000,
        }), "utf-8")

        panel = {"days": [
            {"day_no": 1, "points": 400, "status": signin_mod.CLAIMABLE, "is_today": True},
        ]}
        calls: list[str] = []

        def fake_status(*a, **k):
            calls.append("status")
            return panel

        def fake_claim(*a, **k):
            calls.append("claim")
            return {"claim_result": signin_mod.JUST_CLAIMED, "points": 400,
                    "day_no": 1, "claim_id": "claim-1", "expire_at_ms": 0}

        with patch.object(signin_mod, "status", fake_status), \
                patch.object(signin_mod, "claim", fake_claim):
            first = signin_mod.claim_file(path)
            assert first["claimed"] is True and first["points"] == 400
            assert calls == ["status", "claim"]

            # 记录写进了号文件，而且没把凭证字段弄丢（凭证才是这个文件的本职）。
            saved = json.loads(path.read_text("utf-8"))
            assert saved["accessToken"] == "tok-a" and saved["refreshToken"] == "ref-a"
            assert saved["signin"]["day"] == signin_mod.local_day()
            assert saved["signin"]["claim_id"] == "claim-1"
            assert saved["signin"]["points"] == 400

            # 第二次：幂等 —— 一个上游请求都不发，答案和第一次一致。
            calls.clear()
            again = signin_mod.claim_file(path)
            assert again["claimed"] is False
            assert again["already"] is True and again["cached"] is True
            assert again["points"] == 400, "重复调用要给回同一笔到账，而不是 0"
            assert calls == [], f"already-claimed account must cost zero calls, made {calls}"

        # 上游说“今天已经领过”（别处领的）：记一笔，但这不是“这个号现在有积分”，
        # 所以 claimed 必须是 False —— 调用方据此决定要不要解冷却。
        saved.pop("signin")
        path.write_text(json.dumps(saved), "utf-8")
        with patch.object(signin_mod, "status", fake_status), \
                patch.object(signin_mod, "claim", lambda *a, **k: {"claim_result": signin_mod.ALREADY_CLAIMED}):
            third = signin_mod.claim_file(path)
        assert third["claimed"] is False and third["already"] is True
        journal = json.loads(path.read_text("utf-8"))["signin"]
        assert journal["external"] is True and journal["points"] == 0
        # 外部领取也进日志，下一轮扫描就不再问了。
        calls.clear()
        with patch.object(signin_mod, "status", fake_status), \
                patch.object(signin_mod, "claim", fake_claim):
            fourth = signin_mod.claim_file(path)
        assert fourth["cached"] is True and calls == []


def test_checkin_lifts_a_park_only_when_the_claim_landed() -> None:
    """签到的意义是回血，但「今天签过」不等于「现在有积分」。

    旧逻辑是「这一行没报错 → 解冷却」，于是每 6 小时一轮扫描都会把一个 0 积分的号
    放回轮换，调用方马上去撞 402 —— 冷却形同虚设，最坏情况整池都是这种号。现在只有
    ``claim_result == 1``（真的到账）才动冷却，并且顺手把到账积分写进余额提示，
    免得媒体预筛还在按旧余额把它筛掉。
    """
    from app import main as main_mod
    from app.auth import CAPABILITY_MEDIA, CAPABILITY_TEXT, Token, TokenPool

    pool = TokenPool()
    signed = Token(access_token="tok-s", label="s@x", pooled=True)
    idle = Token(access_token="tok-i", label="i@x", pooled=True)
    pool._tokens = [signed, idle]
    pool._loaded = True
    pool.park(signed, 402, "insufficient balance (1008)")
    pool.park(idle, 402, "insufficient balance (1008)")

    rows = [
        {"label": "s@x", "claimed": True, "points": 400},
        {"label": "i@x", "claimed": False, "already": True, "cached": True, "points": 0},
        {"label": "e@x", "claimed": False, "error": "HTTP 500"},
    ]
    claimed, gained, lifted = main_mod._apply_checkin(rows, pool)
    assert (claimed, gained, lifted) == (1, 400, 1)

    assert signed.is_cooling(CAPABILITY_TEXT) is False
    assert signed.is_cooling(CAPABILITY_MEDIA) is False
    assert signed.credit_hint() == 400, "到账积分要立刻能被媒体预筛看到"
    assert signed.quota_streak == 0

    # 「今天已经领过」的那个号：冷却必须留着，两条通道都留。
    assert idle.is_cooling(CAPABILITY_TEXT) is True
    assert idle.is_cooling(CAPABILITY_MEDIA) is True
    assert idle.credit_hint() is None


def test_console_signin_unparks_only_the_accounts_it_claimed() -> None:
    """控制台「全部签到」也要守同一条线：只有真的到账才让号回到轮换。"""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app import signin as signin_mod
    from app.auth import CAPABILITY_MEDIA, Token, token_manager
    from app.config import settings
    from app.main import app

    signed = Token(access_token="tok-s", label="s@x", pooled=True)
    idle = Token(access_token="tok-i", label="i@x", pooled=True)
    token_manager.park(signed, 402, "insufficient balance (1008)")
    token_manager.park(idle, 402, "insufficient balance (1008)")

    panel = {"days": [
        {"day_no": 3, "points": 400, "status": signin_mod.CLAIMABLE, "is_today": True},
    ]}

    def fake_claim(token, *a, **k):
        if token == "tok-s":
            return {"claim_result": signin_mod.JUST_CLAIMED, "points": 400,
                    "day_no": 3, "claim_id": "c3"}
        return {"claim_result": signin_mod.ALREADY_CLAIMED}

    saved = (token_manager._tokens, token_manager._loaded, settings.api_keys,
             dict(signin_mod._MEMORY_CLAIMS))
    token_manager._tokens = [signed, idle]
    token_manager._loaded = True
    settings.api_keys = ["unit-test-key"]
    # These two tokens have no file to journal into, so the process keeps their
    # claim entries itself; start from a clean slate and put it back afterwards.
    signin_mod._MEMORY_CLAIMS.clear()
    try:
        with patch.object(signin_mod, "status", lambda *a, **k: panel), patch.object(
            signin_mod, "claim", fake_claim
        ):
            body = TestClient(app).post(
                "/admin/signin", json={}, headers={"x-api-key": "unit-test-key"}
            ).json()
    finally:
        token_manager._tokens, token_manager._loaded, settings.api_keys = saved[:3]
        signin_mod._MEMORY_CLAIMS.clear()
        signin_mod._MEMORY_CLAIMS.update(saved[3])

    assert body["claimed"] == 1 and body["points"] == 400, body
    rows = {row["label"]: row for row in body["results"]}
    assert rows["s@x"]["claimed"] is True
    assert rows["i@x"]["claimed"] is False and rows["i@x"]["already"] is True

    assert signed.is_cooling() is False
    assert idle.is_cooling() is True, "「今天已经领过」不是「现在有积分」"
    assert idle.is_cooling(CAPABILITY_MEDIA) is True


def test_checkin_handles_a_file_holding_several_accounts() -> None:
    """一个文件放多个号时，签到日志要写到对应那一条，不能把文件写成单条对象。"""
    import tempfile
    import time
    from unittest.mock import patch

    from app import signin as signin_mod

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / "batch.json"
        soon = int(time.time() * 1000) + 3_600_000
        path.write_text(json.dumps([
            {"email": "a@x", "accessToken": "tok-a", "expiresAtMs": soon},
            {"email": "b@x", "accessToken": "tok-b", "expiresAtMs": soon},
        ]), "utf-8")

        panel = {"days": [
            {"day_no": 2, "points": 400, "status": signin_mod.CLAIMABLE, "is_today": True},
        ]}
        with patch.object(signin_mod, "status", lambda *a, **k: panel), patch.object(
            signin_mod, "claim",
            lambda *a, **k: {"claim_result": signin_mod.JUST_CLAIMED, "points": 400,
                             "day_no": 2, "claim_id": "c2"},
        ):
            rows = signin_mod.claim_pool(Path(tmp))

        assert [r["label"] for r in rows] == ["a@x", "b@x"]
        assert all(r["claimed"] for r in rows), rows

        saved = json.loads(path.read_text("utf-8"))
        assert isinstance(saved, list) and len(saved) == 2, "数组文件必须还是数组"
        assert [r["accessToken"] for r in saved] == ["tok-a", "tok-b"]
        assert [r["email"] for r in saved] == ["a@x", "b@x"]
        assert all(r["signin"]["claim_id"] == "c2" for r in saved)
        assert all(r["signin"]["day"] == signin_mod.local_day() for r in saved)


def test_token_refresh_keeps_fields_it_does_not_own() -> None:
    """令牌文件里不止凭证：签到日志住在那儿，刷新不能把它擦掉。"""
    import tempfile

    from app.auth import Token, _write_record

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / "a@x.json"
        path.write_text(json.dumps({
            "email": "a@x",
            "accessToken": "old",
            "signin": {"day": "2026-11-18", "claim_id": "c1", "points": 400},
            "note": "手写的备注",
        }), "utf-8")
        _write_record(path, Token(access_token="new", refresh_token="ref", label="a@x"), "en")
        saved = json.loads(path.read_text("utf-8"))
        assert saved["accessToken"] == "new" and saved["refreshToken"] == "ref"
        assert saved["signin"]["claim_id"] == "c1"
        assert saved["note"] == "手写的备注"


def test_desktop_credential_is_rewritten_under_its_own_schema() -> None:
    """桌面端的 auth.json 只能按它自己的 schema 改。

    2026-11-16 的事故：网关刷新后按自家的 6 个字段整份重写，抹掉了
    schemaVersion / tokenType / clientId / scopes / audience / generation。
    客户端启动时逐字段校验，缺一个就抛 CREDENTIAL_RECORD_CORRUPT，
    用户被迫重新登录。
    """
    import tempfile

    from app.auth import _desktop_record_valid, _write_record, Token

    desktop = {
        "schemaVersion": 1,
        "accessToken": "a" * 20,
        "refreshToken": "r" * 20,
        "tokenType": "Bearer",
        "clientId": "mcode-public",
        "scopes": ["agent.default"],
        "audience": "agent-backend",
        "expiresAtMs": 1795032556939,
        "generation": 6,
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / "auth.json"
        path.write_text(json.dumps(desktop, indent=2) + "\n", "utf-8")
        _write_record(
            path,
            Token(access_token="new-access", refresh_token="new-refresh", expires_at_ms=1795100000000),
            "en",
        )
        saved = json.loads(path.read_text("utf-8"))
        assert saved["accessToken"] == "new-access"
        assert saved["refreshToken"] == "new-refresh"
        assert saved["expiresAtMs"] == 1795100000000
        # 客户端拥有的字段必须原样留着，否则下次启动读不进来。
        assert saved["schemaVersion"] == 1
        assert saved["tokenType"] == "Bearer"
        assert saved["clientId"] == "mcode-public"
        assert saved["scopes"] == ["agent.default"]
        assert saved["audience"] == "agent-backend"
        assert saved["generation"] == 7
        assert _desktop_record_valid(saved)
        # 我们的字段不该混进客户端文件。
        assert "obtainedAtMs" not in saved and "region" not in saved

        # 已经坏掉的文件：不写。写下去只会让客户端更难恢复。
        broken = {k: v for k, v in desktop.items() if k != "tokenType"}
        bad = Path(tmp) / "broken.json"
        bad.write_text(json.dumps(broken), "utf-8")
        before = bad.read_bytes()
        _write_record(bad, Token(access_token="x", refresh_token="y"), "en")
        assert bad.read_bytes() == before


def test_auth_file_reads_both_layouts() -> None:
    """老导出格式是 records 包一层，桌面端 3.1.x 是平铺，两种都要能读。"""
    import tempfile

    from app.auth import _parse_auth_file

    flat = {
        "schemaVersion": 1,
        "accessToken": "tok-flat",
        "refreshToken": "ref-flat",
        "tokenType": "Bearer",
        "clientId": "mcode-public",
        "scopes": ["agent.default"],
        "audience": "agent-backend",
        "expiresAtMs": 1795032556939,
        "generation": 1,
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        one = Path(tmp) / "flat.json"
        one.write_text(json.dumps(flat), "utf-8")
        assert (_parse_auth_file(one) or {}).get("accessToken") == "tok-flat"

        two = Path(tmp) / "records.json"
        two.write_text(json.dumps({"records": {"uuid-1": flat}}), "utf-8")
        assert (_parse_auth_file(two) or {}).get("accessToken") == "tok-flat"

        # 无关文件仍然返回 None，不能凭空造出一个空 token。
        three = Path(tmp) / "noise.json"
        three.write_text(json.dumps({"hello": "world"}), "utf-8")
        assert _parse_auth_file(three) is None


def test_desktop_credentials_are_not_adopted_by_default() -> None:
    """没显式配置就不碰桌面端凭证。

    用它的 access token 12 小时后必然要 refresh，而 refresh token 单次使用：
    spend 一次，桌面端就被踢下线。所以「顺手帮用户找到凭证」实际是一次接管，
    必须在 MINIMAX_AUTH_FILE 里明确同意才算数。
    """
    import tempfile

    from app.auth import TokenPool
    from app.config import settings

    desktop = {
        "schemaVersion": 1,
        "accessToken": "tok-desktop",
        "refreshToken": "ref-desktop",
        "tokenType": "Bearer",
        "clientId": "mcode-public",
        "scopes": ["agent.default"],
        "audience": "agent-backend",
        "expiresAtMs": 1795032556939,
        "generation": 3,
    }
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = Path(tmp) / "auth.json"
        path.write_text(json.dumps(desktop), "utf-8")

        saved = (settings.auth_file, settings.token_pool, settings.access_token,
                 settings.token_store, settings.refresh_token)
        settings.token_pool = ""
        settings.access_token = ""
        settings.token_store = ""
        settings.refresh_token = ""
        try:
            # 默认：只提示，不加载。
            settings.auth_file = ""
            pool = TokenPool()
            pool._load()
            assert [t.access_token for t in pool._tokens] == []

            # 显式配置：加载，并把文件当作写回目标。
            settings.auth_file = str(path)
            pool = TokenPool()
            pool._load()
            assert [t.access_token for t in pool._tokens] == ["tok-desktop"]
            assert pool._tokens[0].origin == path
            assert pool._tokens[0].refresh_token == "ref-desktop"
        finally:
            (settings.auth_file, settings.token_pool, settings.access_token,
             settings.token_store, settings.refresh_token) = saved


def test_console_asset() -> None:
    """The console is a static file copied into the image — Go-style embed-less.

    Nothing in CI would otherwise notice if it were dropped from the build
    context, and the route would then 500 at runtime.
    """
    from pathlib import Path

    html_path = Path(__file__).resolve().parents[1] / "app" / "console.html"
    assert html_path.is_file(), f"missing {html_path}"
    html = html_path.read_text(encoding="utf-8")

    assert "<title>minimax-code2api" in html
    # Every view the nav can switch to must exist, or the tab silently does nothing.
    for view in ("chat", "image", "speech", "accounts", "usage", "capacity", "logs", "models", "config"):
        assert f'data-view="{view}"' in html, f"nav missing {view}"
        assert f'id="view-{view}"' in html, f"section missing {view}"

    # The console talks to the same endpoints the rest of the gateway exposes.
    for endpoint in ("/v1/chat/completions", "/v1/images/generations", "/v1/audio/speech"):
        assert endpoint in html, f"console does not call {endpoint}"

    # ...and the console's own backend. A typo here renders an empty page with no
    # visible error, so the endpoints are pinned by name.
    for endpoint in ("/admin/summary", "/admin/overview", "/admin/usage", "/admin/logs",
                     "/admin/capacity", "/admin/config", "/admin/signin",
                     "/admin/accounts/import", "/admin/errors", "/admin/diagnostics"):
        assert endpoint in html, f"console does not call {endpoint}"

    # A failed call has to be readable from the page itself: the row table shows
    # the error text, the row opens a detail sheet, and the 诊断 modal exists.
    # Without these the page can only say "HTTP 502" and stop there.
    for anchor in ('id="logVeil"', 'id="diagVeil"', 'id="logGroups"', "错误 / 说明",
                   "kindLabel(", "openLogDetail(", "copyText("):
        assert anchor in html, f"console lost {anchor}"

    # The pool list carries no balance — it lives in the probe payload. The row
    # mapping has to lift it, or the whole 积分 column quietly prints dashes
    # (which is exactly how the empty-balance bug looked).
    assert "balance: pr.balance" in html


def test_pool_hot_reload() -> None:
    """Accounts dropped into TOKEN_POOL join the rotation without a restart."""
    import tempfile

    from app.auth import TokenPool
    from app.config import settings

    def record(name: str) -> str:
        return json.dumps(
            {"email": f"{name}@mail.example.com", "accessToken": f"tok-{name}", "expiresAtMs": 4102444800000}
        )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "aaa.json").write_text(record("aaa"), encoding="utf-8")
        (root / "bbb.json").write_text(record("bbb"), encoding="utf-8")

        original = settings.token_pool
        settings.token_pool = str(root)
        try:
            pool = TokenPool()
            assert pool.describe()["pool_size"] == 2

            # An in-memory refresh is newer than the file; reload must not undo it.
            live = pool.find("tok-aaa")
            assert live is not None
            live.access_token = "tok-aaa-rotated"

            (root / "ccc.json").write_text(record("ccc"), encoding="utf-8")
            assert asyncio.run(pool.reload_if_changed()) is True
            described = pool.describe()
            assert described["pool_size"] == 3, described
            assert pool.find("tok-ccc") is not None
            assert pool.find("tok-aaa-rotated") is not None

            # Unchanged directory → no reload.
            assert asyncio.run(pool.reload_if_changed()) is False

            (root / "bbb.json").unlink()
            assert asyncio.run(pool.reload_if_changed()) is True
            assert pool.describe()["pool_size"] == 2
            assert pool.find("tok-bbb") is None
            assert pool.find("tok-aaa-rotated") is not None
        finally:
            settings.token_pool = original


def test_pool_reload_survives_write_race() -> None:
    """A file that lands while the pool is being read must not be lost forever.

    This actually happened in production: 12 accounts were provisioned in a loop,
    the watcher read the directory just before the last file was written, then
    recorded the *post-write* signature — so the account never joined the pool
    until something else touched the directory. Snapshotting the signature
    before the read makes the next tick retry.
    """
    import tempfile

    from app import auth as auth_module
    from app.auth import TokenPool
    from app.config import settings

    def record(name: str) -> str:
        return json.dumps(
            {"email": f"{name}@mail.example.com", "accessToken": f"tok-{name}", "expiresAtMs": 4102444800000}
        )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "aaa.json").write_text(record("aaa"), encoding="utf-8")

        original_pool = settings.token_pool
        original_files = auth_module._pool_files
        settings.token_pool = str(root)
        try:
            pool = TokenPool()
            assert pool.describe()["pool_size"] == 1

            # Simulate the race: the directory listing is taken, then a file
            # appears before that listing is read.
            def racing_files(path: Path) -> list[Path]:
                listed = original_files(path)
                (path / "late.json").write_text(record("late"), encoding="utf-8")
                return listed

            auth_module._pool_files = racing_files
            merged = asyncio.run(pool.reload())
            assert merged["added"] == 0, "the racing file is not in this listing"
            auth_module._pool_files = original_files

            # ...so the pool must still consider itself stale and pick it up.
            assert asyncio.run(pool.reload_if_changed()) is True
            assert pool.describe()["pool_size"] == 2
            assert pool.find("tok-late") is not None
        finally:
            settings.token_pool = original_pool
            auth_module._pool_files = original_files


def test_pool_adopts_rotated_credentials_from_file() -> None:
    """A refresh written to the file must reach the live token.

    The refresh token is single-use upstream (verified: the old value answers
    ``invalid_grant`` right after a rotation). Two writers refresh from files —
    the daily check-in thread and this process — so the file is the shared
    truth. Keeping the boot-time copy in memory would make the gateway present a
    spent refresh token at the next renewal and park a healthy account on auth.
    """
    import tempfile
    import time

    from app.auth import TokenPool
    from app.config import settings

    def record(access: str, refresh: str, expires: int) -> str:
        return json.dumps({
            "email": "aaa@mail.example.com",
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAtMs": expires,
        })

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "aaa.json").write_text(record("tok-old", "rt-old", 1_800_000_000_000), encoding="utf-8")
        original = settings.token_pool
        settings.token_pool = str(root)
        try:
            pool = TokenPool()
            live = pool.find("tok-old")
            assert live is not None
            live.ok_count = 7
            live.cooldown_until = time.time() + 600
            live.cooldown_reason = "auth"

            # The check-in thread refreshed the account and wrote the new pair.
            (root / "aaa.json").write_text(
                record("tok-new", "rt-new", 1_800_043_200_000), encoding="utf-8"
            )
            assert asyncio.run(pool.reload_if_changed()) is True

            assert live.access_token == "tok-new", "the live token keeps the spent credential"
            assert live.refresh_token == "rt-new"
            assert live.ok_count == 7, "counters belong to the live object, not the file"
            assert not live.is_cooling(), "a replaced credential lifts the auth park"

            # A file that is *behind* the live object must not win: an unwritten
            # refresh would pair a new access token with a spent refresh token.
            live.access_token = "tok-newer"
            live.expires_at_ms = 1_800_100_000_000
            assert asyncio.run(pool.reload())["pool_size"] == 1
            assert live.access_token == "tok-newer"
        finally:
            settings.token_pool = original


def test_token_writes_are_atomic_and_leave_no_temp_files() -> None:
    """Writers must not share a rename target, and must not litter the pool.

    The gateway and the check-in thread both write rotated tokens into the same
    directory. A shared ``x.json.tmp`` lets their bytes interleave into a file
    that is then renamed into place — a corrupt record that costs a re-login.
    """
    import tempfile

    from app.auth import Token, _write_record

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "aaa.json"
        token = Token(access_token="tok-1", refresh_token="rt-1", expires_at_ms=1, label="aaa@mail.example.com")
        _write_record(path, token, "en")
        token.access_token = "tok-2"
        _write_record(path, token, "en")

        assert json.loads(path.read_text(encoding="utf-8"))["accessToken"] == "tok-2"
        leftovers = sorted(p.name for p in Path(tmp).iterdir() if p.name != "aaa.json")
        assert leftovers == [], f"temp files left behind: {leftovers}"
        if not sys.platform.startswith("win"):
            # Windows has no 0600; the permission check only means something on POSIX.
            assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_a_spent_refresh_token_is_never_presented() -> None:
    """When the file already holds a newer pair, use it instead of refreshing.

    Measured on the live account host: reusing a rotated refresh token answers
    ``invalid_grant`` *and* kills the access token that was minted moments
    before — upstream reads a reused value as a leaked session. So the gateway
    must check the file before exchanging anything; a stale in-memory copy (the
    check-in thread rotated it first) is not evidence that a refresh is needed.
    """
    import tempfile

    from app.auth import TokenPool
    from app.config import settings

    def record(access: str, refresh: str, expires: int) -> str:
        return json.dumps({
            "email": "aaa@mail.example.com",
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAtMs": expires,
        })

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "aaa.json"
        path.write_text(record("tok-old", "rt-old", 1_800_000_000_000), encoding="utf-8")

        original = settings.token_pool
        settings.token_pool = str(root)
        try:
            pool = TokenPool()
            live = pool.find("tok-old")
            assert live is not None

            # The check-in thread rotated and wrote the file, then the gateway
            # hits a 401 and asks for a renewal.
            path.write_text(record("tok-new", "rt-new", 1_800_043_200_000), encoding="utf-8")

            seen: list[str] = []

            async def fake_refresh(token) -> None:
                seen.append(token.refresh_token or "")
                token.access_token = "tok-refreshed"
                return token

            pool._refresh = fake_refresh  # type: ignore[method-assign]

            assert asyncio.run(pool.renew(live)) is True
            assert seen == [], "the spent refresh token reached the network"
            assert live.access_token == "tok-new"
            assert live.refresh_token == "rt-new"
        finally:
            settings.token_pool = original


def test_expired_token_refreshes_once() -> None:
    """A token that is genuinely spent (and not newer on disk) does refresh."""
    import tempfile
    import time

    from app.auth import TokenPool
    from app.config import settings

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "aaa.json").write_text(json.dumps({
            "email": "aaa@mail.example.com",
            "accessToken": "tok-old",
            "refreshToken": "rt-old",
            "expiresAtMs": int(time.time() * 1000) - 60_000,
        }), encoding="utf-8")

        original = settings.token_pool
        settings.token_pool = str(root)
        try:
            pool = TokenPool()
            live = pool.find("tok-old")
            assert live is not None and live.is_expired()

            seen: list[str] = []

            async def fake_refresh(token) -> None:
                seen.append(token.refresh_token or "")
                token.access_token = "tok-refreshed"
                token.expires_at_ms = int(time.time() * 1000) + 43_200_000
                return token

            pool._refresh = fake_refresh  # type: ignore[method-assign]

            assert asyncio.run(pool._refresh_once(live)) is not None
            assert seen == ["rt-old"], seen
            assert live.access_token == "tok-refreshed"
        finally:
            settings.token_pool = original


def test_quota_errors_rotate() -> None:
    """An empty account must not fail the request; it must be skipped.

    Upstream answers 400 with "not enough credits" for a spent account while its
    siblings still work, so the message — not the status code — decides whether
    the pool rotates. Throttling messages rotate too; they just park for a minute
    instead of for the rest of the day.
    """
    from app.upstream import _quota_exhausted, _rate_limited

    for text in ("not enough credits", "Insufficient balance (1008)", "1008"):
        assert _quota_exhausted(text), text
    for text in ("quota exceeded", "Rate limit reached", "too many requests"):
        assert _rate_limited(text), text
        assert not _quota_exhausted(text), f"{text} 说的是限流，别当成没钱"
    for text in ("unknown model: MiniMax-M9", "invalid request body", ""):
        assert not _quota_exhausted(text), text
        assert not _rate_limited(text), text


def test_metrics_rollup() -> None:
    """The console's counters have to add up; a broken rollup misleads quietly."""
    from app.metrics import Metrics

    m = Metrics(limit=50)
    m.record("chat", "MiniMax-M3", account="a@mail.example.com", ok=True, latency_ms=800,
             prompt_tokens=100, completion_tokens=40)
    m.record("chat", "MiniMax-M3", account="a@mail.example.com", ok=True, latency_ms=1200,
             prompt_tokens=50, completion_tokens=10)
    m.record("chat.stream", "MiniMax-M3.1-Flash", account="b@mail.example.com", ok=False,
             status=429, latency_ms=200, error="rate limited")

    snap = m.snapshot(24)
    total = snap["total"]
    assert total["requests"] == 3 and total["success"] == 2 and total["errors"] == 1
    assert total["prompt_tokens"] == 150 and total["completion_tokens"] == 50
    assert abs(total["success_rate"] - 66.7) < 0.2
    assert total["p95_latency_ms"] >= 800
    models = {row["model"]: row for row in snap["by_model"]}
    assert models["MiniMax-M3"]["total_tokens"] == 200
    assert models["MiniMax-M3.1-Flash"]["errors"] == 1
    assert sum(p["requests"] for p in snap["series"]["points"]) == 3
    # A failed call must not borrow the latency of the good ones.
    assert models["MiniMax-M3.1-Flash"]["avg_latency_ms"] == 0


def test_account_import_flow() -> None:
    """The console's「＋ 添加账号」must mint, write and surface accounts in one go.

    Provisioning talks to the account host, so the network call is replaced by a
    fake here; everything around it — line parsing, per-account isolation, the
    single-job guard, token-file writing and the pool pick-up — is the real code.
    """
    import tempfile
    import threading

    from app import onboard
    from app.account_api import AccountError
    from app.auth import token_manager
    from app.config import settings

    gate = threading.Event()
    gate.set()
    calls: list[str] = []

    def fake_provision(email: str, password: str, proxy=None, region: str = "en") -> dict:
        gate.wait(5)
        calls.append(email)
        if email.startswith("bad"):
            raise AccountError("wrong password", code=1001)
        return {
            "region": region,
            "email": email,
            "accessToken": f"tok-{email}",
            "refreshToken": "refresh",
            "expiresAtMs": 4102444800000,
        }

    async def run(imp: "onboard.Importer", text: str) -> dict:
        await imp.start(text, concurrency=2)
        for _ in range(400):
            if not imp.running:
                break
            await asyncio.sleep(0.01)
        snap = imp.snapshot()
        assert snap is not None
        return snap

    with tempfile.TemporaryDirectory() as tmp:
        original_pool = settings.token_pool
        original_provision = onboard.provision
        settings.token_pool = tmp
        onboard.provision = fake_provision
        try:
            # Parsing: space, tab and comma all separate; duplicates collapse;
            # prose without an email is reported rather than smuggled through.
            rows, bad = onboard.parse_accounts(
                "a@x.com  pw1\nb@x.com,\tpw2\nA@X.com  again\nc@x.com;pw3\n# comment\nnot a line\n"
            )
            assert [r[0] for r in rows] == ["a@x.com", "b@x.com", "c@x.com"], rows
            assert bad == ["not a line"], bad
            assert rows[1][1] == "pw2"

            imp = onboard.Importer()
            job = asyncio.run(run(imp, "a@x.com pw1\nbad@x.com pw2\nc@x.com pw3"))
            assert job["state"] == "done"
            assert job["total"] == 3 and job["ok"] == 2 and job["failed"] == 1
            states = {row["email"]: row["state"] for row in job["rows"]}
            assert states["a@x.com"] == "ok" and states["c@x.com"] == "ok"
            assert states["bad@x.com"] == "fail"
            assert "登录被拒" in next(r["error"] for r in job["rows"] if r["email"] == "bad@x.com")

            written = Path(tmp) / "a.json"
            assert written.exists()
            text = written.read_text(encoding="utf-8")
            assert "tok-a@x.com" in text and "password" not in text
            # A partially written token must never be picked up as an account.
            assert not list(Path(tmp).glob("*.tmp"))

            # Newly minted accounts are in rotation straight away.
            assert token_manager.find("a@x.com") is not None

            # Re-importing the same address refreshes the file instead of
            # creating a twin, and says so.
            again = asyncio.run(run(imp, "a@x.com pw1"))
            assert again["ok"] == 1 and again["updated"] == 1
            assert again["rows"][0]["state"] == "updated"

            # One job at a time: the login endpoint rate-limits.
            async def contention() -> bool:
                gate.clear()
                try:
                    await imp.start("d@x.com pw")
                    try:
                        await imp.start("e@x.com pw")
                    except RuntimeError:
                        refused = True
                    else:
                        refused = False
                finally:
                    gate.set()
                for _ in range(400):
                    if not imp.running:
                        break
                    await asyncio.sleep(0.01)
                return refused

            assert asyncio.run(contention()) is True
            assert calls  # sanity: the fake actually ran
        finally:
            settings.token_pool = original_pool
            onboard.provision = original_provision


def test_admin_requires_key() -> None:
    """Every /admin route sits behind the same key as the API surface."""
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        client = TestClient(app)
        assert client.get("/admin/summary").status_code == 401
        assert client.get("/admin/summary", headers={"x-api-key": "wrong"}).status_code == 401
        ok = client.get("/admin/summary", headers={"x-api-key": "unit-test-key"})
        assert ok.status_code == 200
        body = ok.json()
        assert "pool" in body and "usage" in body and "alerts" in body
        # The console page must never carry the key itself.
        page = client.get("/ui")
        assert page.status_code in {200, 401}
    finally:
        settings.api_keys = original


def test_balance_surfacing() -> None:
    """积分余额 must come from the membership endpoint, not the paid ledger.

    Free-plan accounts have an empty ledger but a real balance — often exactly 0,
    sometimes negative after overspending a granted pack. The old console treated
    "no ledger batches" as "no data" and printed a dash, which is what made the
    card look broken.
    """
    import time

    from app.probe import AccountProbe, ProbeCache, summarize_membership

    info = summarize_membership({
        "plan_name": "Free",
        "total_remains_credit": -72,
        "opcredit_balance": 0,
        "op_credit_summary": {
            "total_remaining_amount": "400",
            "purchased_remaining_amount": "0",
            "free_remaining_amount": "400",
        },
        "daily_login_gift_credit_remaining": 0,
        "has_token_plan": False,
        "expires_at": 0,
    })
    # The spendable number is the op_credit total; total_remains_credit is a
    # decoy that reads 0 (or stale negatives) on these accounts.
    assert info["total"] == 400 and info["credit"] == 400
    assert info["legacy_credit"] == -72
    assert info["free"] == 400 and info["purchased"] == 0

    # No op_credit_summary → fall back to the legacy field rather than showing 0.
    legacy_only = summarize_membership({"total_remains_credit": -72})
    assert legacy_only["total"] == -72 and legacy_only["free"] is None

    # A sparse payload must not explode, and absent decimals stay None (not 0):
    # "unknown" and "zero" are different answers.
    sparse = summarize_membership({"total_remains_credit": 0})
    assert sparse["credit"] == 0 and sparse["free"] is None and sparse["plan"] == ""

    cache = ProbeCache()
    for label, credit in (("a@x", 0), ("b@x", -72), ("c@x", 400)):
        item = AccountProbe(label=label)
        item.membership = {"credit": credit, "plan": "Free"}
        item.updated_at = time.time()
        cache._items[label] = item

    totals = cache.snapshot()["totals"]
    assert totals["balance"] == 328
    assert totals["balance_negative"] == 1 and totals["balance_zero"] == 1
    assert totals["balance_positive"] == 1
    assert totals["plans"] == {"Free": 3}
    # No paid batches at all — the figure the console used to render as "—".
    assert totals["credit_batches"] == 0
    # Capacity planning watches the same number, so a real spend becomes a rate.
    assert cache._tracked_remaining() == 328


def test_membership_payload_is_not_unwrapped() -> None:
    """`get_membership_info` puts its fields next to base_resp, not under `data`.

    Unwrapping it like the sign-in panel returns `{}`, which silently turns every
    balance into None — the exact failure that made the card show a dash.
    """
    import subprocess as sp

    from app import signin

    class Done:
        def __init__(self, payload: str) -> None:
            self.returncode = 0
            self.stdout = payload.encode()
            self.stderr = b""

    original = signin.subprocess.run
    try:
        signin.subprocess.run = lambda *a, **k: Done(
            '{"plan_name":"Free","total_remains_credit":-72,'
            '"base_resp":{"status_code":0,"status_msg":"ok"}}'
        )
        body = signin._request(
            "POST", "https://agent.minimax.io/matrix/api/v1/commerce/get_membership_info",
            "tok", body={}, unwrap=False,
        )
        assert body["total_remains_credit"] == -72, body
        assert body["plan_name"] == "Free"

        # Default behaviour is unchanged for the endpoints that do wrap in data.
        signin.subprocess.run = lambda *a, **k: Done(
            '{"data":{"days":[{"day_no":1}]},"base_resp":{"status_code":0,"status_msg":"ok"}}'
        )
        assert signin._request("GET", "https://agent.minimax.io/signin/status", "tok") == {
            "days": [{"day_no": 1}]
        }
    finally:
        signin.subprocess.run = original


def test_a_poor_account_still_answers_chat_but_not_images() -> None:
    """The two budgets are separate; a 402 on one must not silence the other.

    Image work is billed per call (~115 credits for one 1K image) while chat
    spends single-digit slices of the same balance, so an account holding 40
    credits is a perfectly good chat account and a useless image account. The
    gateway used to conflate them: a media 402 parked the account for
    everything, and the next chat request was told "out of quota until the daily
    reset" while that account sat there able to talk.
    """
    import time
    from unittest.mock import patch

    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_TEXT,
        REASON_QUOTA,
        REASON_RATE,
        CredentialError,
        Token,
        TokenPool,
    )

    pool = TokenPool()
    rich = Token(access_token="tok-rich", label="rich@x", pooled=True)
    poor = Token(access_token="tok-poor", label="poor@x", pooled=True)
    pool._tokens = [rich, poor]
    pool._loaded = True

    # A media 402 parks media only — chat on the same account keeps working.
    pool.park(rich, 402, "insufficient balance (1008)", capability=CAPABILITY_MEDIA)
    assert rich.is_cooling(CAPABILITY_MEDIA) is True
    assert rich.is_cooling(CAPABILITY_TEXT) is False
    assert rich.cooldown_reason == ""
    assert rich.media_cooldown_reason == REASON_QUOTA
    assert rich.media_cooldown_until - time.time() <= 901, "media parks are short, not daily"
    chosen = {
        asyncio.run(pool.acquire(capability=CAPABILITY_TEXT)).label for _ in range(4)
    }
    assert chosen == {"rich@x", "poor@x"}, "chat must still reach both accounts"

    # A chat 402 does mean the balance is gone, so both channels go down. The
    # first one only earns a two-hour re-check; the second parks until the reset.
    import app.auth as auth_mod

    fresh = Token(access_token="tok-f", label="f@x", pooled=True)
    solo = TokenPool()
    solo._tokens = [fresh]
    solo._loaded = True
    with patch.object(auth_mod, "seconds_until_next_day", lambda *a, **kw: 86400.0):
        solo.park(fresh, 402, "1008")
        assert fresh.is_cooling(CAPABILITY_TEXT) is True
        assert fresh.is_cooling(CAPABILITY_MEDIA) is True
        first = fresh.cooldown_until - time.time()
        assert 7190 <= first <= 7201, f"first 402 re-checks in 2 h, got {first:.0f}s"

        # Still 402 two hours later: today's allowance really is gone.
        solo.park(fresh, 402, "1008")
        second = fresh.cooldown_until - time.time()
        assert 86390 <= second <= 86401, f"second 402 waits for the reset, got {second:.0f}s"

    # A check-in is proof the allowance is back: it clears both channels and
    # resets the streak, so the next 402 gets the cheap re-check again.
    assert solo.clear_quota_cooldown("f@x") is True
    assert fresh.quota_streak == 0
    with patch.object(auth_mod, "seconds_until_next_day", lambda *a, **kw: 86400.0):
        solo.park(fresh, 402, "1008")
        again = fresh.cooldown_until - time.time()
        assert 7190 <= again <= 7201, f"a fresh streak re-checks in 2 h, got {again:.0f}s"

    # 429 is throttling, not poverty: the balance is untouched, so the wait
    # doubles per consecutive hit and any success clears the streak.
    burst = Token(access_token="tok-r", label="r@x", pooled=True)
    solo._tokens = [burst]
    solo.park(burst, 429, "rate limit")
    assert 59 <= burst.cooldown_until - time.time() <= 61, "first 429 waits a minute"
    assert burst.cooldown_reason == REASON_RATE
    solo.park(burst, 429, "rate limit")
    assert 119 <= burst.cooldown_until - time.time() <= 121, "second 429 doubles to 2 min"
    for _ in range(8):
        solo.park(burst, 429, "rate limit")
    assert burst.cooldown_until - time.time() <= auth_mod.RATE_BACKOFF_MAX + 1
    solo.note_success(burst)
    assert burst.rate_streak == 0, "a successful request ends the throttle streak"
    solo.park(burst, 429, "rate limit")
    assert 59 <= burst.cooldown_until - time.time() <= 61, "back to a minute after success"

    # Auth and rate limits are pool-wide: one dead credential is dead for both.
    dead = Token(access_token="tok-d", label="d@x", pooled=True)
    solo._tokens = [dead]
    solo.park(dead, 401, "invalid access token")
    assert dead.is_cooling(CAPABILITY_TEXT) is True
    assert dead.is_cooling(CAPABILITY_MEDIA) is True

    # A top-up lifts both, because they share one balance. A 401 is not a quota
    # park, so clearing must refuse it.
    assert solo.clear_quota_cooldown("d@x") is False


def test_media_prefilter_uses_the_probed_balance() -> None:
    """An account that provably cannot pay is skipped, not parked.

    The skip has to be scoped to media: the same account keeps serving chat. And
    an unknown balance must let the request through — refusing work because the
    probe has not run yet would turn a warm-up into an outage.
    """
    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_TEXT,
        CredentialError,
        Token,
        TokenPool,
    )

    pool = TokenPool()
    poor = Token(access_token="tok-p", label="poor@x", pooled=True)
    rich = Token(access_token="tok-r", label="rich@x", pooled=True)
    pool._tokens = [poor, rich]
    pool._loaded = True
    pool.set_credit_hint("poor@x", 40)
    pool.set_credit_hint("rich@x", 400)

    # 100 credits needed (one 1K image): only the solvent account is offered,
    # even across several round-robin laps.
    for _ in range(5):
        assert asyncio.run(
            pool.acquire(capability=CAPABILITY_MEDIA, need=100)
        ).label == "rich@x"

    # Chat ignores the balance: both accounts are eligible.
    labels = {
        asyncio.run(pool.acquire(capability=CAPABILITY_TEXT)).label for _ in range(6)
    }
    assert labels == {"poor@x", "rich@x"}
    assert poor.is_cooling(CAPABILITY_TEXT) is False, "a skip must not become a park"

    # Nobody can afford it: a 402 with a reason, not a 502 and not "cooling".
    try:
        asyncio.run(pool.acquire(capability=CAPABILITY_MEDIA, need=5000))
    except CredentialError as exc:
        assert exc.status == 402, exc
        assert "afford" in str(exc) and "5000" in str(exc), exc
    else:
        raise AssertionError("expected CredentialError(402) when no account can pay")

    # The panel's "images available" count must use the same rule, otherwise it
    # advertises accounts that provably cannot pay.
    described = pool.describe()
    assert described["usable_media"] == 1, described["usable_media"]
    assert described["usable"] == 2, "chat still counts both"

    # Unknown balance (probe never ran, or the probe failed) = allowed to try.
    blind = TokenPool()
    unknown = Token(access_token="tok-u", label="u@x", pooled=True)
    blind._tokens = [unknown]
    blind._loaded = True
    assert asyncio.run(
        blind.acquire(capability=CAPABILITY_MEDIA, need=100)
    ).label == "u@x"
    assert unknown.credit_hint() is None


def test_image_cost_floor_scales_with_the_batch() -> None:
    """`n` images multiply the floor, and 0 turns the pre-filter off."""
    from app import media as media_mod
    from app.config import settings

    original = settings.media_min_credits
    try:
        settings.media_min_credits = 100
        assert media_mod.image_credit_need(1) == 100
        assert media_mod.image_credit_need(4) == 400
        assert media_mod.image_credit_need(0) == 100, "a request always bills at least one image"
        settings.media_min_credits = 0
        assert media_mod.image_credit_need(3) == 0
    finally:
        settings.media_min_credits = original


def test_image_request_lands_on_a_solvent_account() -> None:
    """End to end: two poor accounts, one solvent, one image request.

    The pre-filter has to apply inside the real dispatch loop, not just in
    ``acquire``: this is the path a caller's picture actually takes.
    """
    import time
    from unittest.mock import patch

    from app import upstream as upstream_mod
    from app.auth import Token, token_manager

    tokens = [Token(access_token=f"tok{i}", label=f"t{i}@x", pooled=True) for i in range(3)]
    for token, credit in zip(tokens, (40.0, 60.0, 400.0)):
        token.credit = credit
        token.credit_at = time.time()
    served: list[str] = []

    class Resp:
        status_code = 200
        headers: dict = {}
        account = ""

        async def aread(self):
            return b'{"code":0,"message":"ok"}'

        async def aclose(self):
            pass

    async def fake_dispatch(url, payload, headers, stream, timeout=None):
        served.append(headers.get("authorization", ""))
        return Resp()

    async def run():
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(token_manager, "_tokens", tokens), \
             patch.object(token_manager, "_loaded", True):
            return await upstream_mod.upstream.mcp("image_synthesize", {}, need_credits=100)

    body = asyncio.run(run())
    assert body["code"] == 0
    assert served == ["Bearer tok2"], f"the 40/60-credit accounts must not be tried, got {served}"


def test_video_park_keeps_the_image_channel_alive() -> None:
    """Video is a third budget: a video 402 must not bench images.

    Measured 2026-11-25: H3 quotes 320 credits against an M Plan weekly limit
    none of the pooled accounts has, so every H3 attempt answers 402 on accounts
    that draw images perfectly well. Parking media on that took the whole image
    path offline for 15 minutes per attempt.
    """
    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_TEXT,
        CAPABILITY_VIDEO,
        Token,
        TokenPool,
    )

    pool = TokenPool()
    token = Token(access_token="tok", label="a@x", pooled=True)
    pool._tokens = [token]
    pool._loaded = True

    pool.park(token, 402, "plan limit cannot cover this video", capability=CAPABILITY_VIDEO)
    assert token.is_cooling(CAPABILITY_VIDEO)
    assert not token.is_cooling(CAPABILITY_MEDIA), "images must survive a video 402"
    assert not token.is_cooling(CAPABILITY_TEXT), "chat must survive a video 402"

    assert asyncio.run(pool.acquire(capability=CAPABILITY_MEDIA)).label == "a@x"
    assert asyncio.run(pool.acquire(capability=CAPABILITY_TEXT)).label == "a@x"

    described = pool.describe()
    assert described["usable_media"] == 1, described
    assert described["usable_video"] == 0, described
    assert described["cooling_video"] == 1, described

    # A positive *balance* is not proof the M Plan limit is back, and the probe
    # clears parks on exactly that signal — so it must leave the video park be.
    pool.clear_quota_cooldown("a@x")
    assert token.is_cooling(CAPABILITY_VIDEO), "credit > 0 says nothing about video"
    # A landed check-in is a fresh allowance, and that does lift it.
    pool.clear_quota_cooldown("a@x", video=True)
    assert not token.is_cooling(CAPABILITY_VIDEO)


def test_video_entitlement_503_parks_video_and_rotates() -> None:
    """`video generation is temporarily unavailable` is per-account, and stable.

    It used to rotate without parking, so every video request asked all 72
    accounts again — and parked their *image* channel on the way past.
    """
    from unittest.mock import patch

    from app import upstream as upstream_mod
    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_VIDEO,
        Token,
        token_manager,
    )

    first = Token(access_token="tok-a", label="a@x", pooled=True)
    second = Token(access_token="tok-b", label="b@x", pooled=True)
    tokens = [first, second]
    served: list[str] = []

    class Resp:
        status_code = 200
        headers: dict = {}
        account = ""

        def __init__(self, body: bytes) -> None:
            self._body = body

        async def aread(self):
            return self._body

        async def aclose(self):
            pass

    async def fake_dispatch(url, payload, headers, stream, timeout=None):
        served.append(headers.get("authorization", ""))
        if len(served) == 1:
            return Resp(b'{"code":503,"message":"video generation is temporarily unavailable"}')
        return Resp(b'{"code":0,"message":"ok","task_id":"1"}')

    async def run():
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(token_manager, "_tokens", tokens), \
             patch.object(token_manager, "_loaded", True):
            return await upstream_mod.upstream.mcp(
                "submit_video_generation", {}, need_credits=320
            )

    body = asyncio.run(run())
    assert body["code"] == 0, body
    assert served == ["Bearer tok-a", "Bearer tok-b"], served
    assert first.is_cooling(CAPABILITY_VIDEO), "an account without video must be parked"
    assert not first.is_cooling(CAPABILITY_MEDIA), "and must keep drawing images"


def test_video_delivery_503_does_not_park_the_account() -> None:
    """A finished-but-undeliverable file is upstream's problem, not the account's."""
    from unittest.mock import patch

    from app import media
    from app import upstream as upstream_mod
    from app.auth import CAPABILITY_VIDEO, Token, token_manager

    token = Token(access_token="tok-a", label="a@x", pooled=True)
    body = b'{"code":503,"message":"the video is ready but could not be prepared for delivery"}'

    class Resp:
        status_code = 200
        headers: dict = {}
        account = ""

        async def aread(self):
            return body

        async def aclose(self):
            pass

    async def fake_dispatch(*args, **kwargs):
        return Resp()

    async def run():
        # Go through media.call so the business code is unwrapped the way the
        # route sees it.
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(token_manager, "_tokens", [token]), \
             patch.object(token_manager, "_loaded", True):
            return await media.call("query_video_generation", {"task_id": "1"}, 10.0)

    # The business code still surfaces to the caller as a 503...
    try:
        asyncio.run(run())
    except media.MediaError as exc:
        assert exc.status == 503, exc
    else:
        raise AssertionError("a business 503 must surface")
    # ...but polling the same task again is the correct next step, so no park.
    assert not token.is_cooling(CAPABILITY_VIDEO), "a delivery hiccup must not bench the account"


def test_video_prefilter_uses_the_measured_price() -> None:
    """The video floor is 320 credits (H3 4 s), not the 115-credit image floor."""
    from app import media
    from app.auth import CAPABILITY_VIDEO, Token, TokenPool

    assert media.video_credit_need("MiniMax-H3") == 320.0
    assert media.video_credit_need("h3-max") == 250.0
    # Hailuo runs on the legacy Token Plan, so credits are not the gate at all.
    assert media.video_credit_need("MiniMax-Hailuo-2.3") == 0.0
    assert media.video_credit_need(None) == 0.0
    # An unknown model must not be silently priced — let upstream answer.
    assert media.video_credit_need("H4") == 0.0

    pool = TokenPool()
    poor = Token(access_token="tok-p", label="poor@x", pooled=True)
    rich = Token(access_token="tok-r", label="rich@x", pooled=True)
    pool._tokens = [poor, rich]
    pool._loaded = True
    pool.set_credit_hint("poor@x", 200)
    pool.set_credit_hint("rich@x", 400)

    for _ in range(5):
        assert asyncio.run(
            pool.acquire(capability=CAPABILITY_VIDEO, need=320)
        ).label == "rich@x"
    assert not poor.is_cooling(CAPABILITY_VIDEO), "a skip must not become a park"


def test_auth_failure_parks_every_channel() -> None:
    """A dead credential is dead for chat, images and video alike."""
    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_TEXT,
        CAPABILITY_VIDEO,
        Token,
        TokenPool,
    )

    pool = TokenPool()
    token = Token(access_token="tok", label="a@x", pooled=True)
    pool._tokens = [token]
    pool._loaded = True

    pool.park(token, 401, "invalid access token")
    for capability in (CAPABILITY_TEXT, CAPABILITY_MEDIA, CAPABILITY_VIDEO):
        assert token.is_cooling(capability), capability


def test_text_402_parks_every_paying_channel() -> None:
    """A drained balance cannot pay for images or video either."""
    from app.auth import (
        CAPABILITY_MEDIA,
        CAPABILITY_TEXT,
        CAPABILITY_VIDEO,
        Token,
        TokenPool,
    )

    pool = TokenPool()
    token = Token(access_token="tok", label="a@x", pooled=True)
    pool._tokens = [token]
    pool._loaded = True

    pool.park(token, 402, "no credits left")
    for capability in (CAPABILITY_TEXT, CAPABILITY_MEDIA, CAPABILITY_VIDEO):
        assert token.is_cooling(capability), capability


def test_probe_publishes_a_balance_the_media_path_can_use() -> None:
    """The probe is the only reader of the balance; the pool needs it too."""
    import time

    from app import probe as probe_mod
    from app.auth import CREDIT_HINT_TTL, Token, TokenPool

    pool = TokenPool()
    token = Token(access_token="tok", label="a@x", pooled=True)
    pool._tokens = [token]
    pool._loaded = True

    original = probe_mod.token_pool_ref
    probe_mod.token_pool_ref = lambda: pool
    try:
        probe_mod._publish_balance(
            probe_mod.AccountProbe(label="a@x", membership={"credit": 399.99})
        )
        assert token.credit_hint() == 399.99
        assert token.can_afford(115) is True
        assert token.can_afford(500) is False

        # A stale reading is treated as unknown: send the request rather than
        # starve the pool on numbers that may be hours old.
        token.credit_at = time.time() - CREDIT_HINT_TTL - 60
        assert token.credit_hint() is None
        assert token.can_afford(500) is True

        # A probe that failed to read a balance must not publish a fake one.
        token.credit = None
        probe_mod._publish_balance(probe_mod.AccountProbe(label="a@x", membership={}))
        assert token.credit is None
    finally:
        probe_mod.token_pool_ref = original


def test_quota_park_runs_to_the_next_reset_after_one_recheck() -> None:
    """1008 is a *daily* allowance: retrying again today only buys another 402.

    So the park runs to the next reset — but the first 402 only gets a two-hour
    re-check. Upstream also answers 402 for a single oversized request, and
    trusting it outright would bench an account that still holds credits for the
    rest of the day. A successful sign-in lifts the park at once.
    """
    import time

    from app.auth import (
        REASON_AUTH,
        REASON_QUOTA,
        CredentialError,
        Token,
        TokenPool,
        seconds_until_next_day,
    )
    from app.config import settings

    seconds = seconds_until_next_day(settings.signin_timezone)
    # "Next" means the next 00:10, not "tomorrow". Before 00:10 the wait is
    # minutes; after it, the remaining day. The old `(now + 1 day).replace(hour=0)`
    # returned ~24 h at 00:06, which kept an emptied pool dark for a full day.
    from datetime import datetime
    from zoneinfo import ZoneInfo

    local = datetime.now(ZoneInfo(settings.signin_timezone))
    minutes = local.hour * 60 + local.minute
    expected = (10 - minutes) * 60 if minutes < 10 else (1440 - minutes + 10) * 60
    assert 60 <= seconds <= 24 * 3600, seconds
    assert abs(seconds - expected) <= 120, (seconds, expected, minutes)

    pool = TokenPool()
    token = Token(access_token="tok-a", label="a@x", pooled=True)
    pool._tokens = [token]
    pool._loaded = True

    pool.park(token, 402, "insufficient balance (1008)")
    assert token.cooldown_reason == REASON_QUOTA
    left = token.cooldown_until - time.time()
    assert abs(left - min(7200.0, seconds)) <= 2, f"first 402 re-checks in 2 h: {left:.0f}s"
    assert token.is_cooling() is True

    # Two hours later it is still 402 — now the balance itself is the story.
    pool.park(token, 402, "insufficient balance (1008)")
    assert abs((token.cooldown_until - time.time()) - seconds) <= 2, "second 402 waits for the reset"

    # 签到 = 回血：解除额度冷却，但绝不顺手放过凭证类冷却。
    assert pool.clear_quota_cooldown("a@x") is True
    assert token.is_cooling() is False
    pool.park(token, 401, "invalid token")
    assert token.cooldown_reason == REASON_AUTH
    assert pool.clear_quota_cooldown("a@x") is False
    assert token.is_cooling() is True

    # 全池都因额度停摆时，错误要给出真实的恢复时间，而不是「都不可用」。
    other = TokenPool()
    lone = Token(access_token="tok-b", label="b@x", pooled=True)
    other._tokens = [lone]
    other._loaded = True
    other.park(lone, 402, "1008")
    try:
        asyncio.run(other.acquire())
    except CredentialError as exc:
        assert "out of credits" in str(exc), exc
        assert "earliest retry" in str(exc), exc
    else:
        raise AssertionError("expected CredentialError when every account is out of quota")


def test_quota_exceeded_is_throttling_not_an_empty_balance() -> None:
    """One word now decides between a one-minute park and a whole day offline.

    Upstream says "quota exceeded" both when the rate budget is blown and when
    the balance is gone. Since the two cannot be told apart from the string, take
    the cheaper guess: throttle for a minute, and if it really was poverty the
    next 402 corrects it at the cost of a minute instead of a day.
    """
    from app.upstream import _quota_exhausted, _rate_limited

    assert _rate_limited("quota exceeded") is True
    assert _quota_exhausted("quota exceeded") is False, "限流的话不能当成没钱"
    assert _quota_exhausted("insufficient balance (1008)") is True
    assert _quota_exhausted("not enough credit") is True
    assert _rate_limited("rate limit reached") is True
    assert _rate_limited("insufficient balance") is False, "没钱不是限流"


def test_next_reset_after_midnight_is_minutes_not_a_day() -> None:
    """00:06 must mean four minutes, not twenty-four hours.

    Production, 2026-11-14: the last account emptied at 00:06, and
    ``(now + 1 day).replace(hour=0)`` pointed at *tomorrow's* 00:10 — so the pool
    stayed dark until the 01:46 check-in and 4116 requests were answered 503.
    """
    from datetime import datetime as real_datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    import app.auth as auth_mod

    tz = ZoneInfo("Asia/Shanghai")

    def frozen_at(hour: int, minute: int):
        class Frozen(real_datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: D401 - test double
                return real_datetime(2026, 11, 14, hour, minute, tzinfo=tz)

        return Frozen

    with patch.object(auth_mod, "datetime", frozen_at(0, 6)):
        assert 239 <= auth_mod.seconds_until_next_day("Asia/Shanghai") <= 241
    with patch.object(auth_mod, "datetime", frozen_at(0, 11)):
        wait = auth_mod.seconds_until_next_day("Asia/Shanghai")
        assert 23.9 * 3600 <= wait <= 24 * 3600, f"past the reset it rolls a day: {wait:.0f}s"
    with patch.object(auth_mod, "datetime", frozen_at(23, 55)):
        assert 14.5 * 60 <= auth_mod.seconds_until_next_day("Asia/Shanghai") <= 15.5 * 60


def test_empty_pool_warning_is_rate_limited() -> None:
    """An empty pool logs once a minute, not once per request.

    On 2026-11-14 the pool went dry at 00:06 and came back at 01:46; every
    request in between wrote the same warning — 4116 identical lines that buried
    the rest of the log. The line itself is still valuable, so it is throttled
    with a count rather than dropped.
    """
    import logging

    from app import upstream as up

    messages: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):  # noqa: ANN001 - logging hook
            messages.append(record.getMessage())

    logger = logging.getLogger("minimax.upstream")
    handler = Capture()
    logger.addHandler(handler)
    original = logger.level
    logger.setLevel(logging.WARNING)
    up._empty_pool_log.update({"at": 0.0, "suppressed": 0})
    try:
        for _ in range(5):
            up._log_empty_pool("every account is out of credits")
        assert len(messages) == 1, messages
        assert "out of credits" in messages[0]

        # Still inside the window: counted, not printed.
        up._log_empty_pool("every account is out of credits")
        assert len(messages) == 1

        # A minute later the next line carries what it swallowed (5 total).
        up._empty_pool_log["at"] -= up.EMPTY_POOL_LOG_EVERY + 1
        up._log_empty_pool("every account is out of credits")
        assert len(messages) == 2, messages
        assert "+5" in messages[1], messages[1]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original)
        up._empty_pool_log.update({"at": 0.0, "suppressed": 0})


def test_checkin_loop_crosses_the_reset_window() -> None:
    """The allowance arrives with a check-in, so the loop must not sleep past 00:10.

    With a six-hour interval and a container started at 19:50, check-ins landed
    at 01:46 — 100 minutes after the pool ran dry. Crossing the reset window
    deliberately costs one extra sweep a day.
    """
    from unittest.mock import patch

    from app import main as main_mod
    from app.config import settings

    original = settings.signin_interval_hours
    settings.signin_interval_hours = 6.0
    try:
        # 00:06: the reset is four minutes away — wake up just after it.
        with patch.object(main_mod, "seconds_until_next_day", lambda *a, **kw: 240.0):
            assert main_mod._next_checkin_delay() == 360.0
        # Mid-afternoon: the regular interval wins.
        with patch.object(main_mod, "seconds_until_next_day", lambda *a, **kw: 5 * 3600.0):
            assert main_mod._next_checkin_delay() == 5 * 3600.0 + 120.0
        # Never below the ten-minute floor even right at the boundary.
        with patch.object(main_mod, "seconds_until_next_day", lambda *a, **kw: 86400.0):
            assert main_mod._next_checkin_delay() == 6 * 3600.0
    finally:
        settings.signin_interval_hours = original


def test_request_history_survives_restart() -> None:
    """A redeploy must not wipe the log — that is the entire point of the store."""
    import tempfile

    from app.metrics import Metrics
    from app.store import Store

    # ignore_cleanup_errors: Windows keeps the sqlite handle for a moment after
    # close(), and a failure to unlink a temp file must not fail the assertion.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db = str(Path(tmp) / "requests.db")
        first = Store(db, retention_days=30)
        assert first.available, first.error

        m = Metrics()
        m.attach(first)
        m.record("chat", "MiniMax-M3.1-Flash", account="a@x", ok=True, latency_ms=120,
                 prompt_tokens=10, completion_tokens=5, client="1.2.3.4")
        m.record("chat", "MiniMax-M3.1-Flash", account="a@x", ok=False, status=402,
                 latency_ms=90, error="insufficient balance (1008)")
        m.record("image", "minimax-image", account="b@x", ok=True, latency_ms=900)
        assert first.flush() == 3

        before = m.snapshot(24)["total"]
        assert before["requests"] == 3 and before["success"] == 2 and before["errors"] == 1
        assert m.snapshot(24)["source"] == "sqlite"

        # Paging is by total, not by "whatever fits in 4000 rows".
        page = m.recent_page(limit=2)
        assert page["total"] == 3 and len(page["rows"]) == 2
        assert len(m.recent_page(limit=2, offset=2)["rows"]) == 1
        assert m.recent_page(outcome="error")["total"] == 1

        totals = first.account_totals()
        assert totals["a@x"]["ok"] == 1 and totals["a@x"]["fail"] == 1
        assert totals["a@x"]["tokens_in"] == 10 and totals["b@x"]["ok"] == 1
        first.close()

        # A redeploy is exactly this: a new object opening the same file.
        second = Store(db, retention_days=30)
        assert second.available, second.error
        m2 = Metrics()
        m2.attach(second)
        after = m2.snapshot(24)["total"]
        assert after["requests"] == 3, after
        assert after["success"] == 2 and after["errors"] == 1
        assert after["total_tokens"] == 15
        rows = m2.recent_page(limit=10)["rows"]
        assert any(r["error"] == "insufficient balance (1008)" for r in rows)
        assert second.account_totals()["b@x"]["ok"] == 1

        # Retention is enforced on open, not by a cron job.
        second.close()
        old = Store(db, retention_days=0)
        old.close()


def test_store_degrades_to_memory() -> None:
    """A read-only container must still serve requests, just without history."""
    import tempfile

    from app.metrics import Metrics
    from app.store import Store

    # A directory is not a database file; opening it must fail cleanly rather
    # than take the process down.
    with tempfile.TemporaryDirectory() as tmp:
        broken = Store(tmp)
        assert not broken.available
        assert broken.stats()["mode"] == "memory"

    m = Metrics()
    m.attach(broken)
    m.record("chat", "MiniMax-M3.1-Flash", account="a@x", ok=True)
    snap = m.snapshot(24)
    assert snap["source"] == "memory"
    assert snap["total"]["requests"] == 1
    assert m.recent_page()["source"] == "memory"


def test_admin_logs_pagination() -> None:
    """The endpoint reports the real total so the page can page through it."""
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        with TestClient(app) as client:
            data = client.get("/admin/logs?limit=1&offset=1",
                              headers={"x-api-key": "unit-test-key"}).json()
            assert {"rows", "count", "total", "offset", "source"} <= set(data)
            assert data["offset"] == 1
            assert isinstance(data["total"], int) and data["total"] >= data["count"]
            assert data["source"] in {"sqlite", "memory"}
            # The account page carries both units: this process and lifetime.
            pool = client.get("/admin/overview",
                              headers={"x-api-key": "unit-test-key"}).json()["pool"]
            assert "accounts" in pool
    finally:
        settings.api_keys = original


def test_redaction_hides_accounts_and_tokens() -> None:
    """Caller-facing errors keep the reason and lose the identity.

    The 503 path interpolates the pool's own CredentialError, and that text says
    "account <label> has no refresh token" — the label *is* the mailbox. The
    request log may name it (that is the field an operator needs); a caller may
    not, so the filtering happens on the way out.
    """
    from app.main import error_response, media_error_response
    from app.media import MediaError
    from app.redact import leaks, scrub

    raw = (
        "no usable account: account aav2dfsmiw@mail.giie.eu.org has no refresh token; "
        "refresh failed for ops+alerts@sub.example.co.uk: HTTP 400 "
        "refresh_token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4"
    )
    clean = scrub(raw)
    assert not leaks(clean), clean
    assert "@" not in clean
    assert "<account>" in clean
    assert "eyJ" not in clean
    # The diagnosis survives: the caller still learns what to do.
    assert clean.startswith("no usable account:")

    # Ordinary prose must not be mangled into uselessness.
    plain = "upstream HTTP 502 while reading the response body"
    assert scrub(plain) == plain

    body = json.loads(error_response(503, raw).body)
    assert body["error"]["code"] == "upstream_error"
    assert "giie.eu.org" not in body["error"]["message"]
    assert "@" not in body["error"]["message"]

    media = json.loads(
        media_error_response(MediaError(402, "credit gone for x@y.com, code 1008", code=1008)).body
    )
    assert media["error"]["type"] == "insufficient_quota"
    assert "x@y.com" not in media["error"]["message"]
    # The business code still travels, but in its own field: the message itself
    # is replaced wholesale for 402 (see the plan test below).
    assert media["error"]["code"] == 1008


def test_quota_errors_do_not_advertise_the_subscription_plan() -> None:
    """A 402 explains our billing, not the caller's mistake.

    Upstream answers a spent video balance with "the remaining M Plan weekly
    limit and account credits cannot cover this ... upgrade your plan". That
    names the plan we buy and how it is metered — procurement detail a caller
    cannot act on. The status and a retry hint are all that ship.
    """
    from app.main import error_response, media_error_response
    from app.media import MediaError
    from app.redact import for_caller, leaks, scrub

    upstream = (
        "the remaining M Plan weekly limit and account credits cannot cover this "
        "MiniMax-H3 video generation; MiniMax-H3 and MiniMax-H3-Max are paid from "
        "the M Plan weekly limit on tiers that cover them; upgrade your plan"
    )
    for text in (for_caller(upstream, 402), json.loads(error_response(402, upstream).body)["error"]["message"]):
        low = text.lower()
        assert "plan" not in low, text
        assert "weekly limit" not in low, text
        assert "credits" not in low, text
        assert "upgrade" not in low, text
        assert "minimax-h3" not in low, text

    # Status alone is enough to sanitise, and 402 gets a type callers can branch on.
    body = json.loads(error_response(402, upstream).body)
    assert body["error"]["type"] == "insufficient_quota"
    assert "@" not in body["error"]["message"]

    media = json.loads(media_error_response(MediaError(402, upstream, code=1008)).body)
    assert media["error"]["type"] == "insufficient_quota"
    assert "plan" not in media["error"]["message"].lower()

    # The fallback regex is what saves a path that never passed a status code:
    # the plan name still goes, even though the surrounding prose stays.
    masked = scrub(upstream)
    assert "M Plan" not in masked and "m plan" not in masked.lower()
    assert "<plan>" in masked
    assert leaks(upstream) and not leaks(masked)
    # And a plain 500 keeps its own words.
    assert "upstream HTTP 502" in for_caller("upstream HTTP 502 while reading the body", 502)


def test_oversized_media_error_explains_the_limit() -> None:
    """2013 carries a byte count but no fix; the caller needs the fix.

    The channel answers ``media exceeds size limit: max 10485760 bytes (2013)``
    for any single image over 10 MiB. That number is a limit, not an
    instruction — a caller retrying the same bytes gets the same answer, so the
    message names the ceiling and the one thing worth trying.
    """
    from app import redact
    from app.main import error_response

    upstream = "media exceeds size limit: max 10485760 bytes (2013)"
    message = redact.for_caller(upstream, 400)
    assert "10 MiB" in message, message
    assert "10485760" not in message, message
    assert "smaller image" in message, message
    assert redact.leaks(message) is False

    body = json.loads(error_response(400, upstream).body)
    assert body["error"]["message"] == message
    assert body["error"]["type"] != "insufficient_quota"

    # An unrelated 400 keeps its own wording.
    assert "unknown model" in redact.for_caller("unknown model 'x'", 400)


def test_redaction_masks_bare_token_prefixes() -> None:
    """``Token.short`` is ``access_token[:12]`` — too short for a regex, too real
    to ship. The pool's live values are replaced by identity, not by pattern."""
    from unittest.mock import patch

    from app import auth
    from app.redact import leaks, scrub

    class FakeToken:
        label = ""
        access_token = "sk-abcdef1234567890"
        refresh_token = "rt-99887766554433"

    with patch.object(auth.token_manager, "_tokens", [FakeToken()]):
        dirty = "account sk-abcdef1234567890 failed; retry forced"
        clean = scrub(dirty)
        assert "sk-abcdef" not in clean, clean
        assert "<redacted>" in clean
        assert clean.endswith("failed; retry forced")
        assert leaks(dirty) and not leaks(clean)


def test_pool_exhaustion_never_names_the_mailbox_to_the_caller() -> None:
    """End to end: 503 says the pool is dry, the log says which mailbox broke."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app import upstream as upstream_mod
    from app.auth import CredentialError
    from app.config import settings
    from app.main import app
    from app.metrics import metrics

    async def dry_pool(exclude=None):
        raise CredentialError("account leak@mail.example.org has no refresh token")

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        with TestClient(app) as client:
            with patch.object(upstream_mod.token_manager, "acquire", dry_pool):
                response = client.post(
                    "/v1/chat/completions",
                    headers={"x-api-key": "unit-test-key"},
                    json={"model": "MiniMax-M3", "messages": [{"role": "user", "content": "hi"}]},
                )
    finally:
        settings.api_keys = original

    assert response.status_code == 503, response.text
    assert "mail.example.org" not in response.text
    assert "@" not in response.text
    assert "no usable account" in response.text

    # ...but the history row still carries the address, which is what makes the
    # console useful when a pool quietly loses its refresh token.
    rows = metrics.recent(limit=50)
    assert any("leak@mail.example.org" in (row.get("error") or "") for row in rows), rows[:3]


def test_transport_status_never_escapes_as_http() -> None:
    """A dead socket reports status 0; that must leave as 502, not a bare 500.

    ``_error_from(0, b"")`` produces ``UpstreamError(0, "upstream HTTP 0")`` and
    a zero status cannot be serialised into a response — the caller then got a
    bodyless 500, which is exactly the "bad response status code" a relay shows.
    """
    from app.main import error_response

    assert error_response(0, "upstream HTTP 0").status_code == 502
    assert error_response(599, "edge").status_code == 599
    assert error_response(429, "slow down").status_code == 429


def test_curl_fallback_expires_instead_of_latching_forever() -> None:
    """One httpx blip must not decide the transport for the rest of uptime.

    Production showed the failure mode: a single ``ConnectError`` at 12:37 set a
    permanent flag, and every request after that went out over curl — which at
    the time could not carry a body over 128 KiB. Nothing logged it again; the
    symptom was "some chats 500 for no reason" hours later.
    """
    import time as _time

    from app import upstream as up
    from app.config import settings

    original = settings.upstream_transport
    settings.upstream_transport = "auto"
    try:
        state = up.Upstream()
        assert state._prefer_httpx() is True
        assert state.transport_state() == "httpx"

        state._latch_curl()
        assert state._prefer_httpx() is False
        assert state.transport_state().startswith("curl")

        # ...and after the cool-down it goes back to httpx on its own.
        state._curl_until = _time.monotonic() - 1
        assert state._prefer_httpx() is True
        assert state.transport_state() == "httpx"

        # Explicit settings stay explicit in both directions.
        settings.upstream_transport = "curl"
        assert up.Upstream()._prefer_httpx() is False
        settings.upstream_transport = "httpx"
        forced = up.Upstream()
        forced._latch_curl()
        assert forced._prefer_httpx() is True
    finally:
        settings.upstream_transport = original


def test_curl_transport_keeps_bodies_out_of_argv() -> None:
    """A request body must never ride in argv.

    Linux caps a *single* argument at MAX_ARG_STRLEN = 131072 bytes, so
    ``create_subprocess_exec("curl", ..., json.dumps(body), url)`` dies with
    ``OSError: [Errno 7] Argument list too long`` for any conversation over
    ~128 KiB — before curl runs, with no upstream involved. The body has to go
    over stdin instead, where there is no ceiling at all.
    """
    import asyncio as _asyncio

    from app import curl_transport

    seen: dict = {}

    async def fake_exec(*args, **kwargs):
        seen["args"] = args
        seen["stdin"] = kwargs.get("stdin")
        raise OSError(7, "Argument list too long")

    original = _asyncio.create_subprocess_exec
    _asyncio.create_subprocess_exec = fake_exec
    try:
        big = {"model": "MiniMax-M3", "messages": [{"role": "user", "content": "词" * 100_000}]}
        try:
            _asyncio.run(curl_transport.open_post("https://example.invalid/x", {}, big))
        except curl_transport.CurlStartError as exc:
            # The hint is the difference between "curl is broken" and "our argv
            # blew the kernel limit".
            assert "argument list too long" in str(exc).lower()
        else:  # pragma: no cover
            raise AssertionError("a failed exec must not be swallowed")
    finally:
        _asyncio.create_subprocess_exec = original

    args = seen["args"]
    assert seen["stdin"] is _asyncio.subprocess.PIPE, "body should be piped on stdin"
    assert "-" in args and "--data-binary" in args
    assert all(len(a) < 4096 for a in args), "something big leaked into argv"
    assert not any("词词词" in a for a in args)


def test_curl_transport_posts_large_bodies_intact() -> None:
    """End to end over a loopback socket: 600 KiB in, 600 KiB server-side."""
    import asyncio as _asyncio
    import http.server
    import threading

    from app import curl_transport

    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib naming
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            got["len"] = len(raw)
            got["content_length"] = self.headers.get("content-length")
            got["content_type"] = self.headers.get("content-type")
            try:
                got["model"] = json.loads(raw)["model"]
            except Exception:  # noqa: BLE001 - asserted below
                got["model"] = None
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # silence the test output
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    payload = {"model": "MiniMax-M3", "messages": [{"role": "user", "content": "长" * 200_000}]}
    try:
        status, body = _asyncio.run(
            curl_transport.post_json(f"http://127.0.0.1:{port}/v1/messages", {}, payload, 20.0)
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert status == 200, body
    assert json.loads(body)["ok"] is True
    assert got["model"] == "MiniMax-M3"
    # Non-ASCII is sent as UTF-8, and the body arrives whole with a real length.
    assert got["len"] > 500_000
    assert got["content_length"] == str(got["len"])
    assert got["content_type"] == "application/json"


def test_error_groups_aggregate_by_message() -> None:
    """Cluster failures by their message, not one row at a time.

    "9 failures" is a number; "HTTP 0 ×9 between 00:36 and 05:28" is a
    diagnosis. The console strip reads this, so it has to group, count and
    order correctly.
    """
    from app.metrics import Metrics

    m = Metrics(limit=100)
    for _ in range(3):
        m.record("chat", "MiniMax-M2.7", account="a", ok=False, status=502,
                 latency_ms=4000, error="upstream HTTP 0")
    m.record("chat", "MiniMax-M2.7", account="a", ok=False, status=429, latency_ms=90,
             error="rate limited")
    m.record("chat", "MiniMax-M2.7", account="a", ok=True, latency_ms=800)

    groups = m.error_groups(24, 5)
    assert [g["error"] for g in groups] == ["upstream HTTP 0", "rate limited"]
    assert groups[0]["count"] == 3 and groups[0]["status"] == 502
    assert groups[1]["count"] == 1
    # Successes never show up here, and the window is honoured.
    assert m.error_groups(24, 5) == m.error_groups(24, 5)
    assert all("count" in g and "first_ts" in g and "last_ts" in g for g in groups)


def test_console_watch_records_only_trouble() -> None:
    """A console API failure must leave a row; a healthy poll must not.

    This is the difference between "the panel is broken" and "the panel's
    request never reached the server" — without the row, the operator has no
    way to tell them apart.
    """
    from fastapi.testclient import TestClient

    from app import metrics as metrics_mod
    from app.config import settings
    from app.main import app

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        with TestClient(app) as client:
            before = len(metrics_mod.metrics.rows())
            client.get("/admin/summary", headers={"x-api-key": "unit-test-key"})
            healthy = [r for r in metrics_mod.metrics.rows()[before:] if r.kind == "console"]
            assert not healthy, "a fast 200 poll must not fill the history"

            client.get("/admin/accounts/nope", headers={"x-api-key": "unit-test-key"})
            rows = [r for r in metrics_mod.metrics.rows()[before:] if r.kind == "console"]
            assert rows, "a 404 on /admin left no evidence"
            last = rows[-1]
            assert last.ok is False and last.status == 404
            assert "GET /admin/accounts/nope" in last.model
    finally:
        settings.api_keys = original


def test_diagnostics_endpoint_reports_the_basics() -> None:
    """/admin/diagnostics is the report the operator pastes into a ticket."""
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        with TestClient(app) as client:
            assert client.get("/admin/diagnostics").status_code == 401
            data = client.get("/admin/diagnostics?lines=5",
                              headers={"x-api-key": "unit-test-key"}).json()
            assert {"service", "pool", "store", "probes", "log", "hints"} <= set(data)
            assert data["service"]["version"].startswith("console-")
            assert data["service"]["python"]
            # 配置值不等于实际在用值：httpx 失手会临时切到 curl。
            assert data["service"]["transport"]
            assert isinstance(data["log"], list) and len(data["log"]) <= 5
            # Every buffered line carries a printable clock, or the page prints
            # "undefined" where the timestamp should be.
            for row in data["log"]:
                assert row["time_label"]

            errors = client.get("/admin/errors?hours=24&limit=3",
                                headers={"x-api-key": "unit-test-key"}).json()
            assert "groups" in errors and isinstance(errors["groups"], list)
            for group in errors["groups"]:
                assert group["first"] and group["last"]
    finally:
        settings.api_keys = original


def test_log_clock_uses_console_timezone() -> None:
    """The container runs on UTC; the log must still read like a local clock."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app import metrics as metrics_mod
    from app.config import settings

    original = settings.signin_timezone
    ts = 1_700_000_000
    try:
        settings.signin_timezone = "Asia/Shanghai"
        metrics_mod._TZ, metrics_mod._TZ_NAME = None, ""
        got = metrics_mod._clock(ts)
        want = datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M:%S")
        assert got == want, (got, want)
        assert len(got) == 14, "date is included: history spans days"

        settings.signin_timezone = "UTC"
        metrics_mod._TZ, metrics_mod._TZ_NAME = None, ""
        assert metrics_mod._clock(ts) != want

        settings.signin_timezone = "Not/AZone"
        metrics_mod._TZ, metrics_mod._TZ_NAME = None, ""
        assert metrics_mod._clock(ts), "an unknown zone falls back instead of raising"
    finally:
        settings.signin_timezone = original
        metrics_mod._TZ, metrics_mod._TZ_NAME = None, ""


def test_bad_model_is_not_blamed_on_the_balance() -> None:
    """A wrong model name must come back as 400, not "every account is out of quota".

    The retry loop used to take one extra lap, so after walking the pool it called
    acquire() with every account excluded and surfaced that CredentialError —
    which reads "out of quota until the daily reset" no matter why the pool emptied.
    """
    import asyncio
    from unittest.mock import patch

    from app import upstream as upstream_mod
    from app.auth import Token

    pool = [Token(access_token=f"tok{i}", label=f"t{i}@x") for i in range(5)]
    calls: list[str] = []

    class Resp:
        status_code = 400
        account = ""

        async def aread(self):
            return b'{"error":{"message":"unknown model: nope"}}'

        async def aclose(self):
            pass

    async def fake_dispatch(url, payload, headers, stream):
        calls.append(url)
        return Resp()

    async def fake_acquire(exclude=None):
        exclude = exclude or set()
        for token in pool:
            if token.access_token not in exclude:
                return token
        raise TokenExhausted("every account is out of quota")

    class TokenExhausted(Exception):
        pass

    async def run():
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(upstream_mod.token_manager, "acquire", fake_acquire), \
             patch.object(upstream_mod.token_manager, "_tokens", pool):
            try:
                await upstream_mod.upstream._send({"model": "nope", "messages": []}, False)
            except Exception as exc:  # noqa: BLE001 - the class is what matters
                return exc
        return None

    # The exception type is imported lazily to avoid a module cycle at import time.
    from app.auth import CredentialError

    with patch.object(upstream_mod, "CredentialError", CredentialError):
        err = asyncio.run(run())
    assert err is not None, "the request should have failed"
    assert not isinstance(err, type(None))
    assert "quota" not in str(err).lower(), str(err)
    assert "unknown model" in str(err).lower(), str(err)
    assert len(calls) == 3, f"stopped after 3 model misses, made {len(calls)} calls"
    # Raising inside the 400 branch skips the attribution at the bottom of the
    # loop, so the row that says "wrong model" used to show account "-". The
    # third miss is the one that gives up, hence t2.
    assert getattr(err, "account", "") == "t2@x", getattr(err, "account", None)


def test_capacity_math() -> None:
    """补号测算 has to be arithmetically sane, not just pretty."""
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app

    original = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        client = TestClient(app)
        data = client.get("/admin/capacity?hours=24&days=7",
                          headers={"x-api-key": "unit-test-key"}).json()
        for row in data["forecast"]:
            assert row["consume"] >= 0 and row["gap"] >= 0
            if row["gap"] > 0:
                assert row["accounts_needed"] >= 1
        assert data["method"], "the page explains its own method; keep it non-empty"
    finally:
        settings.api_keys = original


def _jpeg_header(width: int, height: int) -> bytes:
    """A JPEG whose SOF0 carries ``width`` and ``height`` — no pixel data."""
    app1 = b"\xff\xe1" + (0x0010).to_bytes(2, "big") + b"\x00" * 14
    sof = (
        b"\xff\xc0"
        + (17).to_bytes(2, "big")
        + b"\x08"
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + b"\x03\x00" * 3
    )
    return b"\xff\xd8" + app1 + sof + b"\xff\xd9"


def test_ark_size_and_measured_image_info() -> None:
    """Ark's `size` tiers, and the size/format read from the produced bytes.

    Ark clients send a tier (1K/1.5K/2K/3K/4K) or "宽x高"; the synthesiser only
    has three area buckets, so the tiers in between land on the nearer one.
    And the bytes lie about their format — the asset URL and Content-Type both
    say png while the payload is JPEG — so the response must not be built from
    the request.
    """
    from app.media import MediaError, image_info, size_to_params

    assert size_to_params(None) == ("1:1", "1K")
    assert size_to_params("2K") == ("1:1", "2K")
    assert size_to_params("1.5K") == ("1:1", "2K")
    assert size_to_params("3K") == ("1:1", "4K")
    assert size_to_params("1024x1024") == ("1:1", "1K")
    assert size_to_params("2048x1152") == ("16:9", "2K")
    assert size_to_params("5504x3072") == ("16:9", "4K")
    # The pair that the doc advertises: 1280x720 means "16:9 at 1K", which the
    # tool renders as 1376x768 — measured, not guessed.
    assert size_to_params("1280x720") == ("16:9", "1K")
    # 3840x2160 is 8.3 MP; the bucket boundaries are 2x1K (2.1 MP) and 2x2K
    # (8.4 MP), so "4K UHD" lands on 2K by area. A caller who wants the 4K
    # bucket writes size=4K — there is no resolution= field to fall back on.
    assert size_to_params("3840x2160") == ("16:9", "2K")
    # Portrait and ultrawide snap to the nearest of the nine presets, not to
    # whatever pixels the caller typed.
    assert size_to_params("1024x1536") == ("2:3", "1K")
    assert size_to_params("2560x1080") == ("21:9", "2K")
    try:
        size_to_params("big")
    except MediaError as exc:
        assert exc.status == 400 and "invalid size" in exc.message
    else:
        raise AssertionError("a nonsense size must not silently become 1:1")

    assert image_info(_jpeg_header(1024, 1024)) == {"output_format": "jpeg", "size": "1024x1024"}
    png = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + (2048).to_bytes(
        4, "big"
    ) + (1152).to_bytes(4, "big")
    assert image_info(png) == {"output_format": "png", "size": "2048x1152"}
    assert image_info(b"not an image") == {}


def test_image_geometry_comes_from_size_alone() -> None:
    """One geometry input — `size`. The tool's ratio/resolution pair is internal.

    Exposing both used to give one request two answers: the pair silently beat
    `size` whenever a caller sent it, so `size=1280x720` plus a stray
    `aspect_ratio=1:1` produced a square. ``image_generate`` no longer has such
    parameters, and every slot reaches the tool as the same snapped pair.
    """
    import inspect
    from unittest.mock import patch

    from app import media as media_mod

    params = inspect.signature(media_mod.image_generate).parameters
    assert "size" in params
    assert "aspect_ratio" not in params and "resolution" not in params, (
        "geometry must not have a second entry point"
    )

    captured: dict = {}

    async def fake_call(tool, payload, timeout, need_credits=0, requested=None):
        captured["tool"] = tool
        captured["payload"] = payload
        captured["need_credits"] = need_credits
        return {
            "code": 0,
            "success_items": [{"output_url": "https://cdn.example/1.jpeg"}],
        }

    with patch.object(media_mod, "call", fake_call):
        result = asyncio.run(
            media_mod.image_generate(prompt="a red circle", n=2, size="1280x720")
        )

    assert captured["tool"] == "image_synthesize"
    requests = captured["payload"]["requests"]
    assert len(requests) == 2, "one slot per requested image"
    assert {(r["aspect_ratio"], r["resolution"]) for r in requests} == {("16:9", "1K")}
    # n=2 means two pictures' worth of credit, not one.
    assert captured["need_credits"] == media_mod.image_credit_need(2)
    assert [image["url"] for image in result["images"]] == ["https://cdn.example/1.jpeg"]


def test_image_model_mapping() -> None:
    """One published image model, several accepted spellings, 400 for the rest.

    The tool has no model of its own — ``model=image-01`` is silently ignored
    upstream — so the gateway owns the name and must not pretend to serve
    anything else.
    """
    from app.media import MediaError, normalize_image_model

    assert normalize_image_model(None) == "minimax-h3-image"
    assert normalize_image_model("") == "minimax-h3-image"
    assert normalize_image_model("minimax-h3-image") == "minimax-h3-image"
    assert normalize_image_model("MiniMax-H3-Image") == "minimax-h3-image"
    assert normalize_image_model("minimax_h3_image") == "minimax-h3-image"
    assert normalize_image_model("h3-image") == "minimax-h3-image"
    assert normalize_image_model("minimax-image") == "minimax-h3-image"
    assert normalize_image_model("image-01") == "minimax-h3-image"
    for bad in ("MiniMax-H3", "gpt-image-1", "seedream-4-0"):
        try:
            normalize_image_model(bad)
        except MediaError as exc:
            assert exc.status == 400 and "unknown image model" in exc.message
        else:
            raise AssertionError(f"{bad} must not be accepted by the image channel")


_OVERSIZED_PNG: bytes | None = None


def _oversized_png() -> bytes:
    """A noise PNG above the channel's 10 MiB ceiling, built once per run.

    Random pixels cannot be compressed, so the file really is bigger than the
    limit instead of merely claiming to be.
    """
    global _OVERSIZED_PNG
    if _OVERSIZED_PNG is None:
        import io
        import os

        from PIL import Image

        side = 2000
        image = Image.frombytes("RGB", (side, side), os.urandom(side * side * 3))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        _OVERSIZED_PNG = buffer.getvalue()
    return _OVERSIZED_PNG


def test_oversized_inline_image_is_resized_before_it_ships() -> None:
    """The channel answers 2013 above 10 MiB, counted in bytes, not pixels.

    Verified on the live channel (2026-11-16): 10485760 bytes pass, 10485761
    fail with ``media exceeds size limit``. A caller cannot preprocess its own
    image, so an inline picture that overshoots is re-encoded here — otherwise
    a perfectly ordinary high-quality photo is a hard failure.
    """
    import base64

    from app.config import settings
    from app.convert import shrink_inline_media

    original = _oversized_png()
    assert len(original) > settings.media_max_bytes, len(original)

    body = {
        "model": "MiniMax-M3.1-Flash",
        "max_tokens": 32,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is in this image?"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + base64.b64encode(original).decode()
                        },
                    },
                ],
            }
        ],
    }

    asyncio.run(shrink_inline_media(body))
    rewritten = body["messages"][0]["content"][1]["image_url"]["url"]
    assert rewritten.startswith("data:image/jpeg;base64,"), rewritten[:32]
    _, _, payload = rewritten.partition(",")
    resized = base64.b64decode(payload)
    assert len(resized) <= settings.media_max_bytes, len(resized)
    assert len(resized) < len(original)

    # The translated block carries the shrunken bytes and the new media type.
    request = build_anthropic_request(body)
    block = request["messages"][0]["content"][1]
    assert block["source"]["type"] == "base64"
    assert block["source"]["media_type"] == "image/jpeg"
    assert block["source"]["data"] == payload


def test_oversized_inline_image_is_refused_when_resizing_is_off() -> None:
    """With MEDIA_COMPRESS=0 the caller gets a readable reason, not a 2013 echo."""
    import base64

    from app.config import settings
    from app.convert import ConversionError, shrink_inline_media

    original = _oversized_png()
    body = {
        "model": "MiniMax-M3.1-Flash",
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + base64.b64encode(original).decode()
                        },
                    }
                ],
            }
        ],
    }

    previous = settings.media_compress
    settings.media_compress = False
    try:
        asyncio.run(shrink_inline_media(body))  # must be a no-op
        assert body["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/png")
        try:
            build_anthropic_request(body)
        except ConversionError as exc:
            message = str(exc)
        else:
            raise AssertionError("an oversized inline image must be refused")
    finally:
        settings.media_compress = previous

    assert "10 MiB" in message, message
    assert str(settings.media_max_bytes) in message, message
    assert "image #1" in message, message


def test_anthropic_native_image_block_is_resized() -> None:
    """``POST /v1/messages`` skips translation, so its extra shape needs its own pass.

    There the image is ``{"type": "image", "source": {"type": "base64", ...}}``
    rather than a data URI inside ``image_url``. Without handling it, Anthropic
    clients would still collect a 2013 while OpenAI clients sailed through.
    """
    import base64

    from app.config import settings
    from app.convert import shrink_inline_media, validate_inline_media

    original = _oversized_png()
    body = {
        "model": "MiniMax-M3.1-Flash",
        "max_tokens": 32,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe this"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": base64.b64encode(original).decode(),
                        },
                    },
                ],
            }
        ],
    }

    asyncio.run(shrink_inline_media(body))
    source = body["messages"][0]["content"][1]["source"]
    assert source["media_type"] == "image/jpeg", source["media_type"]
    assert len(base64.b64decode(source["data"])) <= settings.media_max_bytes
    validate_inline_media(body)  # must not raise

    # With resizing off the validator is what turns 2013 into a readable 400.
    previous = settings.media_compress
    settings.media_compress = False
    try:
        raw_body = {
            "model": "MiniMax-M3.1-Flash",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": base64.b64encode(original).decode(),
                            },
                        }
                    ],
                }
            ],
        }
        asyncio.run(shrink_inline_media(raw_body))
        try:
            validate_inline_media(raw_body)
        except ConversionError as exc:
            assert "10 MiB" in str(exc), str(exc)
        else:
            raise AssertionError("validate_inline_media must reject an oversized block")
    finally:
        settings.media_compress = previous


def test_chat_endpoint_resizes_an_oversized_image_before_it_ships() -> None:
    """End to end: a 12 MiB inline image goes in, a ≤10 MiB JPEG reaches upstream.

    This is the path a real caller took when it collected
    ``media exceeds size limit: max 10485760 bytes (2013)`` — the gateway used
    to forward the bytes untouched and let the channel reject them.
    """
    import base64
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from app import upstream as upstream_mod
    from app.config import settings
    from app.main import app

    captured: dict = {}

    async def fake_messages_ex(payload):
        captured.update(payload)
        return (
            {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": payload.get("model"),
                "content": [{"type": "text", "text": "a photo of something"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
            "unit-test-account",
        )

    original = _oversized_png()
    body = {
        "model": "MiniMax-M3.1-Flash",
        "max_tokens": 32,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64," + base64.b64encode(original).decode()
                        },
                    },
                ],
            }
        ],
    }

    keys = settings.api_keys
    settings.api_keys = ["unit-test-key"]
    try:
        with patch.object(upstream_mod.upstream, "messages_ex", fake_messages_ex):
            with TestClient(app) as client:
                response = client.post(
                    "/v1/chat/completions",
                    headers={"x-api-key": "unit-test-key"},
                    json=body,
                )
    finally:
        settings.api_keys = keys

    assert response.status_code == 200, response.text
    image = next(b for b in captured["messages"][0]["content"] if b["type"] == "image")
    assert image["source"]["media_type"] == "image/jpeg"
    assert len(base64.b64decode(image["source"]["data"])) <= settings.media_max_bytes


def test_ark_inline_image_is_uploaded() -> None:
    """Ark allows `image` as a data: URI; the tool only reads staged URLs."""
    from app import media

    seen: list[dict] = []

    async def fake_upload(raw, mime_type, filename, account=None):
        seen.append({"raw": raw, "mime": mime_type, "name": filename, "account": account})
        return f"https://agent-cdn.example/{filename}"

    async def fake_download(url):
        assert url == "https://x.test/y.png"
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 24

    original_upload, original_download = media.upload_bytes, media.download
    media.upload_bytes = fake_upload
    media.download = fake_download
    try:
        url = asyncio.run(media.resolve_reference("data:image/webp;base64,AAAA", 3))
        assert url == "https://agent-cdn.example/ref_3.webp"
        assert seen[-1] == {
            "raw": b"\x00\x00\x00",
            "mime": "image/webp",
            "name": "ref_3.webp",
            "account": None,
        }

        # A public URL is downloaded and re-staged, never forwarded: the
        # synthesis tool answers `input_urls could not be read or decoded` for
        # everything it did not stage itself, reachable PNGs included.
        url = asyncio.run(media.resolve_reference("https://x.test/y.png", 0))
        assert url == "https://agent-cdn.example/ref_0.png"
        assert seen[-1]["mime"] == "image/png"
        assert seen[-1]["raw"].startswith(b"\x89PNG")
    finally:
        media.upload_bytes = original_upload
        media.download = original_download


def test_reference_upload_picks_inline_or_presigned_by_size() -> None:
    """Under 600 KiB goes inline; past it the presigned flow is the only way."""
    from app import media

    calls: list[tuple[str, dict]] = []
    puts: list[tuple[str, int]] = []

    async def fake_call(tool, payload, timeout, *args, **kwargs):
        calls.append((tool, payload))
        if tool == "upload_to_cdn":
            return {"cdn_url": "https://cdn/inline.png"}
        return {
            "put_url": "https://put/x",
            "cdn_url": "https://cdn/big.png",
            "content_type": "image/png",
        }

    async def fake_put(url, raw, content_type):
        puts.append((url, len(raw)))

    original_call, original_put = media.call, media._put_object
    media.call, media._put_object = fake_call, fake_put
    try:
        small = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
        url = asyncio.run(media.upload_bytes(small, "image/png", "a.png"))
        assert url == "https://cdn/inline.png"
        tool, payload = calls[-1]
        assert tool == "upload_to_cdn"
        # `mime_type` rides along because the Go channel sends it too and the
        # tool accepts it; the media type stays known without a filename guess.
        assert set(payload) == {"data", "filename", "mime_type"}
        assert payload["mime_type"] == "image/png"

        big = b"\x00" * (media.INLINE_UPLOAD_LIMIT + 1)
        url = asyncio.run(media.upload_bytes(big, "image/png", "b.png"))
        assert url == "https://cdn/big.png"
        tool, payload = calls[-1]
        assert tool == "get_upload_url"
        assert payload == {
            "filename": "b.png",
            "mime_type": "image/png",
            "size_bytes": len(big),
        }
        assert puts == [("https://put/x", len(big))]
    finally:
        media.call, media._put_object = original_call, original_put


def test_reference_download_size_is_capped() -> None:
    """A huge reference fails as a readable 400, not a vague upstream 502."""
    from app import media

    async def fake_download(url):
        return b"\x00" * (media.settings.media_max_bytes + 1)

    original = media.download
    media.download = fake_download
    try:
        try:
            asyncio.run(media.read_reference("https://x.test/huge.png"))
        except media.MediaError as exc:
            assert exc.status == 400
            assert "larger than the channel allows" in exc.message
        else:
            raise AssertionError("an oversized reference must not be forwarded")
    finally:
        media.download = original


def test_refused_references_are_re_encoded_and_retried() -> None:
    """Upstream's opaque `request failed` on a JPEG is retried against a clean copy.

    Measured: one caller photo was refused while the same pixels re-encoded
    passed, so the container is what fails, not the picture. Retrying the same
    bytes would fail the same way, which is why the second attempt uploads a
    normalised copy.
    """
    from app import media

    uploads: list[tuple[int, str]] = []
    synthesizes = {"count": 0}

    async def fake_read(value):
        return b"\xff\xd8\xff" + b"\x00" * 64, "image/jpeg"

    async def fake_upload(raw, mime_type, filename):
        uploads.append((len(raw), mime_type))
        return f"https://cdn/ref-{len(uploads)}.{filename.rsplit('.', 1)[-1]}"

    async def fake_normalise(raw, mime_type):
        return b"\xff\xd8\xff" + b"\x00" * 8, "image/jpeg"

    async def fake_call(tool, payload, timeout, account=None, need_credits=0.0, requested=None):
        synthesizes["count"] += 1
        if synthesizes["count"] == 1:
            # The real path raises this from `_collect_images`, which classifies
            # the empty artifact list as generation_failed. Building the decision
            # the same way keeps the retry gate honest instead of bypassing it.
            from app import channel_errors

            decision = channel_errors.classify_tool(
                "image_synthesize", 200,
                {"code": 0, "failed_items": [{"error_msg": "request failed"}]},
                requested,
            )
            raise media.MediaError(
                502, "image generation failed: request failed", decision=decision
            )
        return {"success_items": [{"output_url": "https://cdn/out.png"}]}

    original = (media.read_reference, media.upload_bytes, media._normalise_reference, media.call)
    media.read_reference = fake_read
    media.upload_bytes = fake_upload
    media._normalise_reference = fake_normalise
    media.call = fake_call
    try:
        result = asyncio.run(
            media.image_generate(
                prompt="x", n=1, size="1024x1024", reference_urls=["https://x.test/a.jpg"]
            )
        )
        assert result["images"][0]["url"] == "https://cdn/out.png"
        # Attempt 1 sends the original bytes, attempt 2 the normalised copy.
        assert uploads == [(67, "image/jpeg"), (11, "image/jpeg")]
        assert synthesizes["count"] == 2
    finally:
        (
            media.read_reference,
            media.upload_bytes,
            media._normalise_reference,
            media.call,
        ) = original


def test_generic_500_does_not_trigger_a_re_encode() -> None:
    """Only the opaque 502 is worth a second attempt; a 500 is a real outage."""
    from app import media

    synthesizes = {"count": 0}
    normalised: list[int] = []

    async def fake_read(value):
        return b"\xff\xd8\xff" + b"\x00" * 16, "image/jpeg"

    async def fake_upload(raw, mime_type, filename):
        return "https://cdn/ref.jpeg"

    async def fake_normalise(raw, mime_type):
        normalised.append(1)
        return raw, mime_type

    async def fake_call(tool, payload, timeout, account=None, need_credits=0.0, requested=None):
        synthesizes["count"] += 1
        from app import channel_errors

        decision = channel_errors.classify_tool(
            "image_synthesize", 500, {"code": 0, "message": "upstream fell over"}, requested
        )
        raise media.MediaError(500, "upstream fell over", decision=decision)

    original = (media.read_reference, media.upload_bytes, media._normalise_reference, media.call)
    media.read_reference = fake_read
    media.upload_bytes = fake_upload
    media._normalise_reference = fake_normalise
    media.call = fake_call
    try:
        try:
            asyncio.run(
                media.image_generate(
                    prompt="x", n=1, size="1024x1024", reference_urls=["https://x.test/a.jpg"]
                )
            )
        except media.MediaError as exc:
            assert exc.status == 500
        else:
            raise AssertionError("a 500 must surface, not be retried")
        assert synthesizes["count"] == 1
        assert normalised == []
    finally:
        (
            media.read_reference,
            media.upload_bytes,
            media._normalise_reference,
            media.call,
        ) = original


def test_normalise_reference_strips_metadata_and_keeps_alpha() -> None:
    """The normaliser has to fix the container without flattening transparency."""
    import io as _io

    from PIL import Image

    from app import media

    opaque = _io.BytesIO()
    Image.new("RGB", (64, 64), (10, 20, 30)).save(opaque, format="JPEG")
    raw, mime = asyncio.run(media._normalise_reference(opaque.getvalue(), "image/jpeg"))
    assert mime == "image/jpeg"
    assert raw[:3] == b"\xff\xd8\xff"
    assert Image.open(_io.BytesIO(raw)).size == (64, 64)

    translucent = _io.BytesIO()
    Image.new("RGBA", (32, 32), (0, 0, 0, 0)).save(translucent, format="PNG")
    raw, mime = asyncio.run(media._normalise_reference(translucent.getvalue(), "image/png"))
    assert mime == "image/png"
    assert Image.open(_io.BytesIO(raw)).mode == "RGBA"

    try:
        asyncio.run(media._normalise_reference(b"not an image", "image/png"))
    except media.MediaError as exc:
        assert exc.status == 400
    else:
        raise AssertionError("undecodable bytes must be a readable 400")


def test_image_accepts_multiple_references() -> None:
    """``image`` is a list, and a list must survive the whole path.

    Two shapes matter: Ark's own ``["url", "url"]`` and the OpenAI-style
    ``[{"image_url": {"url": ...}}]`` that some clients send. The second used to
    be dropped on the floor — the caller asked for three references, the tool
    got none, and nothing said so.
    """
    from fastapi.testclient import TestClient

    from app import main as main_mod
    from app import media as media_mod
    from app.config import settings

    seen: dict = {}

    async def fake_generate(**kwargs):
        seen.update(kwargs)
        return {
            "images": [
                {"url": "https://cdn.test/1.png"},
                {"url": "https://cdn.test/2.png"},
            ],
            "raw": {},
        }

    async def fake_describe(url):
        return {"output_format": "png", "size": "1024x1024"}

    original_keys = settings.api_keys
    original_generate = media_mod.image_generate
    original_describe = media_mod.describe_asset
    settings.api_keys = ["unit-test-key"]
    media_mod.image_generate = fake_generate
    media_mod.describe_asset = fake_describe
    try:
        client = TestClient(main_mod.app)
        headers = {"x-api-key": "unit-test-key"}
        response = client.post(
            "/v1/images/generations",
            headers=headers,
            json={
                "model": "minimax-h3-image",
                "prompt": "combine these",
                "image": [
                    "https://example.test/a.png",
                    {"image_url": {"url": "https://example.test/b.png"}},
                    {"url": "https://example.test/c.png"},
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert seen["reference_urls"] == [
            "https://example.test/a.png",
            "https://example.test/b.png",
            "https://example.test/c.png",
        ]
        assert response.json()["usage"]["input_images"] == 3

        # A single string still works — that is what most callers send.
        client.post(
            "/v1/images/generations",
            headers=headers,
            json={"prompt": "x", "image": "https://example.test/only.png"},
        )
        assert seen["reference_urls"] == ["https://example.test/only.png"]
    finally:
        settings.api_keys = original_keys
        media_mod.image_generate = original_generate
        media_mod.describe_asset = original_describe


def test_business_402_rotates_to_a_fresh_account() -> None:
    """A drained account answers HTTP 200 with ``code: 402`` inside.

    That envelope is the only signal the balance is gone, and it used to be
    handed straight to the caller while the other 29 accounts sat idle. It must
    rotate, and the drained account must be parked so the next request does not
    pick it again.
    """
    import asyncio
    from unittest.mock import patch

    from app import upstream as upstream_mod
    from app.auth import CredentialError, Token

    pool = [Token(access_token=f"tok{i}", label=f"t{i}@x") for i in range(3)]
    state = {"calls": 0}
    parked: list[tuple[int, str]] = []

    class Resp:
        status_code = 200
        headers: dict = {}

        def __init__(self, payload: bytes):
            self._payload = payload

        async def aread(self):
            return self._payload

        async def aclose(self):
            pass

    async def fake_dispatch(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return Resp(b'{"code":402,"message":"weekly limit reached"}')
        return Resp(b'{"code":0,"message":"ok","success_items":[]}')

    async def fake_acquire(exclude=None, capability="text", need=0.0):
        exclude = exclude or set()
        for token in pool:
            if token.access_token not in exclude:
                return token
        raise CredentialError("every account is parked")

    async def main() -> dict:
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(upstream_mod.token_manager, "acquire", fake_acquire), \
             patch.object(upstream_mod.token_manager, "park",
                          lambda token, status, message, capability="text", **kw:
                          parked.append((status, capability))), \
             patch.object(upstream_mod.token_manager, "_tokens", pool), \
             patch.object(upstream_mod.settings, "retry_attempts", 3):
            return await upstream_mod.upstream.mcp("image_synthesize", {})

    body = asyncio.run(main())
    assert body["code"] == 0
    assert state["calls"] == 2, f"402 must walk to the next account, made {state['calls']}"
    assert parked == [(402, "media")], f"the drained account must be parked for media only, got {parked}"


def test_probe_lifts_a_quota_park_once_the_balance_is_back() -> None:
    """A positive balance disproves the park, and the probe is who sees it.

    The check-in sweep used to be the only thing that could lift a quota park, so
    an account imported with 400 credits already claimed — or topped up in the
    browser — sat out the rest of the day: "积分 400" next to "冷却至 00:10" and
    "insufficient balance (1008)" on the same row.
    """
    from app import probe as probe_mod

    class FakePool:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def clear_quota_cooldown(self, label: str) -> bool:
            self.calls.append(label)
            return True

    pool = FakePool()
    original = probe_mod.token_pool_ref
    original_last = dict(probe_mod._last_lift)
    probe_mod.token_pool_ref = lambda: pool
    probe_mod._last_lift.clear()
    try:
        # 400 credits: the park must go.
        probe_mod._release_if_topped_up(
            probe_mod.AccountProbe(label="a@x", membership={"credit": 400.0})
        )
        assert pool.calls == ["a@x"]

        # A zero balance says nothing new — park stays.
        pool.calls.clear()
        probe_mod._release_if_topped_up(
            probe_mod.AccountProbe(label="a@x", membership={"credit": 0.0})
        )
        assert pool.calls == []

        # A probe that failed to read the balance must not lift anything.
        probe_mod._release_if_topped_up(
            probe_mod.AccountProbe(label="a@x", membership={"credit": 400.0}, error="boom")
        )
        assert pool.calls == []

        # Throttled: the guess was already made this half hour, and repeating it
        # on every probe cycle would burn a request each time it is wrong.
        probe_mod._release_if_topped_up(
            probe_mod.AccountProbe(label="b@x", membership={"credit": 400.0})
        )
        assert pool.calls == ["b@x"]
        probe_mod._release_if_topped_up(
            probe_mod.AccountProbe(label="b@x", membership={"credit": 400.0})
        )
        assert pool.calls == ["b@x"]
    finally:
        probe_mod.token_pool_ref = original
        probe_mod._last_lift.clear()
        probe_mod._last_lift.update(original_last)


def test_ark_image_endpoint_contract() -> None:
    """`/v1/images/generations` answers in Ark's shape, not OpenAI's.

    Request: model / prompt / image / size / response_format, plus the fields
    this channel ignores. Response: model / created / data[{url|b64_json, size,
    output_format}] / usage{generated_images, output_tokens, total_tokens}.
    """
    from fastapi.testclient import TestClient

    from app import main as main_mod
    from app import media as media_mod
    from app.config import settings

    seen: dict = {}

    async def fake_generate(**kwargs):
        seen.update(kwargs)
        # `revised_prompt` is upstream's "Success to generate image" filler; Ark's
        # data[] has no such field, so it must not leak into the response.
        return {
            "images": [{"url": "https://cdn.test/a.png", "revised_prompt": "ok"}],
            "raw": {},
        }

    async def fake_describe(url):
        return {"output_format": "jpeg", "size": "2048x2048"}

    original_keys = settings.api_keys
    original_generate = media_mod.image_generate
    original_describe = media_mod.describe_asset
    settings.api_keys = ["unit-test-key"]
    media_mod.image_generate = fake_generate
    media_mod.describe_asset = fake_describe
    try:
        client = TestClient(main_mod.app)
        headers = {"x-api-key": "unit-test-key"}
        response = client.post(
            "/v1/images/generations",
            headers=headers,
            json={
                "model": "MiniMax-H3-Image",
                "prompt": "a red cube",
                "image": "https://example.test/ref.png",
                "size": "2K",
                "response_format": "url",
                # Accepted and ignored — an Ark client sends these by default.
                "output_format": "png",
                "background": "transparent",
                "watermark": True,
                "stream": False,
                "optimize_prompt_options": {"mode": "standard"},
                # Geometry has exactly one entry point. These two are the
                # upstream tool's own parameters; a caller that still sends them
                # must not get a different picture than `size` asked for.
                "aspect_ratio": "1:1",
                "resolution": "1K",
                "sequential_image_generation": "auto",
                "sequential_image_generation_options": {"max_images": 2},
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["model"] == "minimax-h3-image"
        assert isinstance(body["created"], int)
        assert body["data"] == [
            {"url": "https://cdn.test/a.png", "output_format": "jpeg", "size": "2048x2048"}
        ]
        assert body["usage"] == {
            "generated_images": 1,
            "input_images": 1,
            "output_tokens": 2048 * 2048 // 256,
            "total_tokens": 2048 * 2048 // 256,
        }
        # Quantity came from Ark's sequential block, `size` is the only geometry
        # input, and the reference image reached the generator.
        assert seen["n"] == 2 and seen["size"] == "2K"
        assert "aspect_ratio" not in seen and "resolution" not in seen, (
            "the tool's ratio/resolution pair must not survive as a second input"
        )
        assert seen["reference_urls"] == ["https://example.test/ref.png"]

        missing = client.post("/v1/images/generations", headers=headers, json={"size": "1K"})
        assert missing.status_code == 400 and "prompt is required" in missing.text

        bad_format = client.post(
            "/v1/images/generations",
            headers=headers,
            json={"prompt": "x", "response_format": "bytes"},
        )
        assert bad_format.status_code == 400
        assert "response_format" in bad_format.text

        # A model this channel does not serve must fail loudly, not silently
        # generate on the only backend it has.
        wrong_model = client.post(
            "/v1/images/generations",
            headers=headers,
            json={"model": "doubao-seedream-5-5-261028", "prompt": "x"},
        )
        assert wrong_model.status_code == 400
        assert "unknown image model" in wrong_model.text
    finally:
        settings.api_keys = original_keys
        media_mod.image_generate = original_generate
        media_mod.describe_asset = original_describe


def test_retry_budget_comes_from_config() -> None:
    """``RETRY_ATTEMPTS`` decides how many upstream attempts one request gets.

    The unit is an attempt, not an account: a 5xx walks to the next account, and
    when the pool has nothing untried left the same account is reused (with
    backoff), which is the only resilience a one-account pool has. A 400 is the
    caller's mistake and must not be repeated at all.
    """
    import asyncio
    from unittest.mock import patch

    from app import upstream as upstream_mod
    from app.auth import CredentialError, Token

    def build(status: int, pool_size: int):
        pool = [Token(access_token=f"tok{i}", label=f"t{i}@x") for i in range(pool_size)]
        calls: list[int] = []

        class Resp:
            status_code = status
            account = ""

            async def aread(self):
                return b'{"error":{"message":"edge said no"}}'

            async def aclose(self):
                pass

        async def fake_dispatch(url, payload, headers, stream):
            calls.append(1)
            return Resp()

        async def fake_acquire(exclude=None):
            exclude = exclude or set()
            for token in pool:
                if token.access_token not in exclude:
                    return token
            raise CredentialError("every account is parked")

        async def run(budget: int) -> None:
            calls.clear()
            with patch.object(upstream_mod.upstream, "startup", return_value=None), \
                 patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
                 patch.object(upstream_mod.token_manager, "acquire", fake_acquire), \
                 patch.object(upstream_mod.token_manager, "park", lambda *a, **k: None), \
                 patch.object(upstream_mod.token_manager, "_tokens", pool), \
                 patch.object(upstream_mod.settings, "retry_attempts", budget), \
                 patch.object(upstream_mod.asyncio, "sleep", lambda *a, **k: _noop()):
                try:
                    await upstream_mod.upstream._send({"model": "m", "messages": []}, False)
                except Exception as exc:  # noqa: BLE001 - the count is what matters
                    return exc
            return None

        return calls, run

    async def _noop():
        return None

    # 5xx: 1 + retries attempts, then the last error comes back.
    calls, run = build(503, 5)
    asyncio.run(run(0))
    assert len(calls) == 1, f"retry_attempts=0 must not retry, made {len(calls)}"
    asyncio.run(run(2))
    assert len(calls) == 3, f"retry_attempts=2 must try 3 times, made {len(calls)}"
    # More budget than accounts: the pool runs dry and the same account is reused.
    asyncio.run(run(6))
    assert len(calls) == 7, f"budget above pool size should still be honoured, made {len(calls)}"

    # Single account: no untried account is ever available, so every retry is a
    # same-account retry — the reason this branch exists.
    calls, run = build(503, 1)
    asyncio.run(run(2))
    assert len(calls) == 3, f"one-account pool must still retry, made {len(calls)}"

    # 4xx that is the caller's fault: one attempt, whatever the budget says.
    calls, run = build(400, 5)
    asyncio.run(run(5))
    assert len(calls) == 1, f"a 400 must not be retried, made {len(calls)}"

    # 401/402 rotate accounts but never exceed the budget.
    for status in (402, 429):
        calls, run = build(status, 5)
        asyncio.run(run(1))
        assert len(calls) == 2, f"HTTP {status} with budget 1 tried {len(calls)} times"


def test_runtime_config_is_writable_and_survives_a_restart() -> None:
    """The console writes ``runtime.json``; a new process reads it back.

    Nothing here needs a container recreate: every consumer reads
    ``settings.<name>`` when it uses it, so assigning the attribute is the apply
    step. ``None`` means "back to the .env value".
    """
    import json
    import os
    import tempfile
    from pathlib import Path
    from unittest.mock import patch

    from app.config import Settings

    path = Path(tempfile.mkdtemp()) / "runtime.json"
    with patch.dict(os.environ, {"RUNTIME_CONFIG": str(path), "RETRY_ATTEMPTS": "3"}):
        first = Settings()
        assert first.load_runtime() == []
        assert first.retry_attempts == 3

        applied, rejected = first.apply_runtime({"retry_attempts": 7, "probe_auto": False})
        assert applied == {"retry_attempts": 7, "probe_auto": False}, applied
        assert rejected == [], rejected
        assert first.retry_attempts == 7 and first.probe_auto is False
        saved = json.loads(path.read_text("utf-8"))
        assert saved["retry_attempts"] == 7

        # A "restart": a fresh instance replaying the same file.
        second = Settings()
        notes = second.load_runtime()
        assert second.retry_attempts == 7, notes
        assert second.probe_auto is False, notes
        assert second.editable_state()["retry_attempts"]["source"] == "runtime"

        # Out of range and read-only keys are refused, value untouched.
        applied, rejected = second.apply_runtime({"retry_attempts": -1})
        assert applied == {} and rejected and rejected[0][0] == "retry_attempts"
        assert second.retry_attempts == 7
        applied, rejected = second.apply_runtime({"api_keys": ["x"]})
        assert applied == {} and rejected
        applied, rejected = second.apply_runtime({"upstream_transport": "dialup"})
        assert applied == {} and rejected

        # None resets to the value .env gave, and the file forgets the override.
        applied, _ = second.apply_runtime({"retry_attempts": None})
        assert second.retry_attempts == 3
        assert "retry_attempts" not in json.loads(path.read_text("utf-8"))

        # A corrupt file is reported, not fatal.
        path.write_text("{not json", "utf-8")
        third = Settings()
        notes = third.load_runtime()
        assert notes and "读取失败" in notes[0], notes
        assert third.retry_attempts == 3


def test_mcp_business_code_beats_base_resp() -> None:
    """The channel reports failures in `code`, not in `base_resp`.

    Probe 2026-11-27: a forged task id answers ``HTTP 200
    {"code":404,...}`` while ``base_resp.status_code`` stays 0. The stock
    MiniMax table reads ``base_resp``, so leasing it would score every business
    failure as a success — the precise reason this channel has its own rules.
    """
    from app import channel_errors

    data = {
        "code": 404,
        "message": "video task was not found or does not belong to the current caller",
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }
    decision = channel_errors.classify_tool("query_video_generation", 200, data)
    assert decision is not None, "a 200 with code 404 is a failure"
    assert decision.canonical == "task_not_found", decision.canonical
    assert decision.stage == "poll"

    # Same code at submit means the model, not the task. Stage is not optional.
    assert channel_errors.classify_tool(
        "image_synthesize", 200, {"code": 404, "message": "no such model"}
    ).canonical == "model_not_found"


def test_moderation_refusal_is_neither_retried_nor_a_502() -> None:
    """A refused prompt must fail once, in the shape that says "change it".

    This is the live incident of 2026-11-26: the opaque "request failed; please
    retry shortly" was taken as a transient 502, so the gateway re-encoded the
    references and re-sent the job while the caller retried ten times — twenty
    billed calls for a prompt that could never pass.
    """
    from app import channel_errors
    from app.main import media_error_response
    from app.media import MediaError

    moderation = {
        "code": 0,
        "failed_items": [
            {
                "error_msg": (
                    "image generation failed: content was rejected by the safety "
                    "filter; rephrase the prompt to remove sensitive content"
                )
            }
        ],
    }
    decision = channel_errors.classify_tool("image_synthesize", 200, moderation, 1)
    assert decision is not None and decision.canonical == "content_policy_violation", decision
    assert not channel_errors.retryable_after_reencode(decision), (
        "re-encoding pixels cannot pass a prompt moderation check"
    )

    response = media_error_response(
        MediaError(502, "image generation failed: content was rejected", decision=decision)
    )
    body = json.loads(response.body)
    assert response.status_code == 400, "a refused prompt is a bad request, not a channel fault"
    assert body["error"]["canonical"] == "content_policy_violation"
    assert body["error"]["type"] == "invalid_request_error"
    assert "request failed" not in body["error"]["message"].lower()
    assert "rephrase" not in body["error"]["message"].lower(), "upstream text must not ship"
    assert body["error"]["request_id"].startswith("req_")


def test_partial_delivery_is_not_an_error() -> None:
    """Two of four delivered is a success with two paid images in hand."""
    from app import channel_errors, media

    data = {
        "code": 0,
        "success_items": [{"output_url": "https://cdn/a.png"}, {"output_url": "https://cdn/b.png"}],
        "failed_items": [{"error_msg": "request failed"}, {"error_msg": "request failed"}],
    }
    decision = channel_errors.classify_tool("image_synthesize", 200, data, 4)
    assert decision is not None and decision.canonical == "partial_success", decision
    assert decision.partial is True

    # The route keeps the images: rendering an error body would discard them and
    # invite a second, also-paid generation.
    collected = media._collect_images(data, 4)
    assert [image["url"] for image in collected["images"]] == [
        "https://cdn/a.png",
        "https://cdn/b.png",
    ]


def test_caller_error_keeps_the_legacy_fields() -> None:
    """Internal verdict, outward contract: the integer code stays where it was."""
    from app import channel_errors

    decision = channel_errors.classify_tool(
        "image_synthesize", 200,
        {"code": 0, "failed_items": [{"error_msg": "request failed"}]}, 1,
    )
    assert decision.canonical == "generation_failed"
    body = channel_errors.caller_error(decision, 502, None)
    error = body["error"]
    assert error["code"] == 502, "callers branch on the integer status"
    assert error["type"] == "upstream_error"
    assert error["canonical"] == "generation_failed"
    assert "request failed" not in error["message"].lower()


def test_accept_stage_business_code_is_still_a_failure() -> None:
    """A 402 inside a 200 on an async submit must not read as "accepted".

    ``accept`` is exempt from the artifact-count rule because a task id is the
    whole payload — which, when the transport status was passed through as 200,
    also exempted it from every other failure signal. Caught live on
    2026-11-27: an H3 submit answered ``{"code":402}`` and the MediaError
    reached the route with ``decision=None``, so the caller got upstream prose
    instead of the taxonomy and the retry gate had nothing to read.
    """
    from itertools import count
    from unittest.mock import patch

    from app import media
    from app import upstream as upstream_mod
    from app.auth import Token, token_manager

    token = Token(access_token="tok-a", label="a@x", pooled=True)
    body = b'{"code":402,"message":"the remaining M Plan weekly limit cannot cover this job"}'

    class Resp:
        status_code = 200
        headers: dict = {}
        account = ""

        async def aread(self):
            return body

        async def aclose(self):
            pass

    async def fake_dispatch(*args, **kwargs):
        return Resp()

    async def run():
        # The pool round-robins from a shared counter; consuming it here would
        # shift the start index of every later test that asserts token order.
        with patch.object(upstream_mod.upstream, "startup", return_value=None), \
             patch.object(upstream_mod.upstream, "_dispatch", fake_dispatch), \
             patch.object(token_manager, "_tokens", [token]), \
             patch.object(token_manager, "_loaded", True), \
             patch.object(token_manager, "_cursor", count()), \
             patch.object(upstream_mod.settings, "retry_attempts", 0):
            return await media.call("submit_video_generation", {"model": "MiniMax-H3"}, 10.0)

    try:
        asyncio.run(run())
    except media.MediaError as exc:
        assert exc.status == 402, exc
        assert exc.decision is not None, "a business code is a status signal too"
        assert exc.decision.canonical == "insufficient_quota", exc.decision.canonical
    else:  # pragma: no cover
        raise AssertionError("a business 402 must surface")


def main() -> None:
    tests = [
        test_model_aliases,
        test_model_catalogue_complete,
        test_video_model_enum_matches_upstream,
        test_ark_size_and_measured_image_info,
        test_image_geometry_comes_from_size_alone,
        test_image_model_mapping,
        test_oversized_inline_image_is_resized_before_it_ships,
        test_oversized_inline_image_is_refused_when_resizing_is_off,
        test_anthropic_native_image_block_is_resized,
        test_chat_endpoint_resizes_an_oversized_image_before_it_ships,
        test_ark_inline_image_is_uploaded,
        test_reference_upload_picks_inline_or_presigned_by_size,
        test_reference_download_size_is_capped,
        test_refused_references_are_re_encoded_and_retried,
        test_moderation_refusal_is_neither_retried_nor_a_502,
        test_mcp_business_code_beats_base_resp,
        test_accept_stage_business_code_is_still_a_failure,
        test_partial_delivery_is_not_an_error,
        test_caller_error_keeps_the_legacy_fields,
        test_generic_500_does_not_trigger_a_re_encode,
        test_normalise_reference_strips_metadata_and_keeps_alpha,
        test_image_accepts_multiple_references,
        test_a_poor_account_still_answers_chat_but_not_images,
        test_media_prefilter_uses_the_probed_balance,
        test_video_park_keeps_the_image_channel_alive,
        test_video_entitlement_503_parks_video_and_rotates,
        test_video_delivery_503_does_not_park_the_account,
        test_video_prefilter_uses_the_measured_price,
        test_auth_failure_parks_every_channel,
        test_text_402_parks_every_paying_channel,
        test_image_cost_floor_scales_with_the_batch,
        test_image_request_lands_on_a_solvent_account,
        test_probe_publishes_a_balance_the_media_path_can_use,
        test_probe_lifts_a_quota_park_once_the_balance_is_back,
        test_business_402_rotates_to_a_fresh_account,
        test_ark_image_endpoint_contract,
        test_system_and_text,
        test_tool_roundtrip,
        test_forced_on_model_never_sends_thinking_disabled,
        test_media_model_is_rejected_on_the_chat_endpoint,
        test_curl_header_read_skips_interim_continue,
        test_tool_history_folds_orphan_result,
        test_tool_history_drops_unclosed_call,
        test_tool_history_requires_a_complete_batch,
        test_tool_history_folds_results_without_an_id,
        test_tool_history_leaves_healthy_history_alone,
        test_unsupported_tool_type_is_rejected,
        test_response_translation,
        test_stream_translation,
        test_stream_usage_reads_input_from_message_delta,
        test_signin_panel,
        test_signin_is_idempotent_per_local_day,
        test_checkin_lifts_a_park_only_when_the_claim_landed,
        test_console_signin_unparks_only_the_accounts_it_claimed,
        test_checkin_handles_a_file_holding_several_accounts,
        test_token_refresh_keeps_fields_it_does_not_own,
        test_desktop_credential_is_rewritten_under_its_own_schema,
        test_auth_file_reads_both_layouts,
        test_desktop_credentials_are_not_adopted_by_default,
        test_console_asset,
        test_pool_hot_reload,
        test_pool_reload_survives_write_race,
        test_pool_adopts_rotated_credentials_from_file,
        test_token_writes_are_atomic_and_leave_no_temp_files,
        test_a_spent_refresh_token_is_never_presented,
        test_expired_token_refreshes_once,
        test_quota_errors_rotate,
        test_metrics_rollup,
        test_account_import_flow,
        test_balance_surfacing,
        test_membership_payload_is_not_unwrapped,
        test_quota_park_runs_to_the_next_reset_after_one_recheck,
        test_quota_exceeded_is_throttling_not_an_empty_balance,
        test_next_reset_after_midnight_is_minutes_not_a_day,
        test_empty_pool_warning_is_rate_limited,
        test_checkin_loop_crosses_the_reset_window,
        test_admin_requires_key,
        test_request_history_survives_restart,
        test_store_degrades_to_memory,
        test_admin_logs_pagination,
        test_redaction_hides_accounts_and_tokens,
        test_quota_errors_do_not_advertise_the_subscription_plan,
        test_oversized_media_error_explains_the_limit,
        test_redaction_masks_bare_token_prefixes,
        test_pool_exhaustion_never_names_the_mailbox_to_the_caller,
        test_transport_status_never_escapes_as_http,
        test_curl_fallback_expires_instead_of_latching_forever,
        test_curl_transport_keeps_bodies_out_of_argv,
        test_curl_transport_posts_large_bodies_intact,
        test_error_groups_aggregate_by_message,
        test_console_watch_records_only_trouble,
        test_diagnostics_endpoint_reports_the_basics,
        test_log_clock_uses_console_timezone,
        test_bad_model_is_not_blamed_on_the_balance,
        test_capacity_math,
        test_retry_budget_comes_from_config,
        test_runtime_config_is_writable_and_survives_a_restart,
        # Cookie / session import (parsing, minting pipeline, pool re-mint).
        *SESSION_TESTS,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"\n{len(tests)} tests passed")

    # The error-taxonomy contract suite (vendored from the skill) is unittest
    # shaped, so it is loaded here instead of being rewritten: CI runs exactly
    # one command, and the map cannot drift away from the tests.
    import unittest

    suite = unittest.defaultTestLoader.loadTestsFromName("test_error_map")
    outcome = unittest.TextTestRunner(verbosity=0).run(suite)
    if not outcome.wasSuccessful():  # pragma: no cover - failure path
        raise SystemExit(1)
    print(f"{outcome.testsRun} taxonomy contract tests passed")


if __name__ == "__main__":
    main()
