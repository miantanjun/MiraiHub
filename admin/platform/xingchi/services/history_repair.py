"""修 Codex 写坏的 `encrypted_content`：把**纯文本**还原成可读的 `input_text`。

## 故障形态（2026-12-09）

Codex 客户端会把个别子代理（sub-agent）的**纯文本**消息塞进 `encrypted_content`
字段。星驰上游拿到这个字段一律当 Fernet 密文解，解不开就整条请求失败：

    {"error": {"code": "invalid_encrypted_content", ...}}

网关此前只做「原样转发」，于是**一条坏消息毁掉整个请求**——用户看到的是
「请求失败」，但历史里根本没有肉眼可见的错误。

## 实测的四条路（都在真上游验证过）

| 方案 | 上游接受 | 模型能读到正文 |
|---|---|---|
| 只把键名改成 `text`/`plaintext`/`content`（保留 `type=encrypted_content`） | 是 | **否** |
| content part 的 `type` 改 `input_text`，保留原 `agent_message` | 是 | **是** |
| 整个 item 改成普通 `message` | 是 | **是** |
| 直接删掉坏项 | 是 | 否 |

所以这里按第 2/3 条做：**只改坏的那一块，正文一个字不动**。删项会让模型凭空
丢掉一段对话，改键名会让它「以为读到了其实没读」——两种都是坏结果。

## 只修真坏的，真密文原样保留

Fernet token 的版本字节是 0x80，base64 后固定以 `gAAAAA` 开头。所以判据很硬：

  * 以 `gAAAAA` 开头且能 base64 解出 0x80 → **真密文**，原样发给上游（它能解）；
  * 其余 → 当纯文本处理，改结构不改内容。

这样不会把合法的加密推理链（`reasoning.encrypted_content`）误伤成文本。

## 开关

    XINGCHI_REPAIR_ENCRYPTED=0    关闭修理（回到「一条坏消息毁整条请求」）
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os

logger = logging.getLogger("admin.platform.xingchi.history_repair")

ENV = "XINGCHI_REPAIR_ENCRYPTED"

#: Fernet 的版本字节；base64(urlsafe) 解出来后第一个字节固定是它。
_FERNET_VERSION = 0x80
#: Fernet token 的下限长度（版本 1 + 时间戳 8 + IV 16 + 密文 + HMAC 32 = 至少 73）。
_FERNET_MIN_CHARS = 60

#: 可能承载密文/正文的字段名（按优先级）
_PAYLOAD_KEYS = ("encrypted_content", "text", "content", "plaintext")

#: 这些 item 类型本身就是「一条消息」，修完保持类型不变
_MESSAGE_TYPES = frozenset({"agent_message", "message", "assistant"})

#: 修复后的默认角色（item 没写 role 时）
_DEFAULT_ROLE = "assistant"


def enabled() -> bool:
    return (os.environ.get(ENV) or "1").strip().lower() not in (
        "0", "false", "off", "no")


def looks_like_fernet(value: str) -> bool:
    """是不是真的 Fernet 密文（能交给上游去解）。

    判据只有两条，都很硬：长度够（Fernet 最短 73 字节 → base64 后 100 字符左右）
    且 base64 解出来的第一个字节是版本号 0x80。纯文本几乎不可能同时满足。
    """
    text = (value or "").strip()
    if len(text) < _FERNET_MIN_CHARS or len(text) % 4:
        return False
    try:
        raw = base64.urlsafe_b64decode(text.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return False
    return bool(raw) and raw[0] == _FERNET_VERSION


def _payload_of(mapping: dict) -> tuple[str, str]:
    """取出 (字段名, 正文)。只认字符串；结构化内容不碰。"""
    for key in _PAYLOAD_KEYS:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return key, value
    return "", ""


def _repair_part(part):
    """content 里的一个 part：type=encrypted_content 且是纯文本 → input_text。"""
    if not isinstance(part, dict):
        return part, False
    if str(part.get("type") or "") != "encrypted_content":
        return part, False
    key, payload = _payload_of(part)
    if not key or looks_like_fernet(payload):
        return part, False
    return {"type": "input_text", "text": payload}, True


def _repair_item(item):
    """一个 input item。返回 (新 item, 是否改过, 说明)。"""
    if not isinstance(item, dict):
        return item, False, ""
    typ = str(item.get("type") or "")

    # 形态 A：整个 item 就是 encrypted_content（Codex 子代理消息的另一种写法）
    if typ == "encrypted_content":
        key, payload = _payload_of(item)
        if not key or looks_like_fernet(payload):
            return item, False, ""
        role = str(item.get("role") or _DEFAULT_ROLE)
        if role not in {"user", "assistant", "developer", "system"}:
            role = _DEFAULT_ROLE
        return {"type": "message", "role": role,
                "content": [{"type": "input_text", "text": payload}]}, True, "item"

    # 形态 B：agent_message / message 里有一个 encrypted_content part
    content = item.get("content")
    if isinstance(content, list):
        repaired = []
        changed = 0
        for part in content:
            new_part, hit = _repair_part(part)
            repaired.append(new_part)
            changed += 1 if hit else 0
        if changed:
            out = dict(item)
            out["content"] = repaired
            if typ and typ not in _MESSAGE_TYPES and typ != "message":
                # 未知类型但 content 被修了：退化成普通 message 更安全
                out["type"] = "message"
                out.setdefault("role", _DEFAULT_ROLE)
            return out, True, "part"
    return item, False, ""


def repair(body: dict) -> tuple[dict, dict]:
    """扫描 `input`，把纯文本的 `encrypted_content` 还原成可读文本。

    返回 (新 body, 统计)。**幂等**：对已修好的 body 再跑一次不会变。
    """
    stats = {"items": 0, "parts": 0, "dropped": 0, "disabled": False}
    if not enabled():
        stats["disabled"] = True
        return body, stats
    items = body.get("input")
    if not isinstance(items, list) or not items:
        return body, stats

    out_items = []
    touched = False
    for item in items:
        new_item, changed, kind = _repair_item(item)
        if changed:
            touched = True
            stats["items" if kind == "item" else "parts"] += 1
        out_items.append(new_item)
    if not touched:
        return body, stats
    new_body = dict(body)
    new_body["input"] = out_items
    logger.warning("星驰历史修复：%d 个 encrypted_content item、%d 个 part 还原为文本",
                   stats["items"], stats["parts"])
    return new_body, stats


def describe(stats: dict) -> str:
    return ("修复 %d 条 item + %d 条 part（encrypted_content → input_text）"
            % (stats.get("items", 0), stats.get("parts", 0)))


def dumps_safe(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)[:200]
    except (TypeError, ValueError):
        return str(value)[:200]
