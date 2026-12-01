"""OpenAI Chat Completions <-> Anthropic Messages translation.

The managed channel speaks Anthropic Messages (``anthropic-version`` header,
``content`` blocks, SSE ``message_start``/``content_block_delta`` events). Most
clients speak OpenAI, so everything is translated here and nowhere else.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Iterable

from .catalog import DEFAULT_MODEL, get_model, resolve_model
from .config import settings
from .tool_history import repair as repair_tool_history

log = logging.getLogger("minimax.convert")

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


class ConversionError(ValueError):
    """Client payload cannot be expressed on the upstream wire format."""


# ---------------------------------------------------------------------------
# Inline media sizing
# ---------------------------------------------------------------------------
def _decode_inline(payload: str) -> bytes | None:
    """Best-effort decode of a base64 body, tolerant of missing padding."""
    text = payload.strip()
    if not text:
        return None
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text, validate=False)
    except Exception:  # noqa: BLE001 - a broken image is the caller's problem
        return None


def _too_big(index: int, size: int) -> str:
    limit = settings.media_max_bytes
    return (
        f"image #{index} is {size / 1048576:.1f} MiB ({size} bytes); this channel accepts "
        f"at most {limit // 1048576} MiB ({limit} bytes) per image — send a smaller "
        "image or turn on automatic resizing (MEDIA_COMPRESS=1)"
    )


def _inline_size(payload: str) -> int:
    """Exact decoded size of a base64 body, computed without decoding it."""
    text = payload.strip()
    if not text:
        return 0
    return max(0, len(text) * 3 // 4 - text.count("="))


def _shrink(image_bytes: bytes, limit: int) -> tuple[bytes, str] | None:
    """Re-encode until the payload fits ``limit``; ``None`` means impossible.

    The upstream ceiling is on transferred bytes, so an ordinary high-quality
    photo trips it while the same picture at quality 80 sails through. Dropping
    JPEG quality costs far less than the request failing outright, and a
    downscale only happens when quality alone cannot close the gap.
    """
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - Pillow is optional at runtime
        return None
    try:
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
    except Exception:  # noqa: BLE001 - not an image, or a format we cannot reopen
        return None
    if image.mode not in {"RGB", "L"}:
        # JPEG has no alpha channel; flatten onto white rather than dropping it.
        if "A" in image.mode:
            canvas = Image.new("RGB", image.size, (255, 255, 255))
            canvas.paste(image, mask=image.split()[-1])
            image = canvas
        else:
            image = image.convert("RGB")

    for quality in (90, 84, 78, 72, 66, 58, 50, 42):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True, progressive=True)
        if buffer.tell() <= limit:
            return buffer.getvalue(), "image/jpeg"

    scale = 0.85
    while int(image.width * scale) >= 64 and int(image.height * scale) >= 64:
        resized = image.resize(
            (int(image.width * scale), int(image.height * scale)), Image.LANCZOS
        )
        buffer = io.BytesIO()
        resized.save(buffer, format="JPEG", quality=74, optimize=True, progressive=True)
        if buffer.tell() <= limit:
            return buffer.getvalue(), "image/jpeg"
        scale *= 0.85
    return None


async def shrink_inline_media(body: dict) -> None:
    """Re-encode inline images that the upstream would reject as oversized.

    Runs before translation so the body the caller sent is what gets adjusted —
    the conversion then copies the new data URI across unchanged. Both wire
    shapes are covered because both endpoints are public: OpenAI's
    ``{"type": "image_url", "image_url": {"url": "data:..."}}`` and Anthropic's
    ``{"type": "image", "source": {"type": "base64", ...}}``.

    Remote URLs are left alone: their size is only knowable by downloading them,
    and a failed download is worse than letting the upstream answer 2013.
    """
    if not settings.media_compress:
        return
    for blocks in _media_containers(body):
        for part in blocks:
            if isinstance(part, dict):
                await _shrink_part(part)


def _media_containers(body: dict) -> list[list]:
    """Every block list that can hold an image, in both wire formats."""
    found: list[list] = []
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                found.append(message["content"])
    system = body.get("system")
    if isinstance(system, list):
        found.append(system)
    return found


async def _shrink_part(part: dict) -> None:
    kind = part.get("type")

    # Anthropic block: the bytes live in source.data, not in a data: URI.
    if kind == "image" and isinstance(part.get("source"), dict):
        source = part["source"]
        payload = source.get("data")
        if source.get("type") != "base64" or not isinstance(payload, str):
            return
        raw = _decode_inline(payload)
        if raw is None or len(raw) <= settings.media_max_bytes:
            return
        shrunk = await asyncio.to_thread(_shrink, raw, settings.media_max_bytes)
        if shrunk is None:
            return  # leave it; the size check reports it with a readable message
        blob, mime = shrunk
        source["data"] = base64.b64encode(blob).decode()
        source["media_type"] = mime
        _log_resize(len(raw), len(blob))
        return

    if kind not in {"image_url", "image", "input_image"}:
        return
    holder = part.get("image_url") or part.get("image")
    url = holder.get("url") if isinstance(holder, dict) else holder
    if not isinstance(url, str) or not url.startswith("data:"):
        return
    _, _, payload = url.partition(",")
    raw = _decode_inline(payload)
    if raw is None or len(raw) <= settings.media_max_bytes:
        return
    shrunk = await asyncio.to_thread(_shrink, raw, settings.media_max_bytes)
    if shrunk is None:
        return
    blob, mime = shrunk
    replacement = f"data:{mime};base64," + base64.b64encode(blob).decode()
    if isinstance(holder, dict):
        holder["url"] = replacement
    elif kind == "image_url":
        part["image_url"] = replacement
    else:
        part["image"] = replacement
    _log_resize(len(raw), len(blob))


def _log_resize(before: int, after: int) -> None:
    log.warning(
        "resized inline image %.1f MiB -> %.1f MiB (jpeg): the channel rejects media above %d bytes",
        before / 1048576, after / 1048576, settings.media_max_bytes,
    )


def _part_size(part: dict) -> int:
    """Decoded byte size of an inline image block, or 0 when it is not inline."""
    if part.get("type") == "image" and isinstance(part.get("source"), dict):
        source = part["source"]
        if source.get("type") == "base64" and isinstance(source.get("data"), str):
            return _inline_size(source["data"])
        return 0
    holder = part.get("image_url") or part.get("image")
    url = holder.get("url") if isinstance(holder, dict) else holder
    if isinstance(url, str) and url.startswith("data:"):
        _, _, payload = url.partition(",")
        return _inline_size(payload)
    return 0


def validate_inline_media(body: dict) -> None:
    """Refuse, with a readable reason, anything still above the ceiling.

    Called after :func:`shrink_inline_media`, so a hit here means resizing was
    turned off, Pillow could not reopen the image, or the picture could not be
    squeezed under the limit even after downscaling.
    """
    index = 0
    for blocks in _media_containers(body):
        for part in blocks:
            if not isinstance(part, dict):
                continue
            index += 1
            size = _part_size(part)
            if size > settings.media_max_bytes:
                raise ConversionError(_too_big(index, size))


# ---------------------------------------------------------------------------
# OpenAI -> Anthropic
# ---------------------------------------------------------------------------
def _content_blocks(content: Any) -> list[dict]:
    """Normalise an OpenAI message ``content`` value into Anthropic blocks."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return [{"type": "text", "text": str(content)}]

    blocks: list[dict] = []
    images = 0
    for part in content:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in {"text", "input_text"}:
            text = part.get("text") or ""
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if not url:
                continue
            images += 1
            if url.startswith("data:"):
                header, _, payload = url.partition(",")
                media_type = header[5:].split(";")[0] or "image/png"
                size = _inline_size(payload)
                if size > settings.media_max_bytes:
                    raise ConversionError(_too_big(images, size))
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": payload},
                    }
                )
            else:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
        elif kind in {"input_audio", "audio"}:
            raise ConversionError("audio input is not supported by this channel")
    return blocks


def _tool_result_blocks(message: dict) -> list[dict]:
    content = message.get("content")
    if isinstance(content, list):
        inner = _content_blocks(content)
        blocks: list[dict] = inner or [{"type": "text", "text": ""}]
    else:
        blocks = [{"type": "text", "text": content or ""}]
    return [
        {
            "type": "tool_result",
            "tool_use_id": message.get("tool_call_id") or "",
            "content": blocks,
        }
    ]


def _assistant_blocks(message: dict) -> list[dict]:
    blocks = _content_blocks(message.get("content"))
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        raw_args = function.get("arguments")
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
            except json.JSONDecodeError:
                parsed = {"_raw": raw_args}
        elif isinstance(raw_args, dict):
            parsed = raw_args
        else:
            parsed = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                "name": function.get("name") or "unknown",
                "input": parsed,
            }
        )
    return blocks


def _system_text(messages: Iterable[dict]) -> list[dict]:
    blocks: list[dict] = []
    for message in messages:
        if message.get("role") in {"system", "developer"}:
            blocks.extend(_content_blocks(message.get("content")))
    return blocks


def _convert_tools(tools: Any) -> list[dict]:
    """Project OpenAI tool definitions onto Anthropic's ``tools`` array.

    A tool this channel cannot express is a 400, not a silent drop. Dropping it
    leaves the model without a capability the caller believes it granted, and
    the resulting answers look like a model failure rather than a request one.
    """
    converted: list[dict] = []
    if tools is None:
        return converted
    if not isinstance(tools, list):
        raise ConversionError("tools must be an array")

    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            raise ConversionError(f"tools[{index}] must be an object")
        kind = tool.get("type")
        function = tool.get("function") if kind == "function" else tool
        if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]:
            if kind and kind != "function":
                raise ConversionError(
                    f"tools[{index}] has unsupported type '{kind}'; "
                    "this channel only accepts function tools"
                )
            raise ConversionError(f"tools[{index}] is missing function.name")
        parameters = function.get("parameters")
        if parameters is not None and not isinstance(parameters, dict):
            raise ConversionError(f"tools[{index}].function.parameters must be an object")
        converted.append(
            {
                "name": function["name"],
                "description": function.get("description") or "",
                "input_schema": parameters or {"type": "object", "properties": {}},
            }
        )
    return converted


def _convert_tool_choice(choice: Any) -> dict | None:
    if choice is None:
        return None
    if isinstance(choice, str):
        return {"auto": {"type": "auto"}, "none": {"type": "none"}, "required": {"type": "any"}}.get(
            choice
        )
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            name = (choice.get("function") or {}).get("name")
            if name:
                return {"type": "tool", "name": name}
        if choice.get("type") in {"auto", "any", "none"}:
            return {"type": choice["type"]}
    return None


def build_anthropic_request(body: dict) -> dict:
    """Translate an OpenAI chat-completions body into an Anthropic body."""
    model = resolve_model(body.get("model"))
    catalog_model = get_model(model)

    # A media model on the chat endpoint is forwarded to an upstream that has no
    # idea what it is, so the caller reads "invalid params, unknown model
    # 'minimax-h3-image'" and concludes the catalog is broken. Name the right
    # endpoint instead. Unknown ids still pass through untouched: that is what
    # keeps a newly released model usable without a gateway rebuild.
    if catalog_model is not None and catalog_model.kind != "chat":
        article = "an" if catalog_model.kind[0] in "aeiou" else "a"
        raise ConversionError(
            f"'{catalog_model.id}' is {article} {catalog_model.kind} model and cannot be used "
            f"on /v1/chat/completions; POST to "
            + ("/v1/images/generations" if catalog_model.kind == "image" else "/v1/videos/generations")
        )

    # Tool history is repaired before projection, not after: this upstream
    # rejects an incomplete batch outright (orphan result, unclosed call, or a
    # batch with only some results), and the fix has to happen while the
    # original message roles are still visible.
    history, repairs = repair_tool_history(body.get("messages") or [])
    if repairs:
        log.info("tool history repaired: %s", json.dumps(repairs, ensure_ascii=False))

    messages: list[dict] = []
    for message in history:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in {"system", "developer"}:
            continue
        if role == "tool":
            blocks = _tool_result_blocks(message)
            target_role = "user"
        elif role == "assistant":
            blocks = _assistant_blocks(message)
            target_role = "assistant"
        else:
            blocks = _content_blocks(message.get("content"))
            target_role = "user"
        if not blocks:
            continue
        # Anthropic expects alternating turns; merge repeats in place.
        if messages and messages[-1]["role"] == target_role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": target_role, "content": blocks})

    if not messages:
        raise ConversionError("messages must contain at least one user message")

    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens") or settings.default_max_tokens
    if catalog_model:
        max_tokens = min(int(max_tokens), catalog_model.max_output)

    request: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
    }

    system = _system_text(history)
    if system:
        request["system"] = system

    if body.get("temperature") is not None:
        request["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        request["top_p"] = float(body["top_p"])
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        request["stop_sequences"] = [stop]
    elif isinstance(stop, list) and stop:
        request["stop_sequences"] = [str(item) for item in stop]
    if body.get("stream"):
        request["stream"] = True

    tools = _convert_tools(body.get("tools"))
    if tools:
        request["tools"] = tools
        choice = _convert_tool_choice(body.get("tool_choice"))
        if choice:
            request["tool_choice"] = choice
        if body.get("parallel_tool_calls") is False:
            request["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}

    # Thinking is switchable on most of the catalogue but *forced on* for
    # MiniMax-M3.1-Flash, which answers a disabled request with
    # ``400 requires adaptive thinking (2013)``. Measured 2026-12-01 on this
    # channel: omitting the field entirely returns 200 and yields text-only
    # content, i.e. exactly what "no thinking" means — while passing
    # ``{"type": "disabled"}`` is a hard 400. So a caller asking to turn
    # reasoning off gets the field dropped, not a rejected request.
    switchable = getattr(catalog_model, "thinking", "switchable") != "forced_on"
    wants_off = False
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        if thinking.get("type") == "disabled":
            wants_off = True
        else:
            request["thinking"] = thinking
    else:
        effort = body.get("reasoning_effort")
        if effort in {"low", "medium", "high"}:
            request["thinking"] = {"type": "enabled"}
        elif effort == "none":
            wants_off = True

    if wants_off and switchable:
        request["thinking"] = {"type": "disabled"}
    elif wants_off:
        log.info(
            "model %s forces thinking on; dropping the disable request instead of "
            "letting the upstream answer 400", model,
        )

    if body.get("metadata") and isinstance(body["metadata"], dict):
        user_id = body["metadata"].get("user_id")
        if user_id:
            request["metadata"] = {"user_id": str(user_id)}

    return request


# ---------------------------------------------------------------------------
# Anthropic -> OpenAI
# ---------------------------------------------------------------------------
def _prompt_tokens(usage: dict) -> tuple[int, int]:
    """Total input tokens and the cache-hit share of them.

    Anthropic splits input into three buckets, and ``input_tokens`` holds only
    the fresh part: ``cache_read_input_tokens`` are cache hits and
    ``cache_creation_input_tokens`` are cache writes, neither of which is
    counted in ``input_tokens``. OpenAI's ``prompt_tokens`` is the whole input,
    so all three are summed here while the cached share is surfaced separately
    for a caller that discounts cache reads.

    Measured on this channel 2026-12-01: a cached turn reports
    ``input_tokens=80, cache_read_input_tokens=128``, and the same request sent
    without streaming reports ``input_tokens=208`` — i.e. 80 alone is not the
    input, 208 is.
    """
    fresh = int(usage.get("input_tokens") or 0)
    cached = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    return fresh + cached + written, cached


def _usage(payload: dict) -> dict:
    usage = payload.get("usage") or {}
    prompt, cached = _prompt_tokens(usage)
    completion = int(usage.get("output_tokens") or 0)
    details = {"cached_tokens": cached} if cached else {}
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        **({"prompt_tokens_details": details} if details else {}),
    }


def build_openai_response(payload: dict, requested_model: str) -> dict:
    texts: list[str] = []
    reasoning: list[str] = []
    tool_calls: list[dict] = []
    for block in payload.get("content") or []:
        kind = block.get("type")
        if kind == "text":
            texts.append(block.get("text") or "")
        elif kind in {"thinking", "reasoning"}:
            reasoning.append(block.get("thinking") or block.get("text") or "")
        elif kind == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": block.get("name") or "unknown",
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    },
                }
            )

    message: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = tool_calls

    finish = FINISH_REASONS.get(payload.get("stop_reason") or "end_turn", "stop")
    if tool_calls and finish == "stop":
        finish = "tool_calls"

    return {
        "id": payload.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model or payload.get("model") or DEFAULT_MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
        "usage": _usage(payload),
    }


# ---------------------------------------------------------------------------
# SSE translation
# ---------------------------------------------------------------------------
async def iter_sse_events(lines: AsyncIterator[bytes] | AsyncIterator[str]) -> AsyncIterator[tuple[str, dict]]:
    """Yield ``(event, data)`` pairs from an Anthropic SSE stream."""
    event = "message"
    buffer: list[str] = []
    async for raw in lines:
        line = (raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else raw).rstrip("\r\n")
        if line.startswith("event:"):
            event = line[6:].strip() or "message"
        elif line.startswith("data:"):
            buffer.append(line[5:].lstrip())
        elif line == "":
            if buffer:
                payload = "\n".join(buffer)
                buffer.clear()
                if payload != "[DONE]":
                    try:
                        yield event, json.loads(payload)
                    except json.JSONDecodeError:
                        continue
            event = "message"
    if buffer:
        payload = "\n".join(buffer)
        try:
            yield event, json.loads(payload)
        except json.JSONDecodeError:
            pass


def _chunk(model: str, chunk_id: str, created: int, delta: dict, finish: str | None = None, usage: dict | None = None) -> str:
    choice: dict[str, Any] = {"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}
    body: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [choice],
    }
    if usage is not None:
        body["usage"] = usage
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"


async def stream_openai(
    events: AsyncIterator[tuple[str, dict]],
    requested_model: str,
) -> AsyncIterator[str]:
    """Translate Anthropic SSE events into OpenAI ``chat.completion.chunk``."""
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    model = requested_model or DEFAULT_MODEL
    started = False
    usage: dict = {}
    finish: str | None = None
    tool_index: dict[int, int] = {}
    next_tool = 0

    def ensure_start() -> str:
        return _chunk(model, chunk_id, created, {"role": "assistant", "content": ""})

    async for event, data in events:
        kind = data.get("type") or event

        if kind == "message_start":
            message = data.get("message") or {}
            model = message.get("model") or model
            usage = _usage(message)
            if not started:
                started = True
                yield ensure_start()

        elif kind == "content_block_start":
            block = data.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = next_tool
                tool_index[int(data.get("index", 0))] = index
                next_tool += 1
                if not started:
                    started = True
                    yield ensure_start()
                yield _chunk(
                    model,
                    chunk_id,
                    created,
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": block.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                                "type": "function",
                                "function": {"name": block.get("name") or "unknown", "arguments": ""},
                            }
                        ]
                    },
                )

        elif kind == "content_block_delta":
            delta = data.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta" and delta.get("text"):
                if not started:
                    started = True
                    yield ensure_start()
                yield _chunk(model, chunk_id, created, {"content": delta["text"]})
            elif dtype == "thinking_delta" and delta.get("thinking"):
                if not started:
                    started = True
                    yield ensure_start()
                yield _chunk(model, chunk_id, created, {"reasoning_content": delta["thinking"]})
            elif dtype == "input_json_delta":
                index = tool_index.get(int(data.get("index", 0)), 0)
                yield _chunk(
                    model,
                    chunk_id,
                    created,
                    {
                        "tool_calls": [
                            {
                                "index": index,
                                "function": {"arguments": delta.get("partial_json") or ""},
                            }
                        ]
                    },
                )

        elif kind == "message_delta":
            delta = data.get("delta") or {}
            if delta.get("stop_reason"):
                finish = FINISH_REASONS.get(delta["stop_reason"], "stop")
            update = data.get("usage") or {}
            # The real input count arrives here, not in message_start: this
            # upstream sends a placeholder ``{"input_tokens": 0}`` on start and
            # fills it in on the delta. Reading only output_tokens here meant
            # every streamed call was recorded with prompt_tokens=0, which a
            # downstream reseller reported as "input: 0".
            if update.get("input_tokens") or update.get("cache_read_input_tokens"):
                prompt, cached = _prompt_tokens(update)
                # Never let a 0 from one frame erase a real count from another.
                if prompt:
                    usage["prompt_tokens"] = prompt
                    if cached:
                        usage["prompt_tokens_details"] = {"cached_tokens": cached}
            output_tokens = update.get("output_tokens")
            if output_tokens is not None:
                usage["completion_tokens"] = int(output_tokens)
                usage["total_tokens"] = int(usage.get("prompt_tokens", 0)) + int(output_tokens)

        elif kind == "message_stop":
            break

        elif kind == "error":
            error = data.get("error") or {}
            payload = {
                "error": {
                    "message": error.get("message") or "upstream error",
                    "type": error.get("type") or "upstream_error",
                    "code": error.get("code"),
                }
            }
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
            return

    if not started:
        yield ensure_start()
    if finish is None:
        finish = "tool_calls" if next_tool else "stop"
    yield _chunk(model, chunk_id, created, {}, finish=finish, usage=usage or None)
    yield "data: [DONE]\n\n"
