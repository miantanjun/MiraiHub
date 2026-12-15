"""Bohrium（玻尔·科学空间 / SciX）上游端点与请求头。

## 真正的上游：模型网关（OpenAI 原生，46 个模型）

    模型网关   https://open.bohrium.com/openapi/model-gateway/v1
               Authorization: Bearer cpa_…        ← 门户里签发的一次性 Key
               /models  /chat/completions  /responses  /messages  /embeddings …

    门户       https://token.bohrium.com
               x-bohrium-token: <brmToken>        ← 桌面端登录态
               /portal-config
               /portal-api/api-keys               （列表）
               /portal-api/api-keys/{id}/reveal   （取回 cpa_ Key）
               /portal-api/api-keys               （POST 创建，payment_method=photon_only）

    权益       https://platform-gateway.dp.tech
               Authorization: Bearer <brmToken> + X-Bohrium-Platform: web
               /platform-gateway/v1/benefits/quota/info
               /platform-gateway/v1/membership/info
               /platform-gateway/v1/novice_task/{list,done}

    社团任务   https://club.bohrium.com
               Cookie: brmToken=<brmToken> + X-Plaza-Daily-Task-Gateway: production
               /api/plaza/tasks  /api/plaza/tasks/claim

## 登录态从哪来

桌面端登录后明文写在：

    %LOCALAPPDATA%\\com.bohrium.scix\\.cookies    → brmToken（JWT）
    %APPDATA%\\com.bohrium.scix\\device-id        → 设备指纹

同一个 brmToken 既签 Key、也读额度/任务。
"""
from __future__ import annotations

import os
import platform

PLATFORM = "bohrium"
LABEL = "Bohrium 科学空间"

WEBSITE = "https://www.bohrium.com"
PORTAL = "https://token.bohrium.com"
GATEWAY = "https://open.bohrium.com/openapi/model-gateway/v1"
PLATFORM_API = "https://platform-gateway.dp.tech"
CLUB = "https://club.bohrium.com"
BOHRAPI = WEBSITE + "/bohrapi"

# 门户
PORTAL_CONFIG_PATH = "/portal-config"
PORTAL_KEYS_PATH = "/portal-api/api-keys"
PORTAL_OVERVIEW_PATH = "/portal-api/overview"

# 模型网关
MODELS_PATH = GATEWAY + "/models"
CHAT_PATH = GATEWAY + "/chat/completions"
RESPONSES_PATH = GATEWAY + "/responses"
MESSAGES_PATH = GATEWAY + "/messages"

# 权益 / 任务
QUOTA_PATH = PLATFORM_API + "/platform-gateway/v1/benefits/quota/info"
MEMBERSHIP_PATH = PLATFORM_API + "/platform-gateway/v1/membership/info"
NOVICE_LIST_PATH = PLATFORM_API + "/platform-gateway/v1/novice_task/list"
NOVICE_DONE_PATH = PLATFORM_API + "/platform-gateway/v1/novice_task/done"
NOVICE_SCENE = "novice_task_membership"
CLUB_TASKS_PATH = CLUB + "/api/plaza/tasks"
CLUB_CLAIM_PATH = CLUB + "/api/plaza/tasks/claim"

#: club 任务中心（官方接口，platform-gateway 上，Bearer + X-Bohrium-Platform: web）
DAILY_TASK_PATH = PLATFORM_API + "/platform-gateway/v1/daily-task"
DAILY_PUBLISHER = "bohrium-user-community"

# 积分页 / 领取（bohrapi）
INTEGRAL_PATH = BOHRAPI + "/v1/account/user/integral"
INTEGRAL_PAGE_PATH = BOHRAPI + "/v1/account/user/integral_page"
INTEGRAL_RECEIVE_PATH = BOHRAPI + "/v1/account/user/integral_receive"
AK_LIST_PATH = BOHRAPI + "/v1/ak/list"

#: 桌面端对话网关（做任务时用 `queryTaskKey` 上报；也是 web 端同一套）
SIGMA_CHAT_PATH = BOHRAPI + "/v1/sigma-search/api/v1/scix/llm/chat/completions"

#: 新建 Key 用的名字（已存在则复用）
KEY_NAME = "mirai"
#: Key 前缀
KEY_PREFIX = "cpa_"

DEFAULT_MODEL = "deepseek-v4.1-flash-1214"


def pi_user_agent() -> str:
    try:
        system = platform.system().lower()
        name = "win32" if system.startswith("win") else system
        return "pi (%s %s; %s)" % (name, platform.release(), platform.machine().lower() or "x64")
    except Exception:  # noqa: BLE001
        return "pi (browser)"


def client_dir() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "com.bohrium.scix")


def cookie_file() -> str:
    return os.path.join(client_dir(), ".cookies")


def device_id_file() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "com.bohrium.scix", "device-id")


def read_device_id() -> str:
    try:
        with open(device_id_file(), "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def gateway_headers(key: str, *, accept: str = "application/json") -> dict:
    return {"Authorization": "Bearer %s" % key, "Accept": accept,
            "Content-Type": "application/json", "User-Agent": pi_user_agent()}


def portal_headers(token: str) -> dict:
    return {"x-bohrium-token": token, "Accept": "application/json",
            "Content-Type": "application/json", "User-Agent": pi_user_agent()}


def platform_headers(token: str) -> dict:
    return {"Authorization": "Bearer %s" % token, "Accept": "application/json",
            "Content-Type": "application/json", "X-Bohrium-Platform": "web",
            "User-Agent": pi_user_agent()}


def bohrapi_headers(token: str) -> dict:
    return {"Authorization": "Bearer %s" % token, "Accept": "application/json",
            "Content-Type": "application/json", "Origin": WEBSITE,
            "Referer": WEBSITE + "/assets", "originator": "pi",
            "User-Agent": pi_user_agent()}


def club_headers(token: str) -> dict:
    return {"Cookie": "brmToken=%s" % token, "Accept": "application/json",
            "Content-Type": "application/json", "Origin": CLUB, "Referer": CLUB + "/",
            "X-Plaza-Daily-Task-Gateway": "production",
            "User-Agent": pi_user_agent()}


def normalize_model(item: dict) -> dict:
    """模型网关条目 → OpenAI `/v1/models` 条目（带上下文/工具/推理档位）。"""
    gateway = item.get("gateway") or {}
    caps = gateway.get("capabilities") or {}
    limits = gateway.get("limits") or {}
    modalities = gateway.get("modalities") or {}
    reasoning = gateway.get("reasoning") or {}
    model_id = str(item.get("id") or "")
    return {
        "id": model_id,
        "object": "model",
        "created": int(item.get("created") or 0),
        "owned_by": str(item.get("owned_by") or "bohrium"),
        "name": str(item.get("display_name") or item.get("name") or model_id),
        "contextWindow": int(limits.get("context_window_tokens") or item.get("context_length") or 0) or None,
        "maxTokens": int(limits.get("max_output_tokens") or item.get("max_tokens") or 0) or None,
        "input": list(modalities.get("input") or ["text"]),
        "output": list(modalities.get("output") or ["text"]),
        "tools": bool(caps.get("tool_call")),
        "reasoning": bool(reasoning.get("supported")),
        "reasoning_efforts": list((reasoning.get("effort") or {}).get("levels") or []),
        "protocols": list(item.get("protocols") or ["chat"]),
        "lifecycle": str(item.get("lifecycle") or ""),
    }


def resolve_model(name: str, known: set[str] | None = None) -> str:
    """模型名原样透传（网关 46 个 id 就是权威），只在空值时给默认。"""
    text = str(name or "").strip()
    if not text:
        return DEFAULT_MODEL
    if known and text in known:
        return text
    lowered = text.lower()
    for prefix in ("bohrium/", "bohrium-", "sigma/", "scix/"):
        if lowered.startswith(prefix):
            candidate = text[len(prefix):]
            if not known or candidate in known:
                return candidate
    return text
