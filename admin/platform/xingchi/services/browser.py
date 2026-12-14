"""星驰批量建号的浏览器侧。

## 为什么非得用浏览器

站点的注册/登录都要过 Cloudflare Turnstile。实测：任何由 Playwright
`launch()` 出来的实例都带 `navigator.webdriver = true`，点完复选框会一直
转圈再重置，永远拿不到 token。**只有「正常启动」的浏览器 + CDP 附加**才过。

所以这里的工作流是：

    找可执行文件 → 起 Xvfb（仅 Linux 无 DISPLAY）→ 起 Chromium（带调试端口）
    → Playwright `connect_over_cdp` 附加 → 点 Turnstile → 填表 → 提交

## 跨平台

可执行文件按以下顺序探测，任何一步命中就用：

    XINGCHI_BROWSER 环境变量
    chromium / chromium-browser / google-chrome / google-chrome-stable
    Windows: msedge.exe / chrome.exe（Program Files 两个位宽都查）

Linux 上如果没有 `DISPLAY`，会自己起一个 Xvfb 虚拟显示 —— headless 模式
过不了 Turnstile，必须有「真实窗口」。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import random
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

logger = logging.getLogger("admin.platform.xingchi.browser")

#: 建号时等的上限（秒）。Turnstile 正常 1-3 秒出 token；拿不到就重新点，
#: 不要一次死等 25 秒 —— 实测「3 次 × 25 秒」最坏要 75 秒，而真正成功多半在第 1 次。
TURNSTILE_WAIT_S = 8.0
#: 单次点击后最多重试几次（5 × 8 秒 = 最坏 40 秒，正常 1-3 秒就出）
TURNSTILE_CLICKS = 5
#: 轮询 token 的间隔（秒）。1 秒粒度会让「1 秒就出」的情况白等半秒以上。
TURNSTILE_POLL_S = 0.35
#: 单个账号从打开页面到提交完成的硬上限
REGISTER_TIMEOUT_S = 120.0

_UA_LINUX = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _which(*names: str) -> str:
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return ""


_HOSTS: dict[int, "BrowserHost"] = {}
_HOST_LOCK = threading.Lock()
#: 登录 / 建号共用同一个 CDP 端点，同一时刻只让一个任务开标签页操作，
#: 否则两个任务会互相点到对方的页面上（Turnstile 只会更难过）。
_ACTION_LOCK = threading.Lock()


def shared_host() -> "BrowserHost":
    """按 CDP 端口复用同一个 BrowserHost（进程内单例）。

    `BrowserHost()` 每次新建对象本身不贵，但 `ensure()` 会去拉起浏览器；
    各处各建一个对象就容易出现「两个端口 / 两个 profile」的错乱。
    """
    port = int(os.environ.get("XINGCHI_CDP_PORT") or 9333)
    with _HOST_LOCK:
        host = _HOSTS.get(port)
        if host is None:
            host = BrowserHost(port=port)
            _HOSTS[port] = host
        return host


def find_browser() -> str:
    """按优先级找一个 Chromium 系可执行文件。找不到返回空串。"""
    env = (os.environ.get("XINGCHI_BROWSER") or "").strip()
    if env and os.path.exists(env):
        return env
    if env:
        hit = shutil.which(env)
        if hit:
            return hit

    names = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"]
    hit = _which(*names)
    if hit:
        return hit

    if platform.system() == "Windows":
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if not base:
                continue
            for rel in (r"Microsoft\Edge\Application\msedge.exe",
                        r"Google\Chrome\Application\chrome.exe"):
                path = os.path.join(base, rel)
                if os.path.exists(path):
                    return path
    return ""


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def _cdp_ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _wait(predicate, timeout: float, step: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def _default_profile_dir() -> str:
    """浏览器的 profile 目录（必须是**稳定**路径）。

    ⚠️ 不能用 `tempfile.gettempdir()`：WorkBuddy 把 TEMP 重定向到
    `<AppData>\\Roaming\\WorkDaddy\\client-tmp\\...`，那个目录会被客户端定期清理。
    Edge 的 `--user-data-dir` 放在里面会出现「浏览器启动成功、填完表单进程就
    消失」——2026-12-14 实测就是这样，换成 LOCALAPPDATA 下的固定目录立刻正常。
    """
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "MiraiHub", "xingchi-chromium-profile")


class BrowserHost:
    """托管一个常驻的 Chromium（+ Linux 下的 Xvfb），对外暴露 CDP 端点。"""

    def __init__(self, *, port: int | None = None, profile_dir: str | None = None,
                 private: bool = False):
        self.port = int(port or os.environ.get("XINGCHI_CDP_PORT") or 9333)
        # ⚠️ 不能用写死的 `/tmp/...`：Windows 上那不是有效路径（会被解析成
        #   当前盘符根目录），Chrome 可能静默起不来。也不能用系统临时目录
        #   （见 `_default_profile_dir` 的说明）。
        default_profile = _default_profile_dir()
        self.profile_dir = profile_dir or os.environ.get("XINGCHI_PROFILE_DIR") or default_profile
        self.binary = find_browser()
        self.private = bool(private)
        self._proc: subprocess.Popen | None = None
        self._xvfb: subprocess.Popen | None = None
        self._display: str | None = None

    # ---- 状态 ----
    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def status(self) -> dict:
        return {
            "binary": self.binary or "未找到",
            "platform": platform.system(),
            "cdp_port": self.port,
            "cdp_ready": _cdp_ready(self.port),
            "display": self._display or os.environ.get("DISPLAY") or "",
            "profile_dir": self.profile_dir,
        }

    # ---- 生命周期 ----
    def ensure(self) -> dict:
        """确保 CDP 端点可用；必要时拉起 Xvfb 与 Chromium。"""
        if _cdp_ready(self.port):
            return self.status()
        if not self.binary:
            raise RuntimeError(
                "找不到 Chromium 系浏览器。安装 chromium / google-chrome，"
                "或设置环境变量 XINGCHI_BROWSER 指向可执行文件。")

        self._start_display()
        self._start_browser()
        if not _wait(lambda: _cdp_ready(self.port), 30):
            raise RuntimeError(
                f"Chromium 已启动但 {self.port} 端口的 CDP 未就绪，"
                f"检查 DISPLAY={self._display or os.environ.get('DISPLAY')} 与 --no-sandbox")
        return self.status()

    def _start_display(self) -> None:
        """Linux 无 DISPLAY 时起一个 Xvfb —— headless 过不了 Turnstile。"""
        if os.environ.get("DISPLAY") or platform.system() != "Linux":
            return
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise RuntimeError("Linux 上没有 Xvfb：Turnstile 需要真实窗口。"
                               "请安装 xvfb，或设置 DISPLAY 指向已有的 X 服务。")
        for num in range(99, 110):
            if os.path.exists(f"/tmp/.X{num}-lock"):
                continue
            proc = subprocess.Popen(
                [xvfb, f":{num}", "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            if proc.poll() is None:
                self._xvfb = proc
                self._display = f":{num}"
                os.environ["DISPLAY"] = self._display
                logger.info("星驰建号：已启动 Xvfb %s", self._display)
                return
        raise RuntimeError("Xvfb 启动失败（:99~:109 都不可用）")

    def _start_browser(self) -> None:
        os.makedirs(self.profile_dir, exist_ok=True)
        # 上次进程被 kill 后 Singleton* 会留在 profile 里，新实例会直接退出、
        # 表现为「Chromium 已启动但 CDP 未就绪」。启动前清掉。
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            stale = os.path.join(self.profile_dir, name)
            try:
                if os.path.islink(stale) or os.path.exists(stale):
                    os.unlink(stale)
            except OSError:
                pass
        args = [
            self.binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1366,900",
        ]
        if platform.system() == "Linux":
            # 容器里没 CAP_SYS_ADMIN，沙箱起不来；/dev/shm 通常只有 64MB
            args += ["--no-sandbox", "--disable-dev-shm-usage"]
        if self.private:
            # 独立 profile 已经是隔离会话；再加一层浏览器隐私窗口，
            # 避免用户默认 profile 的登录态串进抓取页。
            args.append("--inprivate" if "msedge" in self.binary.lower() else "--incognito")
        args.append("about:blank")
        env = dict(os.environ)
        if self._display:
            env["DISPLAY"] = self._display
        # 输出落到文件：起不来时（profile 锁、缺库、DISPLAY 错）才有据可查，
        # 丢 DEVNULL 的话只能看到「CDP 未就绪」这一句。
        # 日志跟着 profile 一起放稳定目录，别落在会被清掉的 TEMP 里 —— 否则
        # 「浏览器起不来」时连崩溃原因都留不下。
        log_path = os.environ.get("XINGCHI_CHROMIUM_LOG") or os.path.join(
            os.path.dirname(self.profile_dir.rstrip("/\\")), "xingchi-chromium.log")
        try:
            log = open(log_path, "ab", buffering=0)
        except OSError:
            log = subprocess.DEVNULL  # type: ignore[assignment]
        self._proc = subprocess.Popen(args, stdout=log, stderr=log, env=env)
        logger.info("星驰建号：已启动浏览器 %s（CDP %s，日志 %s）", self.binary, self.port, log_path)

    def shutdown(self) -> None:
        for proc in (self._proc, self._xvfb):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        self._proc = self._xvfb = None


# ---------------------------------------------------------------------------
# 建号动作
# ---------------------------------------------------------------------------
_TOKEN_JS = (
    "(() => { const el = document.querySelector('input[name=\"cf-turnstile-response\"]');"
    " return el ? el.value : null; })()"
)

#: Turnstile 容器的选择器。注册页与登录页是两个不同组件，`data-testid` 不一定相同，
#: 所以按「具体 → 通用」依次试，取第一个真的有尺寸的。
_TURNSTILE_SELECTORS = (
    '[data-testid="registration-turnstile"]',
    '[data-testid="login-turnstile"]',
    '[data-testid$="turnstile"]',
    ".cf-turnstile",
    "#cf-turnstile",
    'iframe[src*="challenges.cloudflare.com"]',
)

#: 任意一个选择器命中即视为「页面已渲染出人机验证」
_TURNSTILE_PRESENT_JS = (
    "(() => (%s).some(s => { const el = document.querySelector(s);"
    " if (!el) return false; const r = el.getBoundingClientRect();"
    " return r.width > 0 && r.height > 0; }))()"
) % json.dumps(list(_TURNSTILE_SELECTORS))


def _turnstile_box(page) -> dict | None:
    for selector in _TURNSTILE_SELECTORS:
        box = page.box_of(selector)
        if box and float(box.get("width") or 0) > 0 and float(box.get("height") or 0) > 0:
            return box
    return None


def _pass_turnstile(page, *, clicks: int = TURNSTILE_CLICKS) -> str:
    """点人机验证直到拿到 token。

    必须用 `Input.dispatchMouseEvent` 发真实鼠标事件 —— `element.click()` 造出来的是
    合成事件，Turnstile 的行为分析一眼就能看出来，会一直不给 token。
    """
    box = _turnstile_box(page)
    if not box:
        raise RuntimeError("页面上没有 Turnstile 容器（站点改版？）")
    got = page.evaluate(_TOKEN_JS)
    if got:
        return str(got)

    cx = float(box["x"]) + 28.0
    cy = float(box["y"]) + float(box["height"]) / 2.0
    for _ in range(clicks):
        # 从左上斜着滑到复选框，再点 —— 落点固定但轨迹每次不同
        page.mouse_glide(cx - 40.0, cy - 20.0, cx, cy, steps=10)
        time.sleep(0.2 + random.random() * 0.2)
        page.mouse_click(cx, cy)
        deadline = time.time() + TURNSTILE_WAIT_S
        while time.time() < deadline:
            got = page.evaluate(_TOKEN_JS)
            if got:
                return str(got)
            time.sleep(TURNSTILE_POLL_S)
    raise RuntimeError(f"Turnstile {clicks} 次点击都没拿到 token")


#: 站点接受任意 7~10 位数字 + @qq.com（不校验号段归属）
EMAIL_DIGITS_MIN = 7
EMAIL_DIGITS_MAX = 10


def _random_email(digits: int = 0, suffix: str = "@qq.com") -> str:
    """生成注册邮箱。`digits<=0` 时在 7~10 位之间随机取。"""
    n = digits if digits and digits > 0 else random.randint(EMAIL_DIGITS_MIN, EMAIL_DIGITS_MAX)
    return "".join(random.choice("0123456789") for _ in range(n)) + suffix


def _random_password() -> str:
    body = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    return f"Xc{body}!{random.randint(10, 99)}"


def _wait_turnstile(page, timeout_s: float = 20.0) -> bool:
    """等 Turnstile 容器出现。容器不在 = 页面没真正加载（被 CF 拦 / 白屏 / 超时）。"""
    return page.wait_for(_TURNSTILE_PRESENT_JS, timeout=timeout_s)


def _fill_form_js(email: str, password: str) -> str:
    """填邮箱 / 密码 / 确认密码。

    直接 `el.value = x` 不会被 Vue 的 v-model 感知 —— 必须走原生 setter 再派发
    `input` 事件（v-model 监听的就是这个）。
    """
    return (
        "(() => {"
        " const set = (el, v) => {"
        "  const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');"
        "  d.set.call(el, v);"
        "  el.dispatchEvent(new Event('input', { bubbles: true }));"
        "  el.dispatchEvent(new Event('change', { bubbles: true }));"
        " };"
        " const inputs = document.querySelectorAll('input');"
        " if (inputs.length < 3) return 'too-few-inputs:' + inputs.length;"
        " set(inputs[0], %s); set(inputs[1], %s); set(inputs[2], %s);"
        " return 'ok';"
        "})()"
    ) % (json.dumps(email), json.dumps(password), json.dumps(password))


_SUBMIT_JS = (
    "(() => {"
    " const btn = Array.from(document.querySelectorAll('button'))"
    "  .find(b => /创建账户|创建帐户|Create Account|Create account|Sign up|注册/"
    "    .test(b.textContent || ''));"
    " if (!btn) return false;"
    " btn.click(); return true;"
    "})()"
)

_READ_STORAGE_JS = (
    "(() => { const o = {}; for (let i = 0; i < localStorage.length; i++)"
    " { const k = localStorage.key(i); o[k] = localStorage.getItem(k); } return o; })()"
)


def register_one(page, *, email: str | None = None, password: str | None = None,
                 timeout_s: float = REGISTER_TIMEOUT_S) -> dict:
    """在给定的 CDP 标签页上注册一个账号，返回 email / password / token。"""
    email = email or _random_email()
    password = password or _random_password()

    # 打开注册页并等 Turnstile 容器真的渲染出来。容器等不到说明这一跳没成，
    # 大概率是 CF 挑战页 / 白屏 —— 重载一次再试，比硬等超时要快。
    loaded = False
    for attempt in range(3):
        page.navigate("https://xingchiapi.com/register")
        if _wait_turnstile(page, 15.0 if attempt == 0 else 10.0):
            loaded = True
            break
        time.sleep(0.8)
        logger.info("星驰建号：第 %d 次打开注册页没看到 Turnstile 容器，重试", attempt + 1)
    if not loaded:
        raise RuntimeError(f"注册页没有渲染出 Turnstile（当前标题：{page.title() or '未知'}）")

    _pass_turnstile(page)

    filled = page.evaluate(_fill_form_js(email, password))
    if filled != "ok":
        raise RuntimeError(f"填表单失败：{filled}")
    if not page.evaluate(_SUBMIT_JS):
        raise RuntimeError("找不到注册提交按钮")

    # 先读一次再等：命中时省掉一整轮 sleep。
    deadline = time.time() + 12
    ls: dict = {}
    while time.time() < deadline:
        got = page.evaluate(_READ_STORAGE_JS)
        ls = got if isinstance(got, dict) else {}
        if ls.get("auth_token"):
            break
        time.sleep(0.25)

    if not ls.get("auth_token"):
        body = page.evaluate("document.body.innerText.slice(0, 300)")
        raise RuntimeError(f"注册未成功：{str(body)[:160]}")

    user: dict = {}
    try:
        user = json.loads(ls.get("auth_user") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {
        "email": email,
        "password": password,
        "auth_token": ls.get("auth_token"),
        "refresh_token": ls.get("refresh_token"),
        "user_id": user.get("id"),
        "balance": user.get("balance"),
    }


# ---------------------------------------------------------------------------
# 重新登录（站点会话失效后的恢复路径）
#
# 为什么要走浏览器：`POST /api/v1/auth/login` 带 Turnstile 校验，直接 POST 会
# 被回 `400 TURNSTILE_VERIFICATION_FAILED`（2026-12-14 实测）。所以只能让真实
# 浏览器过一遍人机验证、提交表单，再从 localStorage 把换回来的 token 读走。
# ---------------------------------------------------------------------------
#: 登录页表单已渲染（登录页用的是**不可见** Turnstile，没有可点的容器）
_LOGIN_READY_JS = (
    "(() => !!document.querySelector('input[type=\"email\"], input[type=\"password\"]'))()"
)

_LOGIN_FILL_JS = (    "(() => {"
    " const set = (el, v) => {"
    "  const d = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');"
    "  d.set.call(el, v);"
    "  el.dispatchEvent(new Event('input', { bubbles: true }));"
    "  el.dispatchEvent(new Event('change', { bubbles: true }));"
    " };"
    " const inputs = Array.from(document.querySelectorAll('input'))"
    "  .filter(el => { const t = (el.type || '').toLowerCase();"
    "    return (t === 'text' || t === 'email' || t === 'password' || t === '')"
    "      && el.offsetParent !== null; });"
    " if (inputs.length < 2) return 'too-few-inputs:' + inputs.length;"
    " const pwd = inputs.findIndex(el => (el.type || '').toLowerCase() === 'password');"
    " if (pwd <= 0) return 'no-password-field';"
    " set(inputs[0], %s);"
    " inputs.slice(1, pwd + 1).forEach(el => set(el, %s));"
    " return 'ok';"
    "})()"
)

_LOGIN_SUBMIT_JS = (
    "(() => {"
    " const norm = b => (b.textContent || '').replace(/\\s+/g, '');"
    " const btns = Array.from(document.querySelectorAll('button'))"
    "  .filter(b => b.offsetParent !== null);"
    # ⚠️ 登录页除了「登录」还有一个「使用 Linux.do 登录」。用 /登录/ 直接 find
    #    会撞上 SSO 那个按钮（DOM 里排在前面），点下去会跳到 linux.do 的
    #     Discourse 登录页 —— 2026-12-14 实测踩过。所以先要**完全等于**「登录」。
    " const exact = btns.find(b => /^(登录|登入|登陆|Login|Signin|Sign in)$/i.test(norm(b)));"
    " if (exact) { if (exact.disabled) return 'disabled'; exact.click(); return 'exact'; }"
    " const loose = btns.find(b => /登录|登入|Sign in|Log in/i.test(norm(b))"
    "  && !/Linux|Google|GitHub|使用|微信|QQ|第三方|OAuth|SSO/i.test(norm(b)));"
    " if (loose) { if (loose.disabled) return 'disabled'; loose.click(); return 'loose'; }"
    " return 'missing';"
    "})()"
)

#: 登录失败时站点把原因画在页面上；读一小段正文用于报错
_LOGIN_ERROR_JS = (
    "(() => { const el = document.querySelector("
    "'.el-message, .el-alert__title, .error, .error-message, [role=\"alert\"]');"
    " return el ? (el.textContent || '').trim().slice(0, 120) : ''; })()"
)


def login_one(page, *, email: str, password: str,
              timeout_s: float = REGISTER_TIMEOUT_S) -> dict:
    """在给定的 CDP 标签页上用邮箱 + 密码重新登录，返回新的一套 token。

    与 `register_one` 的差别只有三处：打开的是 `/login`、只填两个输入框、
    提交按钮文案不同。Turnstile / 读 localStorage 的逻辑完全复用。
    """
    email = str(email or "").strip()
    if not email or not password:
        raise RuntimeError("缺少邮箱或密码，无法重新登录")

    # 同一个 profile 里连着登好几个号：先把上一个号留在 localStorage 的
    # auth_token 清掉。不清的话站点一看到 token 就把 /login 跳去后台，
    # 页面上根本没有表单，只会报「没渲染出 Turnstile」。
    try:
        page.navigate("https://xingchiapi.com/")
        time.sleep(0.4)
        page.evaluate("(() => { try { localStorage.clear(); sessionStorage.clear(); }"
                      " catch (e) {} return true; })()")
    except Exception as exc:  # noqa: BLE001 - 清不掉也继续，最坏是多失败一轮
        logger.info("星驰重登：清 localStorage 失败（%s），继续尝试", exc)

    loaded = False
    for attempt in range(3):
        page.navigate("https://xingchiapi.com/login")
        # 登录页是**不可见** Turnstile（只有一个隐藏的 cf-turnstile-response
        # 输入框，没有可点的容器），所以不能等容器 —— 等表单出来就算加载完。
        if page.wait_for(_LOGIN_READY_JS, timeout=15.0 if attempt == 0 else 10.0):
            loaded = True
            break
        time.sleep(0.8)
        logger.info("星驰重登：第 %d 次打开登录页没看到表单，重试", attempt + 1)
    if not loaded:
        raise RuntimeError("登录页没有渲染出表单（当前标题：%s）"
                           % (page.title() or "未知"))

    # 有可点的 Turnstile 容器就先点掉；不可见模式（本站现状）直接交给提交时自动解。
    if _turnstile_box(page):
        try:
            _pass_turnstile(page)
        except Exception as exc:  # noqa: BLE001 - 不可见模式下这里必然拿不到
            logger.info("星驰重登：可见 Turnstile 未拿到 token（%s），按不可见模式继续",
                        exc)

    filled = page.evaluate(_LOGIN_FILL_JS % (json.dumps(email), json.dumps(password)))
    if filled != "ok":
        raise RuntimeError("填登录表单失败：%s" % filled)
    # 登录按钮在不可见 Turnstile 解完之前是 disabled 的（实测填完表单约 8 秒
    # 才 enabled）。直接点会「静默无效」，所以必须等到它真的可点。
    submitted = ""
    submit_deadline = time.time() + 35
    while time.time() < submit_deadline:
        state = str(page.evaluate(_LOGIN_SUBMIT_JS) or "")
        if state in ("exact", "loose"):
            submitted = state
            break
        if state == "missing" and time.time() > submit_deadline - 28:
            raise RuntimeError("登录页上找不到「登录」按钮")
        time.sleep(0.5)
    if not submitted:
        raise RuntimeError("「登录」按钮一直是禁用状态（Turnstile 没有解开）")

    deadline = time.time() + 30
    ls: dict = {}
    reloaded = False
    while time.time() < deadline:
        try:
            got = page.evaluate(_READ_STORAGE_JS)
        except Exception:  # noqa: BLE001 - 提交瞬间跨页导航会让 evaluate 断一次
            got = None
        ls = got if isinstance(got, dict) else {}
        if ls.get("auth_token"):
            break
        # 有些情况表单会重载一次（Turnstile 校验后），重填再提一次。
        if not reloaded and time.time() > deadline - 22:
            try:
                if page.evaluate(_LOGIN_READY_JS) and page.evaluate(
                        _LOGIN_FILL_JS % (json.dumps(email), json.dumps(password))) == "ok":
                    page.evaluate(_LOGIN_SUBMIT_JS)
                    reloaded = True
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.4)

    if not ls.get("auth_token"):
        reason = ""
        try:
            reason = str(page.evaluate(_LOGIN_ERROR_JS) or "").strip()
            if not reason:
                reason = str(page.evaluate("document.body.innerText.slice(0, 200)") or "")
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError("重新登录没拿到 token：%s" % (reason or "页面无响应")[:160])

    user: dict = {}
    try:
        user = json.loads(ls.get("auth_user") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {
        "email": email,
        "auth_token": ls.get("auth_token"),
        "refresh_token": ls.get("refresh_token"),
        "user_id": user.get("id"),
        "balance": user.get("balance"),
    }


def relogin(email: str, password: str) -> dict:
    """起浏览器 → 登录 → 关页面。同步阻塞，调用方自己保证串行/超时。"""
    from admin.platform.xingchi.core.cdp import CDPPage

    if not _ACTION_LOCK.acquire(timeout=180):
        raise RuntimeError("浏览器正被其它任务占用（建号 / 重登），稍后再试")
    host = shared_host()
    page = None
    try:
        host.ensure()
        page = CDPPage(host.port)
        return login_one(page, email=email, password=password)
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        _ACTION_LOCK.release()
