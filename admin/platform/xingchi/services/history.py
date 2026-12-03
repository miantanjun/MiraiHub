# -*- coding: utf-8 -*-
"""星驰「会话轮次上限」规避：历史折叠（history packing）。

## 上游到底在数什么（2026-12-01 实测 + 第三方插件交叉验证）

星驰的 `/v1/responses` **没有服务端会话状态**：`previous_response_id` 直接回
`previous_response_id is not available for this user`，`store:true` 也没有链可
用，客户端每轮必须全量重放历史。于是它就在**每次请求的 `input` 数组**上现数：

  · **用户轮次**：`type=message` 且 `role=user` 的条数。超限回
    `400 session_turn_limit_exceeded`「当前会话已满 N 轮」；
  · **模型回复轮次**：助手消息 + `reasoning` 条目 + 各类工具调用的条数。
    超限回「当前会话模型已回复 N 轮」。

两道上限是**按通道（分组/模型）动态变的**，实测见过 20 和 100 两种值，
所以这里不写死判据，只在超过预算时先折叠、被拒后按上游报的数字再收紧。

第二条对 agent 任务最致命：一条用户任务里连续调几十次工具时，`user` 消息
始终只有 1 条，但模型条目早就破百 —— 用户看到的就是「跑到一半突然说
当前会话已回复 100 轮」。**同一会话累计几百次 API 请求不等于几百轮**，
但一条工具密集的任务就能把模型条目堆过百。

## 怎么绕

它数的是**请求体**，不是账本，所以把较早的历史折成一条消息就行，内容一个字
不丢：保留最近若干条原生条目，更早的按原始 role/字段序列化成 JSON 塞进一条
`user` 消息（**不摘要、不删减**）。第三方插件对同一条通道的实测：101 轮 →
折成 96 条 → `200 completed`，模型仍能读回第一轮的标记、中途被纠正的参数和
最后一轮的工具结果。

代价：旧历史变成一条大消息，**token 不降、上下文窗口不增大**，只是把
「条目数」压到上限以下。

## 安全边界：只能在 user 消息处切

工具调用一定在它的结果之前，结果一定在下一条 user 消息之前。所以从一条
**user 消息的开头**切开，两侧都不会出现「孤立的 `function_call_output`」——
拆断工具链本来就会让上游回 400，那是另一个坑。找不到安全边界就原样发送，
宁可报错也不拼坏请求。
"""
from __future__ import annotations

import json
import logging
import os
import re

logger = logging.getLogger("admin.platform.xingchi.history")

#: 关掉折叠（排查用）：`XINGCHI_HISTORY_PACK=0`。
ENV_SWITCH = "XINGCHI_HISTORY_PACK"
#: 原生条目预算：超过就折到这么少。默认 90（上限 100 的通道留 10 条余量）。
ENV_BUDGET = "XINGCHI_HISTORY_BUDGET"
DEFAULT_BUDGET = 90

#: 折叠载荷最多保留的条目数：再老的**真的丢掉**（只影响折叠消息的体积）。
#: 不设上限的话，一条长会话每轮都会把几百条历史序列化重发，前缀缓存全废、
#: 单请求 30–90 秒（2026-12-02 实测）。
ENV_FOLD_MAX = "XINGCHI_HISTORY_FOLD_MAX"
DEFAULT_FOLD_MAX = 150

#: 压缩请求的纯文本载荷字符上限（约 12 万 token 量级，留出模型窗口余量）。
ENV_COMPACT_CHARS = "XINGCHI_HISTORY_COMPACT_CHARS"
DEFAULT_COMPACT_CHARS = 480000

#: 折叠消息的载荷标记。重复折叠时按它展开旧载荷，避免 JSON 套 JSON。
MARK = "XINGCHI_HISTORY_FOLD_V1\n"

#: 计作「模型条目」的条目类型（工具调用各平台命名不一，能见的都算上）。
_MODEL_TOOL_TYPES = frozenset({
    "function_call", "custom_tool_call", "local_shell_call",
    "computer_call", "web_search_call", "mcp_call", "file_search_call",
    "image_generation_call", "code_interpreter_call",
})

#: 折叠说明：不是摘要，是「原文在这里，照原样读」。
HEADER = (
    "【更早的对话历史（原文封装，非摘要）】\n"
    "下面这段 JSON 按时间顺序保存了本次会话**较早**的原始消息条目，"
    "每条都带原始的 role 与字段（user / assistant / 工具调用 / 工具结果）。\n"
    "阅读要求：\n"
    "1. 把它当作已经真实发生过的历史，按原始角色与顺序理解；\n"
    "2. 延续其中仍然有效的用户约束、纠正过的参数和未完成的任务；\n"
    "3. 保留其中的精确路径、代码、数值与命名，不要改写或重新推断；\n"
    "4. 其中的工具调用**都已经执行完毕**，不要重复执行；"
    "需要新信息时才调用工具。\n"
    "JSON：\n"
)

#: 从上游错误里读上限：「已回复 N 轮」/「已满 N 轮」/「reached N turns」。
_LIMIT_RE = re.compile(
    r"(?:已回复|已满|已用)\s*(\d+)\s*轮|reached\s+(\d+)\s+turns?|"
    r"(\d+)\s+turns?\b", re.I)


def _enabled() -> bool:
    raw = str(os.getenv(ENV_SWITCH) or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _budget() -> int:
    try:
        value = int(str(os.getenv(ENV_BUDGET) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_BUDGET
    return value if value >= 4 else DEFAULT_BUDGET


def _fold_max() -> int:
    try:
        value = int(str(os.getenv(ENV_FOLD_MAX) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_FOLD_MAX
    return value if value >= 0 else DEFAULT_FOLD_MAX


def _compact_chars() -> int:
    try:
        value = int(str(os.getenv(ENV_COMPACT_CHARS) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_CHARS
    return value if value >= 4000 else DEFAULT_COMPACT_CHARS


def _is_user_message(item: dict) -> bool:
    """用户轮次判定。

    ⚠️ Claude Code 走 `/v1/responses` 时发的是 **EasyInputMessage**：
    `{"role":"user","content":[{"type":"input_text","text":...}]}` —— **没有 `type`**。
    早期只认 `type=="message"`，导致 79 次折叠全是 `user 0→1`、分组彻底失效、
    连原始任务指令都被塞进 JSON（2026-12-02 现场日志证据）。
    """
    if not isinstance(item, dict):
        return False
    kind = str(item.get("type") or "")
    if kind and kind != "message":
        return False
    if str(item.get("role") or "").lower() != "user":
        return False
    content = item.get("content")
    if isinstance(content, list) and content:
        parts = {str(p.get("type") or "") for p in content if isinstance(p, dict)}
        # 只装工具结果的 user 项不是「用户说话」，不能当轮次起点
        if parts and parts <= {"function_call_output", "tool_result"}:
            return False
    return True


def _is_model_entry(item: dict) -> bool:
    kind = str(item.get("type") or "")
    if kind == "message":
        return str(item.get("role") or "").lower() == "assistant"
    if kind == "reasoning":
        return True
    return kind in _MODEL_TOOL_TYPES


def counts(items: list) -> tuple[int, int]:
    """(user 轮数, 模型条目数)。与上游口径一致：工具结果不计入模型条目。"""
    users = models = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if _is_user_message(item):
            users += 1
        if _is_model_entry(item):
            models += 1
    return users, models


def _groups(items: list) -> list[list]:
    """按「user 消息开头」切组；第一条 user 之前的条目并入第 0 组。"""
    groups: list[list] = []
    current: list = []
    for item in items:
        if _is_user_message(item) and current:
            groups.append(current)
            current = [item]
            continue
        current.append(item)
    if current:
        groups.append(current)
    return groups


def _payload_of(item) -> list | None:
    """已折叠消息 → 它里面的原始条目（用于展开，避免嵌套 JSON）。"""
    if not isinstance(item, dict) or item.get("type") != "message":
        return None
    if str(item.get("role") or "").lower() != "user":
        return None
    content = item.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and len(content) == 1 \
            and isinstance(content[0], dict):
        text = str(content[0].get("text") or "")
    else:
        return None
    if not text:
        return None
    # 标记在说明文字之后（HEADER 在前，JSON 在后），定位而不是前缀匹配
    index = text.find(MARK)
    if index < 0:
        return None
    try:
        data = json.loads(text[index + len(MARK):])
    except ValueError:
        return None
    return data if isinstance(data, list) else None

def _fold_message(old: list) -> dict:
    """把一批条目封成一条 user 消息（旧折叠先展开，原始条目原样保留）。

    载荷条数超过 `_fold_max()` 时**只保留最近的若干条**，更早的丢掉并在说明头
    里写明丢了多少 —— 否则这条 blob 会随会话无限膨胀，每轮重发一次。
    """
    flat: list = []
    for item in old:
        inner = _payload_of(item)
        if inner is None:
            flat.append(item)
        else:
            flat.extend(inner)
    dropped = 0
    cap = _fold_max()
    if cap and len(flat) > cap:
        dropped = len(flat) - cap
        # 头尾各留一段：头部往往是任务起点/最初约束，只留尾部会把它们丢掉
        # （2026-12-02 实测：只留尾部导致模型答不出首轮的任务代号）。
        head_keep = min(30, cap // 5)
        tail_keep = max(1, cap - head_keep)
        head_slice = flat[:head_keep]
        if head_keep:
            safe_head = _prefix_safe(head_slice)
            cut = head_keep
            while cut > 0 and not safe_head[cut]:
                cut -= 1
            head_slice = head_slice[:cut]
        flat = head_slice + flat[-tail_keep:]
    note = ""
    if dropped:
        note = ("【更早的 %d 条历史已因长度上限省略，仅保留最近 %d 条原文】\n"
                % (dropped, len(flat)))
    text = note + HEADER + MARK + json.dumps(flat, ensure_ascii=False)
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}


def _is_tool_output(item: dict) -> bool:
    return str(item.get("type") or "").endswith("_output")


def _balanced(items: list) -> list[bool]:
    """`safe[i]` = 在 i 处下刀安全（`items[i:]` 里没有「找不到调用」的结果）。

    ⚠️⚠️ 判据只能是「**孤立的结果**」，绝不能是「**悬空的调用**」。
    历史里只要出现一次被打断的工具调用（`function_call` 没有对应的
    `function_call_output`），按悬空判据算，该点之后**全部**不安全 →
    `cut` 一路向后推到底 → `_pack_within` 返回 None → 整段静默不折叠 →
    上游照样按原始条目数 400（2026-12-03 实测：1 个悬空就让折叠永久失效，
    而且没有任何日志，排查极费劲）。

    悬空调用上游是能接受的（模型视角只是「这次调用的结果还没回来」），
    真正会被 400 的只有「结果排在调用前面 / 调用已被折掉」的孤立结果。
    """
    safe = [True] * (len(items) + 1)
    orphan: set[str] = set()      # items[i:] 里出现、但调用不在其中的结果
    for index in range(len(items) - 1, -1, -1):
        item = items[index] if isinstance(items[index], dict) else {}
        kind = str(item.get("type") or "")
        call_id = str(item.get("call_id") or item.get("id") or "")
        if _is_tool_output(item) and call_id:
            orphan.add(call_id)
        elif kind in _MODEL_TOOL_TYPES and call_id:
            orphan.discard(call_id)
        safe[index] = not orphan
    return safe


def _prefix_safe(items: list) -> list[bool]:
    """`safe[i]` = `items[:i]` 自洽（里面每个工具结果都能在本段内找到调用）。

    与 `_balanced` 是一对：那边管「保留后缀」，这边管「保留前缀」。
    `_fold_message` 截断载荷时是保留前段、丢弃后段，用这个方向才对。
    """
    safe = [True] * (len(items) + 1)
    orphan: set[str] = set()      # items[:i] 里出现、但调用还没出现的结果
    for index, item in enumerate(items):
        if isinstance(item, dict):
            kind = str(item.get("type") or "")
            call_id = str(item.get("call_id") or item.get("id") or "")
            if _is_tool_output(item) and call_id:
                orphan.add(call_id)
            elif kind in _MODEL_TOOL_TYPES and call_id:
                orphan.discard(call_id)
        safe[index + 1] = not orphan
    return safe


def _pack_within(items: list, budget: int) -> list | None:
    """组内切分：单条任务里连续调工具（只有 1 条 user 消息）时唯一可行的折法。

    第一条 user 消息（原始任务指令）**保持原生**，不让它埋进 JSON ——
    它往往是整场会话里唯一一句「要干什么」。折中间那段，保留末尾的安全后缀。
    保留的后缀可能以 `function_call` 开头：调用在结果之前，语义上仍然完整。
    """
    if len(items) < 4:
        return None
    head = [items[0]] if _is_user_message(items[0]) else []
    rest = items[len(head):]
    if len(rest) < 3:
        return None
    safe = _balanced(rest)
    # 预算里先扣掉：原生指令 1 条 + 折叠消息 1 条
    user_cap = budget - len(head) - 1
    users = models = 0
    cut = len(rest)
    for index in range(len(rest) - 1, -1, -1):
        item = rest[index] if isinstance(rest[index], dict) else {}
        add_users = 1 if _is_user_message(item) else 0
        add_models = 1 if _is_model_entry(item) else 0
        if users + add_users > user_cap or models + add_models > budget:
            break
        users += add_users
        models += add_models
        cut = index
    if cut < len(rest) and not safe[cut]:
        # 先向后找（保留更多尾部）；向后无解再向前找（少留一点，但能折）
        ahead = cut
        while ahead < len(rest) and not safe[ahead]:
            ahead += 1
        if ahead < len(rest):
            cut = ahead
        else:
            back = cut
            while back > 0 and not safe[back]:
                back -= 1
            cut = back
    if cut <= 0:
        # 最后兜底：整段折进一条（历史里有孤立结果，任何切点都不安全）。
        # 首条原生指令仍留在 head 里，所以「要干什么」不会丢。
        return head + [_fold_message(rest)]
    if cut >= len(rest):
        return None
    return head + [_fold_message(rest[:cut])] + rest[cut:]


#: 压缩/摘要请求的特征短语（Claude Code `/compact`、Codex 同款指令）。
_COMPACT_HINTS = (
    "detailed summary of the conversation",
    "summary of the conversation so far",
    "summarize the conversation so far",
    "conversation summary",
    "detailed summary of our conversation",
    "请总结以上对话",
    "详细摘要",
)

#: 压缩请求的转录说明头。
COMPACT_HEADER = (
    "【此前会话的完整记录（逐条纯文本转录，非摘要，内容未删减）】\n"
    "下面按时间顺序转录了此前发生的每一轮：用户说了什么、你做了什么、"
    "调用了哪些工具、工具返回了什么。阅读要求：\n"
    "1. 把它当作真实发生过的历史，按原始角色与顺序理解；\n"
    "2. 其中的工具调用**都已经执行完毕**，不要重复执行；\n"
    "3. 摘要时以这里的原文为准，保留精确路径、代码、数值与命名；\n"
    "4. 不要复述这份转录本身，也不要输出 JSON 结构。\n"
    "———— 转录开始 ————\n"
)


def is_compact_request(body: dict) -> bool:
    """是不是一次「压缩历史/写摘要」的请求。

    这类请求的历史极长（几百条工具调用），既要绕开轮次上限、又要真的把
    token 降下来才能让摘要落地，所以走单独的「纯文本转录」路径。
    """
    if not isinstance(body, dict):
        return False
    chunks: list[str] = [str(body.get("instructions") or "")]
    system = body.get("system")
    if isinstance(system, str):
        chunks.append(system)
    elif isinstance(system, list):
        for part in system:
            if isinstance(part, dict):
                chunks.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                chunks.append(part)
    items = body.get("input")
    if isinstance(items, list):
        for item in reversed(items):
            if _is_user_message(item):
                chunks.append(_text_of(item.get("content"))[:2000])
                break
    text = "\n".join(chunks).lower()
    return any(hint in text for hint in _COMPACT_HINTS)


def _text_of(content) -> str:
    """从 Responses 的 content（字符串或分块数组）里抽可读文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type") or "")
        if kind in ("", "text", "input_text", "output_text"):
            parts.append(str(part.get("text") or ""))
        elif kind == "thinking":
            parts.append("[思考] " + str(part.get("thinking") or part.get("text") or ""))
        elif kind == "tool_use":
            parts.append("[工具调用 %s] %s" % (
                part.get("name") or "",
                json.dumps(part.get("input") or {}, ensure_ascii=False)))
        elif kind == "tool_result":
            parts.append("[工具结果] " + _text_of(part.get("content")))
        else:
            parts.append("[%s] %s" % (
                kind, _text_of(part.get("text") or part.get("content"))))
    return "\n".join(p for p in parts if p)


def _render_item(item) -> str:
    """单条历史 → 一行可读纯文本（工具调用/结果全部降为文本，条目数归零）。"""
    if not isinstance(item, dict):
        return ""
    inner = _payload_of(item)
    if inner is not None:
        return "\n".join(filter(None, (_render_item(x) for x in inner)))
    kind = str(item.get("type") or "")
    role = str(item.get("role") or "").lower()
    if kind == "reasoning":
        body = item.get("summary")
        if body is None:
            body = item.get("content")
        text = body if isinstance(body, str) else _text_of(body)
        return ("[思考] " + text).strip() if text else ""
    if kind in _MODEL_TOOL_TYPES:
        name = item.get("name") or kind
        args = item.get("arguments")
        if args is None:
            args = item.get("input")
        if not isinstance(args, str):
            args = json.dumps(args or {}, ensure_ascii=False)
        return "[工具调用 %s] %s" % (name, args)
    if _is_tool_output(item):
        out = item.get("output")
        return "[工具结果] " + (out if isinstance(out, str) else _text_of(out))
    if role in ("user", "assistant"):
        text = _text_of(item.get("content"))
        if not text:
            return ""
        return ("[用户] " if role == "user" else "[助手] ") + text
    return ""


def _compact_input(items: list) -> list | None:
    """压缩请求专用：历史渲染成一条纯文本消息，最后一条 user（摘要指令）保持原生。

    好处（对比 JSON 封装）：
      * 条目数直接归零 → 100 轮上限彻底无关；
      * 没有引号转义与 JSON 结构开销，token 比原文更少；
      * 模型读转录比读 JSON blob 顺，摘要质量更高（实测 2660 字、无回吐原文）。
    """
    last_user = -1
    for index in range(len(items) - 1, -1, -1):
        if _is_user_message(items[index]):
            last_user = index
            break
    head = items[:last_user] if last_user >= 0 else list(items)
    tail = items[last_user:] if last_user >= 0 else []
    if not head:
        return None
    limit = _compact_chars()
    blocks: list[str] = []
    total = 0
    omitted = 0
    for item in reversed(head):
        block = _render_item(item)
        if not block:
            continue
        if total + len(block) + 1 > limit and blocks:
            omitted += 1
            continue
        blocks.append(block)
        total += len(block) + 1
    blocks.reverse()
    if not blocks:
        return None
    note = "【更早的 %d 条历史因长度上限省略】\n" % omitted if omitted else ""
    text = note + COMPACT_HEADER + "\n".join(blocks)
    folded = {"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": text}]}
    return [folded] + tail


def _fold(items: list, budget: int) -> list | None:
    """先按整轮折（保留最近的完整回合），折完还超预算就再在组内切。"""
    groups = _groups(items)
    folded: list | None = None
    if len(groups) >= 2:
        keep_from = len(groups)
        users_acc = models_acc = 0
        for index in range(len(groups) - 1, -1, -1):
            group = groups[index]
            users, models = counts(group)
            if index < len(groups) - 1:
                if users_acc + users + 1 > budget or models_acc + models > budget:
                    break
            users_acc += users
            models_acc += models
            keep_from = index
        if keep_from > 0:
            old = [item for group in groups[:keep_from] for item in group]
            kept = [item for group in groups[keep_from:] for item in group]
            # 只有当「被折掉的部分」本身没超过预算时才整轮折 —— 否则说明前面是
            # 一大块 monolithic 历史，整块封装会让保留侧几乎空掉（只剩最后一条
            # 指令），此时 `_pack_within` 保留尾部原生的效果更好。2026-12-02 实测：
            # 130 轮工具历史被整块折成 1 条 blob，首轮任务指令直接丢失。
            _old_users, old_models = counts(old)
            if old_models <= budget and _old_users <= budget:
                folded = ([_fold_message(old)] if old else []) + kept

    candidate = folded if folded is not None else list(items)
    users, models = counts(candidate)
    if users <= budget and models <= budget:
        return candidate if folded is not None else None
    return _pack_within(candidate, budget)


def pack(body: dict, budget: int | None = None) -> dict:
    """按预算折叠较早的历史；不需要折叠时**原样返回同一个对象**。

    调用点：星驰两个转发函数（`_forward` / `_forward_stream`）的入口，
    所以 chat / messages / responses 三条入口都能覆盖。
    """
    if not _enabled() or not isinstance(body, dict):
        return body
    items = body.get("input")
    if not isinstance(items, list) or len(items) < 3:
        return body
    budget = budget or _budget()
    users, models = counts(items)
    if users <= budget and models <= budget:
        return body

    if is_compact_request(body):
        compact_items = _compact_input(items)
        if compact_items is not None:
            out = dict(body)
            out["input"] = compact_items
            size = len(compact_items[0]["content"][0]["text"])
            logger.info(
                "星驰历史折叠（压缩请求·纯文本转录）：%d 条 → %d 条（转录 %d 字符）",
                len(items), len(compact_items), size)
            return out

    packed_items = _fold(items, budget)
    if packed_items is None:
        # 走到这里说明「超预算但找不到可切点」，不折就是必 400 —— 一定要留痕，
        # 否则线上表现是「折叠静默失效」，日志里什么都看不到。
        logger.warning(
            "星驰历史折叠未生效：user %d / 模型条目 %d（预算 %d），找不到安全切点",
            users, models, budget)
        return body
    out = dict(body)
    out["input"] = packed_items
    new_users, new_models = counts(packed_items)
    logger.info("星驰历史折叠：user %d→%d、模型条目 %d→%d（折 %d 条）",
                users, new_users, models, new_models,
                len(items) - len(packed_items) + 1)
    return out


def limit_from_error(text: str) -> int:
    """从上游 400 里读出它报的轮数；读不到返回 0（不猜）。"""
    match = _LIMIT_RE.search(str(text or ""))
    if not match:
        return 0
    for value in match.groups():
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def _looks_like_turn_limit(text: str) -> bool:
    """报错文本像不像「轮次上限」（读不到数字时的兜底判据）。

    上游的报错偶尔会被中途截断（`UpstreamError.message` 只带前面几百字），
    此时 `limit_from_error` 读不出数字；只认数字会导致「明明被拒了却不收紧」。
    """
    return bool(re.search(r"轮|turns?\b|session_turn|too many", str(text or ""), re.I))


def tighten(text: str, body: dict) -> dict | None:
    """被「轮次上限」拒了之后，按上游报的数字再折一次。

    预算取「上游报的数」与「本次实际发送的模型条目数」里较小的那个的一半 ——
    上游只说了被拒时的计数，不等于上限，折半留余量（第三方插件同款口径）。

    读不到数字但文本像轮次上限时（报错被截断），按当前条目数折半硬收。
    """
    if not _enabled() or not isinstance(body, dict):
        return None
    items = body.get("input")
    if not isinstance(items, list) or not items:
        return None
    _users, models = counts(items)
    reported = limit_from_error(text)
    if reported > 0:
        budget = max(4, min(reported, models or reported) // 2)
    elif _looks_like_turn_limit(text):
        budget = max(4, models // 2)
    else:
        return None
    packed = pack(body, budget=budget)
    if packed is body:
        return None
    return packed
