"""KroWork 公开注册入口（手机号验证码，免客户端）。

复用控制台同一条服务端流程（`core.webauth`）：

    begin()      → 建授权会话（PKCE + 登录页 form action）
    send_code()  → 平台给手机发验证码
    submit()     → 校验验证码 → 建会话 → 拦 302 取 code → 换 token → 入号池

公开页的 `sms/send` 一次要做两件事（前端在短信模式下不先调 begin，
见 `admin/ui/src/join/useJoin.ts` 的 `choose()`）：先 begin 拿 auth_id，
再发码，然后把 auth_id 塞进公开会话。这样 `sms/verify` 才有东西可用。

用户全程只需要一部手机：填号 → 收码 → 填码，不装任何客户端。
"""
from __future__ import annotations

import logging

from admin.platform.krowork.core import webauth
from admin.security import clean_display_name

logger = logging.getLogger("admin.public_auth.krowork")

spec = {"platform": "krowork", "label": "KroWork", "modes": ["sms"], "order": 30}

#: 公开页单个会话的可见时长（与 public_auth.SESSION_TTL 对齐，留 1 分钟余量）
EXPIRES_IN = 540


def _mask(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return s[:1] + "**"
    return s[:2] + "***" + s[-2:]


def _begin_session() -> str:
    """建一个 krowork 授权会话，返回 auth_id；失败抛 502。"""
    result = webauth.begin("cn")
    if result.get("status") == "failed":
        raise _error(502, result.get("detail") or "发起登录失败")
    auth_id = str(result.get("auth_id") or "")
    if not auth_id:
        raise _error(502, "上游没有返回授权会话")
    return auth_id


def _error(status: int, detail: str):
    from fastapi import HTTPException

    return HTTPException(status_code=status, detail=detail)


def begin(mode: str, db, ip: str) -> dict:
    """兜底入口：直接给一个可打开的授权链接（用户也可以在网页里登录）。

    公开页默认走 `sms/send`，这条只在「想用网页登录」时用得上。
    """
    result = webauth.begin("cn")
    if result.get("status") == "failed":
        raise _error(502, result.get("detail") or "发起登录失败")
    from admin import public_auth

    sid = public_auth.register_session("krowork", "web", ip, {
        "auth_id": str(result.get("auth_id") or ""),
    })
    return {"session": sid,
            "auth_url": str(result.get("auth_url") or ""),
            "expires_in": EXPIRES_IN}


def poll(session_id: str, db, info: dict) -> dict:
    """网页登录方式没有可轮询的状态；告诉前端继续等（由 sms/verify 收尾）。"""
    data = info.get("data") or {}
    auth_id = str(data.get("auth_id") or "")
    if not auth_id:
        return {"status": "failed", "message": "会话已失效，请重新开始"}
    return {"status": "pending"}


def sms_send(mobile: str, country: str, db, ip: str) -> dict:
    auth_id = _begin_session()
    sent = webauth.send_code(auth_id, mobile, country or "+86")
    if not sent.get("ok"):
        raise _error(400, str(sent.get("detail") or "发送验证码失败"))
    from admin import public_auth

    sid = public_auth.register_session("krowork", "sms", ip, {
        "auth_id": auth_id,
        "mobile": (mobile or "").strip(),
        "country": country or "+86",
    })
    return {"session": sid, "expires_in": EXPIRES_IN,
            "retry_after": int(sent.get("retry_after") or 60)}


def sms_verify(session_id: str, info: dict, code: str, password: str,
               db, ip: str) -> dict:
    data = info.get("data") or {}
    auth_id = str(data.get("auth_id") or "")
    if not auth_id:
        return {"status": "failed", "message": "会话已失效，请重新开始"}
    result = webauth.submit(auth_id, code,
                            str(data.get("mobile") or ""),
                            str(data.get("country") or "+86"))
    if not result.get("ok"):
        # verify 阶段的错误要能重试：不回 failed，让用户改验证码再提交。
        raise _error(400, str(result.get("detail") or "验证码校验失败"))

    name = ""
    account = None
    try:
        from admin.models import Account

        account_id = int(result.get("account_id") or 0)
        if account_id:
            account = db.query(Account).filter(Account.id == account_id).first()
            name = str(getattr(account, "name", "") or getattr(account, "uid", ""))
    except Exception:  # noqa: BLE001 - 取名字失败不影响入库结果
        logger.debug("KroWork 公开入口取账号名失败", exc_info=True)

    try:
        from admin import public_auth

        public_auth.refresh_account_quota(db, "krowork", account)
    except Exception:  # noqa: BLE001
        logger.debug("KroWork 公开入口刷新额度失败", exc_info=True)

    safe = clean_display_name(name, "") or ""
    return {"status": "done", "account": {"name": _mask(safe)}}


def cancel(session_id: str, info: dict) -> None:
    data = info.get("data") or {}
    auth_id = str(data.get("auth_id") or "")
    if auth_id:
        try:
            webauth.cancel(auth_id)
        except Exception:  # noqa: BLE001 - 取消失败不影响用户
            logger.debug("KroWork 撤销会话失败", exc_info=True)
