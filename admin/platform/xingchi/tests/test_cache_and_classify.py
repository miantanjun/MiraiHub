# -*- coding: utf-8 -*-
"""星驰「前缀缓存」与「403 分类」的离线用例（零风险，不触网）。

背景：上游按**字节前缀**复用缓存，命中率低于门槛（2026-12-14 实测 55%）就
直接 `403 openai_low_cache_paused` 暂停该账号调度 —— 也就是「星驰在杀号」。

这里只测三件事，都是踩过的坑：

  1. 折叠产物跨轮**字节恒等**（改之前公共前缀 0.2%，改之后 99.9%）；
  2. 消息 id 规范化保留**类型前缀**（丢了前缀 ⇒ 上游整条 400）；
  3. `403` 的四种语义别混（余额耗尽 / 缓存暂停 / UA 错 / 真失效）。

    ../venv/bin/python -m pytest admin/platform/xingchi/tests/test_cache_and_classify.py -q
"""
from __future__ import annotations

import json
import re

import pytest

from admin.platform.xingchi.core import client
from admin.platform.xingchi.services import history


# ---------------------------------------------------------------------------
# 造数据：形状对齐真实 Codex 会话（user 任务 + 连续工具调用 + 偶尔插话）
# ---------------------------------------------------------------------------
def _user(text: str, index: int = 0) -> dict:
    return {"type": "message", "role": "user", "id": "msg_%06d" % index,
            "content": [{"type": "input_text", "text": text}]}


def _assistant(text: str, index: int = 0) -> dict:
    return {"type": "message", "role": "assistant", "id": "msg_a%06d" % index,
            "content": [{"type": "output_text", "text": text}]}


def _call(index: int) -> dict:
    return {"type": "function_call", "id": "fc_%06d" % index,
            "call_id": "call_%d" % index, "name": "shell",
            "arguments": json.dumps({"cmd": "ls step %d" % index})}


def _output(index: int) -> dict:
    return {"type": "function_call_output", "id": "ctco_%06d" % index,
            "call_id": "call_%d" % index, "output": "result " + "x" * 800}


def _session(rounds: int) -> dict:
    items = [_user("MARKER-ALPHA 请把 retry_limit 改成 7，然后跑测试")]
    for index in range(rounds):
        items.append(_assistant("第 %d 步" % index, index))
        items.append(_call(index))
        items.append(_output(index))
        if index % 6 == 5:
            items.append(_user("继续第 %d 段" % index, index))
    items.append(_user("继续"))
    return {"model": "gpt-6.3-astra", "input": items}


def _prefix_ratio(a: dict, b: dict) -> tuple[int, float]:
    ta = json.dumps(a["input"], ensure_ascii=False)
    tb = json.dumps(b["input"], ensure_ascii=False)
    common = 0
    for left, right in zip(ta, tb):
        if left != right:
            break
        common += 1
    return common, 100.0 * common / max(1, min(len(ta), len(tb)))


# ---------------------------------------------------------------------------
# 1. 折叠产物跨轮字节恒等
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rounds", [40, 80, 160])
def test_fold_payload_is_byte_stable_across_rounds(rounds):
    """第 N 轮与第 N+1 轮的折叠产物必须几乎完全同字节。

    这是缓存命中率的**唯一**判据：上游只认字节前缀。
    修之前这里是 0.2%（说明文字里带「省略 N 条」，且切点随 total 漂移）。
    """
    first = history.pack(_session(rounds))
    second = history.pack(_session(rounds + 1))
    _common, pct = _prefix_ratio(first, second)
    assert pct > 90.0, "折叠产物跨轮前缀只有 %.1f%%" % pct


def test_fold_payload_has_no_per_round_numbers():
    """载荷里不许出现「省略 N 条」这种每轮都变的数字。

    V2（2026-12-15）改了载荷形状：逐行 JSONL、无 OMIT_NOTE 尾巴，所以这里
    只断言「V2 标记在最前面」+「标记前只有固定 HEADER」+「没有随轮次变的
    条数说明」。跨轮前缀由 `test_*_prefix_ratio` 那几条覆盖，那才是真判据。
    """
    old = _session(120)["input"]
    message = history._fold_message(old)
    assert message is not None
    text = message["content"][0]["text"]
    assert text.startswith(history.HEADER)
    # V2 优先；老实现（V1）也该被接受，避免这条用例把版本写死。
    mark = history.MARK_V2 if history.MARK_V2 in text else history.MARK
    assert mark in text
    head = text[:text.index(mark)]
    assert "省略" not in head
    # HEADER 是常量（自身就含「每条」），判据只能是「没有随轮次变的数字」。
    assert not re.search(r"省略\s*\d+|共\s*\d+\s*条|\d+\s*条已", head), head


def test_fold_payload_still_unwraps_after_note(monkeypatch):
    """载荷尾部挂了说明文字，`_payload_of` 仍要能把它展开（否则 JSON 套 JSON）。"""
    first = history._fold_message([_user("a"), _assistant("b")])
    again = history._fold_message([first, _user("c")])
    payload = history._payload_of(again)
    assert payload is not None and len(payload) == 3
    assert not any(history.MARK.strip() in json.dumps(i, ensure_ascii=False)
                   for i in payload)


def test_fold_keeps_first_turn_marker(monkeypatch):
    """折叠后仍能读回第一轮的标记（会话的第一句「要干什么」不能被丢掉）。

    `_pack_within` 会把第一条 user 消息保持原生，其余折进载荷 —— 所以这里
    只断言「整份请求体里还找得到它」，不限定在哪个位置。
    """
    monkeypatch.setenv(history.ENV_BUDGET, "20")
    packed = history.pack(_session(120))
    assert "MARKER-ALPHA" in json.dumps(packed["input"], ensure_ascii=False)


def test_fold_tail_switch_still_produces_sane_output(monkeypatch):
    """回退开关（保留尾部）不能把折叠搞坏，只是前缀会飘。"""
    monkeypatch.setenv(history.ENV_FOLD_TAIL, "1")
    packed = history.pack(_session(120))
    users, models = history.counts(packed["input"])
    assert users <= history._budget() and models <= history._budget()


# ---------------------------------------------------------------------------
# 2. 消息 id 规范化
# ---------------------------------------------------------------------------
def test_canonical_id_keeps_type_prefix():
    """⚠️⚠️ 最重要的一条：前缀原样保留。丢了它就是整条 400。"""
    cases = [_user("同一个内容"), _assistant("同一个内容"),
             _call(1), _output(1),
             {"type": "reasoning", "id": "rs_0123456789abcdef", "summary": []}]
    for item in cases:
        old_prefix = str(item["id"]).split("_")[0] + "_"
        new = history._canonical_id(item)
        assert new.startswith(old_prefix), (item["id"], new)


def test_canonicalize_ids_is_deterministic_and_idempotent():
    body = _session(20)
    first = history.canonicalize_ids(body)
    second = history.canonicalize_ids(json.loads(json.dumps(body)))
    ids_first = [i.get("id") for i in first["input"]]
    ids_second = [i.get("id") for i in second["input"]]
    assert ids_first == ids_second            # 同样的内容 ⇒ 同样的 id
    again = history.canonicalize_ids(first)
    assert again is first                     # 幂等：第二次是原对象


def test_canonicalize_ids_leaves_items_without_id_alone():
    body = {"model": "m", "input": [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "无 id"}]},
    ]}
    out = history.canonicalize_ids(body)
    assert out is body                        # 没 id 就不补、也不改


def test_canonicalize_ids_does_not_mutate_input():
    body = _session(5)
    original = json.dumps(body, ensure_ascii=False)
    history.canonicalize_ids(body)
    assert json.dumps(body, ensure_ascii=False) == original


def test_canonicalize_ids_rewrites_item_reference_pointer():
    """指针按「旧 id → 新 id」的映射重写，不能改成自身内容的摘要。"""
    body = {"model": "m", "input": [
        _user("被引用的那条", 1),
        {"type": "item_reference", "id": "msg_000001"},
    ]}
    out = history.canonicalize_ids(body)
    new_target = out["input"][0]["id"]
    assert out["input"][1]["id"] == new_target
    assert out["input"][1]["id"] != "msg_000001"


def test_canonicalize_ids_does_not_collide_on_duplicate_content():
    """历史里重复出现的同一句话（「继续」）不能算出同一个 id。

    上游对重复 item id 是整条报错，而「继续」在 Codex 会话里到处都是。
    """
    body = {"model": "m", "input": [
        _user("继续", 1), _user("继续", 2), _user("继续", 3),
    ]}
    out = history.canonicalize_ids(body)
    ids = [item["id"] for item in out["input"]]
    assert len(set(ids)) == 3
    assert all(i.startswith("msg_") for i in ids)


def test_canonicalize_ids_kill_switch(monkeypatch):
    monkeypatch.setenv(history.ENV_CANON_IDS, "0")
    body = _session(5)
    assert history.canonicalize_ids(body) is body


def test_canonicalized_ids_are_stable_across_rounds():
    """两轮里同一条历史（客户端换了 UUID）要算出同一个 id。"""
    first = _session(10)
    second = json.loads(json.dumps(first))
    second["input"].append(_assistant("新增一步", 99))
    second["input"].append(_call(99))
    second["input"].append(_output(99))
    # 模拟客户端每轮重新生成 UUID：内容不变、id 全变
    for index, item in enumerate(second["input"]):
        if isinstance(item.get("id"), str):
            item["id"] = item["id"].split("_")[0] + "_rnd%06d" % index
    left = [i.get("id") for i in history.canonicalize_ids(first)["input"]]
    right = [i.get("id") for i in history.canonicalize_ids(second)["input"]]
    assert left == right[:len(left)]


# ---------------------------------------------------------------------------
# 3. 403 的四种语义
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status,text,expected", [
    (403, '{"error":{"code":"INSUFFICIENT_BALANCE","message":"额度不足"}}', "quota"),
    (403, '{"error":{"message":"insufficient balance"}}', "quota"),
    (403, '{"error":{"code":"openai_low_cache_paused","message":"缓存命中率过低"}}', "rate"),
    (403, '{"error":{"code":"client_not_allowed"}}', "upstream"),
    (403, "<html><body>403 Forbidden</body></html>", "upstream"),
    (403, '{"error":{"message":"token invalid"}}', "auth"),
    (401, '{"error":{"message":"invalid api key"}}', "auth"),
    (429, '{"error":{"message":"rate limited"}}', "rate"),
    (402, '{"error":{"message":"payment required"}}', "quota"),
    (400, '{"error":{"code":"chat_completions_disabled"}}', "request"),
    (502, "bad gateway", "upstream"),
])
def test_classify_403_semantics(status, text, expected):
    assert client._classify(status, text) == expected


def test_low_cache_paused_message_is_not_reported_as_bad_key():
    exc = client._gateway_error(
        403, '{"error":{"code":"openai_low_cache_paused","message":"low"}}', "t")
    assert "缓存命中率" in exc.message
    assert "Key 无效" not in exc.message
