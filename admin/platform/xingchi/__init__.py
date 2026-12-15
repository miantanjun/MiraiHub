"""XingChi（星驰 API 公益站）平台网关。

## 目录职责

    admin/platform/xingchi/
      __init__.py            平台声明 + install()
      gateway.py             /v1/* 转发实现（OpenAI Responses 上游）
      platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
      core/endpoints.py      端点表 / 模型目录表 / 北京时间窗口
      core/client.py         上游 HTTP（模型网关 + 账号面 Cookie 会话）
      core/paths.py          本机登录态扫描（astron-session.json / config.toml）
      services/accounts.py   账号池 / 导入 / 额度同步
      services/checkin.py    每日登录积分签到（流水实证）
      routers/accounts.py    /api/xingchi/*

## 上游摘要（2026-11-13 逆向桌面端 + 网页后台实测）

    模型调用 POST {gw}/model-gateway/v1/responses
              **OpenAI Responses 协议**（与桌面端内核 wire_api 一致），
              Bearer modelBearerToken（JWT，约 3 年，换发后旧 token 仍可用）
    模型目录 GET {gw}/api/v1/model-manager/models
              不计费，按账号实时拉；目录滞后于桌面端时用内置补位表
    账号面   https://agent.xfyun.cn/xingchen-studio/…
              Cookie 会话（ssoSessionId + account_id 必需）+ 必需身份头
              clientType / studioVersion；信封 {flag, code, desc, data}
    签到     只读当日 CREDIT 流水：出现 GRANT「每日登录赠送」即已发放
              （零写）；否则 complete 待领取弹窗里的 DAILY_REWARD_DIALOG
              那一条，再以流水认定（短延迟复读一次，仍没有记 failed）

## 凭证从哪来

XingChi 桌面端把登录态写成明文 JSON：
`<DataRoot>/userdata/astron-session.json`（modelBearerToken + 网页会话
token/ssoSessionId/accountId/uid），其次 `<DataRoot>/runtime/acode-home/
config.toml`（只有模型凭据，无网页会话 → 积分/签到不可用）。DataRoot
按 XINGCHI_HOME/SYNARA_HOME → Windows 注册表 → `~/.acode/acode/` 顺序找。
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.xingchi")

PLATFORM = "xingchi"
REALMS = ("cn",)
REALM_IDS = {"cn": "xingchi"}


def _task_runners() -> dict:
    from admin.platform.xingchi import platform_gateway as _pg
    from admin.platform.xingchi.routers import accounts as _routes

    return {"xingchi_refresh_catalog": _pg._run_refresh_quota,
            "xingchi_checkin": _pg._run_checkin_all,
            "xingchi_autofill": _routes._run_autofill}


def install() -> None:
    """登记 PlatformSpec（幂等）。"""
    from admin.platform import registry as _registry

    for realm in REALMS:
        platform_id = REALM_IDS[realm]
        if _registry.get(platform_id) is not None:
            continue
        _registry.register(PlatformSpec(
            id=platform_id,
            label="星驰 XingChi",
            realms=(),
            enabled=True,
            # ⚠️ 纯 API Key 平台：无本机登录态可扫、无设备授权接口，
            #   只能粘贴 sk- key（import-only）。前端必须保留 import、
            #   不能注入 begin-auth（否则点了 404）。
            supports_local_scan=False,
            auth_mode="import-only",
            gateway="admin.platform.xingchi.gateway",
            platform_gateway="admin.platform.xingchi.platform_gateway:XingChiGateway",
            storage_platform=PLATFORM,
            realm=realm,
            icon="xingchi",
            notes="星驰 API 公益站（api.xingchiapi.com）：OpenAI Responses "
                  "协议上游，UA 白名单放行；粘贴 sk- Key 导入，多 Key 组号池轮转。"
                  "当前模型 gpt-6.1-sol。",
            rating={
                "tier": "npc",
                "reason": "公益站免费额度，单模型、按 UA 白名单放行，"
                          "稳定性待观察。",
            },
            extra={
                "task_runners": list(_task_runners().keys()),
                # import-only 的**导入**入口保留（纯 key 粘贴仍是最快的方式）；
                # 批量建号是独立动作，不依赖 auth_mode：它走本机 Chromium 注册，
                # 拿到 refresh_token + sk-key 后自动入池。
                "actions": ["import", "export", "refresh-quota",
                            "batch-register", "checkin", "provision"],
                "batch_register": True,
            },
        ))
        logger.debug("XingChi 平台已登记：%s", platform_id)


install()
