#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史工具调用与 tools 声明不一致时的降级（2026-12-14）。

现场：Codex 把统一执行工具从 `custom` 的 `exec` 换成 `function` 的
`exec_command`，但同一 thread 的历史里还留着 21 条 `custom_tool_call`
name="exec"。星驰上游严格校验「每个调用都要有同名声明」，否则整条 400，
文案只有 `Upstream request failed` ⇒ 看起来像号坏了，换遍所有号还是 400。

运行：
  python tests/test_tool_align.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))
sys.path.insert(0, str(ROOT))

from admin.platform.xingchi.services import tool_align  # noqa: E402


def _body(inputs, tools):
    return {"model": "gpt-6.3-astra", "stream": True,
            "input": inputs, "tools": tools}


def _call(cid, name, payload="ls -la"):
    return {"type": "custom_tool_call", "call_id": cid, "id": "ctc_" + cid,
            "name": name, "input": payload, "status": "completed"}


def _out(cid):
    return {"type": "custom_tool_call_output", "call_id": cid,
            "id": "ctco_" + cid, "output": "ok"}


def _fn_call(cid, name):
    return {"type": "function_call", "call_id": cid, "name": name,
            "arguments": "{\"a\":1}"}


def _fn_out(cid):
    return {"type": "function_call_output", "call_id": cid, "output": "done"}


def test_undeclared_custom_call_is_degraded() -> None:
    body = _body([_call("c1", "exec"), _out("c1")],
                 [{"type": "function", "name": "exec_command"}])
    new, names = tool_align.align(body)
    assert names == ["exec"]
    assert [i["type"] for i in new["input"]] == ["message", "message"]
    assert new["input"][0]["role"] == "assistant"
    assert "exec" in new["input"][0]["content"][0]["text"]
    assert new["input"][1]["role"] == "user"
    # 原 body 不被原地修改
    assert body["input"][0]["type"] == "custom_tool_call"


def test_declared_custom_call_is_kept() -> None:
    body = _body([_call("c1", "exec"), _out("c1")],
                 [{"type": "custom", "name": "exec"}])
    new, names = tool_align.align(body)
    assert names == []
    assert new is body


def test_namespace_inner_function_is_kept() -> None:
    body = _body([_fn_call("f1", "js"), _fn_out("f1")],
                 [{"type": "namespace", "name": "mcp__node_repl",
                   "tools": [{"type": "function", "name": "js"}]}])
    new, names = tool_align.align(body)
    assert names == []
    assert new is body


def test_undeclared_function_is_degraded() -> None:
    body = _body([_fn_call("f1", "spawn_agent"), _fn_out("f1")],
                 [{"type": "function", "name": "exec_command"}])
    new, names = tool_align.align(body)
    assert names == ["spawn_agent"]
    assert [i["type"] for i in new["input"]] == ["message", "message"]


def test_orphan_output_is_degraded() -> None:
    body = _body([_out("nobody")], [{"type": "function", "name": "x"}])
    new, names = tool_align.align(body)
    assert new["input"][0]["type"] == "message"


def test_no_tools_means_all_calls_degraded() -> None:
    body = _body([_call("c1", "exec"), _out("c1")], [])
    new, _ = tool_align.align(body)
    assert [i["type"] for i in new["input"]] == ["message", "message"]


def test_idempotent() -> None:
    body = _body([_call("c1", "exec"), _out("c1")], [])
    once, _ = tool_align.align(body)
    twice, names = tool_align.align(once)
    assert names == []
    assert twice is once


def test_empty_body_is_noop() -> None:
    for body in ({}, {"input": []}, {"input": "x"}):
        new, names = tool_align.align(body)
        assert names == []
        assert new is body


def test_long_output_is_clipped() -> None:
    body = _body([_call("c1", "exec"),
                  {"type": "custom_tool_call_output", "call_id": "c1",
                   "output": "x" * 20000}], [])
    new, _ = tool_align.align(body)
    text = new["input"][1]["content"][0]["text"]
    assert len(text) < 8000
    assert "已截断" in text


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
