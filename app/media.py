"""Multimodal tools on the managed desktop channel.

The desktop client exposes its image / video / speech / music capabilities as
MCP tools behind a desktop gateway proxy, not on the LLM path:

    POST {mcp_url}/image_synthesize
    POST {mcp_url}/submit_video_generation
    POST {mcp_url}/query_video_generation
    POST {mcp_url}/synthesize_speech
    POST {mcp_url}/batch_text_to_music
    POST {mcp_url}/get_voice_list

Two things differ from the Messages endpoint and are easy to get wrong:

* **Business codes ride inside a 200.** The envelope is
  ``{"code": 0, "message": "ok", ...}``. ``code=402`` means the account balance
  is exhausted, ``code=503`` on a video query means the task finished but the
  server could not prepare the file for delivery. Both must surface as errors,
  and the 402 text is worth relaying verbatim: it is the only signal a caller
  gets that topping up is required.
* **File paths are client-side.** Every tool returns an OSS/agent-CDN URL; the
  desktop app downloads it into the workspace. Here the URL *is* the result, so
  media endpoints hand it back instead of writing a file.
"""

from __future__ import annotations

import base64
import io
import logging
import math
import time
from typing import Any

from . import channel_errors
from .auth import token_manager
from .config import settings
from .metrics import metrics
from .upstream import UpstreamError, upstream

log = logging.getLogger("minimax.media")

# Generation can run for minutes: the client allows 10 min for image/video/TTS
# and the MCP proxy itself caps the request there too.
IMAGE_TIMEOUT = 300.0
UPLOAD_TIMEOUT = 120.0
VIDEO_SUBMIT_TIMEOUT = 120.0
VIDEO_QUERY_TIMEOUT = 90.0
SPEECH_TIMEOUT = 300.0
MUSIC_TIMEOUT = 600.0
VOICES_TIMEOUT = 60.0

# The upstream tool's `model` enum, verbatim:
#   MiniMax-H3        4–15s, 768P or 2K        — best quality, paid
#   MiniMax-H3-Max    5–15s, 480P or 768P      — fast variant (~20s), paid
#   MiniMax-Hailuo-2.3 6 or 10s, 768P (1080P only at 6s) — the free-ish default
# H3 / H3-Max bill against the M Plan weekly limit and answer 402 with a long
# explanation when that is spent; Hailuo is what the bundled accounts can run.
VIDEO_MODELS = ("MiniMax-H3", "MiniMax-H3-Max", "MiniMax-Hailuo-2.3")
DEFAULT_VIDEO_MODEL = "MiniMax-Hailuo-2.3"

# Aspect ratios the image synthesiser accepts, as width:height prime pairs.
_ASPECT_PRESETS = ((21, 9), (16, 9), (3, 2), (4, 3), (1, 1), (4, 5), (3, 4), (2, 3), (9, 16))


class MediaError(RuntimeError):
    """An upstream tool failure with an HTTP status already mapped.

    ``status``/``code`` keep the outward contract callers already parse. The
    canonical verdict from the image taxonomy rides along in ``decision``; it is
    what the retry gate, the log line and the caller's ``canonical`` field are
    built from, and it is ``None`` for failures that never spoke to a provider
    (a bad ``size`` argument, an over-size reference image).
    """

    def __init__(
        self,
        status: int,
        message: str,
        code: int | None = None,
        payload: Any = None,
        decision: Any = None,
        tool: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.payload = payload
        self.decision = decision
        self.tool = tool

    @property
    def canonical(self) -> str:
        return getattr(self.decision, "canonical", "") or ""

    @property
    def status_field(self) -> str | None:
        """The upstream task status, when the failure carried one."""
        if isinstance(self.payload, dict):
            value = self.payload.get("status")
            if isinstance(value, str):
                return value
        return None


def _status_for(code: int) -> int:
    """Map an upstream business code onto an HTTP status for our caller."""
    if code in {400, 401, 402, 403, 404, 429, 503}:
        return code
    return 502


def _min_credits() -> float:
    """Floor below which an account provably cannot pay for one media job."""
    try:
        return max(0.0, float(settings.media_min_credits))
    except (TypeError, ValueError):
        return 0.0


def image_credit_need(count: int) -> float:
    """Credits a ``count``-image request is expected to cost, as a lower bound.

    One 1K image measured at ~115 credits, so the configured floor is a
    *sufficiency* test, not a price list: an account below it cannot pay, while
    an account above it may still be short for a 4K or multi-image job. That
    second case is what the media park is for.
    """
    return _min_credits() * max(1, int(count))


# What one video job quotes, read off the upstream 402 body rather than guessed:
# "this task costs 320 credits" for H3 4 s, "250 credits" for H3-Max 5 s 480P.
# Hailuo-2.3 is billed against the legacy Token Plan, not credits, so its credit
# floor is genuinely zero.
VIDEO_CREDIT_PRICES = {
    "MiniMax-H3": 320.0,
    "MiniMax-H3-Max": 250.0,
    "MiniMax-Hailuo-2.3": 0.0,
}


def video_credit_need(model: str | None) -> float:
    """Credit floor for one video job on ``model``.

    A floor, not a price: the charge scales with duration and the quote for the
    longest render is not measured. Under-estimating is the safe direction — a
    borderline account is let through and the upstream 402 settles it, which now
    costs only the video channel.
    """
    try:
        return VIDEO_CREDIT_PRICES.get(normalize_video_model(model), 0.0)
    except MediaError:
        return 0.0


async def call(
    tool: str, payload: dict, timeout: float, account: str | None = None,
    need_credits: float = 0.0, requested: int | None = None,
) -> dict:
    """Invoke one MCP tool and unwrap the business-code envelope."""
    data, _ = await call_ex(tool, payload, timeout, account, need_credits, requested)
    return data


def _account_label(served: str) -> str:
    """Map the token that served a call back to its account label."""
    token = token_manager.find(served)
    return (token.label or token.short) if token else "-"


async def call_ex(
    tool: str, payload: dict, timeout: float, account: str | None = None,
    need_credits: float = 0.0, requested: int | None = None,
) -> tuple[dict, str]:
    """Same as :func:`call`, but also returns the account that served it.

    ``requested`` is how many images the caller asked for. It is what tells a
    partial delivery (two of four, still billed) apart from a clean success, so
    the metrics row can say ``partial`` instead of silently scoring 100%.
    """
    started = time.time()
    try:
        data, served = await upstream.mcp_ex(
            tool, payload, timeout=timeout, account=account, need_credits=need_credits
        )
    except UpstreamError as exc:
        # Classify before the status is collapsed to a legacy code: the canonical
        # verdict is what decides rotation, retries and the caller's ``canonical``.
        decision = channel_errors.classify_tool(tool, exc.status, exc.payload, requested)
        metrics.record(
            f"mcp:{tool}", tool,
            account=account or getattr(exc, "account", "") or "-",
            ok=False, status=channel_errors.outward_status(decision, exc.status),
            latency_ms=(time.time() - started) * 1000,
            error=_logged(exc.message, decision),
        )
        raise MediaError(
            exc.status, exc.message, payload=exc.payload, decision=decision, tool=tool
        ) from exc

    label = _account_label(served)
    code = data.get("code", 0)
    if isinstance(code, int) and code != 0:
        message = data.get("message") or f"upstream tool {tool} failed (code {code})"
        # The business code *is* the status here: the transport said 200. Feeding
        # 200 to the classifier makes the accept phase treat the envelope as a
        # normal acknowledgement (an async submit legitimately carries no
        # artifact), so a 402 or 503 inside it would be scored as success.
        decision = channel_errors.classify_tool(tool, _status_for(code), data, requested)
        # A business code on an HTTP 200 is still a failed call; the console
        # would otherwise show a 100% success rate while generation never works.
        metrics.record(
            f"mcp:{tool}", tool, account=label, ok=False,
            status=channel_errors.outward_status(decision, _status_for(code)),
            latency_ms=(time.time() - started) * 1000, error=_logged(str(message), decision),
        )
        raise MediaError(
            _status_for(code), str(message), code=code, payload=data,
            decision=decision, tool=tool,
        )

    failures = data.get("failed_items")
    successes = data.get("success_items")
    if isinstance(failures, list) and failures:
        # The image tool reports per-item failures inside a 200 with ``code: 0``.
        # Counting that as success is how the console showed 83/83 while the
        # caller was getting 502s.
        decision = channel_errors.classify_tool(tool, 200, data, requested)
        delivered = len(successes) if isinstance(successes, list) else 0
        metrics.record(
            f"mcp:{tool}", tool, account=label, ok=delivered > 0,
            status=200 if delivered else channel_errors.outward_status(decision, 502),
            latency_ms=(time.time() - started) * 1000,
            error=("partial: " if delivered else "") + _logged(_first_failure(failures), decision),
        )
        if decision is not None and delivered:
            log.info(
                "image: partial delivery %d/%s (rule %s)",
                delivered, requested or "?", decision.rule_id,
            )
    else:
        decision = channel_errors.classify_tool(tool, 200, data, requested)
        metrics.record(
            f"mcp:{tool}", tool, account=label, ok=True, status=200,
            latency_ms=(time.time() - started) * 1000,
        )
    return data, served


def _first_failure(failures: list) -> str:
    first = failures[0] if failures else {}
    if not isinstance(first, dict):
        return "upstream reported a failed item"
    return str(first.get("error_msg") or first.get("err_code") or "upstream reported a failed item")


def _logged(message: str, decision: Any) -> str:
    """Operator-side text: the canonical rule first, then what upstream said."""
    if decision is None:
        return message
    return f"[{decision.canonical}] {message}"


# ---------------------------------------------------------------------------
# image
# ---------------------------------------------------------------------------
# One canonical model name for this channel. The tool itself takes no model at
# all — a request carrying ``model=image-01`` is silently ignored — so the name
# is ours to define. Callers arrive with several spellings, so they are folded
# onto one id and the response always echoes the canonical one.
IMAGE_MODELS = ("minimax-h3-image",)
DEFAULT_IMAGE_MODEL = IMAGE_MODELS[0]
_IMAGE_ALIASES = {
    "minimax-h3-image",
    "h3-image",
    "h3image",
    "minimax-image",
    "minimaximage",
    "minimax-image-01",
    "minimaximage01",
    "image-01",
    "image01",
    "mini-image",
    "miniimage",
}


def normalize_image_model(model: str | None) -> str:
    """Fold a caller's model name onto the one id this channel serves.

    An unknown name is a 400 rather than a silent fallback: answering 200 while
    quietly ignoring ``model`` is how a caller ends up believing they are on a
    model they are not.
    """
    if not isinstance(model, str) or not model.strip():
        return DEFAULT_IMAGE_MODEL
    key = model.strip().lower().replace("_", "-").replace(" ", "")
    key = key.replace("--", "-")
    if key in _IMAGE_ALIASES:
        return DEFAULT_IMAGE_MODEL
    raise MediaError(
        400,
        f"unknown image model {model!r}; this channel serves "
        f"{', '.join(IMAGE_MODELS)} (aliases: minimax-image, image-01)",
        code=400,
    )


# Ark's `size` speaks in tiers: 1K / 1.5K / 2K / 3K / 4K per model family. The
# synthesiser only has three buckets, picked by total area, so the tiers in
# between land on the nearer one instead of being rejected.
_SIZE_TIERS = {
    "1k": "1K",
    "1.5k": "2K",
    "2k": "2K",
    "3k": "4K",
    "4k": "4K",
}
_AREA_1K = 1024 * 1024
_AREA_2K = 2048 * 2048


def size_to_params(size: str | None) -> tuple[str, str]:
    """Translate Ark's ``size`` (tier or ``WxH``) into (aspect_ratio, resolution).

    ``size`` is the *only* geometry input the gateway accepts. Callers speak
    pixels or a tier; the tool only understands a ratio plus an area bucket, so
    everything is snapped here and nowhere else — one request shape, one answer.

    Tiers fix the resolution and leave the ratio alone; ``WxH`` snaps to the
    nearest supported ratio and the nearest area bucket, which is as close as
    this channel can get — the returned pixels are whatever the tool produces,
    and the response reports that truthfully rather than echoing the request.

    Why the pair instead of forwarding ``width``/``height``: the tool does accept
    them, but they lose to ``resolution``/``aspect_ratio`` whenever those are
    present, and on their own they still get snapped. Measured on this channel
    (2026-11-13, same prompt):

        resolution=1K + aspect_ratio=1:1   -> 1024x1024
        resolution=1K + aspect_ratio=16:9  -> 1376x768
        resolution=2K + aspect_ratio=16:9  -> 2752x1536
        resolution=4K + aspect_ratio=16:9  -> 5504x3072
        width=1280 height=720, no ratio    -> 1408x768
        width=3840 height=2160 + 1K + 1:1  -> 1024x1024   (pair wins)

    So ``1280x720`` here means "16:9 at the 1K bucket" (1376x768) — one stable
    answer, instead of 1408x768 through one path and 1376x768 through another.
    """
    if not size:
        return "1:1", "1K"
    text = str(size).strip().lower().replace(" ", "")
    if not text or text == "auto":
        return "1:1", "1K"
    if text in _SIZE_TIERS:
        return "1:1", _SIZE_TIERS[text]

    try:
        width_text, height_text = text.split("x", 1)
        width, height = int(width_text), int(height_text)
        if width <= 0 or height <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        raise MediaError(
            400, f"invalid size {size!r}: use a tier (1K/2K/4K) or 'WxH'", code=400
        ) from None

    ratio = width / height
    best = min(_ASPECT_PRESETS, key=lambda pair: abs(math.log(ratio) - math.log(pair[0] / pair[1])))
    area = width * height
    if area <= 2 * _AREA_1K:
        resolution = "1K"
    elif area <= 2 * _AREA_2K:
        resolution = "2K"
    else:
        resolution = "4K"
    return f"{best[0]}:{best[1]}", resolution


def _jpeg_size(raw: bytes) -> tuple[int, int] | None:
    index = 2
    length = len(raw)
    while index + 9 < length:
        if raw[index] != 0xFF:
            index += 1
            continue
        marker = raw[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        if marker == 0xDA:  # start of scan: no more headers after this
            return None
        segment = int.from_bytes(raw[index + 2:index + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(raw[index + 5:index + 7], "big")
            width = int.from_bytes(raw[index + 7:index + 9], "big")
            return width, height
        if segment < 2:
            return None
        index += 2 + segment
    return None


def image_info(raw: bytes) -> dict[str, Any]:
    """Format and pixel size read from the bytes themselves.

    The asset URL ends in ``.png`` and the CDN answers ``image/png``, but the
    payload is JPEG with an AIGC watermark in Exif. The bytes are the only
    trustworthy source, and Ark's response carries the real format and size, so
    they are read from here rather than guessed from the request.
    """
    info: dict[str, Any] = {}
    if len(raw) >= 4 and raw[:3] == b"\xff\xd8\xff":
        info["output_format"] = "jpeg"
        size = _jpeg_size(raw)
    elif len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        info["output_format"] = "png"
        size = (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big"))
    elif len(raw) >= 30 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        info["output_format"] = "webp"
        size = None
        if raw[12:16] == b"VP8X":
            size = (
                int.from_bytes(raw[24:27], "little") + 1,
                int.from_bytes(raw[27:30], "little") + 1,
            )
    else:
        return {}
    if size and size[0] and size[1]:
        info["size"] = f"{size[0]}x{size[1]}"
    return info


async def describe_asset(url: str, timeout: float = 20.0) -> dict[str, Any]:
    """Read only the head of a generated asset to learn its format and pixels.

    A ranged GET keeps this at a few kilobytes instead of the 8 MB a 4K image
    weighs; the CDN honours the range, and when it does not the stream is
    abandoned as soon as the header is parsed.
    """
    await upstream.startup()
    try:
        async with upstream.client.stream(
            "GET",
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={"range": "bytes=0-131071"},
        ) as response:
            if response.status_code not in (200, 206):
                return {}
            head = b""
            async for chunk in response.aiter_bytes():
                head += chunk
                info = image_info(head)
                # Keep reading past the magic bytes: the format is known after
                # four of them, but SOF0 (the pixel size) sits behind the Exif
                # block, so stopping at the first hit is what made every 1K
                # asset come back without a size.
                if info.get("size") or len(head) >= 524288:
                    return info
            return image_info(head)
    except Exception as exc:  # noqa: BLE001 - metadata is a nicety, never fatal
        # The asset URL is signed: query carries the credential, so only the
        # host and path may reach a log line.
        log.debug(
            "cannot describe asset %s: %s",
            channel_errors.ge.sanitize_url(url) if isinstance(url, str) else url,
            exc,
        )
        return {}


# ``matrix_upload_to_cdn`` refuses anything past this size and points at the
# presigned-upload flow instead, so the split happens here rather than on error.
INLINE_UPLOAD_LIMIT = 600 * 1024

_MIME_BY_FORMAT = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


def _sniff_mime(raw: bytes) -> str:
    """Read the media type from the bytes; URL suffixes and CDN headers lie."""
    return _MIME_BY_FORMAT.get(str(image_info(raw).get("output_format") or ""), "image/png")


def _extension_for(mime_type: str) -> str:
    return (mime_type.rsplit("/", 1)[-1] or "png").replace("jpg", "jpeg")


async def _put_object(url: str, raw: bytes, content_type: str) -> None:
    """Upload bytes to a presigned target.

    Redirects are followed here even though the shared client disables them:
    object stores routinely answer a presigned PUT with a 307 to the shard that
    actually holds the bucket, and refusing it would surface as an upload
    failure that retrying never fixes.
    """
    await upstream.startup()
    client = upstream.client
    try:
        response = await client.put(
            url,
            content=raw,
            headers={"Content-Type": content_type},
            timeout=UPLOAD_TIMEOUT,
            follow_redirects=True,
        )
    except Exception as exc:  # noqa: BLE001 - network layer
        raise MediaError(502, f"image upload failed: {exc}") from exc
    try:
        if response.status_code not in (200, 201, 204):
            raise MediaError(502, f"image upload rejected with HTTP {response.status_code}")
    finally:
        await response.aclose()


async def upload_bytes(raw: bytes, mime_type: str, filename: str) -> str:
    """Stage reference bytes on the channel's own CDN and return a readable URL.

    This is mandatory, not an optimisation. ``image_synthesize`` does not fetch
    arbitrary public URLs: ``input_urls`` only resolves for objects this channel
    staged itself, and every other address — including a perfectly reachable
    PNG on someone else's CDN — comes back as

        input_urls could not be read or decoded; download the resource in your
        local or sandbox workspace first, then call matrix_get_upload_url ...

    Two paths, because the inline tool caps out at 600 KiB: small files go
    through ``upload_to_cdn`` in one call, larger ones ask for a presigned
    target and PUT the bytes themselves.
    """
    if len(raw) <= INLINE_UPLOAD_LIMIT:
        result = await call(
            "upload_to_cdn",
            {
                "data": base64.b64encode(raw).decode("ascii"),
                "filename": filename,
                "mime_type": mime_type,
            },
            UPLOAD_TIMEOUT,
        )
        url = result.get("cdn_url") or ""
        if not url:
            raise MediaError(502, "image upload returned no cdn_url", payload=result)
        return url

    prepared = await call(
        "get_upload_url",
        {"filename": filename, "mime_type": mime_type, "size_bytes": len(raw)},
        UPLOAD_TIMEOUT,
    )
    put_url = str(prepared.get("put_url") or "")
    if not put_url:
        raise MediaError(502, "upload target returned no put_url", payload=prepared)
    await _put_object(put_url, raw, str(prepared.get("content_type") or mime_type))
    url = str(prepared.get("cdn_url") or "")
    if not url:
        raise MediaError(502, "upload target returned no cdn_url", payload=prepared)
    return url


async def upload_image(
    data: str, mime_type: str = "image/png", filename: str | None = None
) -> str:
    """Base64-in, CDN-URL-out wrapper kept for callers of the old signature."""
    return await upload_bytes(base64.b64decode(data), mime_type, filename or "ref.png")


async def read_reference(value: str) -> tuple[bytes, str]:
    """Load one reference image from a URL, a ``data:`` URI or bare base64."""
    text = (value or "").strip()
    if not text:
        raise MediaError(400, "empty image reference", code=400)
    if text.startswith("data:"):
        header, _, blob = text.partition(",")
        mime_type = (header[5:].split(";")[0] or "image/png").strip().lower()
        try:
            return base64.b64decode(blob), mime_type
        except Exception as exc:  # noqa: BLE001 - malformed input
            raise MediaError(400, "image reference is not valid base64", code=400) from exc
    if "://" in text:
        raw = await download(text)
        if len(raw) > settings.media_max_bytes:
            raise MediaError(
                400,
                "a reference image is larger than the channel allows "
                f"({settings.media_max_bytes} bytes); send a smaller image",
                code=400,
            )
        return raw, _sniff_mime(raw)
    # Bare base64: some Ark SDKs drop the data: prefix on the way through.
    try:
        return base64.b64decode(text), "image/png"
    except Exception as exc:  # noqa: BLE001 - malformed input
        raise MediaError(400, "image reference is neither a URL nor base64", code=400) from exc


async def resolve_reference(value: str, index: int = 0) -> str:
    """Turn a URL or an inline image into something the tool can actually read.

    A public URL is downloaded and re-staged rather than forwarded: forwarding
    was the original behaviour and it fails for every third-party host, which is
    exactly what a caller means when they send one.
    """
    raw, mime_type = await read_reference(value)
    return await upload_bytes(raw, mime_type, f"ref_{index}.{_extension_for(mime_type)}")


async def _normalise_reference(raw: bytes, mime_type: str) -> tuple[bytes, str]:
    """Re-encode one reference into a plain image upstream can always decode.

    Measured on a caller's photo: a 1024x1024 JPEG that opens fine everywhere
    locally was refused by ``image_synthesize`` with the generic
    ``request failed`` (no err_code), while the same pixels re-encoded passed.
    What upstream chokes on is the container — EXIF/ICC blocks and exotic JPEG
    profiles — not the picture. Alpha is preserved by falling back to PNG.
    """
    from PIL import Image

    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception as exc:  # noqa: BLE001 - corrupt input from the caller
        raise MediaError(400, "a reference image could not be decoded", code=400) from exc

    buffer = io.BytesIO()
    if image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        image.convert("RGBA").save(buffer, format="PNG", optimize=True)
        return buffer.getvalue(), "image/png"
    image.convert("RGB").save(buffer, format="JPEG", quality=92, optimize=True)
    return buffer.getvalue(), "image/jpeg"


async def image_generate(
    *,
    prompt: str,
    n: int = 1,
    size: str | None = None,
    reference_urls: list[str] | None = None,
) -> dict:
    """Run ``image_synthesize`` and return the raw envelope plus a clean item list.

    ``size`` is the single source of geometry: the ratio and the area bucket are
    both derived from it by :func:`size_to_params`. There is deliberately no way
    to pass them separately — two inputs meant two answers for one request, and
    the pair silently overrode ``size`` whenever a caller sent both.

    A job whose references were refused is retried once against normalised
    copies. Upstream answers the same opaque ``request failed`` for a JPEG it
    cannot decode as for a real outage, so the only way to tell them apart is to
    send a copy that cannot be misdecoded: baseline, no EXIF, no ICC.
    """
    aspect, res = size_to_params(size)
    refs = list(reference_urls or [])

    requests: list[dict[str, Any]] = []
    for index in range(max(1, n)):
        item: dict[str, Any] = {"prompt": prompt, "output_file": f"slot_{index}.png"}
        item["aspect_ratio"] = aspect
        item["resolution"] = res
        requests.append(item)

    need = image_credit_need(len(requests))

    if not refs:
        data = await call(
            "image_synthesize", {"requests": requests}, IMAGE_TIMEOUT,
            need_credits=need, requested=len(requests),
        )
        return _collect_images(data, len(requests))

    loaded = [await read_reference(value) for value in refs]
    for attempt in range(2):
        try:
            staged = [
                await upload_bytes(raw, mime, f"ref_{index}.{_extension_for(mime)}")
                for index, (raw, mime) in enumerate(loaded)
            ]
            for item in requests:
                item["input_urls"] = staged
            data = await call(
                "image_synthesize", {"requests": requests}, IMAGE_TIMEOUT,
                need_credits=need, requested=len(requests),
            )
            return _collect_images(data, len(requests))
        except MediaError as exc:
            # Only a refusal that re-encoding can plausibly fix is worth a second
            # upstream call. A moderation hit or an exhausted balance answers the
            # same thing byte-for-byte, and retrying it is how one refused prompt
            # turns into twenty billed calls.
            if attempt == 1 or not channel_errors.retryable_after_reencode(exc.decision):
                raise
            log.warning(
                "image: upstream refused the references (%s); re-encoding them "
                "and retrying once",
                (exc.message or "")[:160],
            )
            loaded = [await _normalise_reference(raw, mime) for raw, mime in loaded]
    raise MediaError(502, "image generation failed")  # pragma: no cover - loop returns


def _collect_images(data: dict, requested: int | None = None) -> dict:
    """Turn one ``image_synthesize`` envelope into the caller-facing shape."""
    images: list[dict[str, Any]] = []
    for item in data.get("success_items") or []:
        url = item.get("output_url")
        if not url:
            continue
        image: dict[str, Any] = {"url": url}
        if item.get("clean_oss_key"):
            image["oss_key"] = item["clean_oss_key"]
        if item.get("text_response"):
            image["revised_prompt"] = item["text_response"]
        images.append(image)

    if not images:
        failed = data.get("failed_items") or []
        detail = ""
        if failed and isinstance(failed[0], dict):
            detail = failed[0].get("error_msg") or ""
            if failed[0].get("err_code"):
                detail = f"{detail} [{failed[0]['err_code']}]".strip()
        decision = channel_errors.classify_tool(
            "image_synthesize", 200, data, requested, force=True
        )
        raise MediaError(
            502, detail or "upstream returned no image", payload=data, decision=decision
        )

    return {"images": images, "raw": data}


# ---------------------------------------------------------------------------
# video
# ---------------------------------------------------------------------------
def normalize_video_model(model: str | None) -> str:
    if not model:
        return DEFAULT_VIDEO_MODEL
    lowered = model.strip().lower()
    for candidate in VIDEO_MODELS:
        if candidate.lower() == lowered:
            return candidate
    # Accept the short aliases the docs use.
    if lowered in {"h3", "h3.0", "minimax-h3"}:
        return "MiniMax-H3"
    if lowered in {"h3-max", "h3max", "minimax-h3-max", "h3-max-fast"}:
        return "MiniMax-H3-Max"
    if lowered in {"h2.3", "hailuo", "hailuo-2.3", "minimax-hailuo-2.3"}:
        return "MiniMax-Hailuo-2.3"
    raise MediaError(
        400,
        f"unknown video model {model!r}; use one of {', '.join(VIDEO_MODELS)} "
        "(H3: 4-15s, 768P/2K; H3-Max: 5-15s, 480P/768P; Hailuo-2.3: 6/10s, 768P/1080P)",
    )


async def video_submit(payload: dict, account: str | None = None) -> tuple[dict, str]:
    """Submit a video task; returns ``(response, account that owns the task)``."""
    return await call_ex(
        "submit_video_generation", payload, VIDEO_SUBMIT_TIMEOUT, account,
        video_credit_need(payload.get("model")),
    )


async def video_query(task_id: str, model: str, account: str | None = None) -> dict:
    """Query one task. Deliberately sends no output path — the server treats one
    as a delivery request and answers 503 when it cannot stage a local file.

    ``account`` must be the one that submitted the task: any other account
    answers ``404 task was not found or does not belong to the current caller``.
    """
    return await call(
        "query_video_generation", {"task_id": task_id, "model": model},
        VIDEO_QUERY_TIMEOUT, account,
    )


# ---------------------------------------------------------------------------
# speech / music
# ---------------------------------------------------------------------------
async def speech(
    *,
    text: str,
    voice_id: str | None = None,
    speed: float | None = None,
    volume: float | None = None,
    pitch: int | None = None,
    emotion: str | None = None,
) -> str:
    payload: dict[str, Any] = {"text": text}
    if voice_id:
        payload["voice_id"] = voice_id
    if speed is not None:
        payload["speed"] = speed
    if volume is not None:
        payload["volume"] = volume
    if pitch is not None:
        payload["pitch"] = pitch
    if emotion:
        payload["emotion"] = emotion

    data = await call(
        "synthesize_speech", payload, SPEECH_TIMEOUT, need_credits=_min_credits()
    )
    url = data.get("output_url")
    if not url:
        raise MediaError(502, "upstream returned no audio", payload=data)
    return url


async def music(
    *,
    prompt: str,
    lyrics: str | None = None,
    sample_rate: int | None = None,
    bitrate: int | None = None,
    audio_format: str | None = None,
    n: int = 1,
) -> dict:
    requests: list[dict[str, Any]] = []
    extension = (audio_format or "mp3").lower()
    for index in range(max(1, n)):
        item: dict[str, Any] = {"prompt": prompt, "output_file": f"slot_{index}.{extension}"}
        if lyrics:
            item["lyrics"] = lyrics
        if sample_rate:
            item["sample_rate"] = sample_rate
        if bitrate:
            item["bitrate"] = bitrate
        if audio_format:
            item["format"] = audio_format
        requests.append(item)

    data = await call(
        "batch_text_to_music", {"requests": requests}, MUSIC_TIMEOUT,
        need_credits=_min_credits() * max(1, len(requests)),
    )

    tracks: list[dict[str, Any]] = []
    for item in data.get("success_items") or []:
        url = item.get("output_url")
        if url:
            tracks.append({"url": url})
    if not tracks:
        failed = data.get("failed_items") or []
        detail = ""
        if failed and isinstance(failed[0], dict):
            detail = failed[0].get("error_msg") or ""
        raise MediaError(502, detail or "upstream returned no audio", payload=data)
    return {"tracks": tracks, "raw": data}


async def voices() -> dict:
    return await call("get_voice_list", {}, VOICES_TIMEOUT)


async def download(url: str, timeout: float = 120.0) -> bytes:
    """Fetch a generated asset so we can stream it back or inline it as base64."""
    await upstream.startup()
    client = upstream.client
    try:
        response = await client.get(url, timeout=timeout, follow_redirects=True)
    except Exception as exc:  # noqa: BLE001 - network layer
        raise MediaError(502, f"asset download failed: {exc}") from exc
    try:
        if response.status_code != 200:
            raise MediaError(502, f"asset download failed with HTTP {response.status_code}")
        return response.content
    finally:
        await response.aclose()
