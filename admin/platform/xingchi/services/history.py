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
    # 标记在说明文字之后（HEADER 在前，JSON 在后），定位而不是前缀匹配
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


def _fold_message(old: list) -> dict | None:
    """把一批条目封成一条 user 消息（旧折叠先展开，原始条目原样保留）。

    **两道上限，缺一不可**：
      * 条数 `_fold_max()`：控制 JSON 条目规模；
      * 字符 `_fold_chars()`：控制真实体积。只限条数是无效的 —— 一次读大文件
        的工具输出就几十万字符，150 条这种条目折完 prompt 仍 38–39 万 token，
        上游单次 30–70 秒，白天拥堵就撞 90 秒读超时变成 502。

    ## 载荷必须「跨轮字节恒等」（前缀缓存）

    上游按**字节前缀**复用缓存，命中率低于门槛（2026-12-14 实测 55%）就直接
    暂停该账号调度。所以这里有三条硬约束，改动前先读：

      1. 载荷 = `HEADER + MARK + json(kept) + OMIT_NOTE`，说明文字里**不放数字**
         （条数每轮都变 ⇒ 第 1 字节就分叉）；
      2. `kept` 的切点只用 `_align_from_head()` 给出的**绝对位置**，与 `total`
         无关（`total` 每轮都在涨）；
      3. 默认**不保留尾部**（见 `ENV_FOLD_TAIL`）：尾部是「被折段里最新的
         那几条」，天然每轮都变。

    三条齐了，折叠产物在第一次折叠之后字节完全固定；实测公共前缀 0.2% → 99%。
    """
    flat: list = []
    for item in old:
        inner = _payload_of(item)
        if inner is None:
            flat.append(item)
        else:
            flat.extend(inner)
    total = len(flat)
    if not total:
        return None
    cap = _fold_max()
    char_cap = _fold_chars()
    want_tail = _fold_tail_enabled()
    deadline = _Deadline(_pack_budget())

    # 体积**一次算清**：`json.dumps(flat[:k])` 的长度恒等于
    # `sum(sizes[:k]) + 2*(k-1)`（默认分隔符是 ", "，逐条 dump 与整表 dump
    # 完全一致）。于是「切到第几条」的体积是纯算术 —— 老实现每挪一次切点就
    # 重新序列化整表，100 MiB 级历史下是 O(n²)，见 2026-12-14 事故。
    sizes = [_size_of(item) for item in flat]
    prefix = [0] * (total + 1)
    for index, size in enumerate(sizes):
        prefix[index + 1] = prefix[index] + size
    head_len = len(HEADER) + len(MARK)
    omit_len = len(OMIT_NOTE)

    def json_len(count: int) -> int:
        # 列表本身还有一对中括号，故 `2*count`（分隔符 2*(count-1) + 括号 2）
        return prefix[count] + 2 * count if count > 0 else 0

    def fold_len(count: int) -> int:
        return head_len + json_len(count) + (omit_len if count < total else 0)

    def fold_len_mixed(head_n: int, tail_from: int, count: int) -> int:
        """`flat[:head_n] + flat[tail_from:]` 这条载荷的长度（纯算术）。"""
        chars = head_len + prefix[head_n] + (prefix[total] - prefix[tail_from])
        chars += 2 * count if count > 0 else 0
        return chars + (omit_len if count < total else 0)

    def fold_text(kept: list) -> str:
        # ⚠️ 顺序是契约：说明文字（HEADER）与标记在前，JSON 在中，可选的
        #    「已省略」提示在最后。任何数字都不许出现在 JSON 之前。
        text = HEADER + MARK + json.dumps(kept, ensure_ascii=False)
        if len(kept) < total:
            text += OMIT_NOTE
        return text

    # 头部预算：保留尾部时头尾各占一半（旧行为）；不保留尾部时整份预算都给
    # 头部 —— 反正中段本来就要丢，不如把「能被缓存的绝对前缀」塞满。
    head_limit = (cap // 2 if cap else total // 2) if want_tail else (cap or total)
    head_cut = min(head_limit, total)
    if head_cut < total:
        # 只有「确实要丢掉中段」时才对齐。整段都装得下（短历史）时切点就是
        # total 本身，没有任何东西被丢，硬对齐反而会把 8 条以下的会话折空
        # （旧用例 `test_refold_unwraps_old_payload` 就是被这个坑住的）。
        head_cut = _align_from_head(head_cut) or head_cut
    while head_cut > 0 and fold_len(head_cut) > char_cap:
        if deadline.hit():
            return None
        head_cut = _align_from_head(head_cut - 1)
    # 保留段不能以「孤立的结果」开头：`flat[:cut]` 里每个结果都要能找到调用。
    safe_head = _prefix_safe(flat[:head_cut])
    while head_cut > 0 and not safe_head[head_cut]:
        head_cut = _align_from_head(head_cut - 1)
    head_slice = flat[:head_cut]

    tail_start = total
    if want_tail:
        for index in range(total - 1, head_cut - 1, -1):
            if cap and head_cut + (total - index) > cap:
                break
            chars = fold_len_mixed(head_cut, index,
                                   head_cut + total - index)
            if chars > char_cap:
                break
            tail_start = index
            if deadline.hit():
                break
        if tail_start < total:
            # 切点对齐到「距尾部桶整数倍」，多留几条（漂移治不了，但不让它
            # 每轮少一条/多一条地抖）。
            aligned = _align_from_tail(tail_start, total)
            if aligned < tail_start:
                chars = fold_len_mixed(head_cut, aligned,
                                       head_cut + total - aligned)
                if chars <= char_cap and (not cap or head_cut + total - aligned <= cap):
                    tail_start = aligned
            # 尾部不能以「孤立的结果」开头：它的调用在被丢段里，上游会 400。
            safe_tail = _balanced(flat[tail_start:])
            skip = 0
            while skip < total - tail_start and not safe_tail[skip]:
                skip += 1
            tail_start += skip

    kept_index = list(range(head_cut)) + list(range(tail_start, total))
    if not kept_index:
        # ⛔ 头段被字符预算压到 0、尾部又没开（默认就是不保留尾部）——
        #    旧代码在这里 `return None`，等于「整段不折」，调用方只能原样发，
        #    上游按条目数 400。触发条件很常见：尾部几条工具结果单条就几十万
        #    字符（2026-12-14 19:35 现场 400K/条）。退化为「只留第一条」，
        #    宁可超字符预算也不返回 None —— 条数是硬红线，体积只是慢。
        kept_index = [0]
        head_cut = 1
    kept = [flat[index] for index in kept_index]
    text = fold_text(kept)
    # 算术预算已经精确，这里只是兜底（`_size_of` 碰上不可序列化对象会退化成
    # `str()`，估算就不准了）。至少留下 1 条 —— 返回 None 等于整段不折。
    while len(kept) > 1 and len(text) > char_cap:
        if deadline.hit():
            break
        kept_index.pop()
        kept.pop()
        text = fold_text(kept)
    if not kept:
        return None
    return {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}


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
    for index in range(length - 1, -1, -1):
        item = rest[index] if isinstance(rest[index], dict) else {}
        suf_users[index] = suf_users[index + 1] + (1 if _is_user_message(item) else 0)
        suf_models[index] = suf_models[index + 1] + (1 if _is_model_entry(item) else 0)
        suf_chars[index] = suf_chars[index + 1] + _size_of(item)

    cut = length
    for index in range(length - 1, -1, -1):
        if suf_users[index] > user_cap or suf_models[index] > budget:
            break
        # 「一条都还没收」时无条件收第一条：否则碰上单条就超上限的超大工具
        # 结果，一条都留不下，cut 原地不动直接返回 None，等于完全不折。
        if index + 1 < length and suf_chars[index] > char_cap:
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
    head = (items[:last_user] + items[last_user + 1:]) if last_user >= 0 else list(items)
    tail = [items[last_user]] if last_user >= 0 else []
    if not head:
        return None
    limit = _compact_chars()
    # 先预留说明头与最长省略提示，否则最后拼起来会突破预算。
    reserve = "【更早的 %d 条历史因长度上限省略】\n" % len(head)
    budget = limit - len(COMPACT_HEADER) - len(reserve)
    block_cap = min(limit * 3 // 5, budget)
    blocks: list[str] = []
    total = 0
    omitted = 0
    stopped = False
    for item in reversed(head):
        block = _render_item(item)
        if not block:
            continue
        if stopped:
            omitted += 1
            continue
        if len(block) > block_cap:
            # 单条就超预算（一次读大文件的工具输出动辄几十万字符）：
            # 保留头尾 + 明确标注省略量，中段丢掉。标记本身也占预算，
            # 先按原长度预留位数，再回填真实省略量。
            marker = "…[truncated %d chars]…" % len(block)
            keep = max(block_cap - len(marker), 2)
            marker = "…[truncated %d chars]…" % max(len(block) - keep, 0)
            front = keep // 2
            back = keep - front
            # ⚠️ 不能写 block[-back:] 而不判 back>0：-0 == 0，会变成 [0:] 取回全文。
            block = block[:front] + marker + (block[-back:] if back > 0 else "")
        if total + len(block) + 1 > budget and blocks:
            omitted += 1
            stopped = True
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
