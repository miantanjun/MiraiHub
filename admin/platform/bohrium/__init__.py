"""Bohrium（玻尔·科学空间 / SciX）平台网关。

## 目录

    admin/platform/bohrium/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发（chat 原生，messages/responses 走协议桥）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      本地网关 + 同源上游的端点与客户端指纹
      core/client.py         发现本地网关（进程环境/连接文件）、SSE、任务接口
      services/accounts.py   凭证（brmToken）、扫描/导入/导出、额度快照
      services/tasks.py      每日 / 每周 / 长期 + 签到 + 保护
      routers/accounts.py    /api/bohrium/*

## 上游形态（2026-12-15 实测）

客户端是「本地 agent + 本地模型网关」：

    GET  127.0.0.1:<port>/v1/models                模型目录（带上下文/倍率，动态）
    POST 127.0.0.1:<port>/v1/chat/completions      OpenAI 协议，真流式
         Authorization: Bearer $BRAIN_SCIX_AUTH_TOKEN
         x-scix-execution: base64url(执行上下文，归属于本地身份)

端口与令牌不写死：从 brain 子进程环境变量 / `document-cli-*/connection.json`
动态发现；会话 id 从 `~/.bohrium/brain.db` 动态发现。

本地不可用时兜底打客户端同源网关（同一个 OpenAI 协议、同一套模型 id）：

    POST www.bohrium.com/bohrapi/v1/sigma-search/api/v1/scix/llm/chat/completions

## 权益 / 任务

    POST /bohrapi/v1/account/user/integral_page     积分任务分页
    GET  /bohrapi/v1/account/user/integral_receive  领取
    GET  /platform-gateway/v1/novice_task/list      新手任务（7 日）
    POST /platform-gateway/v1/novice_task/done      上报完成（零成本类）
    GET  club.bohrium.com/api/plaza/tasks           club 每日任务
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.bohrium")

PLATFORM = "bohrium"
REALMS = ("",)
REALM_IDS = {"": "bohrium"}


def _task_runners() -> dict:
    try:
        from admin.platform.bohrium.platform_gateway import TASKS

        return dict(TASKS)
    except Exception:  # noqa: BLE001
        logger.warning("Bohrium 任务表读取失败，按名字兜底登记", exc_info=True)
        return {"bohrium_daily_tasks": None,
                "bohrium_weekly_tasks": None, "bohrium_longterm_tasks": None,
                "bohrium_keepalive": None, "bohrium_protect": None,
                "bohrium_refresh_quota": None}


def install() -> None:
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="Bohrium 科学空间",
            realms=(),
            enabled=True,
            supports_local_scan=True,
            auth_mode="local-scan",
            gateway="admin.platform.bohrium.gateway",
            platform_gateway="admin.platform.bohrium.platform_gateway:BohriumGateway",
            storage_platform=PLATFORM,
            realm=realm,
            icon="bohrium",
            notes=("玻尔·科学空间：本地模式网关（127.0.0.1，动态端口/令牌）优先，"
                   "同源 OpenAI 网关兜底；任务覆盖每日/每周/长期 + club + 保护"),
            rating={"tier": "elite",
                    "reason": "本地模型网关：OpenAI 原生 + 真流式；模型目录动态获取"},
            extra={
                "actions": ["scan", "import", "import-file", "refresh-quota",
                            "checkin", "tasks", "keepalive", "protect", "export"],
                "task_runners": list(_task_runners().keys()),
                "protocols": ["openai", "anthropic", "responses"],
                "quota_unit": "integral",
                "models_source": "local-gateway",
                "tasks": {"daily": "bohrium_daily_tasks",
                          "weekly": "bohrium_weekly_tasks",
                          "longterm": "bohrium_longterm_tasks"},
            },
        ))
        logger.debug("Bohrium 平台已登记：%s", platform_id)


install()
