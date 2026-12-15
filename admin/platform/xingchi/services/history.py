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

import hashlib
import json
import logging
import os
import re
import time

logger = logging.getLogger("admin.platform.xingchi.history")

#: 关掉折叠（排查用）：`XINGCHI_HISTORY_PACK=0`。
ENV_SWITCH = "XINGCHI_HISTORY_PACK"
#: 原生条目预算：超过就折到这么少。默认 90（上限 100 的通道留 10 条余量）。
ENV_BUDGET = "XINGCHI_HISTORY_BUDGET"
DEFAULT_BUDGET = 90

#: 上游**硬**上限：星驰按请求体数「模型已回复轮次」，超过就直接 400
#: `session_turn_limit_exceeded`（文案恒为 105）。这是**红线**，不是预算：
#: `pack()` 返回前必须保证模型条目 ≤ 它，无论折叠过程出了什么问题。
#: 上界口径见 2026-12-14 真实报错；调大只会把 400 提前。
ENV_TURN_LIMIT = "XINGCHI_HISTORY_TURN_LIMIT"
DEFAULT_TURN_LIMIT = 105

#: 折叠载荷最多保留的条目数：再老的**真的丢掉**（只影响折叠消息的体积）。
#: 不设上限的话，一条长会话每轮都会把几百条历史序列化重发，前缀缓存全废、
#: 单请求 30–90 秒（2026-12-02 实测）。
ENV_FOLD_MAX = "XINGCHI_HISTORY_FOLD_MAX"
DEFAULT_FOLD_MAX = 150

#: 折叠载荷的**体积**上限（字符）。条数上限管不住体积：一次读大文件的工具
#: 输出就可能几十万字符，150 条这样的条目折完，prompt 仍是 38–39 万 token，
#: 上游单次 30–70 秒，白天一拥堵就撞穿 90 秒读超时，全变成 502（2026-12-03 实测）。
ENV_FOLD_CHARS = "XINGCHI_HISTORY_FOLD_CHARS"
DEFAULT_FOLD_CHARS = 200000

#: 原生保留段（最近若干轮，不折进 JSON）的**体积**上限（字符）。
#: 只限条数时，90 个模型条目里若夹着几次大文件读取，原生段自己就 300K+ 字符，
#: 折叠压下来的体积又被它吃掉，prompt 依旧几十万 token。
ENV_PACK_CHARS = "XINGCHI_HISTORY_PACK_CHARS"
DEFAULT_PACK_CHARS = 300000

#: 压缩请求的纯文本载荷字符上限（约 12 万 token 量级，留出模型窗口余量）。
ENV_COMPACT_CHARS = "XINGCHI_HISTORY_COMPACT_CHARS"
DEFAULT_COMPACT_CHARS = 480000

#: 折叠消息的载荷标记。重复折叠时按它展开旧载荷，避免 JSON 套 JSON。
MARK = "XINGCHI_HISTORY_FOLD_V1\n"

#: V2 载荷标记：逐行 JSONL（`{"chunk":i,"items":[...]}`），配合确定性瘦身。
#:
#: 换 V2 的原因（2026-12-15 实测）：V1 把整段历史当一个 JSON 数组序列化，
#: 一旦前 64 条的 JSON 就超 `_fold_chars()`，`head_cut` 会被 `_align_from_head`
#: 一路砍到 **0**（`_align_from_head(63) == 0`，不是 64），然后走
#: `kept_index = [0]` 兜底 —— 折叠载荷只剩第 1 条，14MB 历史折成 410 字符，
#: 模型当场丢失任务目标（线上 193 次折叠里 104 次如此，54%）。
#: `_payload_of` 同时认 V1/V2，存量会话照样展开。
MARK_V2 = "XINGCHI_HISTORY_FOLD_V2\n"

#: 每次「批降级」推进的块数（1 块 = `_STABLE_BUCKET` = 64 条）。
#:
#: ⛔ 这是前缀缓存的命门，改动前必读：
#: 允许逐块降级（每轮只把 1 块从「带工具」降成「仅对话」）会把命中率打死 ——
#: 每次降级都让**该块及其后所有字节**改变，实测相邻两轮公共前缀只剩 2.5%，
#: 上游命中率门槛是 55%，低于它就暂停账号调度（429 `openai_low_cache_paused`）。
#: 一次推进 6 块（384 条）能腾出 ~100K 缓冲，随后 5–6 块严格 append-only，
#: 实测中位公共前缀 100%、只有跨 Epoch 那 1 次降到 ~5%。
_EPOCH_CHUNKS = 6

#: 单块内各类型的瘦身上限（字符）：(头部, 尾部)。
#: 工具输出 8000 字符 → 250 + 标记 + 150，约 20 倍压缩，命令/报错类型和退出码都还在。
_SLIM_OUTPUT = (250, 150)
_SLIM_ARGS = (350, 120)
_SLIM_USER = (3000, 1000)
_SLIM_ASSISTANT = (1500, 500)

#: 截断标记。**必须是常量**：写成 `...[omitted 7540 chars]...` 时数字每轮都变，
#: 同一块的字节每轮不同，前缀缓存会在那里整段断掉。
TRUNC_MARK = "\n...[truncated]...\n"

#: 折叠载荷的固定结构开销（说明头 + 标记 + JSONL 的 `{"chunk":i,"items":[]}`
#: 包装与换行）。`_pack_within` 用原始体积 + 瘦身估算判预算时要把它算进去，
#: 否则正好卡在 `char_cap` 边缘的历史会多留一条、折出来贴边超限。
_FOLD_OVERHEAD = 4096


def _slim_size_of(item) -> int:
    """`_slim_item` 之后的序列化体积（口径与 `_size_of` 一致）。

    ⚠️ 必须和 `_slim_item` 的截断规则同步；改一处就要改另一处，否则
    `_pack_within` 的预算判断会和实际折出来的体积脱钩。
    """
    slim = _slim_item(item, keep_tools=True)
    if slim is None:
        return 0
    return _size_of(slim)


def _slim_chars_estimate(items: list, budget: int | None = None) -> int:
    """一段历史「瘦身后」的 JSONL 载荷体积估算。

    给 `_pack_within` 判断「被折段瘦身之后还装得下吗」用。真实体积由
    `_render_chunk` 逐块拼出来，这里按同样的块切分（`_STABLE_BUCKET`）累加，
    再加块间的换行与 `{"chunk":i,"items":[...]}` 的结构开销。

    复杂度 O(n)，每个 item 只 `_slim_item` 一次；调用点已在外层按后缀和
    预筛，正常不会对整段反复调用。
    """
    if not items:
        return 0
    try:
        block = max(8, int(_STABLE_BUCKET))
    except (TypeError, ValueError):
        block = 64
    total = 0
    for start in range(0, len(items), block):
        chunk = items[start:start + block]
        line = _render_chunk(start // block, chunk, keep_tools=True)
        if line:
            total += len(line) + 1
    return total

#: 折叠尾部说明（**必须是常量**：里面一旦写「省略 N 条 / 保留 M 条」这种每轮都变的
#: 数字，折叠产物的字节就每轮都不同，上游按字节前缀复用的缓存会整段失效）。
#: 具体条数只写日志，不进载荷。
OMIT_NOTE = "\n【说明：以上为较早的历史原文，中间有部分条目已按长度上限省略】\n"

#: 折叠载荷里要不要再留一段「最近的历史」（旧行为，头尾各留一半）。
#:
#: ⚠️ 默认 **关**。尾部的内容每轮都在变（它是「被折段里最新的那几条」），
#: 一旦写进载荷，载荷字节就每轮不同 —— 而上游是**按字节前缀**判断缓存命中的，
#: 公共前缀会断在头部结束的位置。关掉尾部后载荷只由「会话的绝对头部」决定，
#: 第一次折叠之后字节完全固定，缓存命中率可以从 ~0.2% 提到 ~99%。
#: 旧的「尾部保留最近进展」与原生保留段高度重复（原生段本来就是最近的 90 条），
#: 丢掉它不影响连贯性；真要回退：`XINGCHI_HISTORY_FOLD_TAIL=1`。
ENV_FOLD_TAIL = "XINGCHI_HISTORY_FOLD_TAIL"

#: 切点对齐的桶大小（条）。折叠产物的切点只在「绝对位置是桶整数倍」的地方取，
#: 这样上下几轮追加几条历史时切点原地不动 —— 否则切点每轮 +1，前缀每轮都断。
#:
#: ## 为什么是 64 而不是 8（2026-12-14 深夜实测）
#:
#: 同一份真实形态历史（9 轮 user、每轮 ~135 条目），逐次请求追加历史，
#: 量相邻两次请求序列化结果的「公共前缀」（上游按字节前缀复用 KV 缓存）：
#:
#:     桶   真实增速(+3/次)   快速(+10/次)   单任务长会话
#:      8      85.3%          45.5%          70.8%
#:     16      92.5%          66.6%          85.1%
#:     32      97.0%          79.9%          91.8%
#:     64      99.2%          90.6%          95.5%   ← 崩塌(<60%)次数 0
#:    128      99.0%          94.0%          96.3%
#:
#: ⚠️ 线上事故（2026-12-14 22:00，账号 #2/#5/#8）：星驰对「近期 GPT 缓存
#: 命中率低于 55%」的号直接 429 `openai_low_cache_paused` 暂停调度，
#: 网关据此给这三个号上了 600 秒冷却。根因就在这里 —— 桶=8 时，
#: 历史每涨 8 条切点就挪一次（原生段起点实测 1042 → 1050），每挪一次
#: 公共前缀从 99.3% 断到 46.1%，实测命中率只剩 10~11%
#: （`cached_tokens` 恒为 14208，即只有折叠 blob 那一段在复用）。
#:
#: 桶=64 的代价可控：原生保留段从 ~90 条降到 ~63 条（保留最近历史
#: 7% → 5%），仍然远多于「最近一轮」的最小连贯需求；被折的旧历史
#: 不是丢失，是按 `_fold_chars` 封进折叠载荷里（原文，非摘要）。
#: 桶再大（128/256）前缀几乎一样稳，但原生段掉到 64/4 条，会开始
#: 丢「最近上下文」，所以停在这里。
_STABLE_BUCKET = 64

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


def _turn_limit() -> int:
    """上游硬上限（模型回复轮次）。读不到/写坏了都退回 105，不许放过。"""
    try:
        value = int(str(os.getenv(ENV_TURN_LIMIT) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_TURN_LIMIT
    return value if value >= 4 else DEFAULT_TURN_LIMIT


def _fold_max() -> int:
    try:
        value = int(str(os.getenv(ENV_FOLD_MAX) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_FOLD_MAX
    return value if value >= 0 else DEFAULT_FOLD_MAX


def _fold_chars() -> int:
    try:
        value = int(str(os.getenv(ENV_FOLD_CHARS) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_FOLD_CHARS
    return value if value >= 8000 else DEFAULT_FOLD_CHARS


def _pack_chars() -> int:
    try:
        value = int(str(os.getenv(ENV_PACK_CHARS) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_PACK_CHARS
    return value if value >= 20000 else DEFAULT_PACK_CHARS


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
    if kind in ("message", "agent_message"):
        # ⚠️ `agent_message` 是 Codex 新版给「模型输出」的条目类型
        #    （`history_repair._MESSAGE_TYPES` 同样认它）。不算进来就会**低估**
        #    模型轮次：2026-12-14 19:35 现场 items=678 里有 20 条 agent_message，
        #    按旧口径 372、按上游口径只会更多。宁可多算，不能少算。
        role = str(item.get("role") or "").lower()
        return role in ("", "assistant")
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


def _fold_tail_enabled() -> bool:
    raw = str(os.getenv(ENV_FOLD_TAIL) or "").strip().lower()
    return raw in ("1", "true", "on", "yes")


#: 折叠的总时间预算（秒）。**这是安全阀，不是性能调优参数**。
#:
#: Codex 每轮是全量重放历史，实测 body p90 137 MiB、p99 201 MiB。这种体积下
#: 任何一处 O(n²) 都会把事件循环拖死：2026-12-14 18:47 `_pack_within` 的切点
#: 循环原地打转（`_align_from_head(cut + 1)` 在 cut 已对齐时返回 cut），
#: 7863 全站无响应 20 分钟，只有杀进程。所以这里设软截止：
#: **超时就放弃折叠、原样发出去**（上游最多回 400，客户端能重试），
#: 绝不允许一个请求把整个网关带走。
ENV_PACK_BUDGET = "XINGCHI_HISTORY_PACK_BUDGET_SECONDS"
DEFAULT_PACK_BUDGET = 6.0


def _pack_budget() -> float:
    try:
        value = float(str(os.getenv(ENV_PACK_BUDGET) or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_PACK_BUDGET
    return value if value > 0 else DEFAULT_PACK_BUDGET


class _Deadline:
    """折叠过程的软截止（单调时钟，不看墙钟）。"""

    __slots__ = ("expires",)

    def __init__(self, seconds: float):
        self.expires = time.monotonic() + seconds

    def hit(self) -> bool:
        return time.monotonic() > self.expires


def _total_chars(items: list, limit_seconds: float = 1.2) -> int:
    """一批条目的序列化字符数；算不完（超大历史）返回 -1，只用于日志。

    ⚠️ 别在热路径里用它做判据 —— 它会把整份历史 `json.dumps` 一遍。
    """
    deadline = _Deadline(limit_seconds)
    total = 0
    for item in items:
        total += _size_of(item)
        if deadline.hit():
            return -1
    return total


def _align_from_head(index: int, bucket: int = _STABLE_BUCKET) -> int:
    """向下对齐到桶边界（从会话头部开始数的绝对位置）。

    折叠载荷的头部**必须**从这个函数给出的位置切：`flat[:cut]` 是会话的
    绝对前缀，只要 `cut` 不变，序列化出来的字节就一个字都不变 —— 上游的
    前缀缓存才能整段复用。若按「相对本轮的 total」算切点，每轮多一条历史
    切点就挪一位，缓存全废（2026-12-14 实测公共前缀 0.2%）。
    """
    return (int(index) // bucket) * bucket


def _align_from_tail(index: int, total: int, bucket: int = _STABLE_BUCKET) -> int:
    """把切点对齐到「距尾部为桶整数倍」的位置（向下对齐 = 多保留几条）。

    只给 `_fold_tail_enabled()` 的尾部保留用。**它治不了漂移** —— 尾部内容
    天然每轮都变，所以默认不启用（见 `ENV_FOLD_TAIL` 的说明）。
    """
    index = max(0, min(int(index), int(total)))
    length = total - index
    grown = -(-length // bucket) * bucket      # ceil
    return max(0, total - grown)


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
    # V2 优先：逐行 JSONL（`{"chunk":i,"items":[...]}`）。存量会话可能还是 V1，
    # 所以两个标记都认 —— 不认 V2 会把新载荷当成普通文本，导致重复折叠时
    # JSON 套 JSON，越折越大。
    v2 = text.find(MARK_V2)
    if v2 >= 0:
        body = text[v2 + len(MARK_V2):]
        out: list = []
        for line in body.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                # 残行（被字符上限截断的半行）直接丢，不阻断展开。
                continue
            items = row.get("items") if isinstance(row, dict) else None
            if isinstance(items, list):
                out.extend(items)
        return out or None

    # V1：标记在说明文字之后（HEADER 在前，JSON 在后），定位而不是前缀匹配
    index = text.find(MARK)
    if index < 0:
        return None
    payload = text[index + len(MARK):]
    try:
        # ⚠️ 不能用 json.loads：载荷末尾还挂着 `OMIT_NOTE`（说明文字），
        #    整段解析会 ValueError ⇒ 展开失败 ⇒ JSON 套 JSON。`raw_decode`
        #    只吃第一个完整 JSON 值，后面的说明文字原样忽略。
        data, _end = json.JSONDecoder().raw_decode(payload.lstrip())
    except ValueError:
        return None
    return data if isinstance(data, list) else None

def _size_of(item) -> int:
    """一条历史序列化后的字符数（体积预算用；算不出来就退回 str）。"""
    try:
        return len(json.dumps(item, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(item))


# ---------------------------------------------------------------------------
# 消息 id 规范化（前缀缓存的第二个破坏点，收益最大）
# ---------------------------------------------------------------------------
#: 关掉 id 规范化（排查用）：`XINGCHI_HISTORY_CANON_IDS=0`。
ENV_CANON_IDS = "XINGCHI_HISTORY_CANON_IDS"

#: `id` 的类型前缀（`msg_` / `rs_` / `fc_` / `ctco_` / `item_` …）。
#:
#: ⚠️⚠️ **前缀必须原样保留**，只换随机部分。上游会校验「前缀与条目类型一致」，
#: 把 `function_call` 的 `fc_` 写成 `msg_` ⇒ 整条请求
#: `400 Upstream request failed`（无 error.code，看起来像坏号，极难定位）。
#: 第一版实现漏了这条，自测只喂了 `message` 一种条目（本来就该是 `msg_`），
#: 完全没暴露；真实会话里 116 个 `function_call` + 99 个 `reasoning` 一撞就炸。
_ID_PREFIX_RE = re.compile(r"^([A-Za-z]{1,8}_)")

#: 带 `id` 但不可规范化 / 不必规范化的条目类型。
_CANON_SKIP_TYPES = frozenset({"item_reference"})


def _canon_ids_enabled() -> bool:
    raw = str(os.getenv(ENV_CANON_IDS) or "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _canonical_id(item: dict, occurrence: int = 0) -> str:
    """按条目内容算一个稳定的 id：前缀沿用原值，随机部分换成内容摘要。

    客户端每轮会给同一条历史重新生成 UUID（`msg_56d3…` → `msg_e20e…`），
    内容全同、字节必不同 —— 上游按字节前缀比对缓存，于是整段失效。
    换成内容摘要后，同样的内容永远得到同样的 id。

    `occurrence` 是「同样内容在本请求里的第几次出现」（从 0 计）。历史里
    「继续」这种句子反复出现，若不带序号，两条会算出**同一个 id** ——
    上游对重复 item id 的处理是整条报错。序号只依赖出现次序，而历史是
    追加式的，所以跨轮依然稳定。
    """
    keep = {k: v for k, v in item.items() if k != "id"}
    try:
        blob = json.dumps(keep, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        blob = str(keep)
    if occurrence:
        blob = "%d\x00%s" % (occurrence, blob)
    digest = hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:24]
    match = _ID_PREFIX_RE.match(str(item.get("id") or ""))
    prefix = match.group(1) if match else ""
    return prefix + digest


def canonicalize_ids(body: dict) -> dict:
    """把 `input` 里每条历史的 `id` 换成内容摘要（稳定、幂等）。

    ## 为什么安全

    | 关注点 | 理由 |
    |---|---|
    | 工具调用配对 | 配对靠 `call_id`，与条目 `id` 无关 |
    | 上游历史引用 | 本网关一律 `store=false`，不依赖服务端存历史 |
    | 指针 | `item_reference` 不按自身内容改，改按「旧 id → 新 id」的映射重写 |
    | 没 id 的条目 | **不补** id（补了反而制造新字节，且前缀无从判断） |
    | 类型契约 | 保留原前缀（见 `_ID_PREFIX_RE` 的警告） |

    ## 顺序

    必须在 `pack()` **之前**调用：折叠会把条目封进一条新 message，进去之后的
    id 已经无关；而折叠产物的稳定性又依赖 id 已经稳定。调用点两个入口都要加
    （`_forward` 非流式 / `_forward_stream` 流式），漏掉流式等于没修。
    """
    if not _canon_ids_enabled() or not isinstance(body, dict):
        return body
    items = body.get("input")
    if not isinstance(items, list) or not items:
        return body
    mapping: dict[str, str] = {}
    seen: dict[str, int] = {}
    staged: list = []
    changed = False
    for item in items:
        if not isinstance(item, dict):
            staged.append(item)
            continue
        old = item.get("id")
        if not isinstance(old, str) or not old:
            staged.append(item)
            continue
        if str(item.get("type") or "") in _CANON_SKIP_TYPES:
            staged.append(item)          # 指针留到第二趟按映射重写
            continue
        base = _canonical_id(item)
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        new = base if not occurrence else _canonical_id(item, occurrence)
        if new == old:
            staged.append(item)
            continue
        mapping[old] = new
        fixed = dict(item)
        fixed["id"] = new
        staged.append(fixed)
        changed = True
    out: list = []
    for item in staged:
        if (isinstance(item, dict)
                and str(item.get("type") or "") in _CANON_SKIP_TYPES):
            target = mapping.get(str(item.get("id") or ""))
            if target and target != item.get("id"):
                fixed = dict(item)
                fixed["id"] = target
                out.append(fixed)
                changed = True
                continue
        out.append(item)
    if not changed:
        return body                       # 没变化就返回原对象（调用方按 `is` 判断）
    result = dict(body)
    result["input"] = out
    return result


def _clip_text(text: str, head: int, tail: int) -> str:
    """头尾保留 + 固定标记。标记里**不放数字**（见 `TRUNC_MARK` 的说明）。"""
    if not isinstance(text, str) or len(text) <= head + tail + len(TRUNC_MARK):
        return text if isinstance(text, str) else ""
    return text[:head] + TRUNC_MARK + (text[-tail:] if tail > 0 else "")


def _slim_item(item, keep_tools: bool = True):
    """单条历史 → 确定性瘦身版（同输入永远同输出，这是前缀缓存的前提）。

    `keep_tools=False` 时把工具调用/结果整条丢掉，只留 user / assistant 对话，
    用于「批降级」把较早的块压成纯对话。
    """
    if not isinstance(item, dict):
        return None
    kind = str(item.get("type") or "")
    role = str(item.get("role") or "").lower()

    # 思考过程体积最大、复用价值最低；上游也已经看不到它了，直接丢。
    if kind == "reasoning":
        return None

    if kind in _MODEL_TOOL_TYPES:
        if not keep_tools:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("input")
        if isinstance(args, str):
            return {**item, "arguments": _clip_text(args, *_SLIM_ARGS)}
        return item

    if _is_tool_output(item):
        if not keep_tools:
            return None
        out = item.get("output")
        if isinstance(out, str):
            return {**item, "output": _clip_text(out, *_SLIM_OUTPUT)}
        return item

    if kind == "message" or role in ("user", "assistant"):
        limit = _SLIM_USER if role == "user" else _SLIM_ASSISTANT
        content = item.get("content")
        if isinstance(content, str):
            return {**item, "content": _clip_text(content, *limit)}
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append({**part, "text": _clip_text(part["text"], *limit)})
                else:
                    parts.append(part)
            return {**item, "content": parts}
        return item

    return item


def _render_chunk(index: int, chunk: list, keep_tools: bool = True) -> str:
    """一个块 → 一行 JSONL。同输入永远同输出（不含任何跨轮变量）。"""
    slimmed = []
    for item in chunk or []:
        out = _slim_item(item, keep_tools=keep_tools)
        if out is not None:
            slimmed.append(out)
    if not slimmed:
        return ""
    return json.dumps({"chunk": index, "items": slimmed},
                      ensure_ascii=False, separators=(",", ":"))


def _fold_message(old: list) -> dict | None:
    """把一批条目封成一条 user 消息（旧折叠先展开，原始条目原样保留）。

    ## 为什么是「分块 JSONL + 批降级」（2026-12-15 重写）

    V1 把整段历史当一个 JSON 数组序列化，靠 `head_cut` 逐条往回收。两个死结：

      1. **塌缩**：前 64 条的 JSON 一旦超 `_fold_chars()`，`_align_from_head(63)`
         返回 **0**（不是 64），`head_cut` 归零后走 `kept_index = [0]` 兜底 ——
         载荷只剩第 1 条。线上 193 次折叠里 104 次如此（54%），14MB 折成 410
         字符，模型丢失任务目标、反复重做同一件事。
      2. **逐块降级 = 缓存全废**：若改成「每轮把 1 块从带工具降成纯对话」，
         该块及其后所有字节每轮都变，实测相邻两轮公共前缀只剩 **2.5%**；
         上游命中率门槛 55%，低于就暂停账号调度（429 `openai_low_cache_paused`）。

    ## 现方案的两层冻结

      * **块内冻结**：每块 = `_STABLE_BUCKET`(64) 条，内容只由该块的原始条目
        决定（`_slim_item` 是纯函数，截断标记是不含数字的常量），所以只要
        `old` 的前缀相同，前面每一块的字节完全相同。
      * **跨块冻结（Epoch 滞回）**：降级一次推进 `_EPOCH_CHUNKS`(6) 块 = 384 条，
        把总长从 ~200K 压回 ~105K，随后 5–6 块严格 append-only。
        实测中位公共前缀 **100%**，只有跨 Epoch 那 1 次请求降到 ~5%。

    ## 注意

    `old` 的长度不保证是 64 的倍数（外层 `_fold` 按 user 消息切组），所以最后
    一块是残块、内容每轮会变 —— 但它只影响**最后一行**，前面各块仍然恒定。
    """
    flat: list = []
    for item in old:
        inner = _payload_of(item)
        if inner is None:
            flat.append(item)
        else:
            flat.extend(inner)
    if not flat:
        return None

    char_cap = _fold_chars()
    budget = max(4000, char_cap - len(HEADER))
    try:
        block = max(8, int(_STABLE_BUCKET))
    except (TypeError, ValueError):
        block = 64

    chunks = [flat[i:i + block] for i in range(0, len(flat), block)]
    total_chunks = len(chunks)
    # 与 chunks 严格 1:1，**不提前滤空**：滤空会让下标错位（纯 reasoning 块会被跳过）。
    full = [_render_chunk(i, ch, keep_tools=True) for i, ch in enumerate(chunks)]

    def joined_len(lines: list) -> int:
        non_empty = [x for x in lines if x]
        return sum(len(x) for x in non_empty) + max(0, len(non_empty) - 1)

    def emit(lines: list) -> dict | None:
        body = "\n".join(x for x in lines if x)
        if not body:
            return None
        return {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": HEADER + MARK_V2 + body}]}

    # 1) 未超预算：整段带上工具，严格 append-only。
    if joined_len(full) <= budget:
        got = emit(full)
        if got is not None:
            return got

    # 2) 超预算：按 Epoch 批量降级（一次 6 块），而不是逐块滑窗。
    degraded = list(full)
    degrade_end = 0
    while joined_len(degraded) > budget and degrade_end < total_chunks:
        stop = min(total_chunks, degrade_end + _EPOCH_CHUNKS)
        for index in range(degrade_end, stop):
            degraded[index] = _render_chunk(index, chunks[index], keep_tools=False)
        degrade_end = stop

    got = emit(degraded)
    if got is not None:
        return got

    # 全降级后仍空（整段只有工具调用）：退化为保留最后 2 块带工具。
    tail_only = [x for x in full if x][-2:]
    got = emit(tail_only)
    if got is not None:
        return got

    # 3) 极端情况：锁住首个含 user 的块（任务目标），其余按 Epoch 丢弃较旧的。
    filled = [i for i, ln in enumerate(degraded) if ln]
    head_index = next((i for i in filled if '"role":"user"' in degraded[i]), 0)
    head_line = degraded[head_index] if degraded else ""
    rest = [degraded[i] for i in filled if i != head_index]
    drop = 0
    while drop < len(rest):
        got = emit([head_line] + rest[drop:])
        if got is not None and joined_len([head_line] + rest[drop:]) <= budget:
            return got
        drop += _EPOCH_CHUNKS

    if not head_line:
        return None
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text",
                         "text": (HEADER + MARK_V2 + head_line)[:char_cap]}]}


def _is_tool_output(item: dict) -> bool:
    kind = str(item.get("type") or "")
    return kind in ("tool_result", "function_call_output") or kind.endswith("_output")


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
    # 逐 ID 的「未抵消结果数」：从右往左扫，**结果先记孤儿，左边出现对应调用才抵消**。
    # ⚠️⚠️ 不能用「结果数 vs 调用数」比较来判定 —— 从右往左扫时，右边的调用
    #    （语义上更晚）会被当成这个结果的提供者，方向就反了：`[out, call]`
    #    这种「结果排在调用前面」的坏序列会被误判成安全。
    #    计数表只解决「重复结果 / 重复 ID」的掩盖问题，方向必须靠先记孤儿保证。
    pending: dict[str, int] = {}
    orphan = 0  # 当前后缀里未匹配的结果总数（含无 ID 的，它永远无法抵消）
    for index in range(len(items) - 1, -1, -1):
        item = items[index] if isinstance(items[index], dict) else {}
        kind = str(item.get("type") or "")
        # ⚠️ 必须带 tool_use_id：Anthropic 格式的 tool_result 用它指回 tool_use，
        #    只认 call_id/id 会把每一条都判成「无 ID 结果」⇒ 所有切点都不安全。
        call_id = str(item.get("call_id") or item.get("id")
                      or item.get("tool_use_id") or "")
        if _is_tool_output(item):
            # 结果先无条件记孤儿；只有「更早的调用」才能把它抵消掉。
            orphan += 1
            if call_id:
                pending[call_id] = pending.get(call_id, 0) + 1
        elif (kind in _MODEL_TOOL_TYPES or kind == "tool_use") and call_id:
            # Anthropic 的 tool_use 不在 _MODEL_TOOL_TYPES 里，单独认一下。
            open_n = pending.get(call_id, 0)
            if open_n > 0:
                pending[call_id] = open_n - 1
                orphan -= 1
        safe[index] = not orphan
    return safe


def _prefix_safe(items: list) -> list[bool]:
    """`safe[i]` = `items[:i]` 自洽（里面每个工具结果都能在**它之前**找到调用）。

    与 `_balanced` 是一对：那边管「保留后缀」，这边管「保留前缀」。
    `_fold_message` 截断载荷时是保留前段、丢弃后段，用这个方向才对。

    ⚠️⚠️ 判据必须是「结果出现时，调用还没出现过才算孤立」。
    2026-12-07 修：旧实现把 `_balanced` 的反向逻辑**正向照抄** —— 结果一出现
    就记进 orphan，而调用出现时只 `discard` 它自己的 id（跟结果的 id 不同），
    于是**正常的「调用 → 结果」也被判成不自洽**。实测后果：`_fold_message`
    的头部保留区（30 条）一路退回只剩 1 条，折叠质量崩掉且没有任何日志。
    """
    safe = [True] * (len(items) + 1)
    seen_calls: set[str] = set()
    orphan: set[str] = set()      # items[:i] 里出现、但前面没有对应调用的结果
    for index, item in enumerate(items):
        if isinstance(item, dict):
            kind = str(item.get("type") or "")
            # 与 `_balanced` 同口径：Anthropic 的 tool_result 用 tool_use_id 指回调用。
            call_id = str(item.get("call_id") or item.get("id")
                          or item.get("tool_use_id") or "")
            if (kind in _MODEL_TOOL_TYPES or kind == "tool_use") and call_id:
                seen_calls.add(call_id)
            elif _is_tool_output(item) and call_id and call_id not in seen_calls:
                orphan.add(call_id)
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
    char_cap = _pack_chars()
    deadline = _Deadline(_pack_budget())

    # 逐条体积/条数**只算一次**，之后全用后缀和查表。
    # ⚠️⛔ 绝不能像老实现那样在切点循环里对 `rest[cut:]` 重新 `counts()` +
    #    `sum(_size_of(...))`：那是每轮一次全量 `json.dumps`，100 MiB 级历史下
    #    是 O(n²) 序列化，直接在事件循环线程里跑满几十秒（2026-12-14 事故）。
    length = len(rest)
    suf_users = [0] * (length + 1)
    suf_models = [0] * (length + 1)
    suf_chars = [0] * (length + 1)
    # 被折段 `rest[:index]` 瘦身后的体积，同样做成后缀和（每项只 `_slim_item` 一次）。
    # ⛔ 不要在下面的循环里现算 `_slim_chars_estimate(rest[:index])`：那是 O(n²)
    #    的 `_render_chunk` 重算，100 MiB 级历史会直接把事件循环卡死。
    suf_slim = [0] * (length + 1)
    for index in range(length - 1, -1, -1):
        item = rest[index] if isinstance(rest[index], dict) else {}
        suf_users[index] = suf_users[index + 1] + (1 if _is_user_message(item) else 0)
        suf_models[index] = suf_models[index + 1] + (1 if _is_model_entry(item) else 0)
        suf_chars[index] = suf_chars[index + 1] + _size_of(item)
        suf_slim[index] = suf_slim[index + 1] + _slim_size_of(item)

    cut = length
    for index in range(length - 1, -1, -1):
        if suf_users[index] > user_cap or suf_models[index] > budget:
            break
        # 「一条都还没收」时无条件收第一条：否则碰上单条就超上限的超大工具
        # 结果，一条都留不下，cut 原地不动直接返回 None，等于完全不折。
        #
        # ⛔⛔ 预算必须按「原生段真实体积 + 被折段**瘦身后**体积」算，不能只拿
        #    原生段的原始体积和 `char_cap` 比。`_fold_message` 现在自带确定性
        #    瘦身（工具结果 8000 → ~420 字符、53K → ~420），折完通常只剩原体积
        #    的 1/20；只比原始体积会把「其实完全装得下」的历史误判成装不下，
        #    `cut` 一路被推到 0，走 `_fold_message(rest)` 全折 —— 实测线上
        #    53K/条 × 358 条的会话因此在重启后仍塌缩成 `模型条目→0`。
        #    折段体积用「按块瘦身后的估算」，与 `_fold_message` 的算法一致。
        if index + 1 < length and (suf_chars[index] + suf_slim[index]
                                   + _FOLD_OVERHEAD) > char_cap:
            break
        cut = index
    # 切点对齐到桶边界（向上，宁可少留一条也不要留一个每轮都会挪的位置）——
    # 这样「折叠载荷」与「原生保留段」的分界跨轮稳定，见 `_align_from_head`。
    # ⛔⛔ 对齐**绝不能顶到 length**：顶到 length 等于「一条都不折」，下面的
    #    `cut >= len(rest)` 会 return None ⇒ 调用方原样把历史发出去 ⇒
    #    上游按原始条目数回 400 `session_turn_limit_exceeded`。
    #    2026-12-14 19:35 现场：items=678 / 模型条目 372，尾部几条工具结果超
    #    字符预算 ⇒ 可留段只剩最后一条 ⇒ 对齐到 8 的倍数后正好 == length
    #    ⇒ 静默 `return None`。日志只有一句「找不到安全切点」，看着像无解，
    #    其实是这个 clamp 少了。退回 length-1 让下面的 while 继续往前推。
    cut = min(length - 1, _align_from_head(cut + _STABLE_BUCKET - 1))
    if cut < length and not safe[cut]:
        # 先向后找（保留更多尾部）；向后无解再向前找（少留一点，但能折）
        ahead = cut
        while ahead < length and not safe[ahead]:
            ahead += 1
        if ahead < length:
            cut = ahead
        else:
            back = cut
            while back > 0 and not safe[back]:
                back -= 1
            cut = back
    while 0 < cut < length:
        if (suf_users[cut] <= user_cap and suf_models[cut] <= budget
                and (suf_chars[cut] <= char_cap or cut == length - 1)):
            break
        if deadline.hit():
            return None
        # ⚠️ 切点按桶向后跳，**不是** +1：切点每轮只挪一位时，前缀缓存的
        #    公共前缀就断在切点处（原生保留段每轮少一条、内容整体左移）。
        #    对齐到 8 的整数倍后，追加不到 8 条历史的轮次切点原地不动，
        #    整个请求体（折叠载荷 + 原生段）都能被缓存复用。
        # ⛔⛔ 这里必须「严格前进」：`_align_from_head()` 是**向下**对齐，cut 本身
        #    落在桶边界上时 `_align_from_head(cut + 1)` 就返回 cut —— 循环原地
        #    打转，连日志都不出（2026-12-14 18:47 全站无响应 20 分钟的真凶）。
        next_cut = _align_from_head(cut) + _STABLE_BUCKET
        if next_cut <= cut:                      # 桶参数被调乱时的最后保险
            next_cut = cut + 1
        while next_cut < length and not safe[next_cut]:
            next_cut += 1
        if next_cut >= length:
            cut = 0
            break
        cut = next_cut
    if cut <= 0:
        # 最后兜底：整段折进一条（历史里有孤立结果，任何切点都不安全）。
        # 首条原生指令仍留在 head 里，所以「要干什么」不会丢。
        folded_message = _fold_message(rest)
        return head + ([folded_message] if folded_message is not None else [])
    if cut >= len(rest):
        return None
    folded_message = _fold_message(rest[:cut])
    return head + ([folded_message] if folded_message is not None else []) + rest[cut:]


#: 压缩/摘要请求的特征短语（Claude Code `/compact`、Codex 同款指令）。
_COMPACT_HINTS = (
    "detailed summary of the conversation",
    "summary of the conversation so far",
    "summarize the conversation so far",
    "conversation summary",
    "detailed summary of our conversation",
    "请总结以上对话",
    "详细摘要",
    # Codex（codex-rs/prompts/templates/compact/prompt.md）实际发的开头。
    # ⚠️ 原先只列上面 7 个词，跟 Codex 的措辞一个都对不上 —— 线上日志里
    #    `纯文本转录` 出现 0 次，`_compact_input` 一直是死代码，/compact
    #    请求全被当成普通折叠处理（跟着塌缩）。
    "context checkpoint compaction",
    "create a handoff summary for another llm",
    "another llm that will resume the task",
    # Claude Code 的 /compact 与自动压缩措辞。
    "paying close attention to the user's explicit requests",
    "wrap your analysis in <analysis> tags",
    # OpenCode / 其它客户端。
    "provide a detailed prompt for continuing our work above",
)

#: 不能算压缩请求的痕迹：这些是**压缩之后**的恢复提示词。
#: 一旦认成压缩请求，压缩后的每一轮正常对话都会再走一次转录路径，形成死循环。
_COMPACT_ANTI_HINTS = (
    "continued from a previous conversation",
    "this session is being continued",
)

#: 压缩请求的转录说明头。
COMPACT_HEADER = (
    "【此前会话的纯文本转录（非摘要，超限内容可能省略）】\n"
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

    ## 匹配范围（刻意收窄，防误判）

    只扫 `instructions` + `system` + **最后一条** user 消息，**不扫整个历史**：
    否则用户正常对话里贴一段含这些词的文件（比如排查文档）就会被误判成
    压缩请求，整段历史被换成转录。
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
    # 压缩**之后**的恢复提示词混进来时不能认：那一轮的输入里也常有
    # 「压缩」字样（摘要在最前面），认了就会每轮都重走转录路径。
    if any(bad in text for bad in _COMPACT_ANTI_HINTS):
        return False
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
            parts.append("[tool_call id=%s name=%s] %s" % (
                part.get("id") or part.get("tool_use_id") or "",
                part.get("name") or "",
                json.dumps(part.get("input") or {}, ensure_ascii=False)))
        elif kind == "tool_result":
            result = "[tool_result id=%s]" % (
                part.get("tool_use_id") or part.get("id") or "")
            if part.get("is_error"):
                result += " [error]"
            parts.append(result + " " + _text_of(part.get("content")))
        else:
            payload = part.get("text")
            if payload is None:
                payload = part.get("content")
            if payload is None:
                payload = json.dumps(part, ensure_ascii=False)
            parts.append("[%s] %s" % (kind or "unknown", _text_of(payload) or str(payload)))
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

    ## 为什么是「先瘦身 + 保头保尾」

    压缩请求要模型写一份 handoff 摘要，模型必须同时看到**任务起点**（原始目标、
    全局约束、早期决策）和**最新进度**（当前报错、下一步）。老实现从最新往回收、
    超预算就丢前面，15MB 长任务里会把任务目标整段截掉，摘要必然丢主线。

    顺序：
      1. 先 `_slim_item` 确定性瘦身（工具输出 8000 → ~420 字符，约 20 倍），
         多数中长任务瘦完就整段塞得下，一字不丢；
      2. 仍超预算时按「头 20% + 尾 80%」切分 —— 头保任务目标，尾保最新进度，
         中间插一句省略说明（压缩请求是一次性摘要，不参与前缀缓存，写数字没问题）；
      3. 末条 user（压缩指令）**独立保留**，永远不参与截断。

    好处（对比 JSON 封装）：
      * 条目数直接归零 → 105 轮上限彻底无关；
      * 没有引号转义与 JSON 结构开销，token 比原文更少；
      * 模型读转录比读 JSON blob 顺，摘要质量更高。
    """
    if not isinstance(items, list) or not items:
        return None

    last_user = -1
    for index in range(len(items) - 1, -1, -1):
        if _is_user_message(items[index]):
            last_user = index
            break
    if last_user < 0:
        history = list(items)
        tail = []
    else:
        history = items[:last_user] + items[last_user + 1:]
        tail = [items[last_user]]
    if not history:
        return None

    # 1) 先瘦身，再渲染：这是能「一字不丢」的关键（瘦身后通常只有原体积的 5%）。
    blocks: list[str] = []
    for item in history:
        slim = _slim_item(item, keep_tools=True)
        if slim is None:
            continue
        if str(slim.get("type") or "") == "reasoning":
            continue
        block = _render_item(slim)
        if block:
            blocks.append(block)

    if not blocks:
        return None

    limit = _compact_chars()
    budget = limit - len(COMPACT_HEADER)
    if budget <= 0:
        budget = limit

    joined = "\n".join(blocks)
    if len(joined) <= budget:
        text = COMPACT_HEADER + joined
        return [{"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": text}]}] + tail

    # 2) 仍超：头 20% 保任务起点，尾 80% 保最新进度。
    head_quota = max(2000, budget // 5)
    tail_quota = max(2000, budget - head_quota)

    head_parts: list[str] = []
    used = 0
    for block in blocks:
        if used + len(block) + 1 > head_quota:
            head_parts.append(block[:max(head_quota - used, 0)])
            used = head_quota
            break
        head_parts.append(block)
        used += len(block) + 1

    tail_parts: list[str] = []
    used = 0
    for block in reversed(blocks):
        if used + len(block) + 1 > tail_quota:
            break
        tail_parts.append(block)
        used += len(block) + 1
    tail_parts.reverse()

    dropped = len(blocks) - len(head_parts) - len(tail_parts)
    gap = ""
    if dropped > 0:
        gap = "\n[... 中间省略 %d 条较早执行记录 ...]\n" % dropped

    text = COMPACT_HEADER + "\n".join(head_parts) + gap + "\n".join(tail_parts)
    if len(text) > limit:
        text = text[:limit]
    return [{"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": text}]}] + tail


def _hard_fold(items: list) -> list | None:
    """最后一道保险：把中间**全部**折成一条，首条与末条 user 保持原生。

    与 `_fold` 的区别：它按预算挑安全切点，挑不到就 `None`；这里根本不挑 ——
    上游按条目数硬拒，**只要模型条目 > 105 就必 400**，宁可把中段全吞掉。

    保留位的理由：
      * 首条 user 往往是整场会话唯一的「要干什么」，折进去模型就丢了任务；
      * 末条 user 是**本次**提问，折进 JSON 等于让模型回答历史里的某个问题。
    其余（含工具调用/结果/reasoning）全部进折叠载荷。
    """
    if not items:
        return None
    head = [items[0]] if _is_user_message(items[0]) else []
    rest = items[len(head):]
    tail: list = []
    if rest and _is_user_message(rest[-1]):
        tail = [rest[-1]]
        rest = rest[:-1]
    if not rest:
        return None
    message = _fold_message(rest)
    if message is None:
        return None
    return head + [message] + tail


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
                # 跨组边界的孤立结果：`_groups` 按 user 消息切组，但历史里
                # 可能存在「调用被用户插话打断」的顺序（call 在上一组，
                # output 落在下一组开头）。整轮折叠把上一组压成文本后，
                # 保留侧就以一个「找不到调用」的结果开头 → 上游直接 400，
                # 而且这里不会经过 `_pack_within` 的 `_balanced` 保护。
                # 处理：把这几个孤立的头退回被折段，宁可多折也不要发坏请求。
                safe_kept = _balanced(kept)
                skip = 0
                while skip < len(kept) and not safe_kept[skip]:
                    skip += 1
                # ⚠️ 当前问题（最后一条 user）绝不能被折进 JSON 文本 ——
                #    一旦被折，模型看到的就是「历史里的某个提问」，而不是要回答的这一条。
                #    若消除孤立结果需要越过它（skip 已越过最后一个 user），就**放弃整轮折叠**，
                #    交给末尾的 `_pack_within`：它自带 `_balanced` 与「任何切点都不安全
                #    就整段折进一条」的兜底，而当前 user 在它的尾部保留区里始终是原生的。
                last_user = max((i for i, item in enumerate(kept)
                                 if _is_user_message(item)), default=-1)
                if last_user < 0 or skip <= last_user:
                    if skip:
                        old = old + kept[:skip]
                        kept = kept[skip:]
                    folded_message = _fold_message(old)
                    folded = ([folded_message] if folded_message is not None else []) + kept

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
        # ⛔⛔ 折不动**绝不能原样发**：上游按条目数硬拒，原样发就是必 400
        #    `session_turn_limit_exceeded`（2026-12-14 19:35 现场：372 条
        #    原样发出，Codex 每轮都报，用户只能 /compact）。这里是契约：
        #    `pack()` 要么返回达标结果，要么返回原 body 但**记 ERROR**，
        #    不存在「安静地什么都不做」。
        packed_items = _hard_fold(items)
        if packed_items is not None:
            logger.warning(
                "星驰历史折叠降级为硬折：user %d / 模型条目 %d（预算 %d）"
                "→ 中段全部并入一条，仅留首末两条 user",
                users, models, budget)
        else:
            # 纯文本转录：条目数归零（只剩 1 条折叠消息 + 末条 user），
            # 是比「整段塞 JSON」更彻底的一档，摘要/压缩请求本来就走它。
            packed_items = _compact_input(items)
            if packed_items is not None:
                logger.warning(
                    "星驰历史折叠降级为纯文本转录：user %d / 模型条目 %d（预算 %d）",
                    users, models, budget)
    if packed_items is None:
        # 两档兜底都没成（只能是没有可折内容）。此时发出去必被拒，
        # 记 ERROR 并在上层按失败处理，不留「静默失效」。
        logger.error(
            "星驰历史折叠彻底失败：user %d / 模型条目 %d（预算 %d）",
            users, models, budget)
        return body
    out = dict(body)
    out["input"] = packed_items
    new_users, new_models = counts(packed_items)
    # 红线复核：预算可以被环境变量调大，但上游的 105 不会变。折完仍超就再折。
    limit = _turn_limit()
    if new_models > limit:
        harder = _hard_fold(packed_items)
        if harder is not None:
            packed_items = harder
            out["input"] = packed_items
            new_users, new_models = counts(packed_items)
            logger.warning(
                "星驰历史折叠复核超硬上限（>%d）：再硬折一次 → 模型条目 %d",
                limit, new_models)
        if new_models > limit:
            logger.error(
                "星驰历史折叠后仍超硬上限：模型条目 %d > %d（user %d）",
                new_models, limit, new_users)
    # 体积必须一起打：条数达标但字符没降（大工具输出），上游照样慢到超时 502。
    # ⚠️ 这里只做日志，用带截止的估算 —— 整份历史 `json.dumps` 一遍在 100 MiB
    #    级 body 上要好几秒，不值得为了行日志阻塞事件循环。
    before = _total_chars(items)
    after = _total_chars(packed_items)
    logger.info(
        "星驰历史折叠：user %d→%d、模型条目 %d→%d（折 %d 条，体积 %s→%s 字符）",
        users, new_users, models, new_models,
        len(items) - len(packed_items) + 1,
        "?" if before < 0 else "%dK" % (before // 1000),
        "?" if after < 0 else "%dK" % (after // 1000))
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
    if re.search(r"429|限流|rate.?limit|cache", str(text or ""), re.I):
        return False
    return bool(re.search(r"轮|turns?\b|session_turn|too many", str(text or ""), re.I))


def tighten(text: str, body: dict, *, status: int = 0) -> dict | None:
    """被「轮次上限」拒了之后，按上游报的数字再折一次。

    预算取「上游报的数」与「本次实际发送的模型条目数」里较小的那个的一半 ——
    上游只说了被拒时的计数，不等于上限，折半留余量（第三方插件同款口径）。

    读不到数字但文本像轮次上限时（报错被截断），按当前条目数折半硬收。

    上游状态码必须由调用方传进来（`status`）：429 限流的文案里也带「多轮」，
    当成轮次上限去压历史只会改写前缀、打掉缓存命中率，让下一次限流来得更早。
    真正的轮次上限是 400，其余状态一律不收紧。
    """
    if status and status != 400:
        return None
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
