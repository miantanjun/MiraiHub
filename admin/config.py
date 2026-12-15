"""管理后台配置（FastAPI + MySQL + Redis）。

所有项均从环境变量读取，推荐通过项目根目录的 `.env` 文件提供（不要写死在代码里）。
复制 `.env.example` 为 `.env` 并填入实际值后使用：

    cp .env.example .env
    # 然后编辑 .env 填入真实数据库密码 / 后台密码 / JWT 密钥等

本地开发默认值只是占位，生产环境务必在 `.env` 中覆盖敏感项。
"""
import os
import logging

from dotenv import load_dotenv

# 加载项目根目录的 .env（无论运行时 CWD 在哪都能找到）。
# 不会覆盖已经存在的系统环境变量（便于容器 / systemd 注入）。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.getenv("WORKBUDDY_DESKTOP") != "1" and os.getenv("WORKBUDDY_ANDROID") != "1":
    load_dotenv(os.path.join(_ROOT, ".env"))

_logger = logging.getLogger(__name__)

#: 运行环境。**必须在所有默认值之前读出来** —— 下面好几项默认值要按环境分叉。
#:   prod / staging / dev，写错任何一个都按 dev 处理会在生产留下开发面，
#:   所以 `admin/env_guard.py` 会在启动时再断言一次。
_APP_ENV = (os.getenv("APP_ENV", "dev") or "dev").strip().lower()
_IS_PROD = _APP_ENV == "prod"


class Settings:
    LOG_REQUEST_PAYLOAD = os.getenv("ADMIN_LOG_REQUEST_PAYLOAD", "0") == "1"
    PAYLOAD_MAX_MB = max(1, min(8, int(os.getenv("ADMIN_LOG_PAYLOAD_MAX_MB", "8"))))
    # Admission waits are short; inference also has an absolute end-to-end deadline.
    GATEWAY_WAIT_TIMEOUT = max(0.0, min(30.0, float(os.getenv("ADMIN_GATEWAY_WAIT_TIMEOUT", "15"))))
    # Queueing for a slot is separate from waiting inside the request: the
    # dispatcher and account selection still need room under peak load, but
    # must stay well inside the whole-request deadline.
    GATEWAY_QUEUE_TIMEOUT = max(0.0, min(115.0, float(os.getenv("ADMIN_GATEWAY_QUEUE_TIMEOUT", "90"))))
    # 网关总时限（单请求端到端硬上限）。**默认 300 秒（5 分钟）**。
    #
    # 为什么从 160 提到 300：推理型模型（Loomy 的 V4.1、Trae 的 SOLO、
    # Qoder 的 dfmodel）会先跑很长一段思考链才出正文，实测单个复杂任务的
    # 思考阶段就能到 100~200 秒，加上正文生成很容易越过 160。
    # 撞上上限的表现不是报错，而是**流被硬掐断**，客户端只看到半截内容或
    # 「Stream ended without finish_reason」，很难与上游故障区分。
    #
    # 上限放到 900：留出「确实需要更长」的调优空间，又挡住误填 99999。
    # 单账号并发上限（MAX_IN_FLIGHT）才是真正的背压手段 —— 时限放长
    # 不会让吞吐变差，只会让慢请求有机会跑完。
    GATEWAY_REQUEST_TIMEOUT = max(1.0, min(900.0, float(os.getenv("ADMIN_GATEWAY_REQUEST_TIMEOUT", "300"))))
    # ---- 公开注册入口（/join 与 /api/join/*）的准入 ----
    #
    # 2026-12-02 报障：群里多个人同时接码，只要有一个人卡住，其余人全被
    # 503 `join_capacity` 挡住。根因是这里只有一把**全局**计数（默认 4）：
    # 谁先占满谁就把整个公开入口锁死 —— 连 `/api/join/official/poll` 这种
    # 2.5 秒一拍的轮询都在吃同一个名额。
    #
    # 现在全局名额只负责保护线程池，单 IP 另有更小的名额，「谁卡住谁自己等」。
    # 默认 8 与 `wb_login.MAX_CONCURRENT_UPSTREAM`(8) 对齐：准入层放进来的
    # 请求正好被上游闸门全接住，不会在第二道门口堆积。
    JOIN_MAX_CONCURRENT = max(1, int(os.getenv("ADMIN_JOIN_MAX_CONCURRENT", "8")))
    #: 单个客户端（IP）同时在途的注册请求上限。占不满全局名额，别人永远有位置。
    JOIN_MAX_PER_CLIENT = max(1, int(os.getenv("ADMIN_JOIN_MAX_PER_CLIENT", "3")))
    #: 名额满时的排队时长（秒）。0 = 立刻 503（旧行为）。
    JOIN_ADMIT_WAIT = max(0.0, min(60.0, float(os.getenv("ADMIN_JOIN_ADMIT_WAIT", "8"))))
    #: 上游登录闸门满时的排队时长（秒）。0 = 立刻 503（旧行为）。
    JOIN_UPSTREAM_WAIT = max(0.0, min(60.0, float(os.getenv("ADMIN_JOIN_UPSTREAM_WAIT", "5"))))

    # ---- 短信发码预算（见 admin/sms_budget.py）----
    #
    # 旧实现是三个进程级全局变量：任何人发码成功 → 全体静默 60 秒；任何人
    # 触发图形验证码 → 全体封 300 秒；全服务每小时只有 10 条额度 —— 等于把
    # 公开入口串行化，一个人就能按停整站。现在四层互相独立，只惩罚触发者。
    SMS_MOBILE_INTERVAL = max(0, int(os.getenv("ADMIN_SMS_MOBILE_INTERVAL", "60")))
    SMS_MAX_PER_HOUR = max(0, int(os.getenv("ADMIN_SMS_MAX_PER_HOUR", "10")))
    SMS_GLOBAL_PER_MINUTE = max(1, int(os.getenv("ADMIN_SMS_GLOBAL_PER_MINUTE", "30")))
    SMS_DEGRADED_PER_MINUTE = max(1, int(os.getenv("ADMIN_SMS_DEGRADED_PER_MINUTE", "5")))
    SMS_FAIL_COOLDOWN = max(0.0, float(os.getenv("ADMIN_SMS_FAIL_COOLDOWN", "60")))
    SMS_CAPTCHA_COOLDOWN = max(0.0, float(os.getenv("ADMIN_SMS_CAPTCHA_COOLDOWN", "300")))
    SMS_DEGRADE_SECONDS = max(0.0, float(os.getenv("ADMIN_SMS_DEGRADE_SECONDS", "30")))
    # 每个 Key 的每分钟请求数 / 同时在途数（Key 上填了值就以 Key 为准）。
    #
    # 2026-11-04 实测（单 Key，逐档加压，5 个平台 × 1~32 并发）：
    #   · 默认 60/分钟会让 16 并发被**匀速放行**：Loomy 的 TTFT 从 1.6s
    #     一路涨到 21.9s，看起来像"上游扛不住"，实际是准入层在排队；
    #   · WorkBuddy 32 并发：TTFT 7.0s、TPS 49.7，与 1 并发的 4.6s/46.9
    #     基本持平 —— 说明池子够大时并发可以拉满；
    #   · Qoder 1~2 并发：TTFT 1.0~1.2s、TPS 175~193，余量充足。
    #
    # 所以默认放到 300/分钟 + 24 并发：够 agent 的工具循环跑，又不会在
    # 单号池上瞬间打爆上游（每号在途上限 3 才是真正的背压）。
    GATEWAY_RATE_PER_MINUTE = int(os.getenv("ADMIN_GATEWAY_RATE_PER_MINUTE", "300"))
    GATEWAY_MAX_CONCURRENT = int(os.getenv("ADMIN_GATEWAY_MAX_CONCURRENT", "24"))
    GATEWAY_LIMIT_BACKEND = os.getenv("ADMIN_GATEWAY_LIMIT_BACKEND", "auto").lower()
    # Per-upstream-account start pacing is independent of per-key concurrency/RPM.
    UPSTREAM_START_INTERVAL_MS = int(os.getenv("ADMIN_UPSTREAM_START_INTERVAL_MS", "75"))
    MAX_TOTAL_ATTEMPTS = int(os.getenv("ADMIN_POOL_MAX_TOTAL_ATTEMPTS", "6"))
    RETRY_WINDOW_SECONDS = float(os.getenv("ADMIN_POOL_RETRY_WINDOW", "90"))
    MODEL_DAILY_COOLDOWN_SECONDS = int(os.getenv("ADMIN_POOL_MODEL_DAILY_COOLDOWN", "86400"))
    # 数据库 / 缓存
    DATABASE_URL = os.getenv(
        "ADMIN_DATABASE_URL",
        "mysql+pymysql://root:root@127.0.0.1:3306/workbuddy_admin?charset=utf8mb4",
    )
    REDIS_URL = os.getenv("ADMIN_REDIS_URL", "redis://127.0.0.1:6379/0")

    # 后端（CodeBuddy / WorkBuddy）
    BACKEND = os.getenv("ADMIN_BACKEND", "https://copilot.tencent.com")

    # 本机 WorkBuddy/CodeBuddy 桌面端登录态目录（用于「扫描本机 / 注入切换」）
    CLIENT_AUTH_DIR = os.getenv(
        "ADMIN_CLIENT_AUTH_DIR",
        r"%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth",
    )

    # 管理后台登录
    #
    # 不设默认值：留空表示「必须由部署方显式配置」。
    # 之前默认 admin / admin123，服务又默认监听 0.0.0.0，等于把号池额度
    # 向整个网络开放。现在未配置时登录会直接失败，而不是退化成一个
    # 众所周知的口令（见 admin/server.py 的启动校验与 login）。
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")
    # .env 只负责首次播种；后台保存的 admin_password 覆盖值由 server.py 优先读取。
    # 保留这个标记供旧集成读取，但不再用它压过后台修改。
    ADMIN_PASSWORD_FROM_ENV = "ADMIN_PASSWORD" in os.environ
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
    # 生产环境务必在 .env 中设置 ADMIN_JWT_SECRET 为 >=32 字节的随机串；
    # 未设置时回退到开发弱密钥并输出告警。
    _jwt = os.getenv("ADMIN_JWT_SECRET")
    if not _jwt:
        _logger.warning("ADMIN_JWT_SECRET 未设置，使用开发弱密钥；生产环境请在 .env 中配置")
        _jwt = "dev-insecure-jwt-secret-change-me"
    JWT_SECRET = _jwt
    # 后台会话有效期（小时）。
    #
    # 2026-11-05 从 24 收到 4：令牌即便只存在 HttpOnly Cookie 里，被偷一次
    # 也意味着 24 小时的全量号池访问权。4 小时足够一次运维班次，超出就重登。
    # 生产启动断言另有一条「<= 8」的硬上限（见 admin/env_guard.py）。
    JWT_EXPIRE_HOURS = int(os.getenv("ADMIN_JWT_EXPIRE_HOURS", "4"))

    #: 本机壳（桌面 EXE / 安卓 WebView）会话 Cookie 的寿命（天）。
    #:
    #: ## 为什么必须和 `JWT_EXPIRE_HOURS` 分开（2026-12-01）
    #:
    #: 桌面壳与安卓壳签的 `local_shell` 令牌**不带 `exp`**，服务端也不落会话表
    #: （见 `admin/security.py:verify_admin_token` 的本地壳分支）—— 令牌本身
    #: 永不过期，真正会「到点」的只有 WebView / 浏览器里那枚 Cookie。
    #:
    #: 它此前和普通登录共用 `JWT_EXPIRE_HOURS`（默认 4 小时），于是客户端与
    #: APK 的表现是**超过 4 小时控制台死一次**：Cookie 被丢掉 → 所有 API 401 →
    #: 前端统一跳 `/admin`。壳侧为此加过「每 3.5 小时悄悄重载一次」的保温，
    #: 那是绕过症状，不是修复。
    #:
    #: 本机壳的鉴权前提是「进程跑在这台机器上」，不是密码，也没有跨机风险：
    #: 每次进控制台都会用新签的令牌换一次 Cookie。生产恒不可达 ——
    #: `env_guard.local_runtime()` 在 `APP_ENV=prod` 下恒 False，本地壳令牌
    #: 在 `verify_admin_token` 那一层就被拒了。
    LOCAL_SHELL_COOKIE_DAYS = int(os.getenv("ADMIN_LOCAL_SHELL_COOKIE_DAYS", "30"))

    # ---------- 后台会话策略（2026-11-05 加固 / 2026-11-10 多设备） ----------
    #: 是否开启「同一账号只允许一个有效会话」。
    #:
    #: ## 默认值从 1 改成 0（2026-11-10）
    #:
    #: 开着的表现是：电脑登录后，手机一登录就把电脑踢掉，反过来也一样 ——
    #: 用户的原话是「系统登录判定太死了，一台设备登录之后另外一台就登录不了」。
    #:
    #: 而当初做单会话要防的是**凭证被复制传播**，那件事其实由另一层挡住了：
    #: 会话行绑设备指纹（`SESSION_BIND_DEVICE`），把 Cookie 拷到别的机器
    #: 过不了校验。所以「多设备同时在线」和「凭证不可共享」并不冲突 ——
    #: 前者放开，后者照旧。
    #:
    #: 需要「只能一台设备」时仍可显式开：`ADMIN_SESSION_SINGLE=1`。
    #: 但更推荐用下面的**设备管理**（踢下线 / 拉黑）按需处置。
    SESSION_SINGLE = os.getenv("ADMIN_SESSION_SINGLE", "0") != "0"
    #: 单会话策略下的踢人方式：True=新设备登录即踢掉旧的（默认），
    #: False=新设备登录直接被拒（提示"已有其它设备在线"）。
    SESSION_KICK_OTHERS = os.getenv("ADMIN_SESSION_KICK_OTHERS", "1") != "0"
    #: 同一账号最多允许多少个设备同时在线（多设备模式下的上限，防被人刷爆）。
    #: 0 = 不限制。默认 8：手机 + 平板 + 几台电脑足够了。
    SESSION_MAX_DEVICES = int(os.getenv("ADMIN_SESSION_MAX_DEVICES", "8"))
    #: 是否把会话绑定到设备标识 Cookie（`wb_device`）。
    #:
    #: 换浏览器/清 Cookie 后必须重新登录；把 `admin_session` 复制到另一台
    #: 浏览器也过不了校验。CLI 走 `X-Admin-Token` 头时不做该绑定。
    SESSION_BIND_DEVICE = os.getenv("ADMIN_SESSION_BIND_DEVICE", "1") != "0"
    #: 设备标识 Cookie 有效期（天）。只用于绑定，不承载任何权限。
    DEVICE_COOKIE_DAYS = int(os.getenv("ADMIN_DEVICE_COOKIE_DAYS", "180"))
    #: 是否强制 CSRF 双提交校验（Cookie 鉴权的写操作）。
    CSRF_ENABLED = os.getenv("ADMIN_CSRF_ENABLED", "1") != "0"

    #: join 访问票据签名密钥。生产必须独立配置，**不要**复用 ADMIN_JWT_SECRET：
    #: 两者生命周期不同（票据 15 分钟、会话 4 小时），共用一把钥匙意味着
    #: 任一泄露点都会同时打穿两个体系。
    JOIN_TICKET_SECRET = os.getenv("JOIN_TICKET_SECRET", "")
    #: join 访问票据 TTL（秒）。
    #:
    #: 2026-11-05 从 15 分钟放宽到 24 小时：票据不再是"一次性"，而是
    #: **有效期内可重复打开**。15 分钟对"发给朋友、对方晚点再点"太苛刻，
    #: 实际使用中只会逼着管理员反复签发。安全性由「总闸 + 代次 + 短码不可猜」
    #: 保证：关闸或再开闸都会让旧链接全部失效。
    JOIN_TICKET_TTL = max(60, min(7 * 86400, int(os.getenv("JOIN_TICKET_TTL", "86400"))))
    #: 票据换来的访问 Cookie TTL（秒）。过期后重新点一次链接即可。
    JOIN_ACCESS_TTL = max(60, min(24 * 3600, int(os.getenv("JOIN_ACCESS_TTL", "14400"))))

    # 服务监听。
    #
    # 生产默认 127.0.0.1：8790 只允许 nginx 反代进来，不做公网直连。
    # 本地/桌面/安卓仍默认 0.0.0.0（客户端从本机访问，且需要局域网调试）。
    HOST = os.getenv("ADMIN_HOST", "127.0.0.1" if _IS_PROD else "0.0.0.0")
    PORT = int(os.getenv("ADMIN_PORT", "8790"))
    # Only these direct peers may supply X-Real-IP / X-Forwarded-For.
    TRUSTED_PROXY_IPS = os.getenv("ADMIN_TRUSTED_PROXY_IPS", "127.0.0.1,::1")

    #: 是否对公网开放 OpenAPI 文档（`/docs`、`/redoc`、`/openapi.json`）
    #: 以及内嵌网关的 `/gw/docs`、`/gw/openapi.json`。
    #:
    #: 默认**关闭**。安全审计把它列为「中高」风险，理由很直接：
    #: 对攻击者来说它就是一张现成的完整攻击面清单 —— 审计方正是靠
    #: `/openapi.json` 里「这批路径的鉴权参数是空的」一眼定位到
    #: `/api/growth/*` 那个未授权漏洞的。
    #: 本地排障要看文档时设 `ADMIN_ENABLE_DOCS=1`。
    ENABLE_DOCS = os.getenv("ADMIN_ENABLE_DOCS", "0") == "1"

    # /v1/messages（Anthropic Messages API）的模型档次映射。
    # Claude Code 发的是 claude-opus-* / claude-sonnet-* / claude-haiku-* 这类名字，
    # 上游不认；这里按档次落到本后台白名单里的模型名。
    # 注意：不要默认成 auto —— 本后台的 auto 是「取第一个启用的模型」，
    # 在 28 个模型里可能挑到 hunyuan-chat 之类不适合写代码的，甚至图像模型。
    # 下面三个默认值按「最强 / 均衡 / 快速」选，可按自己号池的实际情况改。
    ANTHROPIC_MODEL_OPUS = os.getenv("ADMIN_ANTHROPIC_MODEL_OPUS", "deepseek-v4-pro")
    ANTHROPIC_MODEL_SONNET = os.getenv("ADMIN_ANTHROPIC_MODEL_SONNET", "glm-5.2")
    ANTHROPIC_MODEL_HAIKU = os.getenv("ADMIN_ANTHROPIC_MODEL_HAIKU", "glm-5.3-flash")

    # /v1/messages 的 harness 脱敏开关（与 converter 的 /gw 端点同款处理）。
    # Claude Code 的 system prompt / tools 是固定模板，内含 "DoS / exploit / credential"
    # 这类合规声明词，会被上游内容审核误判并整条拒绝，典型报错就是
    #   400 {"code":11128,"msg":"Illegal API invocation from an unapproved channel"}
    # 开启后会压缩 harness 并给敏感词插零宽空格。默认开启 —— 关掉大概率直接发不出去。
    ANTHROPIC_DESENSITIZE = os.getenv("ADMIN_ANTHROPIC_DESENSITIZE", "1") != "0"
    # 配合上项：跳过 harness 压缩，只做零宽脱敏（保留 system 原文，误拦风险略高）
    ANTHROPIC_NO_COMPACT = os.getenv("ADMIN_ANTHROPIC_NO_COMPACT", "0") == "1"

    # 计费：后端未回传 credits 时，按 total_tokens * 系数 / 1000 估算（系数单位为「每千 token 积分」）
    COST_PER_TOKEN = float(os.getenv("ADMIN_COST_PER_TOKEN", "0.01"))

    # 上游记录客户端 IP 时使用的 header 名（排障逃生门，默认关闭）。
    # 官方客户端直连上游从不携带 X-Forwarded-For / X-Real-IP / X-Client-IP，
    # 上游计量只看 Bearer 令牌 —— 主动带 IP 头反而是可识别的代理特征，
    # 所以默认一律不发；仅当运维显式配置头名时才发送该头。
    UPSTREAM_CLIENT_HEADER = os.getenv("ADMIN_UPSTREAM_CLIENT_HEADER", "")

    # 上游请求用量「client」列显示的产品名。
    # 腾讯 CodeBuddy/WorkBuddy 后端通过 X-IDE-Name 头识别客户端，默认 "WorkBuddy"。
    UPSTREAM_CLIENT_NAME = os.getenv("ADMIN_UPSTREAM_CLIENT_NAME", "WorkBuddy")

    # Initial automatic strategy; console changes persist in SystemSetting.
    # throughput / expiry_weighted / expiring / lru / weighted / remain / oldest
    ACCOUNT_SELECT = os.getenv("ADMIN_ACCOUNT_SELECT", "expiry_weighted")

    # ---------- 开发 / 测试辅助工具 ----------
    #: 逆向产物（客户端源码）管理：后台一键拆包 app.asar、手动指定安装目录。
    #:
    #: **只对开发/测试环境有意义**：生产服务器既没有客户端安装包，也不该在上面
    #: 放 225MB 的源码。默认开启（本地开发方便），生产部署**默认关闭**，
    #: 且 `admin/env_guard.py` 会在 APP_ENV=prod 时对 1 直接拒绝启动。
    #: 关闭后 /api/app-source/* 全部返回 404，后台也不显示该区域。
    DEV_TOOLS = os.getenv("ADMIN_DEV_TOOLS", "0" if _IS_PROD else "1") != "0"

    # ---------- 流量治理（限流 / 并发 / 保活） ----------
    #: 单账号最大在途请求数（0 = 不限）。
    #: 粘性路由与加权选号都会倾向少数账号，叠加长连接后单号容易过载，
    #: 上游按账号限速时会成片 429/5xx；在途上限把并发摊平到整个池子。
    MAX_IN_FLIGHT = int(os.getenv("ADMIN_POOL_MAX_IN_FLIGHT", "3"))
    #: 会话粘性路由开关。开启后同一会话固定同一账号：
    #: 上游前缀缓存不碎、多轮更快更省，且一次会话不在号池里逐轮跳号（拟人）。
    STICKY_ENABLED = os.getenv("ADMIN_SESSION_STICKY", "1") != "0"
    #: 会话绑定的空闲 TTL（秒），滚动续期，空闲即过期释放。
    STICKY_TTL_SECONDS = int(os.getenv("ADMIN_SESSION_STICKY_TTL", "1800"))
    #: 会话绑定 GC 周期（秒）。
    STICKY_GC_SECONDS = int(os.getenv("ADMIN_SESSION_STICKY_GC", "300"))
    #: 单请求最多换号次数（原实现硬编码 3，这里可配）。
    #:
    #: 2026-09-26 从 3 调到 6。原因：号池有 16 个账号，而单请求只试 3 个，
    #: 会看到「已尝试 3 个账号」会以为号池坏了。实测那次的失败是**流静默超时**
    #: （上游 180s 没吐字节，日志里 total≈184092ms），不是限流 —— 所有账号都是
    #: 健康的（0 冷却 / 0 熔断 / 0 降权 / 0 欠费）。
    #:
    #: 注意这里有个**必须知道的取舍**：transport 类失败每个账号要等满
    #: `STREAM_IDLE_TIMEOUT`(180s) 才失败，所以调大它会线性拉长最坏等待
    #: （6 × 180s = 18 分钟）。它只在「首个账号卡住、后续账号快速失败」时才有净收益。
    #: 想更激进就设 `ADMIN_POOL_MAX_ROTATE`，想保守就设回 3。
    MAX_ROTATE = int(os.getenv("ADMIN_POOL_MAX_ROTATE", "6"))
    #: 软限流（429）冷却基数（秒）；连续触发按 2 倍指数退避，封顶 SOFT_RATE_MAX。
    SOFT_RATE_SECONDS = int(os.getenv("ADMIN_POOL_SOFT_RATE", "600"))
    #: 软冷却指数退避封顶（秒）。默认 2h，与参考实现一致。
    SOFT_RATE_MAX_SECONDS = int(os.getenv("ADMIN_POOL_SOFT_RATE_MAX", "7200"))
    #: 「纯请求速率」限流（code 14003 RateLimitError / subcategory
    #: `quota_request_limit`）的冷却基数（秒）。
    #:
    #: 为什么不和 SOFT_RATE_SECONDS 共用一个值：两者量级差一个数量级。
    #: SOFT_RATE_SECONDS=600 是给 6000–6008（每分钟/每小时请求数）这类
    #: **配额型**限流用的，等 10 分钟是合理的；而 14003 的语义是
    #: 「当前模型请求繁忙 / 请求过于频繁，请稍后重试」——上游自己给的建议
    #: 就是「稍后重试」，官方 UI 文案也是「请切换模型或稍后重试」。
    #: 给它 600 秒会把一次**瞬时**抖动放大成 10 分钟的整池停摆：
    #: 一次请求轮转 3 个号，几个并发请求就能把 15 个号的池子全部冷掉
    #: （2026-09-23 线上故障即为此：16 个号 76 秒内全部 soft_rate，
    #: 冷却到 10 分钟后，期间所有请求直接 503）。
    REQUEST_RATE_SECONDS = int(os.getenv("ADMIN_POOL_REQUEST_RATE", "20"))
    #: 纯请求速率限流的指数退避封顶（秒）。留足退避余量但不至于停摆太久。
    REQUEST_RATE_MAX_SECONDS = int(os.getenv("ADMIN_POOL_REQUEST_RATE_MAX", "120"))
    #: 连续失败熔断阈值与退避（次 / 秒 / 封顶秒）。
    BREAKER_THRESHOLD = int(os.getenv("ADMIN_POOL_BREAKER_THRESHOLD", "5"))
    BREAKER_COOLDOWN_SECONDS = int(os.getenv("ADMIN_POOL_BREAKER_COOLDOWN", "600"))
    BREAKER_COOLDOWN_MAX_SECONDS = int(os.getenv("ADMIN_POOL_BREAKER_COOLDOWN_MAX", "21600"))
    #: 连续 12153「session dead」达到该次数才永久禁用。
    #: 12153 在真实环境会被临时性触发（上游抖动/并发刷新），一次就禁用等于误杀。
    SESSION_DEAD_THRESHOLD = int(os.getenv("ADMIN_POOL_SESSION_DEAD_THRESHOLD", "3"))
    #: 模型级限流（code 6004）时的兜底退避（秒），无上游重置时间时使用。
    MODEL_SOFT_RATE_SECONDS = int(os.getenv("ADMIN_POOL_MODEL_SOFT_RATE", "600"))
    #: 该后端无此模型（code 11102）的负缓存 TTL（秒）。重试无意义，只能换模型/换号。
    MODEL_BLOCK_SECONDS = int(os.getenv("ADMIN_POOL_MODEL_BLOCK", "21600"))
    #: token 保活定时任务的整点（本地时区）。留空则用默认 [22]。
    _raw_keepalive = os.getenv("ADMIN_KEEPALIVE_HOURS", "22")
    KEEPALIVE_HOURS = [int(x) for x in _raw_keepalive.replace("，", ",").split(",")
                       if x.strip().isdigit()] or [22]
    #: token 保活是否启用。
    KEEPALIVE_ENABLED = os.getenv("ADMIN_KEEPALIVE_ENABLED", "1") != "0"
    #: 保活/批量任务里账号之间的最小间隔（秒），避免批量请求被识别为机器行为。
    KEEPALIVE_ACCOUNT_GAP = float(os.getenv("ADMIN_KEEPALIVE_ACCOUNT_GAP", "0.8"))
    #: 续期窗口兜底刷新（秒）。0 表示关闭这个兜底。
    #:
    #: 存在理由：保活是「每天一个整点」的预设节奏，只要那一刻服务不在线
    #: （重启、部署、断电），当天就整轮错过。一次两次无所谓 —— refresh 窗口
    #: 有 60 天，但旧机制确实能积压出「连续 18 天没跑过」。这个兜底把
    #: 「整点错过」降级成「最多晚 N 秒」，不再依赖保活的准点性。
    #:
    #: 默认 6 小时：与 `admin/token_expiry.py` 的 RENEWAL_GUARD_DAYS=14 配合，
    #: 死亡线前的后半程有几十次补救机会。对上游负担很小 —— 每次只是把当前
    #: refreshToken 换一份新的，与官方客户端 24h 一次的节奏同量级。
    RENEWAL_SWEEP_SECONDS = int(os.getenv("ADMIN_RENEWAL_SWEEP_SECONDS", "21600"))

    # ---------- 上游阶段超时（另有 300 秒的网关总时限） ----------
    #: 连接超时（秒）：连不上就快速换号，不让用户干等。
    STREAM_CONNECT_TIMEOUT = float(os.getenv("ADMIN_STREAM_CONNECT_TIMEOUT", "15"))
    #: 流式**静默**超时（秒）：两次数据之间的最大间隔。
    #:
    #: 它约束的是上游读空闲时间；网关的总时限（300 秒）覆盖排队、上传、
    #: 上游处理和客户端接收，避免单个阻塞请求长期占用账号与连接资源。
    #:
    #: **必须 ≥ 网关总时限**，否则它会先于总时限把流掐断：
    #: Trae 的 `_timeout()` 直接读这个值去连上游，之前 180 < 300，
    #: 推理型模型思考到 200 秒就被上游读超时打断，而网关还以为是正常结束。
    #: 现在统一到 300，两边口径一致。
    # 600s：这是**帧间隔/静默**上限，不是请求总时长。深度思考模型静默
    # 3~4 分钟属正常工作状态，不能被网关掐断（用户实测反馈）。
    STREAM_IDLE_TIMEOUT = float(os.getenv("ADMIN_STREAM_IDLE_TIMEOUT", "600"))

    # ---------- 保活帧形态（不是本类的取值字段） ----------
    # `admin/platform/protocol_bridge.py` 在导入时直接读环境变量
    # `MIRAIHUB_KEEPALIVE_DATA_FRAME`：默认（未设或 1）发合法的 data 帧，
    # 置 0 回退旧的 `: ping` 注释帧 —— 注释帧不产生事件，客户端 idle
    # 计时器不会重置。它和上面的 STREAM_IDLE_TIMEOUT 互补：那个管
    # 「服务端读上游」的静默，这个管「客户端能否看见事件流仍在推进」。

    #: 写入（上传 prompt）超时（秒）。
    STREAM_WRITE_TIMEOUT = float(os.getenv("ADMIN_STREAM_WRITE_TIMEOUT", "60"))
    #: 连接池等待超时（秒）：池子饱和就快速失败，交给上层退避，而不是无限排队。
    STREAM_POOL_TIMEOUT = float(os.getenv("ADMIN_STREAM_POOL_TIMEOUT", "20"))

    # 登录防爆破：三个维度各自计数，任一到阈值即锁该维度（见 admin/ratelimit.py）
    #   * (IP, 用户名) 对 —— 主维度：攻击者只锁「他的 IP × 他猜的用户名」；
    #   * 同 IP 全局 —— 上限更高，兜住「换用户名撒网」的爆破总量；
    #   * 指纹（可选）—— 客户端上报设备/浏览器指纹时额外收紧，不报则不启用。
    # 窗口与锁时长三维度共用。这样任何人打错密码都锁不到真实管理员的 IP。
    LOGIN_MAX_ATTEMPTS = int(os.getenv("ADMIN_LOGIN_MAX_ATTEMPTS", "5"))
    LOGIN_IP_MAX_ATTEMPTS = int(os.getenv("ADMIN_LOGIN_IP_MAX_ATTEMPTS", "0"))  # 0 = 自动取主维度阈值 ×3
    LOGIN_WINDOW_SECONDS = int(os.getenv("ADMIN_LOGIN_WINDOW_SECONDS", "300"))  # 5 分钟窗口
    LOGIN_LOCK_SECONDS = int(os.getenv("ADMIN_LOGIN_LOCK_SECONDS", "900"))      # 锁 15 分钟

    # ---------- 风控封号自动复核（11140 等 account_fault）----------
    #: 后台定时对「禁用/冷却中的风控号」做一次**真实模型调用**探测：
    #: 探测通过 → 自动解封（恢复 active 并清计数）；仍 11140 → 按退避顺延下次复核。
    #: 为什么必须真调模型：fetch_models / 余额接口对风控号常常照样放行，
    #: 只有 craft 端点才反映「能不能用模型」。
    BAN_RECHECK_ENABLED = os.getenv("ADMIN_BAN_RECHECK_ENABLED", "1") != "0"
    #: 两次复核之间的最小间隔（秒），也是退避基数。
    BAN_RECHECK_MIN_INTERVAL = int(os.getenv("ADMIN_BAN_RECHECK_MIN_INTERVAL", "1800"))
    #: 复核退避封顶（秒）。持续 11140 的号最长 6 小时探一次，不再更密。
    BAN_RECHECK_MAX_INTERVAL = int(os.getenv("ADMIN_BAN_RECHECK_MAX_INTERVAL", "21600"))

    #: 11140（临时风控）的账号冷却时长（分钟）。
    #:
    #: 为什么单独一个旋钮：11140 是**临时**风控，上游通常几十分钟就放开；
    #: 而 14017/14015/14016 是授权层面的**硬失败**，冷却再久也不会自愈。
    #: 之前一律 30 分钟，导致「手动解了能聊，一会儿又冷却」且用户不知道
    #: 到底什么时候能恢复。现在硬失败按这个值的 4 倍冷却，并用
    #: BAN_RECHECK 做真实探测解封 —— 恢复时间对两类错误都可预期。
    ACCOUNT_FAULT_COOL_MINUTES = int(os.getenv("ADMIN_ACCOUNT_FAULT_COOL_MINUTES", "10"))

    #: **11140（账号级授权风控）单独的冷却时长**，默认 2 小时。
    #:
    #: ## 为什么和 `ACCOUNT_FAULT_COOL_MINUTES` 分开（2026-11-06）
    #:
    #: 原来 11140 和其它 account_fault 一起吃 10 分钟冷却 —— 这个值对
    #: 「临时限流」够用，对 11140 远远不够。社区两份实测复盘（workbuddy2api
    #: hub `wb_accounts.py` / panel `pool/degrade.go`）都记录了同一件事：
    #:
    #:   > 看到 11140 就换号继续打同一台设备，设备指纹会连坐 ——
    #:   > 一个请求能遍历整个池子，7 个号在一次任务里全被封。
    #:
    #: 11140 是**账号级授权风控**，不是限流。给 10 分钟，等于每 10 分钟就
    #: 拿同一个号再去撞一次，撞一次加深一次。hub 的口径是固定 2 小时、
    #: 不吃任何兜底、只有真成功一次才清。
    #:
    #: 设为 0 表示立刻回退到旧的「吃 ACCOUNT_FAULT_COOL_MINUTES」。
    RESTRICTED_COOL_MINUTES = int(os.getenv("ADMIN_RESTRICTED_COOL_MINUTES", "120"))

    # ---- 风控预警通知 ----
    #:
    #: 渠道配置格式（一个环境变量装全部，避免十几个变量）：
    #:   ADMIN_ALERT_CHANNELS="email:ops@x.com;feishu:https://open.feishu.cn/...;qqbot:http://host/send?group=123"
    #: 用 `;` 分隔渠道、`:` 分隔类型与目标（只切第一个冒号，地址里的冒号保留）。
    ALERT_CHANNELS = os.getenv("ADMIN_ALERT_CHANNELS", "")
    #: 总开关。关闭后哨兵仍记录信号，只是不发通知。
    ALERT_ENABLED = os.getenv("ADMIN_ALERT_ENABLED", "1") != "0"
    #: 同一「平台 + 业务码」的通知冷却（秒），避免连坐时被刷屏。
    ALERT_COOLDOWN = int(os.getenv("ADMIN_ALERT_COOLDOWN", "600"))

    # SMTP（邮件渠道）
    ALERT_SMTP_HOST = os.getenv("ADMIN_ALERT_SMTP_HOST", "")
    ALERT_SMTP_PORT = int(os.getenv("ADMIN_ALERT_SMTP_PORT", "465"))
    ALERT_SMTP_USER = os.getenv("ADMIN_ALERT_SMTP_USER", "")
    ALERT_SMTP_PASSWORD = os.getenv("ADMIN_ALERT_SMTP_PASSWORD", "")
    ALERT_SMTP_FROM = os.getenv("ADMIN_ALERT_SMTP_FROM", "")
    #: 端口不是 465 时是否走 STARTTLS（587 通常要）。
    ALERT_SMTP_STARTTLS = os.getenv("ADMIN_ALERT_SMTP_STARTTLS", "1") != "0"

    #: **简写配置**：一条字符串顶掉上面五个变量。
    #:
    #:   ADMIN_ALERT_SMTP=qqSMTP:xxxxx          -> smtp.qq.com:465(SSL)
    #:   ADMIN_ALERT_SMTP=qqSMTP:me@qq.com:xxxx -> 顺带指定发件邮箱
    #:   ADMIN_ALERT_SMTP=me@qq.com:xxxx        -> 同上（省略 provider）
    #:   ADMIN_ALERT_SMTP=xxxx                  -> 16 位 QQ 授权码，自动识别
    #:
    #: 只有 QQ 邮箱的授权码是「一条就能发」的：服务器、端口、SSL 全都能推出来，
    #: 唯一推不出来的是**授权码属于哪个邮箱**（腾讯不提供反查）。所以发件账号
    #: 取 `ADMIN_ALERT_MAIL_TO` / 邮箱渠道的收件地址 / 上面的 `me@qq.com`。
    ALERT_SMTP = os.getenv("ADMIN_ALERT_SMTP", "")
    #: 默认收件邮箱：没配 `email:` 渠道时，预警就发到这里（也是 QQ 授权码的自寄账号）。
    ALERT_MAIL_TO = os.getenv("ADMIN_ALERT_MAIL_TO", "")

    @staticmethod
    def alert_channels() -> list[dict]:
        """解析 `ALERT_CHANNELS` 成 `[{"type": ..., "target": ...}]`。

        只在第一个冒号处切分 —— 目标常是 URL，里面还有冒号
        （`https://...`），用 `split(":", 1)` 才不会把 URL 切碎。
        """
        raw = (os.getenv("ADMIN_ALERT_CHANNELS", "") or "").strip()
        if not raw:
            return []
        out = []
        for chunk in raw.split(";"):
            item = chunk.strip()
            if not item:
                continue
            kind, sep, target = item.partition(":")
            kind = kind.strip().lower()
            target = target.strip()
            if sep and kind and target:
                out.append({"type": kind, "target": target})
        return out

    @staticmethod
    def alert_enabled() -> bool:
        """总开关 + 至少一个渠道有目标，才算启用。

        「默认收件邮箱」也算一个有效目标：只配了 QQ 授权码 + 收件邮箱、
        没有单独加 `email:` 渠道时，预警照样要发得出去。
        """
        if os.getenv("ADMIN_ALERT_ENABLED", "1") == "0":
            return False
        if (os.getenv("ADMIN_ALERT_MAIL_TO", "") or "").strip():
            return True
        return bool(Settings.alert_channels())

    # CORS：共享网关用 Authorization 头鉴权（无需 Cookie），故默认关闭 credentials；
    # 留空或 * 表示允许任意来源；如需限制可设 ADMIN_CORS_ORIGINS=https://a.com,https://b.com
    _raw_cors = os.getenv("ADMIN_CORS_ORIGINS", "*")
    CORS_ORIGINS = [o.strip() for o in _raw_cors.split(",") if o.strip()] or ["*"]


settings = Settings()