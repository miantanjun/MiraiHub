"""Responses SSE framing shared by the streaming and aggregate paths."""
from __future__ import annotations

import json
from collections.abc import Iterable, Iterator


def _decode(lines: list[bytes]) -> dict:
    name = b""
    data = []
    for line in lines:
        field, _, value = line.partition(b":")
        if field == b"event":
            name = value.strip()
        elif field == b"data":
            data.append(value.removeprefix(b" "))
    if not data:
        return {}
    payload = b"\n".join(data).strip()
    if payload == b"[DONE]":
        return {"type": "[DONE]"}
    try:
        event = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        return {}
    if not isinstance(event, dict):
        return {}
    if name and not event.get("type"):
        event["type"] = name.decode("utf-8", "replace")
    return event


def event_frames(lines: Iterable[bytes | str]) -> Iterator[tuple[bytes, dict]]:
    """Accept iter_lines() or readline() lines. Normalize line endings to LF.

    A final valid JSON event may have no trailing blank line. An incomplete
    JSON fragment never counts as a successful terminal event.
    """
    pending: list[bytes] = []
    for i, raw in enumerate(lines):
        line = raw.encode("utf-8") if isinstance(raw, str) else raw
        line = line.rstrip(b"\r\n")
        if i == 0:
            line = line.removeprefix(b"\xef\xbb\xbf")
        if line:
            pending.append(line)
        elif pending:
            yield b"\n".join(pending) + b"\n\n", _decode(pending)
            pending.clear()
        else:
            yield b"\n", {}
    if pending:
        yield b"\n".join(pending) + b"\n\n", _decode(pending)


def terminal_kind(event: dict) -> str:
    """Classify an explicit terminal event. [DONE] alone lacks a response."""
    kind = event.get("type")
    if kind == "[DONE]":
        return "done"
    if kind == "response.failed":
        return "failed"
    if kind == "error" or event.get("error"):
        return "error"
    if kind not in ("response.completed", "response.incomplete"):
        return ""
    response = event.get("response")
    if not isinstance(response, dict) or not response:
        return "error"
    status = response.get("status")
    if response.get("error") or status in ("failed", "cancelled", "canceled"):
        return "failed"
    if kind == "response.incomplete" or status == "incomplete":
        return "incomplete"
    if status and status != "completed":
        return "error"
    return "completed"
