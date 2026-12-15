# -*- coding: utf-8 -*-
"""星驰历史折叠（`services/history.py`）的离线用例。

    ../venv/bin/python -m pytest admin/platform/xingchi/tests -q -p no:cacheprovider

不触网：只喂 `input` 数组，断言
  1. 计数口径（user 轮次 / 模型条目，工具结果不计入）；
  2. 折叠后条目数落到预算内、最近一轮原生保留；
  3. 工具调用与结果不被拆开（两侧都查：孤立的 `function_call_output`
     与孤立的 `function_call`）；
  4. 内容不丢（折叠 JSON 里能找回第一轮标记），重复折叠不产生嵌套 JSON；
  5. 被「轮次上限」拒绝时能从错误里读数字并收紧预算。
"""
from __future__ import annotations

import json

import pytest

from admin.platform.xingchi.services import history


def _user(text: str) -> dict:
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}


def _assistant(text: str) -> dict:
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}


def _call(call_id: str) -> dict:
    return {"type": "function_call", "call_id": call_id,
            "name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}


def _output(call_id: str, text: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def _tool_heavy_history(rounds: int) -> list:
    """一条 user 任务里连续多轮工具调用（Claude Code 的真实形状）。"""
    items = [_user("MARKER-ALPHA 请在仓库里把 retry_limit 改成 7")]
    for index in range(rounds):
        items.append(_assistant("第 %d 步" % index))
        items.append(_call("call_%d" % index))
        items.append(_output("call_%d" % index, "step %d result" % index))
    items.append(_user("继续"))
    return items


def _multi_round(turns: int) -> list:
    """多条 user 请求推进的会话（每轮都带一次工具调用与结果）。"""
    items: list = []
    for index in range(turns):
        text = "第 %d 轮请求" % index
        if index == 0:
            text = "MARKER-ALPHA 请在仓库里把 retry_limit 改成 7"
        items.append(_user(text))
        items.append(_assistant("第 %d 轮回复" % index))
        items.append(_call("call_%d" % index))
        items.append(_output("call_%d" % index, "step %d result" % index))
    return items


def _blob_of(item) -> list:
    """取出折叠消息里的原始条目（断言用）。

    载荷有两种格式：V2 是逐行 JSONL（`{"chunk":i,"items":[...]}`），
    V1 是单个 JSON 数组。`history._payload_of` 都认，这里复用它，
    免得测试和实现对格式各写一份。
    """
    text = str(item["content"][0]["text"])
    if "XINGCHI_HISTORY_FOLD_V2" in text:
        return history._payload_of(item) or []
    return json.loads(text[text.find(history.MARK) + len(history.MARK):])


def test_counts_ignore_tool_results():
    items = [_user("a"), _assistant("b"), {"type": "reasoning", "summary": []},
             _call("c1"), _output("c1", "ok"), _user("d")]
    users, models = history.counts(items)
    assert users == 2
    assert models == 3  # assistant + reasoning + function_call


def test_small_history_untouched():
    body = {"model": "gpt-6.1-sol", "input": _tool_heavy_history(3)}
    assert history.pack(body) is body


def test_pack_folds_old_and_keeps_recent(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "1")
    monkeypatch.setenv(history.ENV_BUDGET, "20")
    items = _tool_heavy_history(60)  # 模型条目 = 120 + 2 条 assistant
    body = {"model": "gpt-6.1-sol", "input": items}
    packed = history.pack(body)

    assert packed is not body
    users, models = history.counts(packed["input"])
    assert users <= 20 and models <= 20
    # 第一项是折叠消息，且最近一轮（末尾的 user）仍然原生
    assert packed["input"][0]["role"] == "user"
    assert str(packed["input"][-1]["content"][0]["text"]) == "继续"
    # 原始 body 不被就地修改
    assert len(body["input"]) == len(items)


def test_tool_pairs_not_split(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "1")
    monkeypatch.setenv(history.ENV_BUDGET, "12")
    body = {"model": "gpt-6.1-sol", "input": _tool_heavy_history(40)}
    packed = history.pack(body)

    calls = {i["call_id"] for i in packed["input"]
             if i.get("type") == "function_call"}
    outs = {i["call_id"] for i in packed["input"]
            if i.get("type") == "function_call_output"}
    # 原生区不许出现「有结果没调用」——上游会 400
    assert outs <= calls
    # 原生区第一项必须是 user 消息（安全切点）
    assert packed["input"][0]["type"] == "message"
    assert packed["input"][0]["role"] == "user"


def test_folded_payload_keeps_content_without_nesting(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "1")
    monkeypatch.setenv(history.ENV_BUDGET, "20")
    items = _multi_round(12)  # 24 条模型条目，超过预算
    packed = history.pack({"model": "m", "input": items})

    # 整轮折叠：被折掉的部分封成第一条 user 消息
    assert packed["input"][0]["type"] == "message"
    assert packed["input"][0]["role"] == "user"
    payload = _blob_of(packed["input"][0])
    # 第一轮的标记还在原文里
    assert "MARKER-ALPHA" in json.dumps(payload, ensure_ascii=False)
    # 载荷里没有嵌套折叠（重复折叠时展开过旧载荷）
    assert not any(history.MARK.strip() in json.dumps(i, ensure_ascii=False)
                   for i in payload)


def test_refold_unwraps_old_payload():
    """对已折叠的消息再折一次：展开旧载荷，不产生 JSON 套 JSON。"""
    first = history._fold_message([_user("a"), _assistant("b")])
    again = history._fold_message([first, _user("c")])
    payload = _blob_of(again)
    assert len(payload) == 3
    assert not any(history.MARK.strip() in json.dumps(i, ensure_ascii=False)
                   for i in payload)


@pytest.mark.parametrize("message,expected", [
    ("当前会话模型已回复 105 轮，达到上限", 105),
    ("当前会话已满 100 轮对话，请新开一个会话继续", 100),
    ("This conversation has reached 100 turns.", 100),
    ("Model has replied 20 turns.", 20),
    ("所有账号都不可用", 0),
    ("", 0),
])
def test_limit_from_error(message, expected):
    assert history.limit_from_error(message) == expected


def test_tighten_halves_budget(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "1")
    body = {"model": "m", "input": _tool_heavy_history(80)}  # 160 条模型条目
    tight = history.tighten("当前会话模型已回复 100 轮，达到上限", body)
    assert tight is not None
    users, models = history.counts(tight["input"])
    assert models <= 50 and users <= 50


def test_tighten_ignores_unrelated_error(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "1")
    body = {"model": "m", "input": _tool_heavy_history(80)}
    assert history.tighten("invalid reasoning.effort", body) is None


def test_switch_disables(monkeypatch):
    monkeypatch.setenv(history.ENV_SWITCH, "0")
    monkeypatch.setenv(history.ENV_BUDGET, "10")
    body = {"model": "m", "input": _tool_heavy_history(40)}
    assert history.pack(body) is body
    assert history.tighten("当前会话模型已回复 100 轮", body) is None
