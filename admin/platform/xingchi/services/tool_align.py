"""把「历史里有调用、当前 `tools` 没声明」的工具调用降级成文本消息。

## 为什么必须处理

星驰上游对 Responses 请求做**严格**校验：`input` 里每一个 `custom_tool_call`
都必须在 `tools` 里找到同名的 `type="custom"` 定义，否则整个请求直接回

    HTTP 400 {"error":{"message":"Upstream request failed","type":"upstream_error"}}

这个错误体**没有任何字段提示**，看上去就像「号坏了」或「体积超限」，
所以以前一直被当成可换号的池故障（`kind=upstream`）重试，换遍所有号还是 400。

## 2026-12-14 现场

Codex 把统一执行工具从 `custom` 的 `exec` 换成了 `function` 的
`exec_command`，但**同一个 thread 的历史里还留着 21 条 `custom_tool_call`
name="exec"**。于是：

* 这个 thread 在 `gpt-6.3-astra` 上**永久 400**（换号无效）；
* 新开的 thread 正常；
* 手动给 `tools` 补一条 `{"type":"custom","name":"exec"}` 立刻 200（实测）。

字段级二分（拿线上 dump 的 body 直打上游，流式）：

| 变体 | 结果 |
|---|---|
| 原样 | 400 |
| 去掉 `tools` | 200 |
| 去掉 `custom_tool_call` / `custom_tool_call_output` | 200 |
| 补 `{"type":"custom","name":"exec"}` 声明 | 200 |
| 把 `custom_tool_*` 降级成普通消息 | 200 |

## 为什么不「补声明」

补声明会让模型以为 `exec` 还能用，但 Codex 侧已经删掉了这个工具，
真调出来客户端不认。降级成文本既能过校验，也不改变模型对「可用工具」的认知。

## 覆盖范围

* `custom_tool_call` → 找 `type="custom"` 的同名声明；
* `function_call` → 找 `type="function"` 的同名声明，或 `namespace` 里嵌套的
  同名函数（Codex 的 `js` / `followup_task` / `spawn_agent` 都是这种形态）；
* 对应的 `*_output` 按 `call_id` 跟随降级；找不到配对的孤儿 output 也降级；
* 没有任何变更时**原样返回同一个对象**（幂等，重复调用零成本）。
"""
from __future__ import annotations

import json
import logging

logger = logging.getLogger("admin.platform.xingchi.services.tool_align")

#: `{type: (声明集合名)}` —— 历史项类型 → 该去哪个声明集合里找。
_CALL_TYPES = {"custom_tool_call": "custom", "function_call": "function"}
_OUTPUT_TYPES = {"custom_tool_call_output", "function_tool_call_output",
                 "function_call_output"}

#: 降级成文本时单条内容的上限（字符）。命令输出动辄几十 KB，
#: 全塞进去会把 body 撑大；截断不影响模型理解上下文。
_MAX_TEXT = 6000


def _declared(tools) -> tuple[set[str], set[str]]:
    """返回 (function 名集合, custom 名集合)。namespace 里的嵌套函数也算声明。"""
    funcs: set[str] = set()
    customs: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        kind = str(tool.get("type") or "")
        name = str(tool.get("name") or "")
        if kind == "function" and name:
            funcs.add(name)
        elif kind == "custom" and name:
            customs.add(name)
        elif kind == "namespace" and name:
            for inner in tool.get("tools") or []:
                if not isinstance(inner, dict):
                    continue
                inner_name = str(inner.get("name") or "")
                if not inner_name:
                    continue
                funcs.add(inner_name)
                funcs.add("%s.%s" % (name, inner_name))
    return funcs, customs


def _clip(text: str) -> str:
    text = str(text or "")
    if len(text) <= _MAX_TEXT:
        return text
    return text[:_MAX_TEXT] + "\n…（已截断 %d 字符）" % (len(text) - _MAX_TEXT)


def _call_as_message(item: dict, kind: str) -> dict:
    """把一条调用项变成 assistant 文本消息（保留名字与入参）。"""
    name = str(item.get("name") or "?")
    if kind == "custom_tool_call":
        payload = _clip(item.get("input") or "")
        text = "[历史工具调用 %s]\n%s" % (name, payload)
    else:
        args = item.get("arguments")
        if isinstance(args, (dict, list)):
            try:
                args = json.dumps(args, ensure_ascii=False)
            except (TypeError, ValueError):
                args = str(args)
        text = "[历史工具调用 %s] %s" % (name, _clip(args or ""))
    return {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}


def _output_as_message(item: dict) -> dict:
    """把一条工具结果变成 user（工具）文本消息。"""
    output = item.get("output")
    if isinstance(output, (dict, list)):
        try:
            output = json.dumps(output, ensure_ascii=False)
        except (TypeError, ValueError):
            output = str(output)
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text",
                         "text": "[历史工具输出]\n%s" % _clip(output or "")}]}


def align(body: dict) -> tuple[dict, list[str]]:
    """把未声明的历史工具调用降级成文本。

    返回 `(body, names)`：`names` 非空表示改过（供调用方打日志）。
    没有改动时返回**原对象**，调用方可以安全地重复调用。
    """
    if not isinstance(body, dict):
        return body, []
    items = body.get("input")
    if not isinstance(items, list) or not items:
        return body, []
    funcs, customs = _declared(body.get("tools"))

    # 第一遍：判定每条调用「留还是降」，并记下各自的 call_id。
    plan: list[str] = []        # keep / degrade / plain
    degraded_ids: set[str] = set()
    kept_ids: set[str] = set()
    names: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            plan.append("plain")
            continue
        item_type = str(item.get("type") or "")
        bucket = _CALL_TYPES.get(item_type)
        if bucket is None:
            plan.append("plain")
            continue
        name = str(item.get("name") or "")
        declared = customs if bucket == "custom" else funcs
        call_id = str(item.get("call_id") or item.get("id") or "")
        if name and name in declared:
            plan.append("keep")
            if call_id:
                kept_ids.add(call_id)
            continue
        plan.append("degrade")
        if call_id:
            degraded_ids.add(call_id)
        if len(names) < 5:
            names.append(name or "?")

    changed = plan.count("degrade")
    if changed == 0:
        # 仍需看有没有孤儿 output（调用的声明还在，但项本身被别处删了）
        for item in items:
            if isinstance(item, dict) and str(item.get("type") or "") in _OUTPUT_TYPES:
                call_id = str(item.get("call_id") or "")
                if call_id and call_id not in kept_ids:
                    changed += 1
                    break
        if changed == 0:
            return body, []

    # 第二遍：输出降级。
    out: list = []
    degraded_outputs = 0
    for item, state in zip(items, plan):
        if state == "keep":
            out.append(item)
            continue
        if state == "degrade":
            kind = _CALL_TYPES.get(str(item.get("type") or ""), "function")
            out.append(_call_as_message(item, kind))
            continue
        if (isinstance(item, dict)
                and str(item.get("type") or "") in _OUTPUT_TYPES):
            call_id = str(item.get("call_id") or "")
            if call_id and call_id not in kept_ids:
                out.append(_output_as_message(item))
                degraded_outputs += 1
                continue
        out.append(item)

    new_body = dict(body)
    new_body["input"] = out
    logger.warning(
        "XingChi 历史工具调用未声明，已降级为文本 | 调用=%d 输出=%d | 名称=%s "
        "| 声明数: function=%d custom=%d",
        changed, degraded_outputs, ",".join(names) or "-", len(funcs), len(customs))
    return new_body, names
