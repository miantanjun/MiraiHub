"""Qoder 公开注册入口（设备码授权，免客户端）。

流程与服务端控制台的「授权登录」完全同源（`core.oauth.DeviceLogin`）：

    begin  → 生成设备授权链接（`auth_url`），用户**手机直接打开**选账号授权
    poll   → `poll_once()`：202/404 = 还没授权；200 = 凭证到手 → 入库

这条路不需要任何客户端、不需要本机凭证：设备码由服务端生成，
用户只在官方页面上点「授权」。
"""
from __future__ import annotations

import logging

from admin.security import clean_display_name

logger = logging.getLogger("admin.public_auth.qoder")

#: 区 → 控制台同一个 spec 概念（qoder / qoder-intl）。公开页只开放国内版：
#: 国际版要连境外主机，手机端体验与出口都不稳定，等有需求再开。
REALM = "cn"

spec = {"platform": "qoder", "label": "Qoder", "modes": ["auth_url"], "order": 40}


def _mask(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return s[:1] + "**"
    return s[:2] + "***" + s[-2:]


def begin(mode: str, db, ip: str) -> dict:
    from fastapi import HTTPException

    from admin.platform.qoder.core import oauth

    try:
        session = oauth.DeviceLogin(REALM)
    except Exception as exc:  # noqa: BLE001 - 上游/本机指纹失败都归这里
        logger.warning("Qoder 设备授权发起失败：%s", exc, exc_info=True)
        raise HTTPException(502, detail="发起 Qoder 授权失败，请稍后重试") from exc

    payload = session.as_dict()
    from admin import public_auth

    sid = public_auth.register_session("qoder", "device", ip, {
        # 会话对象留在进程内：公开会话本身也是进程内结构，不做序列化。
        "session": session,
        "nonce": str(payload.get("nonce") or ""),
    })
    return {"session": sid,
            "auth_url": str(payload.get("auth_url") or ""),
            "expires_in": int(payload.get("expires_in") or 600)}


def poll(session_id: str, db, info: dict) -> dict:
    data = info.get("data") or {}
    session = data.get("session")
    if session is None:
        return {"status": "failed", "message": "授权会话已失效，请重新开始"}

    try:
        credentials = session.poll_once()
    except Exception as exc:  # noqa: BLE001 - 上游 5xx / 解析失败
        logger.info("Qoder 公开入口轮询失败：%s", exc)
        # 不判终态：上游抖动时下一拍还能成功，让前端继续等。
        return {"status": "pending"}
    if credentials is None:
        return {"status": "pending"}

    from admin.platform.qoder.services import accounts as qoder_accounts

    try:
        result = qoder_accounts.import_record(db, credentials)
    except ValueError as exc:
        return {"status": "failed", "message": str(exc) or "凭证未通过校验"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Qoder 公开入口入库失败：%s", exc, exc_info=True)
        return {"status": "failed", "message": "账号入库失败，请重新授权"}

    account = result.get("account") if isinstance(result, dict) else None
    name = ""
    if account is not None:
        name = str(getattr(account, "name", "") or getattr(account, "uid", "") or "")
    try:
        from admin import public_auth

        public_auth.refresh_account_quota(db, "qoder", account)
    except Exception:  # noqa: BLE001
        logger.debug("Qoder 公开入口刷新额度失败", exc_info=True)

    safe = clean_display_name(name, "") or ""
    return {"status": "done", "account": {"name": _mask(safe)}}


def cancel(session_id: str, info: dict) -> None:
    # 设备码有上游 TTL（默认 10 分钟），没有撤销接口。
    return None
