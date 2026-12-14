# -*- coding: utf-8 -*-
"""折叠的性能与死循环回归（2026-12-14 事故）。

事故现场：18:47 起 7863 全站无响应 20 分钟，进程单核 98% 空转，只能杀进程。
调用栈指到 `_pack_within` 的切点循环 —— `_align_from_head(cut + 1)` 在 `cut`
本身已落在桶边界上时**返回 cut**，循环原地打转；同时循环里对 `rest[cut:]`
重新 `counts()` + `sum(_size_of(...))`，是每轮一次全量 `json.dumps`。

这组用例守住三件事：
  1. 那个切点场景必须秒级返回（挂住的话用例超时失败，不会拖死整个进程）；
  2. 折叠的「算术体积」必须与真实序列化逐字节等长（预算判据全靠它）；
  3. 大 body 的折叠耗时必须线性（O(n²) 回归会立刻超时）。
"""
from __future__ import annotations

import json
import threading
import time

import pytest

from admin.platform.xingchi.services import history


def _body(rounds: int, pad: int = 2400, *, single_user: bool = True) -> dict:
    items = [{"type": "message", "role": "user", "id": "msg_start",
              "content": [{"type": "input_text",
                           "text": "把一个仓库里的 retry_limit 改成 7 然后跑测试"}]}]
    for index in range(rounds):
        items.append({"type": "message", "role": "assistant",
                      "id": "msg_a%d" % index,
                      "content": [{"type": "output_text", "text": "第 %d 步" % index}]})
        items.append({"type": "function_call", "id": "fc_%d" % index,
                      "call_id": "call_%d" % index, "name": "shell",
                      "arguments": json.dumps({"cmd": "ls -la %d" % index})})
        items.append({"type": "function_call_output", "id": "ctco_%d" % index,
                      "call_id": "call_%d" % index, "output": "x" * pad})
    items.append({"type": "message", "role": "user", "id": "msg_end",
                  "content": [{"type": "input_text", "text": "继续"}]})
    return {"model": "gpt-6.3-astra", "input": items}


def _run_with_timeout(func, seconds: float):
    """在守护线程里跑：挂死时用例失败，而不是把 pytest 卡住。"""
    box: dict = {}

    def worker():
        started = time.monotonic()
        try:
            box["value"] = func()
        except BaseException as exc:          # noqa: BLE001 - 原样回传给主线程
            box["error"] = exc
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "折叠超过 %.0fs 没有返回（切点循环又开始打转了）" % seconds
    if "error" in box:
        raise box["error"]
    return box.get("value"), box.get("elapsed", 0.0)


def test_pack_within_terminates_when_cut_on_bucket_boundary(monkeypatch):
    """事故复现：`cut` 正好落在 8 的整数倍上，且保留段超字符预算。"""
    monkeypatch.setenv(history.ENV_PACK_CHARS, "20000")
    monkeypatch.setenv(history.ENV_BUDGET, "30")
    body = _body(60)
    out, elapsed = _run_with_timeout(lambda: history.pack(body), 25.0)
    assert elapsed < 10.0, elapsed
    assert out is not None
    assert len(out["input"]) < len(body["input"])
    users, models = history.counts(out["input"])
    assert users <= 31, users
    assert models <= 30, models


def test_fold_len_arithmetic_matches_real_serialization():
    """`HEADER + MARK + json(flat[:k]) + OMIT` 的长度必须能被算术算准。

    折叠预算全部改成了前缀和算术（为了让大 body 线性），一旦这个恒等式不成立，
    预算就失真 —— 要么折出超大载荷，要么一条都留不下。
    """
    flat = [{"type": "message", "role": "assistant", "id": "msg_%d" % index,
             "content": [{"type": "output_text", "text": "字" * (index % 7) * 13}]}
            for index in range(37)]
    sizes = [history._size_of(item) for item in flat]
    prefix = [0]
    for size in sizes:
        prefix.append(prefix[-1] + size)
    total = len(flat)
    head_len = len(history.HEADER) + len(history.MARK)
    for count in range(1, total + 1):
        estimate = head_len + prefix[count] + 2 * count
        if count < total:
            estimate += len(history.OMIT_NOTE)
        real = len(history.HEADER + history.MARK
                   + json.dumps(flat[:count], ensure_ascii=False))
        if count < total:
            real += len(history.OMIT_NOTE)
        assert estimate == real, (count, estimate, real)


def test_large_body_pack_is_linear(monkeypatch):
    """~20 MiB 的历史必须在秒级折完；O(n²) 回归会直接超时。"""
    monkeypatch.setenv(history.ENV_BUDGET, "60")
    body = _body(300, pad=20000)
    size = len(json.dumps(body, ensure_ascii=False))
    out, elapsed = _run_with_timeout(lambda: history.pack(body), 40.0)
    assert size > 5 * 1024 * 1024, size
    assert elapsed < 10.0, elapsed
    assert len(out["input"]) < len(body["input"])


def test_fold_message_gives_up_when_time_budget_is_exhausted(monkeypatch):
    """软截止：超预算就放弃折叠（返回 None），绝不无限期占着 CPU。"""
    monkeypatch.setenv(history.ENV_FOLD_CHARS, "8000")
    monkeypatch.setenv(history.ENV_PACK_BUDGET, "0.000001")
    old = _body(40)["input"]
    result, elapsed = _run_with_timeout(lambda: history._fold_message(old), 15.0)
    assert elapsed < 5.0, elapsed
    assert result is None or isinstance(result, dict)


# ---------------------------------------------------------------- 2026-12-14 19:35
# 「折叠失效」事故：`_align_from_head()` 是**向下**对齐，可留段只剩最后一条时
# `_align_from_head(cut + 7)` 会一路顶到 `length` ⇒ `cut >= len(rest)` ⇒
# `_pack_within` 返回 None ⇒ 调用方原样发历史 ⇒ 星驰回 400
# `session_turn_limit_exceeded`（现场 372 条，阈值 105）。


def _tail_heavy_body(pairs: int = 6, tail_bytes: int = 400000) -> dict:
    """条数与事故一致：可留段只有最后一条，且它单条就超字符预算。"""
    items = [{"type": "message", "role": "user", "id": "msg_start",
              "content": [{"type": "input_text", "text": "任务"}]},
             {"type": "message", "role": "assistant", "id": "msg_a",
              "content": [{"type": "output_text", "text": "开始"}]}]
    for index in range(pairs):
        items.append({"type": "function_call", "id": "fc_%d" % index,
                      "call_id": "c%d" % index, "name": "shell", "arguments": "{}"})
        items.append({"type": "function_call_output", "id": "ctco_%d" % index,
                      "call_id": "c%d" % index, "output": "y" * tail_bytes})
    return {"model": "gpt-6.3-astra", "input": items}


def test_pack_within_alignment_never_swallows_the_cut():
    """对齐到桶边界不许把 cut 顶成 length —— 那等于「一条都不折」。"""
    body = _tail_heavy_body()
    out = history._pack_within(body["input"], 90)
    assert out is not None, "对齐顶到 length 时会静默返回 None（19:35 事故）"
    users, models = history.counts(out)
    assert models <= 90, models
    assert len(out) < len(body["input"])


def test_pack_hard_folds_instead_of_sending_untouched(monkeypatch):
    """`_fold` 彻底无解时必须降级硬折，绝不能原样返回超限历史。"""
    monkeypatch.setattr(history, "_fold", lambda items, budget: None)
    monkeypatch.setenv(history.ENV_BUDGET, "4")   # 保证越过「不必折叠」的早退
    body = _tail_heavy_body()
    out = history.pack(body)
    assert out is not body
    _users, models = history.counts(out["input"])
    assert models <= history._turn_limit(), models
    # 原始任务指令保持原生
    assert out["input"][0]["content"][0]["text"] == "任务"


def test_pack_never_exceeds_upstream_turn_limit(monkeypatch):
    """真实规模（~600 模型条目 / 857 条）必须折到硬上限以下。"""
    monkeypatch.delenv(history.ENV_BUDGET, raising=False)
    items = [{"type": "message", "role": "user", "id": "msg_u0",
              "content": [{"type": "input_text", "text": "任务：修网关缓存"}]}]
    for index in range(252):
        items.append({"type": "message", "role": "assistant", "id": "msg_a%d" % index,
                      "content": [{"type": "output_text", "text": "第 %d 步" % index}]})
        if index % 3 == 0:
            items.append({"type": "reasoning", "id": "rs_%d" % index,
                          "summary": [{"type": "summary_text", "text": "想 %d" % index}]})
        items.append({"type": "function_call", "id": "fc_%d" % index,
                      "call_id": "c%d" % index, "name": "shell", "arguments": "{}"})
        items.append({"type": "function_call_output", "id": "ctco_%d" % index,
                      "call_id": "c%d" % index, "output": "x" * 900})
        if index % 34 == 33:
            items.append({"type": "message", "role": "user", "id": "msg_u%d" % index,
                          "content": [{"type": "input_text", "text": "继续 %d" % index}]})
    items.append({"type": "message", "role": "user", "id": "msg_end",
                  "content": [{"type": "input_text", "text": "继续"}]})
    before = history.counts(items)[1]
    assert before > history._turn_limit(), before
    out = history.pack({"model": "gpt-6.3-astra", "input": items})
    _users, models = history.counts(out["input"])
    assert models <= history._turn_limit(), models
    # 末条 user（本次提问）必须保持原生，不能被折进 JSON
    assert out["input"][-1].get("role") == "user"
    assert out["input"][-1]["content"][0]["text"] == "继续"


def test_agent_message_counts_as_model_turn():
    """`agent_message` 是 Codex 的模型输出条目，必须计入（漏算会低估轮次）。"""
    entry = {"type": "agent_message", "id": "am_1",
             "content": [{"type": "output_text", "text": "结论"}]}
    assert history._is_model_entry(entry) is True
    assert history.counts([entry])[1] == 1
