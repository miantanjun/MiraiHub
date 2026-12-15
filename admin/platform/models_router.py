"""`GET /v1/models` 的**跨平台聚合**版本。

## 为什么需要

原来 `/v1/models` 只返回默认平台（WorkBuddy）的 17 个模型：
其他平台的模型在客户端里根本看不到，用户以为「网关只有这些模型」。

## 聚合策略

**不带 `X-Platform`（普通调用）** —— 返回全部平台的并集，并且：

* 同一个模型在多个平台都有时，为每个平台各出一条**带后缀**的 id
  （`deepseek-v4.1-flash-workbuddy` / `deepseek-v4.1-flash-trae-cn`），
  这样用户在客户端里选一个就能固定落点，不需要加 header。
* 只在一个平台存在的，直接用裸 id（不加无意义的后缀）。
* `owned_by` 填平台 id，客户端能直接看出归属。

**带 `X-Platform`** —— 保持原样，只返回该平台的模型（不聚合），
让「明确指定平台」的客户端行为不变。

## 与主应用的边界

默认平台的模型表由主应用（converter）维护，这里只是**读库**并合并，
不修改任何一方的行为。主应用仍然处理真正的推理请求。
"""
from __future__ import annotations

import logging
import time

logger = logging.getLogger("admin.platform.models_router")

#: 缓存（秒）：模型表不会秒级变化，而这里要查全库
_TTL = 10.0
#: **每个 slot（view + 分组）各存一份**：{slot: {"payload", "at", "signature"}}。
#:
#: 以前是一个全局的 at/signature 加一个 payload 字典 —— 只要任意一个 slot
#: 被重建，全局 at 就被刷新，另一个已经过期的 slot 也被判成「新鲜」，
#: 于是「聚合视图」的请求会把「全量视图 / 其它分组」的旧清单一起续命 10 秒
#: （改完分组还是老内容）。TTL 与指纹必须跟着各自的 slot 走。
_cache: dict = {}


def _signature(db) -> str:
    """模型配置的指纹：启用数 + 最大 id + max(updated_at)，变了就重建缓存。

    ## 分组内容不在这里

    分组成员是**结构性身份**：`build_payload` 把 `frozenset(group_models(...))`
    和这个指纹一起放进缓存 key 的元组里（不拼字符串 —— 模型 id 里可能有逗号）。
    分组相关数据全部由成员集合覆盖，所以这里**不再**做
    count / max(id) / max(updated_at) 那三个全表聚合：它们既是每次分组请求的
    额外开销，又看不出「delete+insert 复用 rowid」的变化。

    ## 为什么要算上 updated_at

    改展示名（upstream_metadata.name）/ 能力覆盖（_override）/ 备注时，
    **行数、最大 id、启用数都不变** —— 旧的指纹看不出任何变化，缓存继续命中，
    客户端要等 10 秒 TTL 才看到新名字与新上下文长度（PATCH /{config_id}
    改的正是这些字段）。ModelConfig.updated_at 有 onupdate，
    把它的 max 聚合进来就能感知任何一次行更新。
    """
    from sqlalchemy import func

    from admin.models import ModelConfig

    row = (db.query(func.count(ModelConfig.id), func.max(ModelConfig.id),
                    func.sum(ModelConfig.enabled),
                    func.max(ModelConfig.updated_at))
           .filter(ModelConfig.enabled == 1).one())
    return "%s|%s|%s|%s" % (row[0], row[1], row[2], row[3] or "")


#: 各平台的上游没有给能力字段时的兜底值。
#:
#: WorkBuddy 的 catalog 有完整 `supportsImages` / `maxInputTokens` /
#: `reasoning.supportedEfforts`，但 **Qoder / Loomy 的 metadata 是空的**，
#: 不兜底的话客户端会按「256K / 32K / 纯文本 / 不支持推理」显示。
#: 这里按「同款模型在别处的已知能力」给合理默认，宁可偏保守也不要留空。
_CAP_FALLBACK: dict[str, dict] = {
    "deepseek": {"context": 1000000, "output": 128000, "images": True, "reasoning": True},
    "glm":      {"context": 200000, "output": 32000,  "images": False, "reasoning": True},
    "kimi":     {"context": 256000, "output": 32000,  "images": False, "reasoning": True},
    "qwen":     {"context": 256000, "output": 32000,  "images": False, "reasoning": True},
    "minimax":  {"context": 512000, "output": 64000,  "images": False, "reasoning": True},
    "doubao":   {"context": 256000, "output": 32000,  "images": False, "reasoning": False},
    "seed":     {"context": 256000, "output": 32000,  "images": False, "reasoning": False},
    "hunyuan":  {"context": 192000, "output": 32000,  "images": False, "reasoning": True},
    "claude":   {"context": 200000, "output": 32000,  "images": True,  "reasoning": True},
    "gpt":      {"context": 128000, "output": 32000,  "images": True,  "reasoning": True},
    "gemini":   {"context": 1000000, "output": 32000, "images": True,  "reasoning": True},
    "step":     {"context": 128000, "output": 32000,  "images": False, "reasoning": False},
    "mimo":     {"context": 128000, "output": 32000,  "images": False, "reasoning": True},
}


#: 上游 tags 里表示「能看图」的标签（小浣熊 `vision`、部分平台的 `image`）。
_VISION_TAGS = frozenset({"vision", "image", "img", "omni", "multimodal",
                          "image-input", "vision-input"})
#: 表示「支持思考/推理」的标签。
_REASON_TAGS = frozenset({"reasoning", "thinking", "cot", "reason"})

def _num(value) -> int:
    """把上游的 `1000000` / `"1M"` / `"256K"` 之类统一成整数。"""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").strip().lower().replace(",", "")
    if not text:
        return 0
    mult = 1
    if text.endswith("k"):
        mult, text = 1000, text[:-1]
    elif text.endswith("m"):
        mult, text = 1000000, text[:-1]
    try:
        return int(float(text) * mult)
    except (TypeError, ValueError):
        return 0


def _capabilities_of(row) -> dict:
    """从一条 model_config 里提取能力信息。

    输出形状（客户端/控制台都用这套字段名）：
        context_window / max_output_tokens / supports_images /
        supports_reasoning / supports_tools / reasoning_efforts
    """
    import json as _json

    raw = getattr(row, "upstream_metadata", None)
    md: dict = {}
    if raw:
        try:
            md = _json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:  # noqa: BLE001
            md = {}
    if not isinstance(md, dict):
        md = {}

    caps: dict = {}
    ctx = _num(md.get("maxInputTokens")) or _num(md.get("contextWindow")) \
        or _num(md.get("maxInputToken"))
    out = _num(md.get("maxOutputTokens")) or _num(md.get("maxTokens")) \
        or _num(md.get("maxOutputToken"))
    if ctx:
        caps["context_window"] = ctx
    if out:
        caps["max_output_tokens"] = out

    img = md.get("supportsImages")
    if img is None:
        img = md.get("supportImage")
    if isinstance(img, bool):
        caps["supports_images"] = img

    reason = md.get("supportsReasoning")
    if isinstance(reason, bool):
        caps["supports_reasoning"] = reason
    efforts = []
    rinfo = md.get("reasoning")
    can_disable = None
    if isinstance(rinfo, dict):
        raw_efforts = rinfo.get("supportedEfforts") or rinfo.get("efforts") or []
        if isinstance(raw_efforts, list):
            efforts = [str(x) for x in raw_efforts if str(x).strip()]
        elif isinstance(raw_efforts, str) and raw_efforts.strip():
            # 有的平台把单档写成字符串（`effort: medium`）
            efforts = [raw_efforts.strip()]
        if "canDisableThinking" in rinfo:
            can_disable = bool(rinfo.get("canDisableThinking"))
            if "supports_reasoning" not in caps:
                caps["supports_reasoning"] = True
        if "defaultEffort" in rinfo:
            caps["default_reasoning_effort"] = str(rinfo["defaultEffort"])
    # `onlyReasoning: true` 表示**不能关闭思考**，等同于 canDisableThinking=false
    if can_disable is None and isinstance(md.get("onlyReasoning"), bool):
        can_disable = not md["onlyReasoning"]
    if can_disable is not None:
        caps["can_disable_thinking"] = can_disable
    if efforts:
        caps["reasoning_efforts"] = efforts

    # ---- 兜底 0：上游自带的 tags ----
    #
    # 小浣熊这类平台（`/model_catalog`）**不返回** supportsImages /
    # supportsReasoning 布尔位，但每个模型带一组能力标签：
    #     sn-glm-5-3-flash -> [..., "vision"]          能看图
    #     sn-glm-5-3       -> [..., "reasoning"]       能思考
    # 之前完全忽略 tags，于是 DSH 的模型目录里这些模型全被当成「纯文本」，
    # 图片勾选框是灰的、推理等级也没有 —— 用户看到的「没按上游返回」。
    tags = [str(t).strip().lower() for t in (md.get("tags") or [])
            if str(t).strip()]
    if tags:
        if "supports_images" not in caps and any(t in _VISION_TAGS for t in tags):
            caps["supports_images"] = True
        if "supports_reasoning" not in caps and any(t in _REASON_TAGS for t in tags):
            caps["supports_reasoning"] = True

    tools = md.get("supportsToolCall")
    if isinstance(tools, bool):
        caps["supports_tools"] = tools

    # ---- 兜底 1：按模型名里的品牌推断 ----
    if "context_window" not in caps or "supports_images" not in caps:
        target = "%s %s" % (getattr(row, "model_id", "") or "", md.get("name") or "")
        low = target.lower()
        fallback = {}
        for brand, conf in _CAP_FALLBACK.items():
            if brand in low:
                fallback = conf
                break
        if fallback:
            caps.setdefault("context_window", fallback["context"])
            caps.setdefault("max_output_tokens", fallback["output"])
            caps.setdefault("supports_images", fallback["images"])
            caps.setdefault("supports_reasoning", fallback["reasoning"])

    # ---- 兜底 2：仍缺就填一组安全值 ----
    # 剩下的多是平台内部工具模型（`refactor_planner` / `code-review-judge`）
    # 和视频模型（`kling-video`）—— 上游根本没有能力元数据。
    # 留空会让客户端显示成灰块，不如给「纯文本 + 128K」这种保守值。
    caps.setdefault("context_window", 128000)
    caps.setdefault("max_output_tokens", 16000)
    caps.setdefault("supports_images", False)
    caps.setdefault("supports_reasoning", False)

    # ---- 最后一层：**本站手调覆盖**（每个模型自己一份） ----
    #
    # 上游目录给的是「这个模型**出厂**长什么样」；但不同账号套餐、不同网关
    # 预算下，运营会想把某个模型的上下文压小、把工具关掉、只留 low 档推理。
    # 这些是**站点策略**，不该写回 upstream_metadata（同步一刷新就被覆盖），
    # 所以单独存在 `_override` 里，优先级高于上游值、低于「不存在这个键」。
    override = md.get("_override")
    if isinstance(override, dict):
        merged = 0
        for key in ("context_window", "max_output_tokens"):
            value = override.get(key)
            if isinstance(value, (int, float)) and value > 0:
                caps[key] = int(value)
                merged += 1
        for key in ("supports_images", "supports_tools", "supports_reasoning",
                    "can_disable_thinking"):
            if isinstance(override.get(key), bool):
                caps[key] = override[key]
                merged += 1
        efforts = override.get("reasoning_efforts")
        if isinstance(efforts, list):
            caps["reasoning_efforts"] = [str(x) for x in efforts if str(x).strip()]
            merged += 1
        effort = override.get("default_reasoning_effort")
        if isinstance(effort, str) and effort.strip():
            caps["default_reasoning_effort"] = effort.strip()
            merged += 1
        if merged:
            # 让前端知道「这不是上游值，是本站调过的」
            caps["overridden"] = True
    return caps


def _caps_flat(caps: dict, display_name: str = "") -> dict:
    """把 `caps` 展开成 DSH/OpenAI 兼容客户端认的顶层字段。

    DSH 的 `discoverModels` zod schema（从 app.asar 反编译确认）：

        {
          id: string,
          name?: string,
          contextWindow?: number,       // 正整数
          maxTokens?: number,           // 正整数
          inputModalities?: ("text"|"image")[]
        }

    注意 `inputModalities` 是**字符串数组**，不是布尔；
    缺省表示「未知」，所以只在确定支持时才给 `image`。
    """
    out: dict = {}
    name = str(display_name or "").strip()
    if name:
        out["name"] = name
    ctx = caps.get("context_window")
    if isinstance(ctx, int) and ctx > 0:
        out["contextWindow"] = ctx
        # OpenRouter / vLLM / LiteLLM 生态认的是下面这几个别名。
        # DSH 只读 `contextWindow`，但别的客户端（Cherry、Lobe）读
        # `context_length` —— 多给几个键没有副作用。
        out["context_length"] = ctx
        out["max_input_tokens"] = ctx
    mt = caps.get("max_output_tokens")
    if isinstance(mt, int) and mt > 0:
        out["maxTokens"] = mt
        out["max_output_tokens"] = mt
    if "supports_images" in caps:
        mods = ["text"]
        if caps.get("supports_images"):
            mods.append("image")
        out["inputModalities"] = mods
        out["architecture"] = {"input_modalities": mods}
    efforts = caps.get("reasoning_efforts")
    if isinstance(efforts, list) and efforts:
        out["reasoningEfforts"] = efforts
    elif caps.get("supports_reasoning"):
        # 上游没公布具体档位、但确实支持推理时，按模型名给一组**该系列
        # 真实存在**的档位。
        #
        # 不能一律给 `["low","medium","high"]`：
        #   · DeepSeek V4.1 上游给的是 `["low","high","max"]`（有 max 无 medium）
        #   · DeepSeek V4    上游给的是 `["high","xhigh"]`
        # 给错档位名，客户端选了它就在**本地**拦截，报
        # `UNSUPPORTED_REASONING_EFFORT`，请求根本发不到网关。
        out["reasoningEfforts"] = _default_efforts_for(name)
    # 默认档位 / 能否关闭思考：客户端用它们决定「推理等级」开关的初值
    default_effort = caps.get("default_reasoning_effort")
    if isinstance(default_effort, str) and default_effort:
        out["defaultReasoningEffort"] = default_effort
    if isinstance(caps.get("can_disable_thinking"), bool):
        out["canDisableThinking"] = caps["can_disable_thinking"]
    return out


def _default_efforts_for(name: str) -> list[str]:
    """按模型名给一组合理的推理档位（上游没公布时的兜底）。

    取值依据：同系列模型在**有元数据平台上**的真实 `supportedEfforts`。
    """
    key = str(name or "").lower()
    if "deepseek" in key:
        if "v4.1" in key:
            # WorkBuddy / Trae 的 v4.1 上游真实值就是 low/high/max
            return ["low", "high", "max"]
        if "v4" in key:
            # v4-flash / v4-pro 上游真实值 high/xhigh。
            # **额外补 max**：上游接受 max（映射到最高档），
            # 而我们没有该平台的档位元数据，多给一个比少给安全 ——
            # 少给会被客户端在本地拦掉，多给了上游自己会处理。
            return ["high", "xhigh", "max"]
        # R1 / V3 这类老模型上游不认 effort，给最小集合避免误拦
        return ["low", "high"]
    if "glm" in key or "kimi" in key or "qwen" in key or "minimax" in key:
        return ["low", "medium", "high"]
    if "claude" in key or "gpt" in key or "gemini" in key:
        return ["low", "medium", "high"]
    return ["low", "medium", "high"]


def slugify_model_id(name: str) -> str:
    """把任意模型名压成规范的调用 id：小写 + 连字符 + 纯 ASCII。

    `/v1/models` 的 `id` 是**调用标识**，不是展示名。规范形态应该是
    `deepseek-v4.1-flash`、`kimi-k3.1-pro` 这样：
      · 全小写
      · 只保留 `[a-z0-9.-]`，其余（空格、括号、中文、下划线）转 `-`
      · 连续 `-` 合并、首尾不留 `-`

    例：
        `DeepSeek V4.1 Flash(x2.0)`      -> `deepseek-v4.1-flash-x2.0`
        `Kimi k2.6 （x6.5）`             -> `kimi-k2.6-x6.5`
        `Doubao_1_5_thinking_pro`        -> `doubao-1-5-thinking-pro`
        `glm-5.3`                        -> `glm-5.3`（已经规范，原样）

    入参带 `:intl` / `:cn` 时区后缀会被保留（`xxx:intl`），
    因为调度层靠它区分国际/国内。
    """
    import re as _re

    text = str(name or "").strip()
    if not text:
        return ""
    realm = ""
    if ":" in text:
        head, tail = text.rsplit(":", 1)
        if tail.lower() in ("cn", "intl"):
            text, realm = head, tail.lower()
    # 1) 去掉括号里的补充说明：`x2.0` / `x6.5` 是**倍率标记**，
    #    不是模型名的一部分；`(Doubao-Seed-2.1-Turbo)` 只是别名。
    #    `Seed-2.1-Turbo (Doubao-Seed-2.1-Turbo)` 应该压成 `seed-2.1-turbo`。
    text = _re.sub(r"[(（][^)）]*[)）]", "", text)
    # 2) 去掉尾部孤立的倍率标记（`x2.0` / `x0.8` / `x6.5`）
    text = _re.sub(r"\s*x\d+(?:\.\d+)?\s*$", "", text, flags=_re.I)
    # 3) 非 ASCII（中文、全角符号）一律当分隔符
    text = _re.sub(r"[^A-Za-z0-9.\-]+", "-", text)
    text = _re.sub(r"-{2,}", "-", text).strip("-.").lower()
    if not text:
        return ""
    return "%s:%s" % (text, realm) if realm else text


#: 缩写 id -> 真实模型名的映射。
#:
#: 上游有很多平台用 `dfmodel` / `kmodel_latest` 这种内部缩写当模型 id，
#: 客户端界面上只显示 id，用户根本看不出是哪个模型。这里把常见的缩写
#: 换成真实模型名，让 `/v1/models` 返回可读的调用名。
#:
#: **只映射确实看不懂的缩写**，`hy3` / `glm-5.3` 这类本身已可读的不动，
#: 避免映射后重名（`hy3` 和 `hy3-x` 的显示名都是 `Hy3`）。
MODEL_NAME_MAP: dict[str, dict[str, str]] = {
    "qoder": {
        "auto": "auto",
        "dfmodel": "deepseek-flash",
        "dmodel": "deepseek-v4-pro",
        "gfmodel": "glm-5.3-flash",
        # `gmodel` / `gmodel_latest` 是**两条不同产品线**（5.3 与 5.4），
        # 不能共用一个可读名，否则归一后会被聚成同一组。
        "gmodel": "glm-5.3",
        "gmodel_latest": "glm-5.4",
        "jmodel": "step-5-preview",
        "kmodel": "kimi-k2.8-preview",
        "kmodel_latest": "kimi-k3.1-pro",
        "mmodel": "minimax-m3.1-flash",
        "qfmodel": "qwen3.8-flash",
        "qmodel_38max": "qwen3.8-max",
        # 2026-11-26 新增：上游把 `qmodel_latest` 换成了 Qwen4-Max，
        # 但映射表没跟着加 —— `/v1/models` 于是把裸 id 当可读名下发
        # （`qmodel-latest-qoder`），客户端里看到的是一串密码。
        "qmodel_latest": "qwen4-max",
    },
    # 腾讯 Marvis：上游只认**槽位名**（`main-auto`），但对外要展示可读模型名。
    # 这张表是「槽位 → 可读名」；反查由 `upstream_of_in_platform` 负责
    # （它本来就支持双向查，见该函数注释）。
    "marvis": {
        "main-auto": "deepseek-v4.1-flash",
        "deepseek-v4-pro-external": "deepseek-v4-pro",
        "hy3-preview-agent": "deepseek-v4-flash",
        "hy3-preview-agent-real": "hy3",
        "hunyuan-turbos-vision": "hunyuan-vision-2.0",
    },
}


def readable_model_id(storage: str, model_id: str) -> str:
    """把上游缩写 id 换成真实模型名（查不到就原样返回）。

    `storage` 是落库平台（`qoder`），不是带区的 id。
    """
    base = str(model_id or "")
    bare = base.split(":")[0] if ":" in base else base
    table = MODEL_NAME_MAP.get(str(storage or "").lower())
    if not table:
        return base
    mapped = table.get(bare) or table.get(bare.lower())
    return mapped or base


def _realm_platform_id(storage: str, realm: str) -> str:
    """把「storage + 区」还原成对外平台 id。

    `qoder` + `intl` -> `qoder-intl`；`trae` + `cn` -> `trae-cn`；
    找不到就退回 storage 本身。
    """
    from admin.platform import registry

    storage = str(storage or "").lower()
    realm = str(realm or "").lower()
    for spec in registry.all_platforms():
        if str(spec.storage()).lower() == storage and (spec.realm or "") == realm:
            return spec.id
    return storage


def _storage_realms() -> dict[str, list[str]]:
    """每个 storage 有哪些区（`{'qoder': ['intl','cn'], 'trae': ['intl','cn']}`）。

    **必须自己确保平台已加载**：服务启动早期 `load_platforms()` 可能还没跑，
    此时 registry 里只有默认平台，`_entry_targets` 会把 qoder 当成单区 →
    国际版整个消失。
    """
    from admin.platform import registry

    try:
        from admin.platform.loader import load_platforms

        load_platforms()
    except Exception:  # noqa: BLE001 - 加载失败按现有 registry 处理
        pass

    out: dict[str, list[str]] = {}
    for spec in registry.all_platforms():
        key = str(spec.storage()).lower()
        realm = spec.realm or ""
        out.setdefault(key, [])
        if realm not in out[key]:
            out[key].append(realm)
    return out


def _entry_targets(row: dict) -> list[tuple[str, str]]:
    """一条 model_configs 记录应该映射到哪些 `(platform_id, realm)`。

    三种情况：
      1. 模型串自带 `:intl`  -> 只对应国际区
      2. storage 只有一个区    -> 就是它
      3. storage 有多个区、模型串没后缀（Qoder 的 dfmodel）
         -> **展开成每个区一条**，这样国内版和国际版都能在列表里看到
    """
    storage = str(row["platform"] or "").lower()
    model_id = str(row["model_id"] or "")
    suffix = model_id.rsplit(":", 1)[-1].lower() if ":" in model_id else ""
    realms = _storage_realms().get(storage) or [""]

    if suffix in ("cn", "intl"):
        return [(_realm_platform_id(storage, suffix), suffix)]
    # 单区平台：**不要给 realm 值**，否则前端会给模型 id 加 `:cn` 后缀
    # （Loomy 只有国内一个区，`spark-x2.6:cn` 这种名字既多余又容易被误当成上游 id）
    if len(realms) <= 1:
        return [(_realm_platform_id(storage, realms[0] if realms else ""), "")]

    # 有多个区、且模型串没后缀 —— 要区分两种情况：
    #   a) 该 storage 的模型表**确实分两套**（Trae：国内有 `xxx`，国际有 `xxx:intl`）
    #      -> 无后缀这条只属于国内，不要再复制到国际
    #   b) 模型表**只有一份**（Qoder：国内国际共用 `dfmodel`）
    #      -> 展开成每个区一条
    # 判断是否有 `xxx:intl` 孪生记录（由调用方通过 `_has_intl_twin` 预先算好）
    if row.get("_has_intl_twin"):
        return [(_realm_platform_id(storage, "cn"), "cn")]

    return [(_realm_platform_id(storage, r), r) for r in realms]


def is_native_model_id(storage: str, name: str, db=None) -> bool:
    """这个名字是不是该平台 `model_configs` 里**已经存在的 model_id**。

    ## 为什么需要它（2026-11-15 线上 404）

    `alias_to_upstream()` 会把「可读名」改写成「上游缩写」
    （`deepseek-flash-qoder` -> `dfmodel`）。但平台之间的约定**并不统一**：

      * Qoder 的配置 id 是缩写（`dfmodel`），可读名只是展示 —— 必须改写；
      * 腾讯 Marvis 的配置 id **就是可读名**（`deepseek-v4.1-flash`），
        槽位名（`main-auto`）只在上游协议里用，由网关自己换算。

    一律改写就会出问题：Marvis 收到 `deepseek-v4.1-flash-marvis`，
    dispatch 先把名字改成 `main-auto`，紧接着按 `model_configs` 校验归属 ——
    清单里只有 `deepseek-v4.1-flash`，`main-auto` 判成「不属于该平台」→ **404**。

    判定只看原生 `model_id`（大小写不敏感），**不看 `readable`**：
    若按可读名匹配，Qoder 的 `deepseek-flash` 会被误判成原生 id 而跳过改写，
    结果把可读名发给上游 → 400。
    """
    target = str(name or "").strip().lower()
    if not target:
        return False
    store = str(storage or "").strip().lower()
    if not store:
        return False
    now = time.time()
    cache = _native_cache
    if (cache.get("at") and now - cache["at"] < _NATIVE_TTL):
        return target in (cache.get("ids") or {}).get(store, set())
    try:
        # ⚠️ `ModelConfig` 在本模块是**函数内局部导入**的，模块顶层没有它 ——
        # 这里必须自己导入一次，否则 NameError 会被下面的 except 吞掉，
        # 整个函数永远返回 False（防护形同虚设，2026-11-15 本地自测发现）。
        from admin.models import ModelConfig

        own_db = db is None
        if own_db:
            from admin.db import SessionLocal

            db = SessionLocal()
        try:
            rows = (db.query(ModelConfig.platform, ModelConfig.model_id).all())
        finally:
            if own_db:
                db.close()
    except Exception:  # noqa: BLE001 - 查不到就当「不是原生」（保持旧行为）
        logger.warning("is_native_model_id 查询失败 storage=%s", storage, exc_info=True)
        return False
    ids: dict[str, set[str]] = {}
    for platform, model_id in rows:
        key = str(platform or "").lower()
        value = str(model_id or "").strip().lower()
        if key and value:
            ids.setdefault(key, set()).add(value)
    _native_cache.update({"at": now, "ids": ids})
    return target in ids.get(store, set())


#: `is_native_model_id` 的缓存（10 秒）。热路径每次请求都会问一遍，
#: 而 `model_configs` 只在同步/编辑时才变。
_NATIVE_TTL = 10.0
_native_cache: dict = {"at": 0.0, "ids": {}}


def _drop_retired_rows(rows):
    """过滤掉**平台已经从代码里删掉**的模型行。

    2026-11-15 豆包网关整体删除，但 `model_configs` 里还留着它的模型行；
    照原样列进 `/v1/models`，客户端会选到「必然 404」的模型。
    判定条件两个都要满足：平台在下线名单里，且注册表里真的查不到它
    （万一将来重建平台，清单会自己恢复，不需要改这里）。
    """
    try:
        from admin.platform import dispatch as _dispatch
        from admin.platform import registry as _registry

        retired = set(_dispatch.RETIRED_PLATFORM_PREFIXES.values())
    except Exception:  # noqa: BLE001 - 取不到名单就不过滤（宁多不漏）
        return rows
    if not retired:
        return rows
    kept = []
    for row in rows:
        platform = str(getattr(row, "platform", "") or "").lower()
        if platform in retired and _registry.get(platform) is None:
            continue
        kept.append(row)
    return kept


def _credits_label(mult, raw: str = "") -> str:
    """信用倍率标签（`x0.11`），只出现在 `?detail=1` 的控制台视图里。

    为什么要有这个字符串：Go 版网关的 `/v1/models` 本来就带 `credits`
    （客户端里的模型名长这样：`[网关] Deepseek-V4.1-Flash · x0.11`），
    WorkDaddy 的「注册模型」面板既按它渲染倍率徽章，也按它拼 models.json
    的模型名。迁到 MiraiHub 后这个字段整个消失 —— 面板上倍率那一列空白，
    上下文/能力也全成了 0（形状对不上），点「应用」还会把好条目写坏。

    优先用 `credits_raw`（同步时上游给的原始串），否则按数值格式化。
    `0` = 免费、负数 = 无倍率概念（按 token 计量），都不给标签。
    """
    text = " ".join(str(raw or "").split())
    if text:
        # `x2.20 credits` 这类带后缀的原始串只取倍率本身
        head = text.split(" ")[0].rstrip(",;、")
        if head[:1].lower() == "x" and len(head) > 1:
            return head.lower()
    try:
        value = float(mult)
    except (TypeError, ValueError):
        return ""
    if value > 0:
        return "x%g" % value
    if value < 0:
        # 负数 = 无倍率概念（图片/视频/Loomy 这类按上游实际用量计费）
        return "按量"
    return ""


def _merge_caps(items) -> dict:
    """组内成员的能力**逐键**合并：先到先得，只把缺的键从后面的成员补上。

    为什么不「整条取第一条有数据的」：跨平台同名模型里，metadata 残缺的平台
    排在前面时会把整份 caps 定死 —— 实测 marvis 的 `main-auto` 没有
    `supports_tools`，聚合条目就丢了这个键，客户端据此认为模型不支持工具调用。
    逐键合并保持原有取值优先级，只补齐空缺。
    """
    merged: dict = {}
    for it in items:
        caps = it.get("caps")
        if not isinstance(caps, dict):
            continue
        for key, value in caps.items():
            merged.setdefault(key, value)
    return merged


def _best_credits(items) -> str:
    """聚合视图的倍率标签：取组内「最贵」那一项的标签。

    正倍率优先（有正面倍率说明真按倍率计费），负数（无倍率概念）只在
    全组都没有正倍率时才用。标签优先复用该项同步来的原始串（`x0.50`），
    这样和 Go 版网关下发的字符串一模一样。
    """
    best_rank = None
    best_item = None
    for it in items:
        mult = it.get("multiplier")
        if not isinstance(mult, (int, float)):
            continue
        value = float(mult)
        rank = (1, value) if value > 0 else (0, value)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_item = it
    if best_item is None:
        return ""
    return str(best_item.get("credits") or "") or _credits_label(best_item.get("multiplier"))


def build_payload(db, *, aggregate_only: bool = False,
                  group_id: int = 0) -> dict:
    """模型清单（OpenAI `/v1/models` 形状）。

    `aggregate_only=True`：同一模型跨平台只出一条，落点交给网关调度。
    `aggregate_only=False`：每平台每区一条，多平台同名带 `-平台名` 后缀。

    ## `group_id`：分组限制（2026-10-31 修复）

    绑定了分组的 API Key **只能看到分组内的模型**。之前这里完全没有
    `group_id` 参数 —— 于是分组 Key 请求 `/v1/models` 拿到全量 54 个，
    而真正调用时网关又会用 `model_not_in_group` 拦掉，
    表现为「客户端里能选、一发就 403」，用户完全没法判断能用哪些。

    实测：某分组只允许 4 个模型，`/v1/models` 返回 54 个（越权 50 个）。

    过滤放在**入口**（SQL 的 where）而不是出口，避免把不该给的模型
    先算出来再丢弃。
    """
    from admin.model_alias import canonical_key, model_display
    from admin.models import ModelConfig
    from admin.platform import model_suffix

    now = time.time()
    # 分组限制：**先**读真实成员，同一个集合既用于 SQL 过滤也参与缓存校验。
    # 不能指望 _signature() 感知成员变化：成员表是 delete+insert，sqlite 会复用
    # 被删行的 rowid，分组名/备注不变时聚合值全都不变 —— 没处理这次改动的
    # worker 会一直命中旧清单。用**裸成员**（组内 id）而不是
    # effective_group_models：后者为了和「启用」求交要物化全部 ModelConfig，
    # 而下面的查询本来就带 enabled == 1，求交是重复劳动。
    allowed_ids = None
    if group_id:
        try:
            from admin.routers.groups import group_models

            allowed_ids = frozenset(group_models(db, int(group_id)))
        except Exception:  # noqa: BLE001 - 受限清单的成员读不到：fail closed
            logger.warning("分组 %s 成员读取失败，按空清单返回且不写缓存", group_id,
                           exc_info=True)
            return {"object": "list", "data": []}

    # 结构性身份：元组 + frozenset，不做字符串拼接（模型 id 里可能有逗号，
    # "a,b" 与 {"a","b"} 拼出来一模一样）。
    signature = (_signature(db), allowed_ids)
    # 缓存 key 必须带分组：否则第一个请求的过滤结果会被所有分组复用
    slot_key = ("agg" if aggregate_only else "full") + (":g%d" % group_id
                                                        if group_id else "")
    # **只读本 slot 的 at/signature**：别的 view 何时刷新与这里无关。
    entry = _cache.get(slot_key)
    if (isinstance(entry, dict) and entry.get("payload") is not None
            and entry.get("signature") == signature
            and now - float(entry.get("at") or 0.0) < _TTL):
        return entry["payload"]

    query = (db.query(ModelConfig)
             .filter(ModelConfig.enabled == 1))
    # 分组限制：只在 SQL 层收窄，后续逻辑完全不变；成员集合复用上面那份
    if allowed_ids is not None:
        if not allowed_ids:
            # 分组存在但一个可用模型都没有 -> 明确返回空清单，
            # 而不是退化成「全量」（那正是越权的成因）。
            empty = {"object": "list", "data": []}
            _store(slot_key, empty, now, signature)
            return empty
        query = query.filter(ModelConfig.model_id.in_(sorted(allowed_ids)))

    rows = query.order_by(ModelConfig.platform.asc(),
                          ModelConfig.model_id.asc()).all()
    rows = _drop_retired_rows(rows)

    # 先算出「哪些 (storage, model_id) 存在 :intl 孪生」——
    # 有孪生说明这个平台**分两套模型表**（Trae），无孪生是共用一份（Qoder）。
    # 注意 `mid[:-5]` 去掉的是 `:intl`（5 个字符）
    twins = {(str(r.platform or "").lower(), str(r.model_id or "")[:-5])
             for r in rows if str(r.model_id or "").endswith(":intl")}

    # 先把每条记录展开成 (platform_id, realm, model_id, display)
    expanded: list[dict] = []
    for row in rows:
        storage = str(row.platform or "").lower()
        if not storage:
            continue
        display = model_display(getattr(row, "upstream_metadata", None))
        mid = str(row.model_id or "")
        # **可读名**（2026-11-15）：Marvis 的 model_id 是上游槽位名
        # （`main-auto`），对外必须换成真实模型名（`deepseek-v4.1-flash`）。
        # 它同时决定三件事：跨平台分组、`/v1/models` 的 id、要不要加平台后缀。
        readable = readable_model_id(storage, mid) or mid
        for pid, realm in _entry_targets({
                "platform": storage, "model_id": mid,
                "_has_intl_twin": (storage, mid) in twins}):
            expanded.append({
                "platform": pid,
                "storage": storage,
                "realm": realm,
                "model_id": str(row.model_id or ""),
                "readable": readable,
                # display 只在有官方展示名时才用；没有就退回可读名
                # （否则槽位名会被当成展示名，卡片上又是 `main-auto`）
                "display": display or readable,
                # 信用倍率：`credits_raw` 是管理员同步时上游给的原始串
                # （`x0.11` / `x2.20 credits`），没有就按数值格式化。
                # 只给 `?detail=1` 的控制台视图用 —— 严格视图会被
                # `to_openai_strict` 的白名单裁掉，客户端拿到的形状不变。
                "credits": _credits_label(getattr(row, "credit_multiplier", None),
                                          getattr(row, "credits_raw", "")),
                "multiplier": getattr(row, "credit_multiplier", None),
                # 能力信息（上下文/输出/图片/推理）来自上游 metadata，
                # 之前完全没输出，客户端只能看到模型名 —— 于是所有模型
                # 都显示成「文本 / 256K / 不支持推理」。
                "caps": _capabilities_of(row),
            })

    # 按归一 key 分组（用于判断「是否跨平台同名」）
    #
    # ⚠️ key 必须用**可读名**算：Marvis 存的是槽位名 `main-auto`，
    # 用它的 key（`mainauto`）会自成一组，于是 `multi=False`、
    # 不加平台后缀 —— 结果就是截图上那条孤零零的 `deepseek-v4.1-flash`，
    # 和别的平台的 `deepseek-v4.1-flash-loomy` 并不了列。
    groups: dict[str, list[dict]] = {}
    for item in expanded:
        key = (canonical_key(item["readable"] or item["model_id"], item["display"])
               or item["readable"] or item["model_id"])
        groups.setdefault(key, []).append(item)

    entries: list[dict] = []
    seen: set[str] = set()

    if aggregate_only:
        for key_, members in groups.items():
            by_platform: dict[str, dict] = {}
            for item in members:
                by_platform.setdefault(item["platform"], item)
            head = next(iter(by_platform.values()))
            # 聚合视图的 id 也用**可读名**（`deepseek-v4.1-flash`），
            # 不能用 `model_id`（Marvis 那边是槽位名 `main-auto`）。
            agg_id = slugify_model_id(head["readable"] or head["model_id"])
            if not agg_id or agg_id in seen:
                continue
            seen.add(agg_id)
            entries.append({
                "id": agg_id,
                "object": "model",
                "created": 0,
                "owned_by": "gateway",
                "platform": "",
                "platform_label": "自动调度",
                "base_model": head["model_id"],
                "display_name": head["display"],
                "platforms": sorted(by_platform.keys()),
                # 聚合视图一条代表多个平台，倍率取「最贵的那个」——
                # 调度落到哪个平台不由调用方决定，取最小值会低估成本。
                "credits": _best_credits(by_platform.values()),
                # 能力信息：组内**逐键**取第一个有值的（不是「整条取第一条」）——
                # 原来整条取会让 marvis 这种 metadata 残缺的平台把 `supports_tools`
                # 一起吞掉，聚合条目于是变成「不支持工具调用」，客户端注册后
                # 整个 agent 都用不了工具。
                **({"caps": _merge_caps(by_platform.values())} if any(
                    it.get("caps") for it in by_platform.values()) else {}),
                **_caps_flat(_merge_caps(by_platform.values()), head["display"]),
            })
    else:
        for key_, members in groups.items():
            by_platform = {}
            for item in members:
                by_platform.setdefault(item["platform"], item)
            multi = len(by_platform) > 1
            for pid, item in by_platform.items():
                # 先把缩写换成真实模型名 → 加平台后缀 → 压成规范 id
                base_id = readable_model_id(item["storage"], item["model_id"])
                raw_id = (model_suffix.apply(pid, base_id)
                          if multi else base_id)
                model_id = slugify_model_id(raw_id) or slugify_model_id(base_id)
                display_id = "%s%s%s" % (
                    item["model_id"], ":" + item["realm"] if item["realm"] else "",
                    "|" + pid)
                uniq = model_id + "|" + pid
                if uniq in seen:
                    continue
                seen.add(uniq)
                spec = None
                try:
                    from admin.platform import registry

                    spec = registry.get(pid)
                except Exception:  # noqa: BLE001
                    pass
                # `display_name` 追加平台名：六个平台可能同名同显示名
                # （Qoder 国内外都是 `DeepSeek-Flash`），不写平台就分不清。
                label = spec.label if spec else pid
                display_name = item["display"]
                if label and label not in display_name:
                    display_name = "%s · %s" % (display_name, label)
                entries.append({
                    "id": model_id,
                    "object": "model",
                    "created": 0,
                    "owned_by": pid,
                    "platform": pid,
                    "platform_label": label,
                    "realm": item["realm"],
                    "base_model": item["model_id"],
                    "display_name": display_name,
                    # 信用倍率 / 数值倍率（仅 `?detail=1` 可见；供 WorkDaddy
                    # 「注册模型」面板显示「消耗倍率」徽章）
                    "credits": item.get("credits") or _credits_label(item.get("multiplier")),
                    "credit_multiplier": item.get("multiplier"),
                    # 上下文 / 输出 / 图片 / 推理 —— 客户端靠这些决定
                    # 「能不能传图」「推理等级面板要不要显示」。
                    "caps": item.get("caps") or {},
                    # **DSH / OpenAI 兼容客户端认的是这几个 camelCase 顶层字段**：
                    # DSH 反编译确认（app.asar `discoverModels` 的 zod schema）：
                    #   { id, name?, contextWindow?, maxTokens?, inputModalities? }
                    # 只放在 `caps` 里它读不到，界面上就是灰块。
                    **_caps_flat(item.get("caps") or {}, display_name),
                })

    entries.sort(key=lambda e: (e["owned_by"], e["id"]))
    payload = {"object": "list", "data": entries}
    _store(slot_key, payload, now, signature)
    return payload


def _canonical_of(storage: str, name: str) -> str:
    """问平台「这个名字规范成什么」（没有钩子返回空串）。

    约定：平台包可提供 `core.endpoints.canonical_model_id(str) -> str`。
    目前只有 Marvis 实现（槽位名 / 上游真实名 / 可读名 三者归一）。
    别的平台没有这个钩子，返回空串 → 调用方退回原来的精确匹配，行为不变。
    """
    store = str(storage or "").strip().lower()
    text = str(name or "").strip()
    if not store or not text:
        return ""
    try:
        mod = __import__("admin.platform.%s.core.endpoints" % store,
                         fromlist=["canonical_model_id"])
        fn = getattr(mod, "canonical_model_id", None)
        if callable(fn):
            return str(fn(text) or "")
    except Exception:  # noqa: BLE001 - 平台没有这个钩子 / 导入失败
        return ""
    return ""


def platform_of_model(name: str, db=None) -> str:
    """查一个模型名归属哪个平台（返回**平台 id**，查不到返回空串）。

    用途：客户端发来的名字没有平台后缀、但其实是某平台专属模型时，
    dispatch 靠它把请求改道到正确的平台网关，而不是交给主应用报 400。

    匹配顺序：
      1. 精确命中某条 model_config 的 slug
      2. 命中缩写映射后的可读名
      3. **平台自己认得的其它写法**（槽位名 / 上游真实名）
    """
    target = str(name or "").strip().lower()
    if not target:
        return ""
    own_db = db is None
    try:
        if own_db:
            from admin.db import SessionLocal

            db = SessionLocal()
        from admin.models import ModelConfig

        rows = db.query(ModelConfig).filter(ModelConfig.enabled == 1).all()
        for row in rows:
            raw = str(row.model_id or "")
            if not raw:
                continue
            storage = str(row.platform or "").lower()
            candidates = {
                raw.lower(),
                slugify_model_id(raw),
                slugify_model_id(readable_model_id(storage, raw)),
            }
            # 平台自报的**规范名**（Marvis：槽位 `main-auto` 与上游真实名
            # `deepseek-v4-1-flash-261017` 都归一到同一个槽位）。不加这一层，
            # 客户端裸写 `main-auto`（早期文档里的调用名）会被判「不属于任何
            # 平台」，落到默认平台后由主应用回 400（2026-11-15 线上实测）。
            canon_target = _canonical_of(storage, target)
            if canon_target:
                canon_row = _canonical_of(storage, raw)
                if canon_row and canon_target == canon_row:
                    target_matched = True
                else:
                    target_matched = target in candidates
            else:
                target_matched = target in candidates
            if not target_matched:
                continue
            # 该 storage 有多个区时无法确定是哪个区 —— 交给后缀，
            # 这里只处理单区或默认区
            realms = _storage_realms().get(storage) or [""]
            realm = "cn" if len(realms) > 1 else (realms[0] if realms else "")
            pid = _realm_platform_id(storage, realm)
            return pid or storage
        return ""
    except Exception:  # noqa: BLE001
        logger.debug("platform_of_model 失败 name=%s", name, exc_info=True)
        return ""
    finally:
        if own_db and db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def upstream_of_in_platform(slug: str, storage: str, db=None) -> str:
    """把「某个平台的名字」还原成**该平台自己的真实 model_id**。

    与 `upstream_of()` 的区别（这就是「同名冲突」的修法）：

        glm-5.3-flash   在 WorkBuddy 叫 `glm-5.3-flash`
                        在 Loomy 叫 `GLM-5.3-Flash`
                        在 Trae  叫 `glm-5.3-flash`

    `/v1/models` 为了跨平台一致，对外统一发小写 slug + 平台后缀
    （`glm-5.3-flash-loomy`）。但上游只认自己的写法 —— 把 slug 原样
    发给 Loomy 就是「模型不存在」。而 `upstream_of()` 是**全局**扫描、
    不区分平台，同名时可能返回别家的拼法，同样会 400。

    所以：平台确定之后，必须按 `(platform, model)` 收窄再还原。
    找不到就原样返回（让上游自己报错，别悄悄换成别的模型）。
    """
    target = str(slug or "").strip().lower()
    store = str(storage or "").strip().lower()
    if not target or not store:
        return ""
    own_db = db is None
    try:
        if own_db:
            from admin.db import SessionLocal

            db = SessionLocal()
        from sqlalchemy import func as _sql_func

        from admin.models import ModelConfig

        rows = (db.query(ModelConfig)
                .filter(ModelConfig.enabled == 1,
                        _sql_func.lower(ModelConfig.platform) == store)
                .all())
        # 1) 完全同名（大小写不敏感）—— 最常见，直接命中
        for row in rows:
            raw = str(row.model_id or "")
            if raw and raw.lower() == target:
                return raw
        # 2) slug 归一后相同（`GLM-5.3-Flash` <-> `glm53flash`）
        for row in rows:
            raw = str(row.model_id or "")
            if not raw:
                continue
            if slugify_model_id(raw) == target:
                return raw
            if slugify_model_id(raw) == slugify_model_id(target):
                return raw
        return ""
    except Exception:  # noqa: BLE001
        logger.debug("平台内模型还原失败 storage=%s slug=%s", store, slug, exc_info=True)
        return ""
    finally:
        if own_db and db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def upstream_of(slug: str, db=None) -> str:
    """把规范 id 还原成**上游真实 id**。

    `/v1/models` 对外给的是 slug（`deepseek-v4-flash`），但上游只认
    自己的 id（`DeepSeek-V4-Flash` / `dfmodel`）。转发前必须换回来，
    否则上游一律 400「模型不存在」。

    实现：遍历已启用的 model_configs，对每条算出它的 slug，命中即返回原 id。
    这是 O(n) 扫描，但 n 只有一百多、且结果会被 dispatch 层的
    `_model_id_for` 缓存，实测无压力。
    """
    target = str(slug or "").strip().lower()
    if not target:
        return ""
    own_db = db is None
    try:
        if own_db:
            from admin.db import SessionLocal

            db = SessionLocal()
        from admin.models import ModelConfig

        rows = db.query(ModelConfig).filter(ModelConfig.enabled == 1).all()
        # 第一轮：**精确 model_id 优先**（2026-11-22 线上故障修复）。
        #
        # 原实现把「精确 id」「归一 slug」「可读名还原」塞在同一个循环里，
        # 谁先被扫到就返回。结果 marvis 的槽位行 `main-auto` —— 它的
        # readable_model_id('marvis','main-auto') 正是 `deepseek-v4.1-flash` ——
        # 抢在 workbuddy 的真实 id `deepseek-v4.1-flash` 之前命中，返回
        # `main-auto`。这个值随后被写进请求体发给 workbuddy 上游，上游回
        # 11102「model [main-auto] service info not found」，网关再把
        # (账号 × main-auto) 记成 model_block 冷却，整个 workbuddy 池瞬间
        # 变成 no_account（账号本身完全正常，余额/状态都没问题）。
        #
        # 名字本身就对得上时没有任何理由改写，所以精确匹配必须先扫一轮。
        for row in rows:
            raw = str(row.model_id or "")
            if raw and raw.lower() == target:
                return raw
        for row in rows:
            raw = str(row.model_id or "")
            if not raw:
                continue
            if slugify_model_id(raw) == target:
                return raw
            # 缩写映射后的名字也要能命中（`deepseek-flash` -> `dfmodel`）
            storage = str(row.platform or "").lower()
            readable = readable_model_id(storage, raw)
            if slugify_model_id(readable) == target:
                return raw
        return ""
    except Exception:  # noqa: BLE001
        logger.debug("slug 还原上游 id 失败 target=%s", slug, exc_info=True)
        return ""
    finally:
        if own_db and db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


#: `/v1/models` 除 `id/object/created` 外**额外放行**的键。
#:
#: 这份名单就是 DSH `discoverModels` zod schema 认的字段（外加两个推理相关
#: 扩展）。**增删这里的每一条都要同步 skill 文档 §4.4 与 check_hotpath.py**，
#: 否则会出现「代码下发但文档说没有」或反过来的偏差。
_STRICT_EXTRA_KEYS = ("name", "contextWindow", "maxTokens",
                      "inputModalities", "reasoningEfforts",
                      "defaultReasoningEffort", "canDisableThinking")


def to_openai_strict(payload: dict, readable: bool = True) -> dict:
    """裁成 `/v1/models` 对外形状（白名单，不放行任意键）。

    有些客户端（Rust 的 serde、Go 的 strict struct）遇到未知字段会直接
    `error decoding response body`，所以这里**白名单**放行：

        id / object / created
        name / contextWindow / maxTokens / inputModalities
        reasoningEfforts / defaultReasoningEffort / canDisableThinking

    前三个是 OpenAI 标准字段，后七个是 DSH `discoverModels` 的 zod schema
    认的扩展字段（见 PROTOCOL-ROUTING-CACHE.md §4.4）。

    ⚠️ `_caps_flat()` 还会产出 OpenRouter 别名（`context_length` /
    `max_output_tokens` / `architecture`），**这里故意不放行** ——
    那些键只在内部 payload（管理端聚合视图）里用。
    要对外也下发就改下面 `_STRICT_KEYS`，但先确认目标客户端不会因未知键报错。

    `readable=True` 时 `id` 用**可读名字**（`DeepSeek-Flash · Qoder 中国版`）
    而不是上游原始 id（`dfmodel-qoder`）。
    """
    out = []
    seen: set[str] = set()
    for item in payload.get("data") or []:
        mid = str(item.get("id") or "")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        # **只用 `id`，不要用 display_name**：
        # display_name 是给人看的（`DeepSeek V4.1 Flash(x2.0)`、
        # `Kimi k2.6 （x6.5）`），带空格、括号、中文，既不能当调用名，
        # 也会让客户端拼出 `模型 'DeepSeek-Flash · Qoder 中国版' 不存在`。
        # 可读性已经在 `id` 里做好了（`deepseek-flash-qoder`）。
        model_id = mid
        if model_id in seen and model_id != mid:
            # 极少见：两个不同 id 撞同一个显示名 —— 加 id 尾巴区分
            model_id = "%s (%s)" % (model_id, mid)
            if model_id in seen:
                continue
        seen.add(model_id)
        entry = {
            "id": model_id,
            "object": "model",
            "created": 0,
        }
        # **能力字段必须带上**：DSH 的 `discoverModels` 从这些顶层
        # camelCase 字段读上下文/输出/输入类型，读不到就显示成
        # 「256K / 32K / 纯文本 / 不支持推理」的灰块。
        # 这些字段都是 OpenAI 生态的常见扩展（vLLM / LiteLLM 也这么发），
        # 严格解析的客户端会忽略未知键，不会因此报错。
        for key in _STRICT_EXTRA_KEYS:
            val = item.get(key)
            if val not in (None, "", [], {}):
                entry[key] = val
        out.append(entry)
    return {"object": "list", "data": out}


def _store(slot: str, payload: dict, now: float, signature: tuple) -> None:
    """写入**本 slot 自己**的缓存条目（view/分组互不覆盖，也不共享时间戳）。

    关键点：这里**只**更新 slot 的 at/signature —— 全局刷新时间戳会让
    另一个早已过期的 slot 被误判成新鲜（旧清单续命）。
    """
    _cache[slot] = {"payload": payload, "at": now, "signature": signature}


def invalidate() -> None:
    """模型配置变化后调用：清空所有 slot（每个 view/分组都必须重建）。"""
    _cache.clear()
