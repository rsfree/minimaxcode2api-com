"""Repair OpenAI tool history before it is projected onto Anthropic turns.

This channel is stricter than the Responses-style upstreams the chat-adapter
notes describe, in one specific way. Measured against the live upstream on
2026-12-01, with ``MiniMax-M3.1-Flash``:

    orphan tool_result (no matching tool_use)
        -> 400 "tool result's tool id(call_nope) not found (2013)"
    tool_use with no result
        -> 400 "tool call result does not follow tool call (2013)"
    two tool_use, only one result
        -> 400 "tool call and result not match (2013)"
    the same facts folded into plain text
        -> 200

So a batch has to be *complete*, not merely paired: one missing result
invalidates every call in that assistant turn. That is why :func:`repair`
keeps only the calls whose result is actually present and rewrites the rest as
text, instead of trying to invent placeholder results (a placeholder can only
be appended to the end of the message list, which produces
``tool_use -> user -> tool_result`` and is rejected just the same).

The two-pass, position-aware algorithm follows the reference implementation in
the ``chat-adapter`` skill (``scripts/tool_pairing.py``); the wording is English
because it lands in ``content`` next to the model's own text, and the emission
rules are tightened for Anthropic, which requires a result to follow its call
immediately.

Measured as *not* enforced by this upstream, so deliberately left alone:
leading assistant message, ``temperature > 1``, an empty ``stop_sequences``
entry, ``tool_result`` ordering, and an empty ``tool_result.content``.
"""

from __future__ import annotations

from typing import Any

# Above this many calls in one request the history is folded oldest-first. The
# reference implementation uses 9 for the Responses protocol; the value is kept
# conservative here until this channel's own ceiling is measured.
MAX_FUNCTION_CALLS = 9

_ORPHAN_PREFIX = "(tool returned: "
_UNCLOSED_PREFIX = "(earlier call without a result: "
_EXCESS_PREFIX = "(earlier calls folded, limit reached: "
_NOTE_SUFFIX = ")"


def _calls(message: dict) -> list:
    calls = message.get("tool_calls")
    return calls if isinstance(calls, list) else []


def _call_id(call: Any) -> str:
    if not isinstance(call, dict):
        return ""
    value = call.get("id")
    return value.strip() if isinstance(value, str) else ""


def _call_name(call: Any) -> str:
    function = call.get("function") if isinstance(call, dict) else None
    name = function.get("name") if isinstance(function, dict) else None
    return name if isinstance(name, str) else ""


def _is_result(message: Any) -> bool:
    """Is this a tool result at all? Checked by role, not by id.

    A result with an empty ``tool_call_id`` is still a result: leaving it in
    place projects a ``tool_result`` with ``tool_use_id: ""``, which the
    upstream rejects as an orphan just like a foreign id.
    """
    return isinstance(message, dict) and message.get("role") == "tool"


def _result_id(message: Any) -> str:
    if not _is_result(message):
        return ""
    value = message.get("tool_call_id")
    return value.strip() if isinstance(value, str) else ""


def _result_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in {"text", "input_text"}:
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(part for part in parts if part)
    return "" if content is None else str(content)


def _with_note(message: dict, note: str) -> dict:
    """Append a note to a message's content, preserving its original shape."""
    out = dict(message)
    content = message.get("content")
    if content is None:
        out["content"] = note
    elif isinstance(content, str):
        out["content"] = f"{content}\n\n{note}" if content else note
    elif isinstance(content, list):
        out["content"] = [*content, {"type": "text", "text": note}]
    else:
        out["content"] = note
    return out


def _fold(message: dict) -> dict:
    """Turn an unpaired tool result into a user turn.

    Folding keeps the fact visible to the model, which is the whole reason it
    beats dropping the message: the reference notes the model can restate a
    folded result accurately.
    """
    return {"role": "user", "content": _ORPHAN_PREFIX + _result_text(message) + _NOTE_SUFFIX}


def repair(messages: Any) -> tuple[list, list[dict]]:
    """Return ``(repaired_messages, actions)``; never mutates the input.

    Actions are ``{"action": ..., ...}`` dicts for the request log, so an
    operator can see that a caller sent a broken history instead of guessing
    why the model behaved oddly.
    """
    if not isinstance(messages, list):
        return [], []
    msgs = list(messages)

    # ---- pass 1: position-aware pairing plan -----------------------------
    results_at: dict[str, list[int]] = {}
    for index, message in enumerate(msgs):
        cid = _result_id(message)
        if cid:
            results_at.setdefault(cid, []).append(index)

    # Index of the next assistant turn that carries tool_calls. A result is
    # only eligible inside its own block: letting one block's result satisfy an
    # earlier block would silently reorder the conversation.
    next_block = [len(msgs)] * len(msgs)
    upcoming = len(msgs)
    for index in range(len(msgs) - 1, -1, -1):
        next_block[index] = upcoming
        message = msgs[index]
        if isinstance(message, dict) and message.get("role") == "assistant" and _calls(message):
            upcoming = index

    plans: dict[int, dict] = {}
    claimed: set[int] = set()
    consumed: set[str] = set()

    for index, message in enumerate(msgs):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = _calls(message)
        if not calls:
            continue

        upper = next_block[index]
        keep: list[tuple[int, str, int]] = []
        unclosed: list[str] = []
        for position, call in enumerate(calls):
            cid = _call_id(call)
            name = _call_name(call) or "<unnamed>"
            # No id: projecting it would mean inventing one, and an invented id
            # cannot match the caller's tool_call_id, so the result would be
            # orphaned. Fold instead of fabricating.
            if not cid or cid in consumed:
                unclosed.append(name)
                continue
            candidates = [
                j for j in results_at.get(cid, ())
                if index < j < upper and j not in claimed
            ]
            if not candidates:
                unclosed.append(name)
                continue
            claimed.add(candidates[0])
            consumed.add(cid)
            keep.append((position, cid, candidates[0]))

        plans[index] = {"calls": calls, "keep": keep, "unclosed": unclosed, "excess": []}

    # ---- pass 1.5: global ceiling, oldest calls folded first --------------
    total_keep = sum(len(plan["keep"]) for plan in plans.values())
    if total_keep > MAX_FUNCTION_CALLS:
        excess = total_keep - MAX_FUNCTION_CALLS
        for index in sorted(plans):
            if excess <= 0:
                break
            plan = plans[index]
            while plan["keep"] and excess > 0:
                position, _cid, out_index = plan["keep"].pop(0)
                claimed.discard(out_index)
                plan["excess"].append(_call_name(plan["calls"][position]) or "<unnamed>")
                excess -= 1

    # ---- pass 2: emit, flattening each tool block -------------------------
    actions: list[dict] = []
    out: list = []
    index = 0
    total = len(msgs)
    while index < total:
        if index in claimed:
            index += 1
            continue

        message = msgs[index]
        if not isinstance(message, dict):
            out.append(message)
            index += 1
            continue

        plan = plans.get(index)
        if plan is not None:
            kept = plan["keep"]
            notes: list[str] = []
            if plan["unclosed"]:
                notes.append(_UNCLOSED_PREFIX + ", ".join(plan["unclosed"]) + _NOTE_SUFFIX)
                actions.append({
                    "action": "drop_unclosed_calls",
                    "tools": plan["unclosed"],
                    "kept": len(kept),
                })
            if plan["excess"]:
                notes.append(_EXCESS_PREFIX + ", ".join(plan["excess"]) + _NOTE_SUFFIX)
                actions.append({
                    "action": "fold_excess_calls",
                    "tools": plan["excess"],
                    "limit": MAX_FUNCTION_CALLS,
                })

            rebuilt = dict(message)
            if kept:
                rebuilt["tool_calls"] = [plan["calls"][position] for position, _cid, _j in kept]
            else:
                rebuilt.pop("tool_calls", None)
            for note in notes:
                rebuilt = _with_note(rebuilt, note)
            out.append(rebuilt)

            if kept:
                for _position, _cid, result_index in kept:
                    out.append(msgs[result_index])
                last = max(result_index for _p, _c, result_index in kept)
                for position in range(index + 1, last + 1):
                    if position in claimed:
                        continue
                    other = msgs[position]
                    if _is_result(other):
                        # Inside the block but unpaired: fold it at the block
                        # tail, never between two results.
                        out.append(_fold(other))
                        actions.append({
                            "action": "fold_orphan_result",
                            "tool_call_id": _result_id(other),
                        })
                    else:
                        # A non-tool message that sat inside the block gets
                        # pushed behind the results, which is the only way the
                        # results can stay adjacent to their call.
                        if isinstance(other, dict) and other.get("role") != "assistant":
                            actions.append({"action": "move_behind_results", "role": other.get("role")})
                        out.append(other)
                index = last + 1
                continue
            index += 1
            continue

        if _is_result(message):
            out.append(_fold(message))
            actions.append({"action": "fold_orphan_result", "tool_call_id": _result_id(message)})
            index += 1
            continue

        out.append(message)
        index += 1

    return out, actions
