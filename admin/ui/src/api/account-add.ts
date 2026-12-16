/**
 * 添加账号（S26）：能力声明 + 各添加方式的接口适配。
 *
 * 旧版实现散在：console-app.js（openAddAccount / submitAddAccount / import* / scan*）、
 * phone-session.js（短信登录）、platform-actions.js（平台动作声明）。
 * 后端：admin/routers/accounts.py（POST /api/accounts、/batch、/import-async、/import-local、
 * /scan-local）与各平台 /api/<平台>/auth/*（krowork / loomy / marvis / raccoon / wps-lingxi）。
 *
 * 设计原则（P6）：**按平台能力声明显示，不在页面里散落 if (platform === 'xxx')**。
 * 平台特有的授权流程集中在本文件的 PLATFORM_AUTH_FLOWS 表里，页面只问 addMethodsFor()。
 */
import { http, type Query } from './http'
import { fmtTime } from '@/utils/format'
import { t as defaultTranslate, type Translate } from '@/i18n'

/* ------------------------------------------------------------------ *
 * 类型
 * ------------------------------------------------------------------ */

/** 页面添加方式（对应「添加账号 ▾」的下拉项）。 */
export type AddMethodKey = 'phone' | 'authorize' | 'manual' | 'import' | 'scan' | 'batch-register'

export interface AddMethod {
  key: AddMethodKey
  label: string
  /** 不可用原因（有值时按钮禁用并显示原因，而不是消失——用户能知道为什么）。 */
  disabledReason?: string
}

/** /api/platforms 里本页用到的字段（PlatformSpec 的子集）。 */
export interface PlatformAddSpec {
  id?: string
  label?: string
  storage_platform?: string
  auth_mode?: string
  supports_local_scan?: boolean
  actions?: string[]
  notes?: string
}

/** 短信登录表单。 */
export interface PhoneForm {
  country: string
  phone: string
  code: string
  /** 新号注册需要补密码（loomy need_password）。 */
  password?: string
  name?: string
}

/** 浏览器授权的步骤状态。 */
export type AuthState = 'idle' | 'opened' | 'pending' | 'scanned' | 'authorized' | 'failed'

export interface BrowserAuthView {
  state: AuthState
  /** 是否已拿到可打开的授权地址。 */
  url: string
  accountId: number
  message: string
  qrImage?: string
  userCode?: string
  /** 服务端要求「把授权后的回调地址贴回来」（手机端 / 无浏览器部署）。 */
  needCallback?: boolean
  /** 服务端实际走的路：`browser`（无头浏览器扫码）/ `manual`（授权页 + 回调）。 */
  mode?: string
}

/** 导入解析结果的一行（预览表格）。 */
export interface ImportPreviewRow {
  index: number
  name: string
  uid: string
  /** 该行最终提交的凭证 JSON 原文。 */
  authJson: string
  /** 结构是否像凭证（能 JSON.parse 且非空）。 */
  valid: boolean
  reason: string
  selected: boolean
  /** 来源文件名（从「选择文件」导入时才有；粘贴行为空）。 */
  file?: string
}

export interface ImportParseResult {
  rows: ImportPreviewRow[]
  /** 可以直接提交的 items（只含结构有效的行）。 */
  items: Array<{ name: string; auth_json: string }>
  /** 非 WB 平台要用原文交给后端（各家备份形态不同）。 */
  text: string
  valid: number
  invalid: number
}

/** GET /api/accounts/scan-local 的一项。 */
export interface ScanLocalItem {
  file?: string
  name?: string
  uid?: string
  nickname?: string
  expires?: string
  expires_at?: string | number
  in_pool?: boolean
  pooled?: boolean
  exists?: boolean
  error?: string
}

export interface ScanLocalPayload {
  dir: string
  exists: boolean
  active_uid: string | null
  items: ScanLocalItem[]
  pool_total?: number
  pool_only?: number
  pool_only_sample?: string[]
}

export interface ScanPreviewRow extends Record<string, unknown> {
  file: string
  name: string
  uid: string
  expires: string
  inPool: boolean
  active: boolean
  error: string
  selected: boolean
}

/* ------------------------------------------------------------------ *
 * 平台授权流程声明（平台特有逻辑集中在这里）
 * ------------------------------------------------------------------ */

export interface AuthFlowSpec {
  kind: 'phone' | 'browser'
  /** 手机号登录：先准备会话（krowork 需要先 begin 拿 auth_id）。 */
  prepare?: { path: string; body?: (form: PhoneForm) => Record<string, unknown> }
  /** 发送验证码。 */
  send?: { path: string; body: (form: PhoneForm, session: Record<string, unknown>) => Record<string, unknown> }
  /** 提交验证码（成功后账号入池）。 */
  verify?: { path: string; body: (form: PhoneForm, session: Record<string, unknown>) => Record<string, unknown> }
  /**
   * 手机号关联多个账号时的选择提交。
   *
   * 一个手机号可能同时挂着个人号与企业号，上游默认回第一个（往往是企业号）——
   * 替用户选等于偷偷把号加进某个租户。所以 verify 返回 `needs_account` 时
   * 必须让用户在这里选一次，`index` 就是 verify 回执里 `accounts[].index`。
   */
  select?: {
    path: string
    body: (form: PhoneForm, session: Record<string, unknown>, index: number) => Record<string, unknown>
  }
  /** 浏览器授权：发起。 */
  begin?: {
    path: string
    body?: (platformId: string) => Record<string, unknown>
    query?: (platformId: string) => Query
  }
  /** 浏览器授权：轮询会话；session 保存 begin 返回的 auth_id/nonce。 */
  poll?: {
    path: string
    query?: (session: Record<string, unknown>) => Query
  }
  fallback?: {
    kind: 'callback' | 'cookie' | 'password'
    path: string
    body: (form: AuthFallbackForm, session: Record<string, unknown>) => Record<string, unknown>
    /** 兜底入口的说明文案 key（缺省按 kind 取 i18n 里的通用文案）。 */
    hintKey?: string
  }
  /**
   * 兜底入口：主动切到「授权页 + 回调提交」。
   *
   * 只在平台确实有这条老链路时声明。手机端（APK）与没有 Edge/Chrome 的部署
   * 拿不到服务端浏览器，`begin` 会自己回落；这个入口用于 begin 走了浏览器
   * 但 CDP 起不来（异步失败）时手动切过去。
   */
  manual?: {
    path: string
    body?: () => Record<string, unknown>
  }
  /**
   * 浏览器授权：取消（可选）。
   *
   * 声明了就在「关抽屉 / 换方式 / 重新发起」时调一次，让服务端立刻收掉会话
   * （浏览器进程、上游连接池都是一个会话一份）。没声明就只能靠服务端 TTL。
   */
  cancel?: {
    path: string
    query?: (session: Record<string, unknown>) => Query
    body?: (session: Record<string, unknown>) => Record<string, unknown>
  }
  /**
   * 发起授权后，前端要不要自己 `window.open` 登录地址。
   *
   * 服务端自己开了独立浏览器（回执 `opened: true`）时必须为 false，
   * 否则会多弹一个默认浏览器标签页。
   */
  autoOpenUrl?: boolean
}

export interface AuthFallbackForm {
  value: string
  username: string
  password: string
}

/**
 * 各平台真实的授权接口（来自 admin/platform/<平台>/routers/accounts.py）。
 *
 * 没收录的平台不会出现对应的添加方式 —— 宁可不显示，也不给一个点了 404 的按钮。
 */
export const PLATFORM_AUTH_FLOWS: Record<string, AuthFlowSpec> = {
  // WorkBuddy：手机号验证码登录（接口位于 admin/routers/login.py）。
  workbuddy: {
    kind: 'phone',
    prepare: { path: '/api/login/start' },
    send: {
      path: '/api/login/send',
      body: (form, session) => ({
        sid: String(session.sid || ''),
        mobile: form.phone,
        country_code: String(form.country || '+86').replace(/\D/g, '') || '86',
      }),
    },
    verify: {
      path: '/api/login/verify',
      body: (form, session) => ({ sid: String(session.sid || ''), code: form.code }),
    },
    // 多账号（个人号 + 企业号）时必须让用户选，不能吃上游默认的第一个。
    select: {
      path: '/api/login/select',
      body: (_form, session, index) => ({ sid: String(session.sid || ''), index }),
    },
  },
  // Loomy：手机号 + 验证码（老号直接登录、新号需要补密码）
  loomy: {
    kind: 'phone',
    send: { path: '/api/loomy/auth/sms', body: (form) => ({ phone: form.phone }) },
    verify: {
      path: '/api/loomy/auth/verify',
      body: (form, session) => ({
        phone: form.phone,
        code: form.code,
        msgid: session.msgid || session.id || '',
        ...(form.password ? { password: form.password } : {}),
        ...(form.name ? { name: form.name } : {}),
      }),
    },
  },
  // krowork：先 begin 拿 auth_id，再发码 / 提交（登录态只有 30 分钟）
  krowork: {
    kind: 'phone',
    prepare: { path: '/api/krowork/auth/begin', body: () => ({ realm: 'cn' }) },
    send: {
      path: '/api/krowork/auth/send-code',
      body: (form, session) => ({
        auth_id: session.auth_id || session.id || '',
        phone: form.phone,
        country: form.country || '+86',
      }),
    },
    verify: {
      path: '/api/krowork/auth/submit',
      body: (form, session) => ({
        auth_id: session.auth_id || session.id || '',
        phone: form.phone,
        code: form.code,
        country: form.country || '+86',
      }),
    },
  },
  // 二维码 / 设备授权（打开授权地址 → 轮询 → 入池）
  marvis: {
    kind: 'browser',
    begin: { path: '/api/marvis/auth/begin' },
    poll: { path: '/api/marvis/auth/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
    // 手机端（APK）与没有 Edge/Chrome 的部署：`begin` 会自己回落成
    // `mode=manual`（授权页 + 粘贴回调）。这个入口给「begin 走了浏览器但
    // 无头浏览器起不来」的情况留一条手动切换的路。
    manual: { path: '/api/marvis/auth/start', body: () => ({ login_type: 'QC' }) },
    fallback: {
      kind: 'callback',
      path: '/api/marvis/auth/submit',
      body: (form, session) => ({ auth_id: String(session.auth_id || ''), callback: form.value.trim() }),
      hintKey: 'page.accounts.authFallback.marvis',
    },
  },
  raccoon: {
    kind: 'browser',
    begin: { path: '/api/raccoon/auth/begin' },
    poll: { path: '/api/raccoon/auth/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
  },
  'wps-lingxi': {
    kind: 'browser',
    begin: { path: '/api/wps-lingxi/auth/start' },
    poll: { path: '/api/wps-lingxi/auth/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
  },
  trae: {
    kind: 'browser',
    begin: { path: '/api/trae/device/start', query: (id) => ({ realm: id.endsWith('-intl') ? 'intl' : 'cn' }) },
    poll: { path: '/api/trae/device/poll', query: (session) => ({ nonce: String(session.nonce || session.auth_id || session.id || '') }) },
    fallback: {
      kind: 'callback', path: '/api/trae/device/callback',
      body: (form, session) => ({ nonce: String(session.nonce || ''), callback_url: form.value.trim() }),
    },
  },
  minimax: {
    kind: 'browser',
    begin: { path: '/api/minimax/device/start', query: (id) => ({ realm: id.endsWith('-intl') ? 'intl' : 'cn' }) },
    poll: { path: '/api/minimax/device/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
  },
  astudio: {
    kind: 'browser',
    begin: { path: '/api/astudio/auth/begin' },
    poll: { path: '/api/astudio/auth/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
    fallback: { kind: 'cookie', path: '/api/astudio/auth/cookie', body: (form) => ({ cookie: form.value.trim() }) },
  },
  codar: {
    kind: 'browser',
    begin: { path: '/api/codar/auth/begin' },
    poll: { path: '/api/codar/auth/poll', query: (session) => ({ auth_id: String(session.auth_id || session.id || '') }) },
    fallback: { kind: 'password', path: '/api/codar/auth/password', body: (form) => ({ username: form.username.trim(), password: form.password }) },
  },
  bohrium: {
    kind: 'browser',
    // 服务端起一个独立 profile 的 Edge/Chrome（带调试端口），poll 用 CDP 读
    // Cookie 里的 brmToken；登录成功后服务端直接写号池，前端判定 authorized。
    begin: { path: '/api/bohrium/auth/start' },
    poll: {
      path: '/api/bohrium/auth/poll',
      query: (session) => ({
        session: String(session.session || session.auth_id || session.id || ''),
      }),
    },
    cancel: {
      path: '/api/bohrium/auth/cancel',
      query: (session) => ({ session: String(session.session || '') }),
    },
    // 服务端已经弹了独立浏览器窗口：前端不要再开标签页。
    autoOpenUrl: false,
  },
}

/** 平台 id 归一：trae-cn → trae（授权流程按落库平台登记）。 */
export function storageOf(spec: PlatformAddSpec | null | undefined): string {
  const raw = String(spec?.storage_platform || spec?.id || '').toLowerCase()
  if (!raw) return ''
  return raw.replace(/-cn$/, '').replace(/-intl$/, '')
}

export function flowOf(spec: PlatformAddSpec | null | undefined): AuthFlowSpec | null {
  const storage = storageOf(spec)
  if (!storage) return null
  return PLATFORM_AUTH_FLOWS[storage] || null
}

/**
 * 「添加账号 ▾」的方式清单。
 *
 * 规则（与 P6 一致）：
 *   · 手机号登录 / 浏览器授权：只有该平台真的实现了对应接口才出现；
 *   · 手动添加 / 导入：所有平台都有（后端 POST /api/accounts、/import-async 通用）；
 *   · 扫描本机：只在 supports_local_scan 为真时出现（服务端读本机登录目录）；
 *   · import-only 平台（auth_mode）不显示授权类入口，只留导入/手动。
 */
/**
 * 添加方式的**部署级**前置条件（不是平台能力）。
 *
 * 目前只有一项：`local_scan`。`APP_ENV=prod` 时后端对
 * `/api/accounts/scan-local`、`/api/accounts/import-local`、`/api/accounts/{id}/inject`
 * 一律返回 404（admin/env_guard.py:PROD_BLOCKED_PREFIXES），而平台能力
 * 声明里 `supports_local_scan` 仍然是 true —— 于是前端画出一个按钮，
 * 点下去只得到「扫描本机失败：Not Found」，用户根本不知道是部署开关。
 *
 * 传 `undefined`（老后端没有 capabilities 字段）= 按可用处理，保持旧行为。
 */
export interface AddMethodContext {
  localScanAllowed?: boolean
  localScanReason?: string
}

export function addMethodsFor(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
  context?: AddMethodContext,
): AddMethod[] {
  const tr = translate ?? defaultTranslate
  const methods: AddMethod[] = []
  const flow = flowOf(spec)
  const authMode = String(spec?.auth_mode || '').toLowerCase()
  const importOnly = authMode === 'import-only'
  // 平台声明了 batch-register（能程序化注册，例如星驰公益站）时多给一个入口。
  // 为什么不在页面上写 if (id === 'xingchi')：平台能力一律由后端 actions 声明。
  const declaredActions: string[] = Array.isArray((spec as unknown as { actions?: string[] })?.actions)
    ? ((spec as unknown as { actions: string[] }).actions)
    : []
  const batchRegister = declaredActions.includes('batch-register')
  if (flow?.kind === 'phone' && flow.send && flow.verify && !importOnly) {
    methods.push({ key: 'phone', label: tr('add.method.phone') })
  }
  if (flow?.kind === 'browser' && flow.begin && flow.poll && !importOnly) {
    methods.push({ key: 'authorize', label: tr('add.method.authorize') })
  }
  // 「手动添加」要求粘贴**平台凭证 JSON**，走后端通用校验（/api/accounts）。
  // 声明了 batch-register 的平台凭证是 sk-key，手填 JSON 必然 400
  // 「不支持的导入平台」—— 所以这类平台不给这个入口（星驰 2026-12-02 实测）。
  // 其余 import-only 平台（trae 等）行为不变，仍有手动入口。
  if (!batchRegister) methods.push({ key: 'manual', label: tr('add.method.manual') })
  methods.push({ key: 'import', label: tr('add.method.import') })
  // batch-register 与 auth_mode 无关：它是「本机浏览器注册」，不是授权流程。
  // 星驰正是 import-only + batch-register 的组合（纯 key 导入 + 程序化注册）。
  if (batchRegister) {
    methods.push({ key: 'batch-register', label: tr('add.method.batchRegister') })
  }
  if (spec?.supports_local_scan && !importOnly) {
    // 平台支持 + 部署允许才可用；部署不允许时**仍然显示**，只禁用并给出原因
    // （页面约定：不让用户猜为什么少了一个入口）。
    const blocked = context?.localScanAllowed === false
    methods.push({
      key: 'scan',
      label: tr('add.method.scan'),
      disabledReason: blocked ? context?.localScanReason || tr('add.method.scanBlocked') : undefined,
    })
  }
  return methods
}

/** 该方式对应的声明（没有这个方式时返回 null）。 */
export function methodOf(
  spec: PlatformAddSpec | null | undefined,
  key: AddMethodKey,
  context?: AddMethodContext,
  translate?: Translate,
): AddMethod | null {
  return addMethodsFor(spec, translate, context).find((method) => method.key === key) || null
}

/** 该方式是否可用（存在且没有被部署条件禁用）。 */
export function methodEnabled(
  spec: PlatformAddSpec | null | undefined,
  key: AddMethodKey,
  context?: AddMethodContext,
): boolean {
  const method = methodOf(spec, key, context)
  return Boolean(method) && !method?.disabledReason
}

/* ------------------------------------------------------------------ *
 * 接口
 * ------------------------------------------------------------------ */

export interface AddAccountResult {
  id: number
  name: string
  ok?: boolean
  duplicated?: boolean
  verified?: boolean
  balance_remain?: number
  message?: string
}

/** 手动添加：凭证由服务端做结构校验 + 真实上游验证。 */
export function addAccountManually(input: { name?: string; auth_json: string }): Promise<AddAccountResult> {
  return http<AddAccountResult>('POST', '/api/accounts', {
    body: { name: input.name || '', auth_json: input.auth_json },
  })
}

export interface ImportAsyncInput {
  storage: string
  items?: Array<{ name?: string; auth_json: string }>
  text?: string
  verify?: boolean
}

/** 导入：后台任务（返回 job 快照，进度由页面的 JobProgress 轮询 /api/accounts/job/{id}）。 */
export function importAccountsAsync(input: ImportAsyncInput): Promise<Record<string, unknown>> {
  return http('POST', '/api/accounts/import-async', {
    body: {
      storage: input.storage,
      items: input.items || [],
      text: input.text || '',
      verify: input.verify !== false,
    },
  })
}

export function scanLocalAccounts(): Promise<ScanLocalPayload> {
  return http<ScanLocalPayload>('GET', '/api/accounts/scan-local')
}

export interface ImportLocalResult {
  ok?: boolean
  added?: number
  updated?: number
  skipped?: number
  errors?: string[]
  total?: number
}

/** 把本机登录目录里的 .info 读入号池（服务端读文件，token 不下发前端）。 */
export function importLocalAccounts(files: string[], all = false): Promise<ImportLocalResult> {
  return http<ImportLocalResult>('POST', '/api/accounts/import-local', {
    body: { files, all },
  })
}

/* ------------------------------------------------------------------ *
 * 扫描本机：默认平台 vs 各平台自己的入口（issue #127）
 *
 * `/api/accounts/scan-local` / `import-local` 是**写死默认平台**的：
 * 它们只读 `CLIENT_AUTH_DIR`（WorkBuddy/CodeBuddy 的凭证目录），不接收
 * platform 参数。于是从 CodeArts/Marvis/Trae 的添加抽屉点「扫描本机」，
 * 列出来的是 WorkBuddy 的号，导入也进默认平台号池 —— 用户看到的是
 * 「扫描到了，但导不进这个平台」。
 *
 * 非默认平台改打各自平台的 `/api/<storage>/scan-local` 与
 * `/api/<storage>/import-local`（这些接口本来就有）。
 * ------------------------------------------------------------------ */

export interface ScanTarget {
  storage: string
  prefix: string
  /** 通用扫描接口（默认平台）还是平台自己的接口。 */
  generic: boolean
}

/** 这个抽屉的「扫描本机」该打哪一组接口。 */
export function scanTargetOf(spec: PlatformAddSpec | null | undefined): ScanTarget {
  const storage = storageOf(spec) || 'workbuddy'
  const generic = storage === 'workbuddy' || storage === 'codebuddy'
  return {
    storage,
    prefix: generic ? '/api/accounts' : '/api/' + storage,
    generic,
  }
}

/** 平台自己的 scan-local 回包（各平台字段名不统一，按需取）。 */
export interface PlatformScanPayload extends Record<string, unknown> {
  items?: Array<Record<string, unknown>>
  hint?: string
  error?: string
  exists?: boolean
  can_import?: boolean
  dir?: string
  storage?: string
  config_root?: string
}

export function scanPlatformLocal(prefix: string): Promise<PlatformScanPayload> {
  return http<PlatformScanPayload>('GET', prefix + '/scan-local')
}

/** 平台自己的 import-local：`uids` 是扫描结果里的账号标识。 */
export function importPlatformLocal(
  prefix: string,
  uids: string[],
  all = false,
): Promise<ImportLocalResult> {
  return http<ImportLocalResult>('POST', prefix + '/import-local', {
    body: { uids, all },
  })
}

/** 平台扫描结果 → 预览行（字段名兼容各平台写法）。 */
export function platformScanRows(
  payload: PlatformScanPayload | null,
  translate?: Translate,
): ScanPreviewRow[] {
  const tr = translate ?? defaultTranslate
  return (payload?.items || []).map((item, index) => {
    const uid = pickString(item, ['uid', 'uid_full', 'userid', 'userId', 'account_id', 'id', 'uid_hint'])
    const name = pickString(item, ['user_name', 'userName', 'name', 'nickname', 'label', 'email', 'account'])
    const rawExpires = item.expires ?? item.expires_at ?? item.expiresAt ?? ''
    const error = String(item.error || '')
    const inPool = Boolean(item.in_pool ?? item.pooled ?? item.exists ?? item.imported)
    return {
      file: uid || String(item.source || 'item-' + (index + 1)),
      name: name || uid || tr('page.accounts.scanUnnamed'),
      uid,
      expires: rawExpires ? String(rawExpires) : '',
      inPool,
      active: false,
      error,
      // 没有 uid 的条目导不进去，默认不勾
      selected: !error && !inPool && Boolean(uid),
    }
  })
}

/** 平台扫描汇总文案（没有通用 payload 的 dir / pool_total 字段）。 */
export function platformScanSummary(
  payload: PlatformScanPayload | null,
  rows: ScanPreviewRow[],
  translate?: Translate,
): string {
  if (!payload) return ''
  const tr = translate ?? defaultTranslate
  const problem = String(payload.error || payload.hint || '')
  if (payload.exists === false) {
    return problem || tr('add.scan.noDir', { dir: String(payload.dir || payload.config_root || '') })
  }
  if (!rows.length && problem) return problem
  const dir = String(payload.dir || payload.storage || payload.config_root || '')
  return tr('add.scan.found', { count: rows.length }) + (dir ? tr('add.scan.dir', { dir }) : '')
}

/** 手机号登录：准备会话（可选，krowork 用）。 */
export function preparePhoneFlow(spec: PlatformAddSpec | null | undefined, form: PhoneForm): Promise<Record<string, unknown>> {
  const flow = flowOf(spec)
  if (!flow?.prepare) return Promise.resolve({})
  return http('POST', flow.prepare.path, { body: flow.prepare.body ? flow.prepare.body(form) : {} })
}

export function sendPhoneCode(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.send) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.send.path, { body: flow.send.body(form, session) })
}

export function verifyPhoneCode(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.verify) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.verify.path, { body: flow.verify.body(form, session) })
}

/**
 * 多账号时提交用户的选择。
 *
 * `index` 来自 verify 回执里的 `accounts[].index`（服务端不暴露 OneID 的
 * account_id；下标只在本次会话内有效）。
 */
export function selectPhoneAccount(
  spec: PlatformAddSpec | null | undefined,
  form: PhoneForm,
  session: Record<string, unknown>,
  index: number,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.select) return Promise.reject(new Error(tr('add.phone.noSms')))
  return http('POST', flow.select.path, { body: flow.select.body(form, session, index) })
}

export function beginBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.begin) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  const platformId = String(spec?.id || storageOf(spec))
  return http('POST', flow.begin.path, {
    body: flow.begin.body ? flow.begin.body(platformId) : {},
    query: flow.begin.query?.(platformId),
  })
}

export function pollBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  session: Record<string, unknown> = {},
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const flow = flowOf(spec)
  if (!flow?.poll) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  return http('GET', flow.poll.path, { query: flow.poll.query ? flow.poll.query(session) : {} })
}

/**
 * 取消当前授权会话（尽力而为）。
 *
 * 没声明 `cancel` 的平台直接返回 —— 那不叫失败，是它只靠服务端 TTL 回收。
 * 调用方不要 await 它的失败：用户点取消时，网络抖一下不该弹错误。
 */
export function cancelBrowserAuth(
  spec: PlatformAddSpec | null | undefined,
  session: Record<string, unknown> = {},
): Promise<Record<string, unknown>> {
  const cancel = flowOf(spec)?.cancel
  if (!cancel) return Promise.resolve({ ok: true, canceled: false })
  return http('POST', cancel.path, {
    query: cancel.query?.(session),
    body: cancel.body ? cancel.body(session) : {},
  })
}

export function submitAuthFallback(
  spec: PlatformAddSpec | null | undefined,
  form: AuthFallbackForm,
  session: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const fallback = flowOf(spec)?.fallback
  if (!fallback) return Promise.reject(new Error('Unsupported authorization method'))
  return http('POST', fallback.path, { body: fallback.body(form, session) })
}

/**
 * 主动切到「授权页 + 回调提交」链路（返回体与 `begin` 同形）。
 *
 * 手机端（APK）里服务端没有浏览器，`begin` 本来就会回落；这个入口用于
 * `begin` 走了浏览器那条路、但无头浏览器后来异常（异步失败）时手动切过去。
 */
export function beginManualAuth(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
): Promise<Record<string, unknown>> {
  const tr = translate ?? defaultTranslate
  const manual = flowOf(spec)?.manual
  if (!manual) return Promise.reject(new Error(tr('add.phone.noBrowser')))
  return http('POST', manual.path, { body: manual.body ? manual.body() : {} })
}

/* ------------------------------------------------------------------ *
 * 纯函数：解析 / 归一 / 校验（单测覆盖）
 * ------------------------------------------------------------------ */

function pickString(source: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = source[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
    if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  }
  return ''
}

/**
 * 导入文本 → 预览行 + 待提交 items。
 *
 * 支持旧版三种粘贴形态：
 *   1. 每行一个 JSON（JSONL）；
 *   2. 一个 JSON 数组；
 *   3. 单个 JSON 对象（含 auth_json 字段，或本身就是凭证）。
 * 结构解析失败的行走 invalid，导入时跳过（不偷偷丢数据）。
 */
export function parseImportText(text: string, translate?: Translate): ImportParseResult {
  const tr = translate ?? defaultTranslate
  const raw = String(text || '').trim()
  if (!raw) return { rows: [], items: [], text: '', valid: 0, invalid: 0 }

  const records: unknown[] = []
  const errors: string[] = []
  try {
    const parsed = JSON.parse(raw) as unknown
    if (Array.isArray(parsed)) records.push(...parsed)
    else records.push(parsed)
  } catch {
    for (const line of raw.split(/\r?\n/)) {
      const item = line.trim().replace(/,$/, '')
      if (!item) continue
      try {
        records.push(JSON.parse(item))
      } catch {
        errors.push(item.slice(0, 60))
      }
    }
  }

  const rows: ImportPreviewRow[] = []
  const items: Array<{ name: string; auth_json: string }> = []
  let index = 0
  for (const record of records) {
    index += 1
    if (!record || typeof record !== 'object') {
      rows.push({
        index,
        name: '',
        uid: '',
        authJson: '',
        valid: false,
        reason: tr('add.import.notObject'),
        selected: false,
      })
      continue
    }
    const object = record as Record<string, unknown>
    const explicit = typeof object.auth_json === 'string' ? object.auth_json : ''
    const authJson = explicit || JSON.stringify(object)
    const credential = explicit ? safeParse(explicit) : object
    const name = pickString(object, ['name', 'nickname', 'display_name'])
    const uid = pickString(credential || {}, ['uid', 'account_id', 'id']) || pickString(object, ['uid'])
    const valid = Boolean(authJson) && Boolean(credential && typeof credential === 'object')
    rows.push({
      index,
      name,
      uid,
      authJson,
      valid,
      reason: valid ? '' : tr('add.import.missingCredential'),
      selected: valid,
    })
    if (valid) items.push({ name, auth_json: authJson })
  }
  for (const error of errors) {
    index += 1
    rows.push({
      index,
      name: '',
      uid: '',
      authJson: '',
      valid: false,
      reason: tr('add.import.parseFailed', { error }),
      selected: false,
    })
  }
  const valid = rows.filter((row) => row.valid).length
  return { rows, items, text: raw, valid, invalid: rows.length - valid }
}

function safeParse(text: string): Record<string, unknown> | null {
  try {
    const value = JSON.parse(text) as unknown
    return value && typeof value === 'object' ? (value as Record<string, unknown>) : null
  } catch {
    return null
  }
}

/** 扫描结果 → 预览行（默认全选可导入项，已在池子里的不勾选）。 */
export function scanPreviewRows(
  payload: ScanLocalPayload | null,
  translate?: Translate,
): ScanPreviewRow[] {
  const tr = translate ?? defaultTranslate
  const activeUid = String(payload?.active_uid || '')
  return (payload?.items || []).map((item, index) => {
    const uid = String(item.uid || '')
    const rawExpires = item.expires ?? item.expires_at ?? ''
    return {
      file: String(item.file || 'item-' + (index + 1)),
      name: String(item.nickname || item.name || uid || tr('page.accounts.scanUnnamed')),
      uid,
      expires: rawExpires ? String(rawExpires) : '',
      inPool: Boolean(item.in_pool ?? item.pooled ?? item.exists),
      active: Boolean(uid && uid === activeUid),
      error: String(item.error || ''),
      selected: !item.error && !(item.in_pool ?? item.pooled ?? item.exists),
    }
  })
}

/** 扫描汇总文案（旧版「发现 N 个，其中 M 个已在池子里」）。 */
export function scanSummary(
  payload: ScanLocalPayload | null,
  rows: ScanPreviewRow[],
  translate?: Translate,
): string {
  if (!payload) return ''
  const tr = translate ?? defaultTranslate
  if (!payload.exists) {
    return tr('add.scan.noDir', { dir: payload.dir || tr('add.scan.unknownPath') })
  }
  return (
    tr('add.scan.found', { count: rows.length }) +
    (payload.pool_only ? tr('add.scan.poolOnly', { count: payload.pool_only }) : '') +
    tr('add.scan.dir', { dir: payload.dir })
  )
}

/**
 * 授权接口返回 → 步骤条状态。
 *
 * 各家字段不统一（status / pending / state / ok / authorized），这里做一次归一；
 * 认不出来就当 pending（继续轮询），不会误报成功。
 */
export function authStateOf(payload: Record<string, unknown> | null): BrowserAuthView {
  const data = payload || {}
  const rawStatus = String(data.status || data.state || '').toLowerCase()
  const url = pickString(data, ['auth_url', 'url', 'verification_uri_complete', 'verification_uri', 'login_url', 'qr_url', 'qr_svg_url'])
  const message = pickString(data, ['message', 'detail', 'error', 'reason', 'hint'])
  const accountId = Number(data.account_id || (data.account as Record<string, unknown> | undefined)?.id || 0) || 0
  let state: AuthState = 'pending'
  if (['failed', 'error', 'expired', 'denied', 'canceled', 'cancelled'].includes(rawStatus) || data.ok === false) state = 'failed'
  else if (rawStatus === 'authorized' || rawStatus === 'done' || rawStatus === 'success' || rawStatus === 'completed' || accountId) {
    state = 'authorized'
  } else if (rawStatus === 'scanned' || data.scanned === true) state = 'scanned'
  else if (url) state = 'opened'
  else if (rawStatus === 'pending' || rawStatus === 'waiting' || rawStatus === '') state = 'pending'
  // `qr` 是 Marvis 那两个链路的字段名（同源图片地址：`/api/marvis/auth/qr.*`）。
  // 原来只认 `qr_image` / `qr_svg_url`，于是 Marvis 的二维码永远不显示。
  const qrImage = pickString(data, ['qr_image', 'qr_svg_url', 'qr'])
  const userCode = pickString(data, ['user_code'])
  const mode = pickString(data, ['mode'])
  const needCallback = Boolean(data.need_callback) || mode === 'manual'
  return {
    state,
    url,
    accountId,
    message,
    ...(qrImage ? { qrImage } : {}),
    ...(userCode ? { userCode } : {}),
    needCallback,
    ...(mode ? { mode } : {}),
  }
}

/** 步骤条文案（授权流程）。 */
export const AUTH_STEPS = ['打开授权地址', '等待确认 / 回调', '账号入池'] as const

export function authStepIndex(view: BrowserAuthView): number {
  if (view.state === 'idle') return 0
  if (view.state === 'opened' || view.state === 'pending') return 1
  if (view.state === 'scanned') return 1
  if (view.state === 'authorized') return 2
  return 1
}

/** 手机号校验（宽松：只挡空值与明显不合法；真实校验在上游）。 */
export function validatePhoneForm(
  form: PhoneForm,
  needsPassword = false,
  translate?: Translate,
): Record<string, string> {
  const tr = translate ?? defaultTranslate
  const errors: Record<string, string> = {}
  const digits = String(form.phone || '').replace(/\D/g, '')
  if (!digits) errors.phone = tr('add.phone.missing')
  else if (digits.length < 6 || digits.length > 15) errors.phone = tr('add.phone.length')
  if (!String(form.code || '').trim()) errors.code = tr('add.phone.code')
  if (needsPassword && !String(form.password || '').trim()) errors.password = tr('add.phone.password')
  return errors
}

/** 手机号打码（列表/提示里不显示完整号码）。 */
export function maskPhone(phone: string): string {
  const digits = String(phone || '').replace(/\D/g, '')
  if (!digits) return ''
  if (digits.length <= 7) return digits.slice(0, 2) + '****'
  return digits.slice(0, 3) + '****' + digits.slice(-4)
}

/** 手动添加的凭证提示（按平台给出可复制的说明，不含平台分支逻辑的副作用）。 */
export function manualHint(
  spec: PlatformAddSpec | null | undefined,
  translate?: Translate,
): string {
  const tr = translate ?? defaultTranslate
  const storage = storageOf(spec)
  if (storage === 'workbuddy' || storage === 'codebuddy') return tr('add.manual.hintWorkbuddy')
  return tr('add.manual.hintOther')
}

/** 导入时后端要的 storage 键。 */
export function importStorageOf(spec: PlatformAddSpec | null | undefined): string {
  return storageOf(spec) || 'workbuddy'
}

/** 导入方式说明（WB 走 items，其余平台走原文 text）。 */
export function importModeOf(spec: PlatformAddSpec | null | undefined): 'items' | 'text' {
  const storage = importStorageOf(spec)
  if (storage === 'workbuddy' || storage === 'codebuddy') return 'items'
  // 玻尔：凭证是一条 `{"token": "brmToken…"}`，前端预览能逐条解析、
  // 后端 import_batch 也接受 items 序列化后的文本。走 items 才能用上
  // 「解析预览 + 勾选」，走 text 会退化成「整段原文直接丢给后端」。
  if (storage === 'bohrium') return 'items'
  return 'text'
}

/** 导入时是否跳过上游验证（只允许「刚导出的备份」场景）。 */
export function defaultVerify(spec: PlatformAddSpec | null | undefined): boolean {
  return importModeOf(spec) === 'items'
}

/** 国家区号候选（旧版 phone-session 的常用区号）。 */
export const COUNTRY_CODES: Array<{ label: string; value: string }> = [
  { label: '+86 中国大陆', value: '+86' },
  { label: '+852 中国香港', value: '+852' },
  { label: '+853 中国澳门', value: '+853' },
  { label: '+886 中国台湾', value: '+886' },
  { label: '+1 美国/加拿大', value: '+1' },
  { label: '+81 日本', value: '+81' },
  { label: '+65 新加坡', value: '+65' },
]

const COUNTRY_KEY: Record<string, Parameters<Translate>[0]> = {
  '+86': 'add.country.cn',
  '+852': 'add.country.hk',
  '+853': 'add.country.mo',
  '+886': 'add.country.tw',
  '+1': 'add.country.na',
  '+81': 'add.country.jp',
  '+65': 'add.country.sg',
}

/** 区号候选（文案跟随语言；value 不变）。 */
export function countryCodes(translate?: Translate): Array<{ label: string; value: string }> {
  const tr = translate ?? defaultTranslate
  return COUNTRY_CODES.map((item) => ({
    label: COUNTRY_KEY[item.value] ? tr(COUNTRY_KEY[item.value]) : item.label,
    value: item.value,
  }))
}

/** 添加成功后的账号文案（旧版 submitAddAccount 的三种结果）。 */
export function addResultText(
  result: AddAccountResult,
  platformLabel: string,
  translate?: Translate,
): string {
  const tr = translate ?? defaultTranslate
  if (result.duplicated) return tr('add.result.duplicated', { id: result.id })
  return tr('add.result.added', {
    name: result.name || tr('add.result.account'),
    platform: platformLabel,
  })
}

/** 导入结果文案（added / updated / skipped / errors）。 */
export function importLocalText(result: ImportLocalResult, translate?: Translate): string {
  const tr = translate ?? defaultTranslate
  const parts = [
    tr('add.import.added', { count: result.added || 0 }),
    tr('add.import.updated', { count: result.updated || 0 }),
    tr('add.import.skipped', { count: result.skipped || 0 }),
  ]
  if (result.errors && result.errors.length) {
    parts.push(tr('add.import.failed', { count: result.errors.length }))
  }
  return parts.join(' · ')
}

/** 扫描项到期时间展示。 */
export function scanExpiresText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return ''
  if (typeof value === 'number') return fmtTime(value)
  return String(value)
}
