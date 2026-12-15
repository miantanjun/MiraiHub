"""科搭 Codar 公开注册入口（扫码授权，免客户端）。

复用控制台的扫码会话（`services.webauth`）：

    begin → 上游给 scene + qr_url，本模块把二维码**下载成本地字节**再转 data URI
    poll  → 长轮询扫码状态；`SUCCESS` 时我们已经换票并入库（webauth 内部完成）

为什么二维码要转 data URI 而不是把 `qr_url` 丢给前端：那是微信的外链图片，
公开页的 CSP 是 `img-src 'self' data: blob:` —— 直接外链会被浏览器挡掉，
用户看到的是破图。`webauth.qr_image()` 本来就有「服务端代理 + 按 magic 判类型」
的实现，这里直接复用。
"""
from __future__ import annotations

import base64
import logging

from admin.security import clean_display_name

logger = logging.getLogger("admin.public_auth.codar")

spec = {"platform": "codar", "label": "科搭 Codar", "modes": ["qr"], "order": 65}


def _mask(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return s[:1] + "**"
    return s[:2] + "***" + s[-2:]


def begin(mode: str, db, ip: str) -> dict:
    from fastapi import HTTPException

    from admin.platform.codar.services import webauth

    try:
        info = webauth.begin()
    except Exception as exc:  # noqa: BLE001 - AuthError 与网络错误都归这里
        logger.warning("Codar 扫码会话创建失败：%s", exc, exc_info=True)
        raise HTTPException(502, detail="发起科搭扫码失败，请稍后重试") from exc

    auth_id = str(info.get("auth_id") or "")
    if not auth_id:
        raise HTTPException(502, detail="科搭没有返回扫码会话")

    qr_base64 = ""
    qr_mime = ""
    try:
        body, media = webauth.qr_image(auth_id)
        qr_base64 = base64.b64encode(body).decode("ascii")
        # 微信的 showqrcode 回的是 **JPEG**，不能一律按 PNG 声明：
        # data URI 的 MIME 与内容不符时，部分浏览器（尤其 WebView）会直接破图。
        qr_mime = str(media or "image/jpeg")
    except Exception:  # noqa: BLE001 - 图片取不到就给链接，别让整个会话失败
        logger.info("Codar 二维码获取失败，降级为链接", exc_info=True)

    from admin import public_auth

    sid = public_auth.register_session("codar", "qr", ip, {"auth_id": auth_id})
    payload = {"session": sid,
               "expires_in": int(info.get("expires_in") or 300)}
    if qr_base64:
        payload["qr_base64"] = qr_base64
        payload["qr_mime"] = qr_mime
    else:
        # 前端把 auth_url 渲染成「打开授权页面」；这里是二维码地址，点开就是码图
        payload["auth_url"] = str(info.get("qr_url") or "")
    return payload


def poll(session_id: str, db, info: dict) -> dict:
    data = info.get("data") or {}
    auth_id = str(data.get("auth_id") or "")
    if not auth_id:
        return {"status": "failed", "message": "扫码会话已失效，请重新开始"}

    from admin.platform.codar.services import webauth

    try:
        public = webauth.poll(db, auth_id)
    except Exception as exc:  # noqa: BLE001 - 长轮询超时/网络抖动都不算终态
        logger.info("Codar 公开入口轮询失败：%s", exc)
        return {"status": "pending"}

    status = str(public.get("status") or "").lower()
    if status == "done":
        name = str(public.get("account") or "")
        return {"status": "done", "account": {"name": _mask(clean_display_name(name, "") or "")}}
    if status in ("failed", "expired", "canceled"):
        return {"status": "failed",
                "message": str(public.get("error") or "扫码未完成，请重新开始")}
    if status in ("bind_phone", "ip_verify"):
        # 上游要求补手机号 / 出口校验：公开页做不了，直接说清
        return {"status": "failed",
                "message": "该账号需要在科搭客户端补一步验证，换一个号或联系管理员"}
    return {"status": "pending"}


def cancel(session_id: str, info: dict) -> None:
    data = info.get("data") or {}
    auth_id = str(data.get("auth_id") or "")
    if not auth_id:
        return
    try:
        from admin.platform.codar.services import webauth

        webauth.cancel(auth_id)
    except Exception:  # noqa: BLE001 - 取消失败不影响用户
        logger.debug("Codar 撤销扫码会话失败", exc_info=True)
