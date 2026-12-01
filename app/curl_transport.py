"""curl-backed transport for egress proxies that reject non-native TLS.

Some local accelerators (the ``go_wails`` family, for instance) inspect the TLS
ClientHello and reset anything that is not a browser or Windows schannel. Python's
OpenSSL cannot look like either, so those requests die with ``WinError 10054``
before a single byte of HTTP is exchanged — while ``curl.exe`` on Windows goes
through because schannel is what the filter expects.

This module posts JSON through the ``curl`` binary instead. It is selected with
``UPSTREAM_TRANSPORT=curl``; ``httpx`` stays the default because it is faster and
supports connection pooling.

**Bodies go over stdin, never argv.** ``create_subprocess_exec`` builds one C
string per argument, and the kernel caps a single argument at ``MAX_ARG_STRLEN``
(131072 bytes on Linux; Windows caps the whole command line at 32767
characters). A chat body with a long conversation crosses that easily, and the
failure mode is not a 413 — it is ``OSError: [Errno 7] Argument list too long``
raised before curl even starts, which surfaces as a bare 500 that has nothing to
do with the upstream or the account. ``curl --data-binary @-`` reads the same
bytes from the pipe, sets ``content-length``, and has no size ceiling.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import AsyncIterator, Iterable
from urllib.parse import urlencode

log = logging.getLogger("minimax.curl")

IS_WINDOWS = sys.platform.startswith("win")

# Strong references to in-flight stdin writers: a bare ``create_task`` can be
# garbage collected mid-write, which truncates the body in the least visible way
# possible.
_writers: set[asyncio.Task] = set()


class CurlStartError(RuntimeError):
    """curl could not be started at all (missing binary, argv/exec limit)."""


def _base_args(url: str, headers: dict[str, str], timeout: float, proxy: str | None,
               content_type: str | None) -> list[str]:
    args = ["curl", "-sS", "-N", "-D", "-", "--http1.1", "-m", str(max(1, int(timeout)))]
    # Suppress the 100-continue handshake: every body here is a whole
    # conversation, so curl would otherwise add ``Expect: 100-continue`` and
    # interleave a second header block with the real response.
    args += ["-H", "Expect:"]
    if IS_WINDOWS:
        # Windows schannel checks revocation over the proxy and fails when the
        # CRL endpoint is unreachable; the handshake itself is still valid.
        args.append("--ssl-no-revoke")
    if proxy:
        args += ["-x", proxy]
    else:
        args += ["--noproxy", "*"]
    args += ["-X", "POST"]
    if content_type:
        args += ["-H", f"content-type: {content_type}"]
    for key, value in headers.items():
        args += ["-H", f"{key}: {value}"]
    return args


async def _read_head(stream: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    """Consume the status line and headers that ``-D -`` writes to stdout.

    ``-D -`` dumps *every* response block, and a POST body larger than a
    kilobyte makes curl offer ``Expect: 100-continue`` — which is the common
    case here, because this gateway sends whole conversations. The result is
    two blocks: an interim ``100`` and the real answer. Returning at the first
    block reported ``HTTP 100`` with the *real* response headers sitting in the
    body, so a succeeded request looked like a channel fault: 2971 such rows
    accumulated before this was spotted (2026-12-01).
    """
    status = 0
    headers: dict[str, str] = {}
    while True:
        try:
            raw = await stream.readline()
        except (asyncio.IncompleteReadError, ValueError):
            break
        if not raw:
            break
        line = raw.decode("iso-8859-1").rstrip("\r\n")
        if not line:
            # End of a block. An interim (1xx) block is always followed by the
            # final one, so only a final status may end the read.
            if 100 <= status < 200:
                continue
            break
        if line.startswith("HTTP/"):
            parts = line.split(" ", 2)
            if len(parts) >= 2 and parts[1].isdigit():
                status = int(parts[1])
            headers.clear()
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
    return status, headers


class CurlStream:
    def __init__(self, proc: asyncio.subprocess.Process, status: int, headers: dict[str, str]) -> None:
        self.proc = proc
        self.status = status
        self.headers = headers

    async def read(self) -> bytes:
        return await self.proc.stdout.read()

    async def lines(self) -> AsyncIterator[bytes]:
        assert self.proc.stdout is not None
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            yield line

    async def close(self) -> None:
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:  # pragma: no cover
                pass
        await self.proc.wait()


async def _feed(proc: asyncio.subprocess.Process, body: bytes) -> None:
    """Write the request body into curl's stdin, then close it."""
    assert proc.stdin is not None
    try:
        proc.stdin.write(body)
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        # curl already exited (bad URL, TLS reset). Its exit code and stderr say
        # why; a broken pipe here is a symptom, not the diagnosis.
        pass
    finally:
        try:
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass


async def _spawn(args: list[str], body: bytes | None) -> asyncio.subprocess.Process:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if body is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise CurlStartError(
            f"cannot start curl: {exc.strerror or exc}"
            + (" (argument list too long — the body must not travel in argv)"
               if getattr(exc, "errno", None) == 7 else "")
        ) from exc
    if body is not None:
        task = asyncio.create_task(_feed(proc, body))
        _writers.add(task)
        task.add_done_callback(_writers.discard)
    return proc


async def open_post(
    url: str,
    headers: dict[str, str],
    payload: dict,
    timeout: float = 600.0,
    proxy: str | None = None,
) -> CurlStream:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    args = _base_args(url, headers, timeout, proxy, content_type="application/json")
    args += ["--data-binary", "@-", url]
    proc = await _spawn(args, body)
    assert proc.stdout is not None
    status, resp_headers = await _read_head(proc.stdout)
    return CurlStream(proc, status, resp_headers)


async def open_form(
    url: str,
    form: dict[str, str],
    timeout: float = 60.0,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
) -> CurlStream:
    body = urlencode(form).encode("utf-8")
    args = _base_args(
        url, headers or {}, timeout, proxy,
        content_type="application/x-www-form-urlencoded",
    )
    args += ["--data-binary", "@-", url]
    proc = await _spawn(args, body)
    assert proc.stdout is not None
    status, resp_headers = await _read_head(proc.stdout)
    return CurlStream(proc, status, resp_headers)


async def post_form(
    url: str,
    form: dict[str, str],
    timeout: float = 60.0,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    stream = await open_form(url, form, timeout, proxy, headers)
    try:
        body = await stream.read()
        code = await stream.proc.wait()
        if stream.status == 0 and code != 0:
            stderr = b""
            if stream.proc.stderr is not None:
                stderr = await stream.proc.stderr.read()
            raise RuntimeError(f"curl failed (exit {code}): {stderr.decode('utf-8', 'ignore')[:300]}")
        return stream.status, body
    finally:
        await stream.close()


async def post_json(
    url: str,
    headers: dict[str, str],
    payload: dict,
    timeout: float = 600.0,
    proxy: str | None = None,
) -> tuple[int, bytes]:
    stream = await open_post(url, headers, payload, timeout, proxy)
    try:
        body = await stream.read()
        code = await stream.proc.wait()
        if stream.status == 0 and code != 0:
            stderr = b""
            if stream.proc.stderr is not None:
                stderr = await stream.proc.stderr.read()
            raise RuntimeError(f"curl failed (exit {code}): {stderr.decode('utf-8', 'ignore')[:300]}")
        return stream.status, body
    finally:
        await stream.close()
