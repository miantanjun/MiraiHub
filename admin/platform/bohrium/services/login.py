"""Bohrium 授权登录：三种方式，按「省事程度」排序。

## ① 从本机导入（最省事，零操作）

桌面端登录后 `%LOCALAPPDATA%\\com.bohrium.scix\\.cookies` 里就有 `brmToken`，
网关直接读 → 扫码都不用。**这是最优路径**：已经在用客户端的人一键入池。

## ② 浏览器授权登录（新号 / 没装客户端）

点「浏览器授权登录」→ 后台起一个**独立 profile 的 Edge/Chrome**（带调试端口）
→ 你在窗口里用手机号/微信/机构账号登录 → 网关用 CDP 轮询 Cookie 拿 `brmToken`
→ 自动落号池 → 关窗。用户全程不用复制任何东西。

> 独立 profile 的意义：不碰你日常浏览器的 Cookie 锁，登录完即用即走。

## ③ 粘贴 token（兜底）

从任意已登录的网页 DevTools 里复制 `brmToken`（或整条 Cookie）粘进来。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request

from admin.platform.bohrium.core import client, endpoints

logger = logging.getLogger("admin.platform.bohrium.login")

#: 登录页（登录成功后会跳到科学空间首页）
LOGIN_URL = endpoints.WEBSITE + "/bohrscience/home2"
#: 会话存活时间（秒）
SESSION_TTL = 900.0

_sessions: dict[str, dict] = {}
#: 已完成会话的结果缓存：前端可能在关窗后才轮询到（或轮询晚一拍），
#: 缓存住就不会把「授权成功」反手报成「会话已失效」。
_done: dict[str, dict] = {}
_DONE_TTL = 120.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _browser_exe() -> str:
    candidates = [
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    found = shutil.which("msedge") or shutil.which("chrome")
    return found or ""


def _cdp_json(port: int, path: str = "/json/list", timeout: float = 3.0):
    url = "http://127.0.0.1:%d%s" % (port, path)
    request = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def _page_targets(targets) -> list[dict]:
    """从 `/json/list` 里挑出**真正承载登录页**的标签页。

    ⛔ 原来直接 `next(t for t in targets if t.type == "page")` —— 新建的
    Edge profile 会先弹一个 `edge://sync-confirmation-dialog/`（"我们现在正在
    你的所有设备上同步你的浏览数据"），它排在 `/json/list` 的第一位。
    于是 CDP 一直连在那个 `edge://` 页面上读 Cookie：
      · 那个页面的 Network 域没有本网站 Cookie，永远读不到 `brmToken`；
      · 用户明明已经登录成功，轮询却一直回「还没检测到登录态」。
    用户看到的就是「浏览器授权登录也没效果」。

    所以这里按 url 优先挑 bohrium 域，其次退到任意 `http(s)://` 页面，
    最后才退到任意 page（保住「登录页还没导航完」的那一瞬间）。
    """
    pages = [t for t in (targets or []) if t.get("type") == "page"
             and t.get("webSocketDebuggerUrl")]
    for predicate in (
        lambda url: "bohrium.com" in url,
        lambda url: url.startswith("http://") or url.startswith("https://"),
        lambda url: True,
    ):
        for page in pages:
            if predicate(str(page.get("url") or "").lower()):
                return [page] + [p for p in pages if p is not page]
    return []


def _cookies_via_cdp(ws_url: str) -> list[dict]:
    """用 CDP 读 Cookie（Network.getCookies）。"""

    async def run():
        try:
            import websockets
        except Exception:  # noqa: BLE001
            return []
        async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
            await asyncio.wait_for(ws.recv(), timeout=5)
            await ws.send(json.dumps({"id": 2, "method": "Network.getCookies", "params": {
                "urls": [endpoints.WEBSITE, endpoints.PORTAL, endpoints.GATEWAY]}}))
            deadline = time.time() + 8
            while time.time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=6)
                message = json.loads(raw)
                if message.get("id") == 2:
                    return list((message.get("result") or {}).get("cookies") or [])
        return []

    try:
        return asyncio.run(run())
    except Exception:  # noqa: BLE001
        return []


def _token_of(cookies: list[dict]) -> str:
    for cookie in cookies:
        if str(cookie.get("name") or "") == "brmToken":
            value = str(cookie.get("value") or "").strip()
            if value:
                return value
    return ""


def start() -> dict:
    """起一个带调试端口的独立浏览器，返回 `{session, port, url}`。"""
    exe = _browser_exe()
    if not exe:
        raise RuntimeError("没有找到 Edge/Chrome，无法打开浏览器授权；请用「从本机导入」或粘贴 token")
    port = _free_port()
    # ⚠️ profile 不能放 TEMP：部分安全软件会清理 TEMP，Edge 在 profile 被抽走
    # 后会当场退出，表现为「点了授权登录，窗口一闪就没了」。
    profile = os.path.join(
        os.environ.get("LOCALAPPDATA", tempfile.gettempdir()),
        "MiraiHub", "bohrium-auth-%d" % port)
    os.makedirs(profile, exist_ok=True)
    args = [exe, "--remote-debugging-port=%d" % port, "--user-data-dir=%s" % profile,
            "--no-first-run", "--no-default-browser-check", "--new-window",
            # 关掉同步/首次运行相关弹窗：新 profile 里 Edge 会先弹
            # 「正在你的所有设备上同步浏览数据」，那个 edge:// 页面会排在
            # /json/list 第一位，把 CDP 的取页逻辑带偏。
            "--disable-sync", "--disable-background-networking",
            "--no-service-autorun", "--disable-component-update",
            LOGIN_URL]
    try:
        proc = subprocess.Popen(args, close_fds=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("启动浏览器失败：%s" % str(exc)[:120]) from exc
    session = "bohr-%s" % time.strftime("%H%M%S") + "-%d" % port
    _sessions[session] = {"proc": proc, "port": port, "profile": profile,
                          "started": time.time()}
    return {"session": session, "port": port, "url": LOGIN_URL,
            # 让前端知道「浏览器已经开了」，别再多开一个标签页；
            # poll_interval / expires_in 也一并给出，前端按它定轮询节奏。
            "opened": True, "mode": "auto",
            "poll_interval": 1.5, "expires_in": int(SESSION_TTL),
            "instructions": "在弹出的浏览器里登录玻尔（手机号/微信/邮箱/机构账号都可以）；"
                            "登录成功后这里会自动完成，不用复制任何东西。"}


def poll(session: str) -> dict:
    """轮询登录态：拿到 brmToken 就落号池并关窗。"""
    cached = _done.get(session)
    if cached is not None:
        if time.time() - float(cached.get("at") or 0) > _DONE_TTL:
            _done.pop(session, None)
        else:
            return dict(cached["payload"], status="done", ok=True)
    state = _sessions.get(session)
    if state is None:
        return {"ok": False, "status": "expired", "error": "登录会话已失效，请重新发起"}
    if time.time() - float(state.get("started") or 0) > SESSION_TTL:
        cancel(session)
        return {"ok": False, "status": "expired", "error": "登录超时，请重新发起"}
    targets = _cdp_json(int(state["port"]))
    if not targets:
        return {"status": "pending", "detail": "浏览器还在启动，稍等一秒再试"}
    pages = _page_targets(targets)
    if not pages:
        return {"status": "pending", "detail": "等待登录页加载"}
    # 逐个标签页读 Cookie：登录完成会跳到首页（换 target）、可能新开标签页，
    # 只认第一个页面会漏。读到就停。
    token = ""
    for page in pages:
        token = _token_of(_cookies_via_cdp(str(page["webSocketDebuggerUrl"])))
        if token:
            break
    if not token:
        # ⛔ 状态必须是 pending 且**不能带 ok:False**：前端 authStateOf() 里
        # `data.ok === false` 直接判成 failed 并停止轮询 —— 于是「刚开浏览器
        # 还没登录」这一秒的正常中间态，被报成「授权失败」并彻底停摆。
        return {"status": "pending",
                "detail": "还没检测到登录态（在浏览器里完成登录即可）"}
    if not client.verify_token(token):
        return {"status": "pending",
                "detail": "检测到 Cookie 但登录态不可用，请确认登录成功"}
    claims = client.token_claims(token)
    identity = (claims.get("identity") or {}) if isinstance(claims, dict) else {}
    integral = {}
    try:
        integral = client.fetch_integral(token)
    except client.UpstreamError:
        integral = {}
    record = {"token": token, "user_id": str(identity.get("userId") or ""),
              "name": "Bohrium %s" % (identity.get("userId") or ""),
              "integral": int(integral.get("balance") or 0)}
    # 先关浏览器（用户看到窗口自己消失），再把结果缓存下来供后续轮询复用。
    cancel(session)
    payload = {"record": record,
               "summary": "授权成功，账号已就绪（%s）" % record["name"]}
    _done[session] = {"payload": payload, "at": time.time()}
    return dict(payload, ok=True, status="done")


def cancel(session: str) -> dict:
    state = _sessions.pop(session, None)
    if state is None:
        return {"ok": False, "error": "会话不存在"}
    _kill(state)
    return {"ok": True}


def _kill(state: dict) -> None:
    """关掉授权窗口。

    只 `terminate()` 父进程会留下一堆 WebView 子进程（Edge 的进程树），
    用户看到的就是「登录完了窗口还杵在那儿」。所以整棵树一起收：
    先 taskkill /T /F，再兜底 terminate。
    """
    proc = state.get("proc")
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001 - taskkill 不可用就退回 terminate
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:  # noqa: BLE001
                pass
    try:
        profile = str(state.get("profile") or "")
        if not profile or not os.path.isdir(profile):
            return
        # Edge 的进程树收掉后句柄还释放一会儿，立刻 rmtree 会 WinError 5 /
        # 32（目录非空），留下一个几十 MB 的 profile 在 LOCALAPPDATA 里。
        # 重试几次，仍失败就留着 —— 下次授权会新建另一个带端口的目录。
        for attempt in range(6):
            shutil.rmtree(profile, ignore_errors=True)
            if not os.path.isdir(profile):
                return
            time.sleep(0.3 + attempt * 0.2)
    except Exception:  # noqa: BLE001
        pass
