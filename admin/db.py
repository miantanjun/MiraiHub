"""SQLAlchemy 引擎 / 会话 / Base，并负责建库建表。"""
import logging
import os
import re
import time
from datetime import datetime

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import QueuePool

from admin.config import settings

logger = logging.getLogger("admin.db")

# SQL 标识符白名单：仅允许常规字母数字下划线，杜绝任何拼接注入。
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _safe_ident(name: str) -> str:
    if not _IDENT_RE.match(name):
        raise ValueError(f"非法 SQL 标识符: {name!r}")
    return name


def _quote_db_name(name: str) -> str:
    """库名（来自配置）去除反引号转义后安全引用。"""
    return name.replace("`", "").replace("\\", "").strip()

_connect_args = {}
if settings.DATABASE_URL.startswith('mysql+pymysql:'):
    _connect_args = dict(connect_timeout=5, read_timeout=30, write_timeout=15)

# ---------------------------------------------------------------------------
# WorkDaddy 补丁 WD-001（S0）：SQLite 参数收敛
# ---------------------------------------------------------------------------
# 上游默认按 MySQL 调参（pool_size=20 / max_overflow=40），换成 SQLite 后
# 多个 Session 会**同时**尝试写。WAL 下「读事务升级为写事务」失败时返回的是
# SQLITE_BUSY_SNAPSHOT 而**不是** SQLITE_BUSY —— `busy_timeout` 对它不生效、
# 不会重试，直接抛 `database is locked`。实测现象：导入 4 个账号只进 2 个。
#
# 试过两个更激进的做法，都不行，记在这里免得重踩：
#   · pool_size=1：流式请求在整个 SSE 期占着连接，单连接秒被吃干，
#     后续全部 QueuePool timeout，事件循环阻塞 180s。
#   · BEGIN IMMEDIATE：MiraiHub 的 `Depends(get_db)` 贯穿整条流，
#     等于长事务一直攥着写锁，全站串行饿死（loop_watch 报卡死 3.3s）。
#
# 留下的方案：池子收敛到 8+8（够用且比 20 保守），锁冲突靠 busy_timeout
# 排队 + 业务侧重试。**SQLite 只是 S0/S1 影子期的过渡**，进 S2 上生产前
# 必须切 MySQL —— 那是上游的原始设计，长事务在 MySQL 行级锁下不是问题。
_URL_STR = str(settings.DATABASE_URL)
_IS_SQLITE = _URL_STR.startswith("sqlite")


def _ensure_sqlite_parent_dir(url: str) -> None:
    """建好 SQLite 库文件所在目录。

    为什么必须有这一层：SQLite 只会创建**库文件**，不会创建它的父目录。
    父目录不存在时 `sqlite3.connect()` 直接抛 `unable to open database file`，
    而不是创建一个空库 —— 于是 `init_db()` 在启动期把 30 次重试全部耗尽，
    服务以降级模式起来、每个请求 503，表面现象就是「START.cmd 一直重试报错」。

    这件事原本写在 `make_env.py` 里（`os.makedirs(data)`）。但 `.env` 一旦
    随包分发、`SETUP.cmd` 会因为「.env 已存在」直接跳过 `make_env.py`，
    建目录这一步就永远不会执行。所以在引擎初始化前兜一层，与 `.env`
    的来源无关。
    """
    if not url.startswith("sqlite"):
        return
    # 用 SQLAlchemy 自己的解析器取库文件路径：`sqlite:///x.db`（相对）与
    # `sqlite:////C:/abs/x.db`（绝对）都能正确落成文件系统路径，
    # 比手工剥 `///` 稳（后者在 Windows 盘符路径上会解析错）。
    try:
        path = make_url(url).database
    except Exception as e:  # 解析失败不该挡住启动，退化成原始字符串
        logger.warning("解析 SQLite URL 失败（%s）：%s", url, e)
        path = url.split("sqlite://", 1)[-1].split("?", 1)[0]
    path = (path or "").strip()
    if not path or ":memory:" in path:
        return
    # `sqlite:////C:/x.db`（四斜杠绝对路径）解析出来是 `/C:/x.db`；Windows 上
    # 这个前导斜杠必须去掉，否则 abspath 会拼成 `C:\C:\x.db` 并 mkdir 失败。
    # 只在「斜杠 + 盘符」时剥，Unix 的 `/var/x.db` 不受影响。
    if re.match(r"^/[A-Za-z]:[\\/]", path):
        path = path[1:]
    parent = os.path.dirname(os.path.abspath(path))
    if not parent:
        return
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as e:
        logger.warning("无法创建 SQLite 数据目录 %s：%s", parent, e)


_ensure_sqlite_parent_dir(_URL_STR)

if _IS_SQLITE:
    engine = create_engine(
        settings.DATABASE_URL,
        pool_pre_ping=True,
        poolclass=QueuePool,
        pool_size=8,
        max_overflow=8,
        pool_timeout=30,
        future=True,
    )
else:
    engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True, pool_recycle=3600,
                            pool_timeout=30, pool_size=20, max_overflow=40,
                            connect_args=_connect_args, future=True)
if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(connection, _record):
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA synchronous=NORMAL")
        # 外键在 SQLite 默认关闭；上游表结构依赖它做级联，打开更接近 MySQL 语义。
        connection.execute("PRAGMA foreign_keys=ON")
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


# ---------------------------------------------------------------------------
# 定时任务专用连接池
# ---------------------------------------------------------------------------
#
# 为什么单独一个池：定时任务（每日签到 / 成长任务 / 保活）本来就是跑在
# `wb-scheduler` 守护线程里，不是独立进程 —— 但线程模型下它和对话共用**同一个
# engine**，也就共用同一个连接池（pool_size=20 + max_overflow=40）。
#
# 一次签到要逐个账号开 session 写入，实测能把池子占满；对话请求随后卡在
# `pool_timeout=30` 上拿不到连接，前端看到的就是 SSE 首字节一直不来。
# 这不是"线程够不够"的问题，是"池子有没有分家"的问题。
#
# 独立池（3 + 2）之后：签到最多占 5 个连接，对话的 60 个基本不受影响；
# 仍然是同一进程、同一条线程，不多开端口、不多开进程。
#
# SQLite 下收益有限（WAL 允许多读一写，瓶颈在文件锁不在池大小），但不有害；
# 真正解决问题场景是 MySQL —— 那里的池大小才是硬约束。
_SCHEDULER_POOL = max(1, int(os.getenv("ADMIN_SCHEDULER_DB_POOL", "3") or 3))
_SCHEDULER_OVERFLOW = max(0, int(os.getenv("ADMIN_SCHEDULER_DB_OVERFLOW", "2") or 2))

scheduler_engine = create_engine(
    settings.DATABASE_URL, pool_pre_ping=True, pool_recycle=3600,
    pool_timeout=15, pool_size=_SCHEDULER_POOL,
    max_overflow=_SCHEDULER_OVERFLOW, connect_args=_connect_args, future=True)
if scheduler_engine.dialect.name == "sqlite":
    @event.listens_for(scheduler_engine, "connect")
    def _scheduler_sqlite_pragmas(connection, _record):
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")

SchedulerSessionLocal = sessionmaker(bind=scheduler_engine, autoflush=False,
                                     expire_on_commit=False)

# Heavy dashboard reads have their own small pool. A slow scan must not take
# the last connection needed to admit or settle a conversation.
_stats_connect_args = {}
if engine.dialect.name == "mysql" and engine.dialect.driver == "pymysql":
    _stats_connect_args = dict(connect_timeout=3, read_timeout=10, write_timeout=5)
stats_engine = create_engine(
    settings.DATABASE_URL, pool_pre_ping=True, pool_recycle=3600,
    pool_size=2, max_overflow=0, pool_timeout=1,
    connect_args=_stats_connect_args, future=True)
if stats_engine.dialect.name == "sqlite":
    @event.listens_for(stats_engine, "connect")
    def _stats_sqlite_pragmas(connection, _record):
        connection.execute("PRAGMA busy_timeout=1000")

StatsSessionLocal = sessionmaker(bind=stats_engine, autoflush=False,
                                expire_on_commit=False)


def get_stats_db():
    with StatsSessionLocal() as db:
        yield db


def is_locked_error(exc) -> bool:
    """是不是 SQLite `database is locked` / MySQL 锁等待超时、死锁（纯函数）。"""
    text_ = str(getattr(exc, "orig", None) or exc or "").lower()
    return ("database is locked" in text_ or "database table is locked" in text_
            or "lock wait timeout" in text_ or "deadlock found" in text_
            or "sqlite_busy" in text_)


def retry_on_locked(fn, *, attempts: int = 3, base_delay: float = 0.2):
    """执行 `fn()`；遇到锁冲突按 0.2s / 0.4s 退避重试，其余异常原样抛出。

    `fn` 必须自己开、关会话（重试时整段重来），例如记账：
    `retry_on_locked(lambda: _record_usage_once(...))`。
    """
    last = None
    for attempt in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 只重试锁冲突
            if not is_locked_error(exc) or attempt >= attempts - 1:
                raise
            last = exc
            time.sleep(base_delay * (2 ** attempt))
    raise last


def write_session():
    """写入用的新会话（proxy 记账走这里）。

    fork 版本在 SQLite 且开了 ADMIN_SQLITE_BEGIN_IMMEDIATE 时会先发 BEGIN IMMEDIATE；
    上游没有对应的 engine 钩子，这里与 SessionLocal() 等价。
    """
    return SessionLocal()
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_database():
    """若 DATABASE_URL 指向的库不存在则创建（仅 MySQL）。"""
    url = settings.DATABASE_URL
    if not url.startswith("mysql"):
        return
    db_name = url.split("/")[-1].split("?")[0]
    rest = url.split("://", 1)[1]
    user_pass, host_rest = rest.split("@", 1)
    user, pwd = (user_pass.split(":", 1) + [""])[:2] if ":" in user_pass else (user_pass, "")
    host_port = host_rest.split("/", 1)[0]
    host = host_port.split(":")[0]
    port = int(host_port.split(":")[1]) if ":" in host_port else 3306
    import pymysql

    conn = pymysql.connect(host=host, port=port, user=user, password=pwd, charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{_quote_db_name(db_name)}` CHARACTER SET utf8mb4")
        conn.commit()
    finally:
        conn.close()


#: 启动阶段访问数据库的重试次数与间隔（秒）。
#:
#: 为什么必须重试而不是直接抛：`_startup()` 里任何异常都会让 uvicorn 启动失败、
#: 进程直接退出。而这台机器内存只有 1870MB，MySQL 已被内核 OOM 杀掉过多次；
#: MySQL 重启的那几十秒里，服务启动必然失败并退出，nginx 侧表现为 502
#: —— 这正是「线上老是崩、老师就断开了」的直接成因。
#: 改为「重试 + 降级启动」后：MySQL 短暂不可用只会让请求返回 503，
#: 进程不再退出，MySQL 一恢复（连接池有 pool_pre_ping）就自动恢复正常。
_STARTUP_RETRIES = 30
_STARTUP_RETRY_INTERVAL = 2.0


def _retry_db_startup(label: str, fn) -> bool:
    """带退避地执行启动期数据库操作；全部失败时返回 False（调用方降级启动）。"""
    last: Exception | None = None
    for attempt in range(1, _STARTUP_RETRIES + 1):
        try:
            fn()
            if attempt > 1:
                logger.warning("数据库%s在第 %d 次尝试后恢复", label, attempt)
            return True
        except Exception as e:  # 含 pymysql 连接异常 / SQLAlchemy 异常
            last = e
            if attempt == 1 or attempt % 5 == 0:
                logger.warning(
                    "数据库%s失败（第 %d/%d 次）：%s；%ss 后重试",
                    label, attempt, _STARTUP_RETRIES, e, _STARTUP_RETRY_INTERVAL,
                )
            time.sleep(_STARTUP_RETRY_INTERVAL)
    logger.error(
        "数据库%s在 %d 次重试后仍失败，服务将以降级模式启动"
        "（进程保持存活，请求返回 503；数据库恢复后无需重启即可自愈）。最后错误：%s",
        label, _STARTUP_RETRIES, last,
    )
    return False


def init_db() -> bool:
    """建表 + 迁移。返回 True 表示成功；False 表示数据库暂不可用（降级启动）。

    绝不向上抛异常：调用方在 FastAPI 的 startup 钩子里，抛出去会让整个服务退出。
    """
    def _do():
        from admin import models  # noqa: F401  确保模型已注册

        Base.metadata.create_all(bind=engine)
        _ensure_column("request_audits", "account_id", "INT", "NULL")
        _ensure_column("request_audits", "client_ip", "VARCHAR(64)", "DEFAULT ''")
        _ensure_column("request_audits", "user_agent", "VARCHAR(512)", "DEFAULT ''")

        # 迁移：封禁表的自动过期时间（NULL = 永久封禁）。
        #
        # 老库没有这一列，而 `is_blocked_ip()` 会按模型读全部列 —— 缺列会让
        # 封禁查询直接抛异常，被 `except` 吞掉后退化成「谁都没被封」，
        # 也就是**风控静默失效**。这种失效比报错更危险，所以迁移必须补齐。
        _ensure_column("blocked_ips", "expires_at", "DATETIME", "NULL")

        # join_invites 表（自助注册凭证）由 create_all 自动建表 —— 它是
        # 全新的表而非老表的加列，所以不需要 _ensure_column。
        #
        # 语义是 fail-closed：表里一张有效凭证都没有 → `/join` 与
        # `/api/join/*` 整体关闭（见 admin/join_gate.py）。
        #
        # 2026-11-05 加固：加 `epoch` 代次列。任何一次总闸 toggle 都会 +1，
        # 旧代次的邀请码立即失效 —— 不需要逐条删，也就不会漏删。
        _ensure_column("join_invites", "epoch", "INT", "NOT NULL DEFAULT 1")
        _ensure_index("join_invites", "ix_join_invites_epoch", ("epoch",))

        # admin_sessions / join_tickets 都是新表，create_all 会建。

        # 迁移：给 api_keys 表加 key_full 列（若不存在）
        _ensure_column("api_keys", "key_full", "VARCHAR(2048)", "DEFAULT ''")

        # 迁移：多平台 / 精细化 Key 的两个列。
        #
        # 桌面版（EXE）用的是**长期存在的 SQLite 库**，老库里这两列都不存在。
        # 漏了迁移的后果不是「功能缺失」而是**接口直接 500**：
        # SQLAlchemy 按模型 SELECT 全部列，表里少一列就整条查询失败 ——
        # 表现为 /api/keys 返回 500、控制台「API Keys」页空白。
        #
        # 实测：`api_keys` 缺 aggregate / account_ids 两项时，
        # GET /api/keys → 500 Internal Server Error。
        # Legacy keys predate this flag and retain their original routing.
        # New ORM/API creations explicitly default to False.
        _ensure_column("api_keys", "aggregate", "BOOLEAN", "DEFAULT 1")
        _ensure_column("api_keys", "account_ids", "TEXT", "")

        # 迁移：给 model_configs 表补齐倍率相关列（旧实例可能缺）
        _ensure_column("model_configs", "credit_multiplier", "FLOAT", "DEFAULT 0")
        _ensure_column("model_configs", "credits_raw", "VARCHAR(120)", "DEFAULT ''")
        _ensure_column("model_configs", "description", "TEXT", "")
        _ensure_column("model_configs", "upstream_metadata", "TEXT", "")

        # 迁移：给 schedules 表加 stop_after 列（daily_checkin 任务的「停止领取时间」）
        _ensure_column("schedules", "stop_after", "DATETIME", "NULL")
        # 上游封禁标记：与 status 分开，便于区分「主动停用」与「被上游限制」
        _ensure_column("accounts", "ban_kind", "VARCHAR(32)", "DEFAULT ''")
        _ensure_column("accounts", "ban_at", "DATETIME", "NULL")
        _ensure_column("accounts", "ban_reason", "VARCHAR(500)", "DEFAULT ''")
        # Older MySQL versions reject defaults on TEXT. Existing rows may be
        # NULL; schedule timing treats NULL and an empty config identically.
        _ensure_column("schedules", "timing_config", "TEXT", "NULL")

        # 迁移：登录管理（设备列表显示用，2026-11-10）
        _ensure_column("admin_sessions", "device_label", "VARCHAR(120)", "DEFAULT ''")
        _ensure_column("admin_sessions", "ip_label", "VARCHAR(120)", "DEFAULT ''")

        # 迁移：给 usage_logs 表加详细用量与真实客户端 IP 列
        _ensure_column("usage_logs", "prompt_tokens", "INT", "NULL")
        _ensure_column("usage_logs", "completion_tokens", "INT", "NULL")
        _ensure_column("usage_logs", "total_tokens", "INT", "NULL")
        _ensure_column("usage_logs", "cached_tokens", "INT", "NULL")
        _ensure_column("usage_logs", "client_ip", "VARCHAR(64)", "DEFAULT ''")
        _ensure_column("usage_logs", "use_case", "VARCHAR(64)", "DEFAULT ''")
        _ensure_column("usage_logs", "reasoning_effort", "VARCHAR(32)", "DEFAULT ''")
        # 迁移：给 usage_logs 表加请求级表格日志字段
        _ensure_column("usage_logs", "seq", "INT", "DEFAULT 0")
        _ensure_column("usage_logs", "ttfb_ms", "INT", "NULL")
        _ensure_column("usage_logs", "latency_ms", "INT", "NULL")
        _ensure_column("usage_logs", "error_kind", "VARCHAR(32)", "DEFAULT ''")
        _ensure_column("usage_logs", "diagnostic_json", "TEXT", "NULL")
        # 迁移：平台归属。
        #
        # 为什么必须显式存而不是靠 `account_id` 反查：
        #   1. 账号删除后日志就失去归属（历史上已积累 204 条孤儿）；
        #   2. 每次按平台统计都要 JOIN accounts，平台一多就是多次全表扫；
        #   3. 平台自己写日志时本就知道自己是谁，白存一份更简单可靠。
        # 新写入由各平台网关填值；历史行由 `_backfill_usage_platform()` 回填。
        _ensure_column("usage_logs", "platform", "VARCHAR(24)", "DEFAULT ''")
        _ensure_index("usage_logs", "ix_usage_logs_platform",
                      ("platform", "created_at"))

        # 迁移：给 accounts 表加稳定性状态机字段
        _ensure_column("accounts", "err_count", "INT", "DEFAULT 0")
        _ensure_column("accounts", "cool_until", "DATETIME", "NULL")
        _ensure_column("accounts", "cool_kind", "VARCHAR(16)", "DEFAULT ''")
        _ensure_column("accounts", "last_err_at", "DATETIME", "NULL")
        _ensure_column("accounts", "last_err_msg", "VARCHAR(255)", "DEFAULT ''")
        _ensure_column("accounts", "last_upstream_error", "TEXT", "NULL")
        _ensure_column("accounts", "selection_priority", "INT", "NULL")
        _ensure_column("accounts", "max_in_flight", "INT", "NULL")
        _ensure_column("account_model_cool", "upstream_error", "TEXT", "NULL")
        _ensure_column("account_model_cool", "reset_source", "VARCHAR(24)", "DEFAULT ''")
        _ensure_column("accounts", "last_picked_at", "DATETIME", "NULL")
        # 余额/积分快照的「上次刷新时间」：任务靠它判断哪些号是 stale 的，
        # 而不是每轮把整个池子重新刷一遍（几千个号那样会永远刷不完）。
        _ensure_column("accounts", "balance_synced_at", "DATETIME", "NULL")
        _ensure_index("accounts", "ix_accounts_balance_synced",
                      ("platform", "status", "balance_synced_at"))

        # 迁移：定时任务上的「出口代理 + 并发」配置
        #
        # 为什么挂在任务上而不是全局：签到可以慢（当天跑完就行，用 1~2 并发），
        # 余额刷新要快但不能把 IP 打死（用代理组 + 适度并发）。
        # 两类任务的节奏完全不同，全局一个值必然顾此失彼。
        _ensure_column("schedules", "proxy_pool", "VARCHAR(32)", "DEFAULT ''")
        _ensure_column("schedules", "concurrency", "INT", "DEFAULT 0")
        _ensure_column("schedules", "time_budget_minutes", "INT", "DEFAULT 0")
        _ensure_column("schedules", "stale_minutes", "INT", "DEFAULT 0")

        # 迁移：熔断 / session-dead 连续计数 / 连败降权 / 快过期积分
        # 这些是「跨重启必须保留」的状态：重启后失忆会导致重新踩同一批雷
        # （冷账号被当健康号选中，再被上游拒一次）。
        _ensure_column("accounts", "breaker_until", "DATETIME", "NULL")
        _ensure_column("accounts", "breaker_fails", "INT", "DEFAULT 0")
        _ensure_column("accounts", "session_dead_fails", "INT", "DEFAULT 0")
        _ensure_column("accounts", "consecutive_fails", "INT", "DEFAULT 0")
        _ensure_column("accounts", "degrade_until", "DATETIME", "NULL")
        _ensure_column("accounts", "credits_expiring", "INT", "DEFAULT 0")

        # 迁移：积分到期口径字段（见 admin/credits.py）。
        # credits_expiring 的历史窗口是 30 天，而官方与参考实现按 7 天判定
        # 「快过期」；这两件事必须分开存，否则调度用的窗口会和界面显示的对不上。
        _ensure_column("accounts", "credits_expiring_soon", "INT", "DEFAULT 0")
        _ensure_column("accounts", "credits_soonest_expire_at", "DATETIME", "NULL")
        _ensure_column("accounts", "credits_evergreen", "INT", "DEFAULT 0")
        _ensure_column("accounts", "credits_expired", "INT", "DEFAULT 0")
        _ensure_column("accounts", "credits_snapshot", "TEXT", "NULL")
        _ensure_column("accounts", "credits_synced_at", "DATETIME", "NULL")

        # 迁移：api_keys 加 group_id 列（绑定模型分组；0=不限制）
        _ensure_column("api_keys", "group_id", "INT", "DEFAULT 0")
        _ensure_column("api_keys", "account_id", "INT", "NULL")
        _ensure_column("api_keys", "max_concurrent", "INT", "NULL")
        _ensure_column("api_keys", "rate_per_minute", "INT", "NULL")
        # 迁移：多平台网关。历史号池与 Key 全部属于 workbuddy，因此默认值即回填值；
        # 空串（''）是 `_ensure_column` 给不出默认值时的历史残留，读取时也按
        # workbuddy 解释（见 admin/platform/registry.py:spec_of_account）。
        _ensure_column("accounts", "platform", "VARCHAR(24)", "DEFAULT 'workbuddy'")
        _ensure_index("accounts", "ix_accounts_platform", ("platform",))
        _ensure_column("api_keys", "platform", "VARCHAR(24)", "DEFAULT ''")
        # 定时任务也要按平台归属：否则 workbuddy 的签到/成长任务会把新平台的号
        # 一起拉进来（那些号没有这些接口，只会稳定报错并污染健康度统计）。
        _ensure_column("schedules", "platform", "VARCHAR(24)", "DEFAULT 'workbuddy'")
        # 模型表保持一张公共表，只按平台分组展示：几十个模型混在一起，
        # 光看名字分不清是哪个平台的。
        _ensure_column("model_configs", "platform", "VARCHAR(24)", "DEFAULT 'workbuddy'")
        _ensure_index("model_configs", "ix_model_configs_platform", ("platform",))
        # 回填：列早于本次改造就已存在（旧版建过），因此 `_ensure_column` 不会
        # 补默认值，老行全是空串。不重建就无法按平台过滤号池。
        _backfill_platform()
        # 回填 usage_logs.platform：必须在 `_backfill_platform()` **之后**，
        # 因为它依赖 accounts.platform 已经被修正成具体平台名。
        _backfill_usage_platform()
        # 归一「区级平台名」-> storage 平台（trae-cn/intl -> trae），
        # 否则统计与筛选里会出现两条同名的「Trae 国内版」。
        _normalize_usage_platform_values()
        # 数据迁移：给 marvis 补一条 `main-auto` 的模型配置（幂等、只插不改）。
        # 没有这一行时 `model_configs` 里 marvis 是空的，
        # `dispatch.resolve()` 按模型名选平台拿不到候选，请求会掉进
        # 「无头分摊」策略（raccoon）→ 404 `model_not_found`。
        _seed_marvis_main_auto()
        # 修复历史脏数据：负倍率曾经把 `api_keys.credit_used` 反向冲成负数
        # （issue #78，「已用 -61.754 / 剩余 1561.75 / 使用率 -4.1%」）。
        _repair_negative_key_credits()
        # 修复历史脏数据：`0000-00-00 00:00:00` 会被 pymysql 读成字符串，
        # 让 `row.created_at.isoformat()` 直接 AttributeError（模型配置页 500）。
        _normalize_zero_datetimes()
        # 迁移：视频任务表（OpenAI /v1/videos 的对外 ID ↔ 上游任务 + 账号）。
        # 老库没有这张表时 create_all 会建；此处只为「表已存在但缺字段」的
        # 半升级状态兜底（历史版本曾在同一路径上改过列）。
        _ensure_column("video_tasks", "usage_log_id", "INT", "DEFAULT 0")
        _ensure_column("video_tasks", "credits", "FLOAT", "DEFAULT 0")
        _ensure_column("video_tasks", "progress", "INT", "DEFAULT 0")
        _ensure_column("video_tasks", "result_json", "TEXT", "NULL")
        _ensure_column("video_tasks", "expires_at", "DATETIME", "NULL")
        _ensure_column("video_tasks", "completed_at", "DATETIME", "NULL")
        _ensure_index("video_tasks", "ix_video_tasks_key_created", ("api_key_id", "created_at"))
        _ensure_index("video_tasks", "ix_video_tasks_status_created", ("status", "created_at"))
        # 迁移：内置智能体的会话与媒体资产。create_all 会建表，这里补索引
        # （老库升级时表可能已存在但缺索引）。
        _ensure_index("agent_conversations", "ix_agent_conv_key_updated",
                      ("api_key_id", "updated_at"))
        # 会话的思考设置与置顶：老库升级时补列。
        _ensure_column("agent_conversations", "reasoning", "VARCHAR(16)", "DEFAULT ''")
        _ensure_column("agent_conversations", "thinking", "INT", "NULL")
        _ensure_column("agent_conversations", "pinned_at", "DATETIME", "NULL")
        _ensure_index("agent_assets", "ix_agent_asset_key_created",
                      ("api_key_id", "created_at"))
        _ensure_index("agent_assets", "ix_agent_asset_conv", ("conversation_id",))
        # Ownership must have a database constraint, including concurrent creates.
        next(i for i in models.ApiKey.__table__.indexes
             if i.name == "ux_api_keys_account").create(bind=engine, checkfirst=True)

        # 迁移：使用记录/日志的查询索引。
        #
        # 为什么必须在迁移里建而不是只靠 create_all：老库的表已经存在，
        # create_all 对已存在的表**什么都不做**，索引永远建不上，
        # 「按账号查询慢」的根因就一直在。这里显式补齐（幂等）。
        #
        # 这几个复合索引的列序都是「等值过滤列 + created_at」：
        # 过滤完直接沿索引倒序取前 N 行，省掉回表排序 ——
        # 这正是使用记录分页从「先全表过滤再 filesort」变成「索引扫描」的关键。
        _ensure_index("usage_logs", "ix_usage_logs_created_id", ("created_at", "id"))
        _ensure_index("usage_logs", "ix_usage_logs_account_created", ("account_id", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_key_created", ("api_key_id", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_model_created", ("model", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_error_created", ("error_kind", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_ip_created", ("client_ip", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_account_id", ("account_id", "id"))
        _ensure_index("usage_logs", "ix_usage_logs_key_id", ("api_key_id", "id"))
        _ensure_index("usage_logs", "ix_usage_logs_model_id", ("model", "id"))
        # 2026-11-28 性能批次：管理面板页面加载的三个大查询热点。
        # （use_case 聚合 / IP 活动覆盖 / Key 视角 IP 汇总覆盖，见 models.py 注释）
        _ensure_index("usage_logs", "ix_usage_logs_usecase_created", ("use_case", "created_at"))
        _ensure_index("usage_logs", "ix_usage_logs_ip_window_cov", ("client_ip", "created_at",
                                                                    "error_kind", "credits", "total_tokens"))
        _ensure_index("usage_logs", "ix_usage_logs_key_ip_created", ("api_key_id", "created_at", "client_ip"))
        # 设备面板 last_seen 排序 / 按 Key 过滤设备 / 封禁身份检查。
        _ensure_index("client_identity_seen", "ix_client_identity_seen_last_seen", ("last_seen",))
        _ensure_index("client_identity_seen", "ix_client_identity_seen_key_last_seen", ("key_id", "last_seen"))
        _ensure_index("client_identities", "ix_client_identities_blocked", ("blocked",))
        _ensure_index("request_audits", "ix_request_audit_ip_started", ("client_ip", "started_at"))
        _ensure_index("accounts", "ix_accounts_status", ("status",))
        _ensure_index("accounts", "ix_accounts_uid", ("uid",))
        _ensure_index("account_model_cool", "ix_account_model_cool_model_until", ("model", "until"))
        # 本部署没有 xingchi_reward_events 表（奖励模块未启用），
        # 对不存在的表建索引会在每次启动打一条 warning，故不加。

        # 迁移：创建 system_settings / schedules 表（create_all 已处理，这里仅兜底）

    return _retry_db_startup("建表/迁移", _do)


def wait_database_ready() -> bool:
    """确保数据库存在（带重试）。返回 False 表示暂不可用，调用方降级启动。"""
    return _retry_db_startup("连接/建库", ensure_database)


def _backfill_usage_platform() -> None:
    """把 `usage_logs.platform` 的空值按账号归属回填（幂等）。

    这是**一次性历史修复**，不是运行时依赖：新日志由写入方直接带上
    `platform`。回填用 `account_id -> accounts.platform` 关联，
    关联不上的（账号已删）留空串 —— 它们不属于任何现存平台，
    统计时天然被排除，这正是我们要的语义。
    """
    try:
        with engine.begin() as conn:
            if engine.dialect.name == "sqlite":
                conn.execute(text(
                    'UPDATE usage_logs SET platform = COALESCE('
                    '(SELECT a.platform FROM accounts a WHERE a.id = usage_logs.account_id),'
                    " '') WHERE platform IS NULL OR platform = ''"))
            else:
                conn.execute(text(
                    "UPDATE `usage_logs` ul LEFT JOIN `accounts` a "
                    "ON a.id = ul.account_id "
                    "SET ul.platform = COALESCE(a.platform, '') "
                    "WHERE ul.platform IS NULL OR ul.platform = ''"))
    except Exception as e:  # noqa: BLE001 - 回填失败不该阻塞启动
        logger.warning("usage_logs.platform 回填失败（不影响启动）：%s", e)


def _normalize_usage_platform_values() -> None:
    """把 `usage_logs.platform` 里的「区级 id」收敛成 storage 平台（幂等）。

    Trae 的两个区共用一张账号池与一张模型表，但早期网关把 `trae-cn` /
    `trae-intl` 直接写进了 platform 列。结果是统计里出现两条同名
    「Trae 国内版」，平台筛选也分裂成两个桶。这里按 registry 的
    `id -> storage()` 关系一次性修正历史行；新行由 `shared.record_usage`
    在写入时就归一。
    """
    try:
        from admin.platform import registry

        pairs = []
        for spec in registry.all_platforms(enabled_only=False):
            storage = str(spec.storage() or "").lower()
            ident = str(spec.id or "").lower()
            if storage and ident and ident != storage:
                pairs.append((ident, storage))
        if not pairs:
            return
        with engine.begin() as conn:
            for ident, storage in pairs:
                if engine.dialect.name == "sqlite":
                    conn.execute(text(
                        "UPDATE usage_logs SET platform = :storage WHERE platform = :ident"),
                        {"storage": storage, "ident": ident})
                else:
                    conn.execute(text(
                        "UPDATE `usage_logs` SET `platform` = :storage "
                        "WHERE `platform` = :ident"),
                        {"storage": storage, "ident": ident})
    except Exception as e:  # noqa: BLE001 - 回填失败不该阻塞启动
        logger.warning("usage_logs.platform 归一失败（不影响启动）：%s", e)


def _backfill_platform() -> None:
    """把 platform 为空串的历史行回填成 workbuddy（幂等）。

    为什么必须单独回填：`_ensure_column` 只在**列不存在**时执行 ALTER，
    而 `platform` 列在更早的版本里就已经建过（无默认值），于是老行全是空串。
    空串会让「按平台过滤号池」把现有账号全部过滤掉 —— 表现就是升级后
    所有请求都报「无可用账号」，这是最坏的回归形态，因此这里强制收敛。

    `schedules` 同理：定时任务若 platform 为空，`_platform_of()` 会回落
    workbuddy，但显式回填能让界面直接显示归属，不必靠代码兜底。
    """
    targets = (("accounts", "platform", "workbuddy"),
               ("schedules", "platform", "workbuddy"),
               ("model_configs", "platform", "workbuddy"))
    for table, column, value in targets:
        try:
            with engine.begin() as conn:
                if engine.dialect.name == "sqlite":
                    conn.execute(text(
                        f'UPDATE "{table}" SET {column}=:v '
                        f"WHERE {column} IS NULL OR {column}=''"), {"v": value})
                else:
                    conn.execute(text(
                        f"UPDATE `{_safe_ident(table)}` SET `{_safe_ident(column)}`=:v "
                        f"WHERE `{_safe_ident(column)}` IS NULL OR `{_safe_ident(column)}`=''"),
                        {"v": value})
        except Exception as e:  # noqa: BLE001 - 回填失败不该阻塞启动
            logger.warning("%s.%s 回填失败（不影响启动）：%s", table, column, e)


def _seed_marvis_main_auto() -> None:
    """给 marvis 补一条 `main-auto` 配置（幂等：先查后插，绝不改已有行）。

    ## 为什么需要这条数据迁移

    `main-auto` 是腾讯 Marvis 的**上游槽位名**，也是最早对外文档里的调用名。
    `model_configs` 里没有 marvis 的行时：

      * `dispatch.resolve()` 第 3 步「按模型名查 `model_configs`」拿不到候选；
      * 于是落到第 4 步「无头分摊」策略（线上 priority=1 是 raccoon）；
      * raccoon 的清单里没有 `main-auto` → 404 `model_not_found`。

    带上 `X-Platform: marvis` 时走的是显式平台分支，所以「带头能通、
    不带头 404」—— 这正是最难排查的那种半通状态。

    ## 为什么倍率是 -1.0

    `shared.credits_for()` 只对**正倍率**计费，`< 0` 是「无倍率概念」标记
    （Marvis 按 token 计量）。写 -1.0 才能保持现在的 `credits = 0`，
    既不误扣，也不会像 0 那样被判成「免费模型」。

    ## 为什么只 INSERT

    运营可能在控制台手调过这一行（启停 / 展示名 / 倍率），启动时覆盖等于
    把人的配置改回去。所以：**存在就完全不动**，不存在才插一条默认值。
    """
    try:
        with engine.begin() as conn:
            exists = conn.execute(text(
                "SELECT 1 FROM model_configs "
                "WHERE LOWER(platform) = :p AND LOWER(model_id) = :m LIMIT 1"),
                {"p": "marvis", "m": "main-auto"}).first()
            if exists:
                return
            # 时间戳由 Python 给（UTC，与 ORM 写入的行同口径），
            # 不用 CURRENT_TIMESTAMP：MySQL 给服务器本地时间，混在一起排序会错位。
            now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(text(
                "INSERT INTO model_configs "
                "(level, platform, model_id, enabled, note, credit_multiplier, "
                "credits_raw, description, upstream_metadata, created_at, updated_at) "
                "VALUES ('system', :p, :m, 1, :note, -1.0, '', '', :meta, :now, :now)"),
                {"p": "marvis", "m": "main-auto",
                 "note": "DeepSeek-V4.1-Flash", "now": now,
                 "meta": '{"name": "DeepSeek-V4.1-Flash"}'})
            logger.info("已为 marvis 补上 main-auto 模型配置")
    except Exception as e:  # noqa: BLE001 - 数据迁移失败不该阻塞启动
        logger.warning("marvis/main-auto 种子写入失败（不影响启动）：%s", e)


def _repair_negative_key_credits() -> None:
    """把 `api_keys.credit_used` 里的负值归零（幂等，只改负值行）。

    ## 为什么要这一步（issue #78）

    「已用」在语义上只增不减，负值一定是记账写坏的结果：倍率 `-1` 是
    「无倍率概念」标记，旧代码把真值判断当「有倍率」，于是每条请求都算出
    负积分并累加进去。修复写入侧之后，历史行仍然带着负值 ——
    界面继续显示「已用 -61.754 / 使用率 -4.1%」，用户以为没修。

    归零而不是置成某个正数：负值是**凭空多出来的额度**，没有任何依据能
    反推出「真实消耗是多少」；归零等于把这一笔错账抹掉，与界面已有的
    「重置已用额度」按钮同语义，不会凭空扣用户的额度。

    同理修 `accounts.balance_remain` 的上界 —— 旧代码 `balance - int(credits)`
    在 credits 为负时会把余额**加多**。抬高的部分无法区分「真实的充值」
    与「错账」，因此这里**不动余额**，只在日志里留一行提示，
    由运营用同步按钮拉上游真实余额覆盖。
    """
    try:
        with engine.begin() as conn:
            dialect = engine.dialect.name
            q = ("UPDATE api_keys SET credit_used = 0 WHERE credit_used < 0"
                 if dialect == "sqlite" else
                 "UPDATE `api_keys` SET `credit_used` = 0 WHERE `credit_used` < 0")
            result = conn.execute(text(q))
            fixed = int(getattr(result, "rowcount", 0) or 0)
        if fixed:
            logger.warning("已修正 %d 个 Key 的负数「已用额度」（负倍率记账事故，issue #78）；"
                           "账号余额请用「同步余额」拉上游真值覆盖", fixed)
    except Exception as e:  # noqa: BLE001 - 数据修复失败不该阻塞启动
        logger.warning("负数「已用额度」修复失败（不影响启动）：%s", e)


def _normalize_zero_datetimes() -> None:
    """把 ``0000-00-00 00:00:00`` 收敛成 NULL（幂等，只扫小表）。

    ## 为什么必须修（2026-12-09「模型配置页 500」）

    非严格模式的 MySQL 允许把解析不出来的值写成零值日期（历史导入用过
    不带列名的 `INSERT ... SELECT`，列错位后时间戳列就吃了 0）。pymysql 的
    `convert_datetime` **解析失败时不抛异常，原样返回字符串**，于是：

        row.created_at              # 声明是 DateTime，实际是 str
        row.created_at.isoformat()  # AttributeError -> 500
        # 'str' object has no attribute 'isoformat'

    线上 `model_configs` 79 行中招；同一份脏数据只影响「正好翻到那一页」的
    接口，报错看起来像随机故障，所以这里在启动时一次性收敛。

    ## 判定为什么用 `YEAR(col)=0`

    不写成 ``col = '0000-00-00 00:00:00'``：开了 `NO_ZERO_DATE` 的实例连
    **比较**都会报 1525（Incorrect DATETIME value），修数据的语句不该被同一份
    脏数据卡住。`YEAR()` 对零值日期返回 0、对 NULL 返回 NULL，两者都好区分。

    只扫「行数可控」的表。`usage_logs` 这种千万级表在本函数里不做全表扫描，
    需要时用 `scripts/repair_model_configs.py` 那类脚本在维护窗口跑。
    """
    targets = ("model_configs", "accounts", "api_keys", "schedules", "video_tasks")
    if engine.dialect.name == "sqlite":
        return  # SQLite 没有零值日期，直接跳过
    for table in targets:
        if not _IDENT_RE.match(table):
            continue
        for column in ("created_at", "updated_at"):
            try:
                with engine.begin() as conn:
                    result = conn.execute(text(
                        f"UPDATE `{table}` SET `{column}` = NULL "
                        f"WHERE `{column}` IS NOT NULL AND YEAR(`{column}`) = 0"))
                    fixed = int(getattr(result, "rowcount", 0) or 0)
                if fixed:
                    logger.warning("%s.%s 有 %d 行零值日期（0000-00-00），已收敛成 NULL",
                                   table, column, fixed)
            except Exception as e:  # noqa: BLE001 - 修数据失败不该阻塞启动
                logger.warning("%s.%s 零值日期清理失败（不影响启动）：%s",
                               table, column, e)


def _ensure_column(table: str, col: str, col_type: str, default: str = ""):
    """检查并添加缺失的列（MySQL 兼容）。表名/列名经白名单校验；其余参数走绑定。"""
    try:
        if engine.dialect.name == "sqlite":
            exists = any(c["name"] == col for c in inspect(engine).get_columns(table))
            if not exists:
                with engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "{_safe_ident(table)}" '
                                      f'ADD COLUMN "{_safe_ident(col)}" {col_type} {default}'))
            return
        with engine.connect() as conn:
            result = conn.execute(
                text(
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:tbl AND COLUMN_NAME=:col"
                ),
                {"tbl": table, "col": col},
            )
            exists = result.scalar() or 0
            if not exists:
                # 表名/列名为编译期常量，经白名单校验后安全内插；col_type/default 亦为常量
                conn.execute(
                    text(
                        f"ALTER TABLE `{_safe_ident(table)}` "
                        f"ADD COLUMN `{_safe_ident(col)}` {col_type} {default}"
                    )
                )
                conn.commit()
    except Exception:
        pass  # 非 MySQL 或权限不足时静默跳过


def _ensure_index(table: str, index: str, columns: tuple[str, ...]) -> bool:
    """确保复合索引存在（幂等）。返回 True 表示本次新建。

    为什么必须显式建：`Base.metadata.create_all()` 对**已存在**的表不做任何事，
    所以老库上新加的索引永远不会生效 —— 这正是「按账号查询使用记录很慢」
    在升级后依然慢的原因。这里走 INFORMATION_SCHEMA 判断后 `CREATE INDEX`。

    索引名与列名都经 `_safe_ident` 白名单校验（只允许字母数字下划线），
    杜绝拼接注入；无法执行的方言（如 SQLite）静默跳过，不影响启动。
    """
    if not columns:
        return False
    try:
        if engine.dialect.name == "sqlite":
            with engine.begin() as conn:
                cols = ", ".join(f'"{_safe_ident(c)}"' for c in columns)
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "{_safe_ident(index)}" '
                                  f'ON "{_safe_ident(table)}" ({cols})'))
            return True
        with engine.connect() as conn:
            exists = conn.execute(
                text(
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:tbl AND INDEX_NAME=:idx"
                ),
                {"tbl": table, "idx": index},
            ).scalar() or 0
            if exists:
                return False
            cols = ", ".join(f"`{_safe_ident(c)}`" for c in columns)
            conn.execute(
                text(f"CREATE INDEX `{_safe_ident(index)}` "
                     f"ON `{_safe_ident(table)}` ({cols})")
            )
            conn.commit()
            logger.info("已创建索引 %s(%s)", index, ",".join(columns))
            return True
    except Exception as e:
        # 权限不足 / 方言不支持 / 并发建索引冲突：都不该让服务启动失败
        logger.warning("创建索引 %s 失败（不影响启动）：%s", index, e)
        return False
