<script setup lang="ts">
/**
 * 账号池 · 添加账号抽屉（S26 的全部添加方式，从 AccountsPage 拆出）。
 *
 * 一个抽屉按 kind 切换内容：手动添加 / 导入（粘贴 → 预览 → 勾选）/ 扫描本机 / 手机号登录 / 浏览器授权。
 * 方式是否可用来自平台能力声明（api/account-add.ts:addMethodsFor），页面不写 if(platform==)。
 *
 * 事件：
 *   · added —— 账号已入池（页面刷新列表）；
 *   · job   —— 导入是后台任务，把 job 快照交给页面的进度条 / JobProgress 轮询。
 * 关闭或卸载时停掉倒计时与授权轮询。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { NCheckbox, NInput, NModal, NSelect } from 'naive-ui'
import { Btn, ErrorBlock, FormDrawer, FormField } from '@/components'
import { useToast } from '@/composables'
import { copyText } from '@/composables/useCopy'
import { failureText } from '@/utils/error'
import { useI18n } from '@/i18n'
import type { Translate } from '@/i18n'
import type { AccountJobSnapshot } from '@/api/accounts'
import {
  addAccountManually,
  addResultText,
  authStateOf,
  authStepIndex,
  beginBrowserAuth,
  beginManualAuth,
  cancelBrowserAuth,
  countryCodes,
  defaultVerify,
  flowOf,
  importAccountsAsync,
  importLocalAccounts,
  importLocalText,
  importModeOf,
  importPlatformLocal,
  importStorageOf,
  manualHint,
  maskPhone,
  parseImportText,
  platformScanRows,
  platformScanSummary,
  pollBrowserAuth,
  preparePhoneFlow,
  scanLocalAccounts,
  scanPlatformLocal,
  scanPreviewRows,
  scanSummary,
  scanTargetOf,
  storageOf,
  submitAuthFallback,
  sendPhoneCode,
  selectPhoneAccount,
  validatePhoneForm,
  verifyPhoneCode,
  type BrowserAuthView,
  type ImportParseResult,
  type ImportPreviewRow,
  type PhoneForm,
  type PlatformAddSpec,
  type PlatformScanPayload,
  type ScanLocalPayload,
  type ScanPreviewRow,
} from '@/api/account-add'
import type { AddDrawerKind } from './types'

const props = defineProps<{
  show: boolean
  kind: AddDrawerKind
  spec: PlatformAddSpec | null
  platformName: string
  /**
   * 部署级能力：本机扫描是否可用（`/api/platforms` 的 `capabilities.local_scan`）。
   *
   * 由页面传进来而不是在抽屉里读 store：抽屉要能被单独挂载（单测 / 预览），
   * 依赖 Pinia store 会让「没有 app.use(pinia)」的宿主直接抛错。
   * `undefined`（老后端 / 老调用方）= 按可用处理。
   */
  localScanAllowed?: boolean
  /** 不可用时展示给用户的原因（后端 `capabilities.local_scan.reason`）。 */
  localScanReason?: string
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  (event: 'added'): void
  (event: 'job', snapshot: AccountJobSnapshot): void
}>()

const { t } = useI18n()
const toast = useToast()

/**
 * 部署级能力：`APP_ENV=prod` 时后端把 `scan-local` / `import-local` / `inject`
 * 一律 404（admin/env_guard.py）。这里在**发请求之前**就拦住并说明原因，
 * 不要让用户看到「扫描本机失败：Not Found」。
 */
const localScanBlocked = computed(() => props.localScanAllowed === false)
const localScanReason = computed(
  () => props.localScanReason || t('add.method.scanBlocked'),
)

const countryOptions = computed(() => countryCodes(t))
const authSteps = computed(() => [
  t('page.accounts.authStepOpen'),
  t('page.accounts.authStepWait'),
  t('page.accounts.authStepPool'),
])

const TITLE_KEY = {
  manual: 'page.accounts.addModeManual',
  import: 'page.accounts.importAccounts',
  scan: 'page.accounts.scan',
  phone: 'add.method.phone',
  authorize: 'add.method.authorize',
} as const

const title = computed(() =>
  t('page.accounts.addJoin', { title: t(TITLE_KEY[props.kind]), platform: props.platformName }),
)

function close(): void {
  cancelAuthSession()
  emit('update:show', false)
}

/* ---------------- 手动添加 ---------------- */
const manualName = ref('')
const manualJson = ref('')
const manualBusy = ref(false)

async function submitManual(): Promise<void> {
  const text = manualJson.value.trim()
  if (!text) {
    toast.error(t('page.accounts.manualJsonRequired'))
    return
  }
  manualBusy.value = true
  try {
    const result = await addAccountManually({ name: manualName.value.trim(), auth_json: text })
    toast.success(addResultText(result, props.platformName, t))
    close()
    emit('added')
  } catch (error) {
    toast.error(failureText(t('page.accounts.addSubmit'), error))
  } finally {
    manualBusy.value = false
  }
}

/* ---------------- 导入 ---------------- */
/**
 * 两种入口**必须分开**（用户 2026-12-02 报障）：
 *   · 导入账号 = 从本机**选 .info 文件**（WorkBuddy 客户端 data 目录里就是这种东西，
 *     一个文件一个号），选完预览、勾选、入库；
 *   · 手动添加 = 把凭证 JSON **粘贴**进文本框。
 * 之前两者都是「一个文本框 + 粘贴」，用户看到的是「这俩不是一个功能吗」。
 *
 * 粘贴仍然保留，但收进「或粘贴文本」折叠区 —— 有些平台导出的是 JSONL 文本，
 * 没有可选的单文件；主路径是文件。
 */
const importText = ref('')
const importVerify = ref(true)
const importBusy = ref(false)
const importSelected = ref<number[]>([])
/** 已选中的文件（读成文本后统一走预览；`.info` 每份就是一个凭证）。 */
const importFiles = ref<Array<{ name: string; size: number; text: string }>>([])
const importFileInput = ref<HTMLInputElement | null>(null)
const importPasting = ref(false)
const importReading = ref(false)
const importMode = computed(() => importModeOf(props.spec))

/** 文件优先；没有文件才解析粘贴文本。 */
const importPreview = computed<ImportParseResult>(() => {
  if (!importFiles.value.length) return parseImportText(importText.value, t)
  const rows: ImportPreviewRow[] = []
  let index = 0
  for (const file of importFiles.value) {
    const parsed = parseImportText(file.text, t)
    if (!parsed.rows.length) {
      index += 1
      rows.push({
        index,
        name: file.name,
        uid: '',
        authJson: '',
        valid: false,
        reason: t('page.accounts.importFileEmpty'),
        selected: false,
        file: file.name,
      })
      continue
    }
    for (const row of parsed.rows) {
      index += 1
      rows.push({ ...row, index, name: row.name || file.name, file: file.name })
    }
  }
  const valid = rows.filter((row) => row.valid).length
  return {
    rows,
    items: [],
    text: '',
    valid,
    invalid: rows.length - valid,
  }
})
const importRows = computed(() => importPreview.value.rows)

watch(importRows, (rows) => {
  importSelected.value = rows.filter((row) => row.selected).map((row) => row.index)
})

function pickImportFiles(): void {
  importFileInput.value?.click()
}

/** 文件大小（.info 通常几 KB，这里只要求「看得出大小」，不追求单位换行）。 */
function formatFileSize(bytes: number): string {
  const value = Number(bytes) || 0
  if (value < 1024) return value + ' B'
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + ' KB'
  return (value / 1048576).toFixed(1) + ' MB'
}

async function onImportFilesPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const list = Array.from(input?.files || [])
  if (!list.length) return
  importReading.value = true
  try {
    const added: Array<{ name: string; size: number; text: string }> = []
    for (const file of list) {
      // 上限 8MB：客户端 .info 通常 2~8KB，超过这个量级的一定不是凭证。
      if (file.size > 8 * 1024 * 1024) {
        toast.error(t('page.accounts.importFileTooBig', { name: file.name }))
        continue
      }
      try {
        added.push({ name: file.name, size: file.size, text: await file.text() })
      } catch {
        toast.error(t('page.accounts.importFileUnreadable', { name: file.name }))
      }
    }
    if (added.length) {
      importFiles.value = [...importFiles.value, ...added]
      importPasting.value = false
    }
  } finally {
    importReading.value = false
    // 允许再次选择同名文件（否则第二次选同一个文件不触发 change）
    if (input) input.value = ''
  }
}

function removeImportFile(index: number): void {
  importFiles.value = importFiles.value.filter((_, item) => item !== index)
}

function toggleImportRow(index: number, checked: boolean): void {
  const next = new Set(importSelected.value)
  if (checked) next.add(index)
  else next.delete(index)
  importSelected.value = [...next]
}

async function submitImport(): Promise<void> {
  const rows = importRows.value.filter((row) => row.valid && importSelected.value.includes(row.index))
  if (!rows.length) {
    toast.error(t('page.accounts.importNone'))
    return
  }
  importBusy.value = true
  try {
    const snapshot = await importAccountsAsync({
      storage: importStorageOf(props.spec),
      items: importMode.value === 'items' ? rows.map((row) => ({ name: row.name, auth_json: row.authJson })) : [],
      // text 模式（各平台备份形态不同）：把选中的文件原文拼起来一起交给后端。
      text: importMode.value === 'text'
        ? (importFiles.value.length
            ? rows.map((row) => row.authJson || '').filter(Boolean).join('\n')
            : importText.value)
        : '',
      verify: importVerify.value,
    })
    close()
    emit('job', snapshot as unknown as AccountJobSnapshot)
  } catch (error) {
    toast.error(failureText(t('page.accounts.importFailed'), error))
  } finally {
    importBusy.value = false
  }
}

/* ---------------- 扫描本机 ---------------- */
const scanLoading = ref(false)
const scanPayload = ref<ScanLocalPayload | null>(null)
const scanPlatformPayload = ref<PlatformScanPayload | null>(null)
const scanRows = ref<ScanPreviewRow[]>([])
const scanSelected = ref<string[]>([])
const scanError = ref('')
const scanBusy = ref(false)

/**
 * 「扫描本机」打哪一组接口（issue #127）。
 *
 * 默认平台走 `/api/accounts/scan-local`（通用接口，只认 WorkBuddy 凭证目录）；
 * 其余平台走各自的 `/api/<storage>/scan-local`，否则 CodeArts 抽屉里会列出
 * 并「导入」WorkBuddy 的号 —— 用户看到的是「扫描到了但导不进这个平台」。
 */
const scanTarget = computed(() => scanTargetOf(props.spec))

async function loadScan(): Promise<void> {
  scanLoading.value = true
  scanError.value = ''
  if (localScanBlocked.value) {
    // 部署关掉了这一族：不发请求（一定是 404），直接把原因写在抽屉里。
    scanRows.value = []
    scanPayload.value = null
    scanPlatformPayload.value = null
    scanLoading.value = false
    scanError.value = localScanReason.value
    return
  }
  try {
    if (scanTarget.value.generic) {
      const payload = await scanLocalAccounts()
      scanPayload.value = payload
      scanPlatformPayload.value = null
      scanRows.value = scanPreviewRows(payload, t)
    } else {
      const payload = await scanPlatformLocal(scanTarget.value.prefix)
      scanPayload.value = null
      scanPlatformPayload.value = payload
      scanRows.value = platformScanRows(payload, t)
    }
    scanSelected.value = scanRows.value.filter((row) => row.selected).map((row) => row.file)
  } catch (error) {
    scanError.value = failureText(t('page.accounts.scanScanFailed'), error)
    toast.error(scanError.value)
  } finally {
    scanLoading.value = false
  }
}

const scanSummaryText = computed(() =>
  scanTarget.value.generic
    ? scanSummary(scanPayload.value, scanRows.value, t)
    : platformScanSummary(scanPlatformPayload.value, scanRows.value, t),
)

function toggleScanRow(file: string, checked: boolean): void {
  const next = new Set(scanSelected.value)
  if (checked) next.add(file)
  else next.delete(file)
  scanSelected.value = [...next]
}

async function submitScan(): Promise<void> {
  if (localScanBlocked.value) {
    toast.warning(localScanReason.value)
    return
  }
  if (!scanSelected.value.length) {
    toast.error(t('page.accounts.scanSelectFirst'))
    return
  }
  scanBusy.value = true
  try {
    const result = scanTarget.value.generic
      ? await importLocalAccounts(scanSelected.value)
      : await importPlatformLocal(scanTarget.value.prefix, scanSelected.value)
    toast.success(t('page.accounts.scanImported', { summary: importLocalText(result, t) }))
    close()
    emit('added')
  } catch (error) {
    toast.error(failureText(t('page.accounts.scanFailed'), error))
  } finally {
    scanBusy.value = false
  }
}

/* ---------------- 手机号登录 ---------------- */
const phoneCountry = ref('+86')
const phoneNumber = ref('')
const phoneCode = ref('')
const phonePassword = ref('')
const phoneName = ref('')
const phoneSession = ref<Record<string, unknown>>({})
const phoneSending = ref(false)
const phoneBusy = ref(false)
const phoneCountdown = ref(0)
const phoneErrors = ref<Record<string, string>>({})
const phoneNeedsPassword = ref(false)
//: 手机号关联多个账号时的候选（个人号 / 企业号），由前端弹框让用户选。
const phoneChoices = ref<Array<{ index: number; name: string; hint: string }>>([])
const phoneChoiceOpen = ref(false)
const phoneChoiceBusy = ref(false)
let countdownTimer: ReturnType<typeof setInterval> | null = null

/**
 * 归一化后端给的候选账号。
 *
 * `index` 是服务端会话里的下标（不是 OneID 的 account_id）；只认整数，
 * 因为提交时原样回给 `/api/login/select`。
 */
function normalizeChoices(raw: unknown): Array<{ index: number; name: string; hint: string }> {
  if (!Array.isArray(raw)) return []
  return raw.map((item, pos) => {
    const row = (item || {}) as Record<string, unknown>
    return {
      index: Number(row.index ?? pos),
      name: String(row.name || '').trim() || `账号 ${pos + 1}`,
      hint: String(row.hint || '').trim(),
    }
  }).filter(row => Number.isInteger(row.index) && row.index >= 0)
}

function stopCountdown(): void {
  if (countdownTimer) {
    clearInterval(countdownTimer)
    countdownTimer = null
  }
}

function startCountdown(): void {
  stopCountdown()
  phoneCountdown.value = 60
  countdownTimer = setInterval(() => {
    if (phoneCountdown.value <= 1) {
      phoneCountdown.value = 0
      stopCountdown()
      return
    }
    phoneCountdown.value -= 1
  }, 1000)
}

function resetPhone(): void {
  stopCountdown()
  phoneNumber.value = ''
  phoneCode.value = ''
  phonePassword.value = ''
  phoneName.value = ''
  phoneSession.value = {}
  phoneErrors.value = {}
  phoneCountdown.value = 0
  phoneNeedsPassword.value = false
  phoneChoices.value = []
  phoneChoiceOpen.value = false
  phoneChoiceBusy.value = false
}

function phoneForm(): PhoneForm {
  return {
    country: phoneCountry.value,
    phone: phoneNumber.value,
    code: phoneCode.value,
    password: phonePassword.value,
    name: phoneName.value,
  }
}

async function onSendCode(): Promise<void> {
  const form = phoneForm()
  const errors = validatePhoneForm({ ...form, code: 'pending' }, false, t)
  delete errors.code
  phoneErrors.value = errors
  if (Object.keys(errors).length) return
  phoneSending.value = true
  try {
    if (!Object.keys(phoneSession.value).length) {
      phoneSession.value = await preparePhoneFlow(props.spec, form)
    }
    const result = await sendPhoneCode(props.spec, form, phoneSession.value, t)
    phoneSession.value = { ...phoneSession.value, ...result }
    startCountdown()
    toast.success(t('page.accounts.phoneSent', { phone: maskPhone(form.phone) }))
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneSendFailed'), error))
  } finally {
    phoneSending.value = false
  }
}

async function onVerifyPhone(): Promise<void> {
  const form = phoneForm()
  const errors = validatePhoneForm(form, phoneNeedsPassword.value, t)
  phoneErrors.value = errors
  if (Object.keys(errors).length) return
  phoneBusy.value = true
  try {
    const result = await verifyPhoneCode(props.spec, form, phoneSession.value, t)
    if (result.need_password || result.needs_password) {
      phoneNeedsPassword.value = true
      toast.info(t('page.accounts.phoneNeedPassword'))
      return
    }
    // 多账号：不能替用户选（上游默认给的第一个常常是企业号）。
    if (result.needs_account || result.needsAccount) {
      const rows = normalizeChoices(result.accounts)
      if (!rows.length) throw new Error(t('page.accounts.phoneChooseFailed'))
      phoneChoices.value = rows
      phoneChoiceOpen.value = true
      return
    }
    finishPhone(result)
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneFailed'), error))
  } finally {
    phoneBusy.value = false
  }
}

/** 用户选好账号后继续登录（与验证码成功后的收尾完全一致）。 */
async function onChooseAccount(index: number): Promise<void> {
  if (phoneChoiceBusy.value) return
  phoneChoiceBusy.value = true
  try {
    const result = await selectPhoneAccount(props.spec, phoneForm(), phoneSession.value, index, t)
    if (result.needs_account || result.needsAccount) {
      const rows = normalizeChoices(result.accounts)
      if (rows.length) phoneChoices.value = rows
      return
    }
    phoneChoiceOpen.value = false
    finishPhone(result)
  } catch (error) {
    toast.error(failureText(t('page.accounts.phoneFailed'), error))
  } finally {
    phoneChoiceBusy.value = false
  }
}

function finishPhone(result: Record<string, unknown>): void {
  // 服务端把账号名放在 account.name 里；也兼容直接回 name 的实现。
  const account = (result.account || {}) as Record<string, unknown>
  const name = typeof account.name === 'string'
    ? account.name
    : (typeof result.name === 'string' ? result.name : '')
  toast.success(name ? t('page.accounts.phoneAddedNamed', { name }) : t('page.accounts.phoneAdded'))
  close()
  resetPhone()
  emit('added')
}

/* ---------------- 浏览器授权 ---------------- */
const authView = ref<BrowserAuthView>({ state: 'idle', url: '', accountId: 0, message: '' })
const authSession = ref<Record<string, unknown>>({})
const authBusy = ref(false)
const fallbackValue = ref('')
const fallbackUsername = ref('')
const fallbackPassword = ref('')
const authFallback = computed(() => flowOf(props.spec)?.fallback)
const fallbackReady = computed(() => authFallback.value?.kind === 'password'
  ? Boolean(fallbackUsername.value.trim() && fallbackPassword.value)
  : Boolean(fallbackValue.value.trim()))

/**
 * 是否跑在安卓壳（APK）里。
 *
 * APK 的 WebView 在 `await` 之后调 `window.open` 会丢掉「用户手势」，
 * `MainActivity.onCreateWindow` 直接 `return false` —— 现象就是点了没反应。
 * 所以壳里必须用**同窗口** `<a href>` 跳转：WebView 的
 * `shouldOverrideUrlLoading → route() → external()` 会把它交给系统浏览器，
 * 而页面本身留在原地（`route()` 返回 true，导航被拦下）。
 */
const androidShell = typeof window !== 'undefined'
  && Boolean((window as unknown as { WBAndroid?: unknown }).WBAndroid)
const authOpenTarget = computed(() => (androidShell ? '_self' : '_blank'))

/** 平台是否提供「授权页 + 回调提交」这条兜底链路（Marvis 有）。 */
const authManualFlow = computed(() => flowOf(props.spec)?.manual)
const canSwitchManual = computed(() => Boolean(authManualFlow.value) && !authView.value.needCallback)

/**
 * 回调输入框是否显示。
 *
 * `callback` 类的兜底原先只在会话里有 `nonce` 时才显示（Trae 的写法），
 * 而 Marvis 用的是 `auth_id` —— 手机端整条路都靠这个输入框收尾，
 * 所以再认服务端明确的 `need_callback` / `mode=manual`。
 */
const authFallbackVisible = computed(() => {
  const fallback = authFallback.value
  if (!fallback) return false
  if (fallback.kind !== 'callback') return true
  return Boolean(authSession.value.nonce || authView.value.needCallback || authView.value.mode === 'manual')
})

/** 兜底入口的种类（模板里用；`authFallback` 本身可能是 undefined）。 */
const authFallbackKind = computed(() => authFallback.value?.kind || 'callback')

/** 兜底入口的说明文案：平台给了 hintKey 就用它，否则用通用文案。 */
const authFallbackHint = computed(() => (
  authFallback.value?.hintKey
  || `page.accounts.authFallback.${authFallbackKind.value}`
) as Parameters<Translate>[0])

const authTicks = ref(0)
let authTimer: ReturnType<typeof setInterval> | null = null
let authGeneration = 0
let authPolling = false

function stopAuthPoll(): void {
  authGeneration += 1
  authPolling = false
  if (authTimer) {
    clearInterval(authTimer)
    authTimer = null
  }
}

function resetAuth(): void {
  stopAuthPoll()
  authTicks.value = 0
  authView.value = { state: 'idle', url: '', accountId: 0, message: '' }
  authSession.value = {}
  fallbackValue.value = ''
  fallbackUsername.value = ''
  fallbackPassword.value = ''
}

async function onSubmitAuthFallback(): Promise<void> {
  if (authBusy.value || !fallbackReady.value) return
  const generation = authGeneration
  authBusy.value = true
  try {
    const payload = await submitAuthFallback(props.spec, {
      value: fallbackValue.value, username: fallbackUsername.value, password: fallbackPassword.value,
    }, authSession.value)
    if (generation !== authGeneration || !props.show) return
    const view = authStateOf(payload)
    if (view.state === 'authorized') {
      stopAuthPoll()
      toast.success(t('page.accounts.authSuccess'))
      close()
      resetAuth()
      emit('added')
    } else {
      authSession.value = { ...authSession.value, ...payload }
      authView.value = authStateOf(authSession.value)
      if (view.state === 'failed') stopAuthPoll()
    }
  } catch (error) {
    if (generation === authGeneration && props.show) toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

/**
 * 取消当前授权会话（尽力而为）：关抽屉 / 重新发起 / 换方式时先放掉上一条。
 * 已经授权的会话不再取消（入池成功后再调一次没意义）。
 */
function cancelAuthSession(): void {
  const session = authSession.value
  const id = String(session.session || session.sid || session.auth_id || '')
  if (!id || authView.value.state === 'authorized') return
  // fire-and-forget：取消失败不该弹错误打断用户
  void cancelBrowserAuth(props.spec, { ...session }).catch(() => undefined)
}

async function onBeginAuth(): Promise<void> {
  cancelAuthSession()
  stopAuthPoll()
  const generation = authGeneration
  authBusy.value = true
  try {
    const payload = await beginBrowserAuth(props.spec, t)
    if (generation !== authGeneration || !props.show) return
    if (storageOf(props.spec) === 'codar' && payload.auth_id) {
      payload.qr_image = '/api/codar/auth/qr.png?auth_id=' + encodeURIComponent(String(payload.auth_id))
    }
    authSession.value = { ...payload }
    const view = authStateOf(payload)
    authView.value = view
    // 手机端别指望 window.open：`await` 之后用户手势已经丢了，WebView 的
    // `onCreateWindow` 会直接拒掉（点了没反应）。壳里交给下面那个
    // `<a :href>` 的同窗口跳转 → `shouldOverrideUrlLoading` → 系统浏览器。
    // 服务端自己开了独立浏览器（回执 opened / autoOpenUrl:false）时不要再开标签页。
    if (!androidShell && view.url && !view.qrImage && payload.opened !== true
        && flowOf(props.spec)?.autoOpenUrl !== false) {
      try {
        window.open(view.url, '_blank', 'noopener,noreferrer')
      } catch {
        /* 弹窗被拦就只显示链接 */
      }
    }
    startAuthPoll()
  } catch (error) {
    toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

/**
 * 主动切到「授权页 + 回调提交」。
 *
 * 手机端服务端本来就没有浏览器，`begin` 会自己回落；这个按钮用于 begin
 * 走了浏览器但无头浏览器后来异常（异步失败，前端只看到 failed）时手动切过去 ——
 * 否则用户只能干看着一个错误，没有任何可点的下一步。
 */
async function onBeginManual(): Promise<void> {
  stopAuthPoll()
  const generation = authGeneration
  authBusy.value = true
  try {
    const payload = await beginManualAuth(props.spec, t)
    if (generation !== authGeneration || !props.show) return
    authSession.value = { ...payload }
    authView.value = authStateOf(payload)
    startAuthPoll()
  } catch (error) {
    toast.error(failureText(t('page.accounts.authBeginFailed'), error))
  } finally {
    authBusy.value = false
  }
}

async function pollAuthOnce(): Promise<void> {
  if (authPolling || !props.show || props.kind !== 'authorize') return
  const generation = authGeneration
  authPolling = true
  try {
    const payload = await pollBrowserAuth(props.spec, authSession.value, t)
    if (generation !== authGeneration || !props.show) return
    authTicks.value = 0
    authSession.value = { ...authSession.value, ...payload }
    const view = authStateOf(authSession.value)
    authView.value = view
    if (view.state === 'authorized') {
      stopAuthPoll()
      toast.success(t('page.accounts.authSuccess'))
      close()
      resetAuth()
      emit('added')
    } else if (view.state === 'failed') {
      stopAuthPoll()
      toast.error(t('page.accounts.authFailed', { reason: view.message || t('page.accounts.authUnknownReason') }))
    }
  } catch (error) {
    if (generation !== authGeneration || !props.show) return
    authTicks.value += 1
    if (authTicks.value >= 3) {
      stopAuthPoll()
      toast.error(failureText(t('page.accounts.authPollFailed'), error))
    }
  } finally {
    if (generation === authGeneration) authPolling = false
  }
}

function startAuthPoll(): void {
  stopAuthPoll()
  authTicks.value = 0
  const deadline = Date.now() + Math.max(30, Number(authSession.value.expires_in) || 300) * 1000
  const interval = Math.max(2, Number(authSession.value.interval) || 2) * 1000
  authTimer = setInterval(() => {
    if (Date.now() >= deadline) {
      stopAuthPoll()
      authView.value = { ...authView.value, state: 'failed' }
      return
    }
    void pollAuthOnce()
  }, interval)
}

async function copyAuthUrl(): Promise<void> {
  if (!authView.value.url) return
  const ok = await copyText(authView.value.url)
  if (ok) toast.success(t('page.accounts.authCopied'))
  else toast.error(t('common.copyFailed'))
}

const authStep = computed(() => authStepIndex(authView.value))

const authStateText = computed(() => {
  const state = authView.value.state
  if (state === 'authorized') return t('page.accounts.authAuthorized')
  if (state === 'failed') return t('page.accounts.authFailedState')
  if (state === 'idle') return t('page.accounts.authIdle')
  return t('page.accounts.authWaiting')
})

/* ---------------- 打开 / 切换 / 提交 ---------------- */

function prepare(kind: AddDrawerKind): void {
  if (kind === 'scan') void loadScan()
  if (kind === 'phone') resetPhone()
  if (kind === 'authorize') resetAuth()
  if (kind === 'import') {
    importText.value = ''
    importSelected.value = []
    importFiles.value = []
    importPasting.value = false
    importVerify.value = defaultVerify(props.spec)
  }
  if (kind === 'manual') {
    manualName.value = ''
    manualJson.value = ''
  }
}

watch(
  () => [props.show, props.kind] as const,
  ([show, kind], previous) => {
    const [wasShown, previousKind] = previous || [false, undefined]
    if (!show) {
      // 关闭：停掉倒计时与授权轮询（离开流程就不要再打上游）。
      stopCountdown()
      stopAuthPoll()
      fallbackValue.value = ''
      fallbackUsername.value = ''
      fallbackPassword.value = ''
      return
    }
    if (!wasShown || previousKind !== kind) prepare(kind)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  cancelAuthSession()
  stopAuthPoll()
  stopCountdown()
})

const submitText = computed(() => {
  if (props.kind === 'import') return t('page.accounts.addSubmitImport', { count: importSelected.value.length })
  if (props.kind === 'scan') return t('page.accounts.addSubmitScan', { count: scanSelected.value.length })
  if (props.kind === 'phone') return t('page.accounts.addSubmitPhone')
  if (props.kind === 'authorize') {
    return authView.value.state === 'idle' ? t('page.accounts.addSubmitAuthorizeStart') : t('page.accounts.addSubmitAuthorize')
  }
  return t('page.accounts.addSubmit')
})

const submitLoading = computed(
  () => manualBusy.value || importBusy.value || scanBusy.value || phoneBusy.value || authBusy.value,
)

function submit(): void {
  if (props.kind === 'manual') return void submitManual()
  if (props.kind === 'import') return void submitImport()
  if (props.kind === 'scan') return void submitScan()
  if (props.kind === 'phone') return void onVerifyPhone()
  if (props.kind === 'authorize') return void onBeginAuth()
}
</script>

<template>
  <FormDrawer
    :show="show"
    :title="title"
    size="lg"
    :submit-text="submitText"
    :submit-loading="submitLoading"
    @update:show="(value: boolean) => emit('update:show', value)"
    @submit="submit"
  >
    <template v-if="kind === 'manual'">
      <FormField :label="t('page.accounts.manualName')" :hint="t('page.accounts.manualNameHint')">
        <n-input
          v-model:value="manualName"
          :placeholder="t('page.accounts.manualNamePlaceholder')"
          maxlength="120"
          clearable
        />
      </FormField>
      <FormField :label="t('page.accounts.manualJson')" required :hint="manualHint(spec, t)">
        <n-input
          v-model:value="manualJson"
          type="textarea"
          :rows="10"
          class="acc-json"
          :placeholder="t('page.accounts.manualJsonPlaceholder')"
        />
      </FormField>
    </template>

    <template v-else-if="kind === 'import'">
      <!-- 主路径：选 .info 文件（工作台/客户端 data 目录里的那种，一个文件一个号） -->
      <div class="acc-filebar">
        <Btn variant="default" size="sm" :loading="importReading" @click="pickImportFiles">
          {{ t('page.accounts.importPickFiles') }}
        </Btn>
        <span class="acc-hint acc-hint--flat">{{ t('page.accounts.importPickHint') }}</span>
      </div>
      <input
        ref="importFileInput"
        class="hidden-input"
        type="file"
        multiple
        accept=".info,.json,.jsonl,.ndjson,.txt,.csv,.bak,.log,application/json,application/x-ndjson,text/plain"
        @change="onImportFilesPicked"
      />
      <ul v-if="importFiles.length" class="acc-files">
        <li v-for="(file, index) in importFiles" :key="file.name + index" class="acc-files__row">
          <span class="acc-files__name" :title="file.name">{{ file.name }}</span>
          <span class="acc-muted tnum">{{ formatFileSize(file.size) }}</span>
          <Btn variant="quiet" size="sm" @click="removeImportFile(index)">
            {{ t('page.accounts.importFileRemove') }}
          </Btn>
        </li>
      </ul>

      <button
        type="button"
        class="acc-paste-toggle"
        @click="importPasting = !importPasting"
      >
        {{ importPasting ? t('page.accounts.importPasteHide') : t('page.accounts.importOrPaste') }}
      </button>
      <FormField
        v-if="importPasting && !importFiles.length"
        :label="t('page.accounts.importPaste')"
        :hint="importMode === 'items' ? t('page.accounts.importHintItems') : t('page.accounts.importHintText')"
      >
        <n-input
          v-model:value="importText"
          type="textarea"
          :rows="8"
          class="acc-json"
          placeholder='{"uid":"...","auth":{...}}'
        />
      </FormField>

      <p class="acc-hint">
        {{ t('page.accounts.importParsed', { valid: importPreview.valid }) }}<template v-if="importPreview.invalid">{{
          t('page.accounts.importParsedInvalid', { invalid: importPreview.invalid })
        }}</template>
      </p>
      <ul v-if="importRows.length" class="acc-scan">
        <li v-for="row in importRows" :key="row.index" class="acc-scan__row" :class="{ 'is-invalid': !row.valid }">
          <n-checkbox
            :checked="importSelected.includes(row.index)"
            :disabled="!row.valid"
            @update:checked="(checked: boolean) => toggleImportRow(row.index, checked)"
          />
          <span class="acc-scan__name">
            {{ row.name || row.uid || t('page.accounts.importRowName', { index: row.index }) }}
          </span>
          <span class="acc-muted">
            <template v-if="row.valid && row.uid">uid <span class="mono">{{ row.uid }}</span></template>
            <template v-else>{{ row.valid ? t('page.accounts.importStructureOk') : row.reason }}</template>
          </span>
        </li>
      </ul>
      <n-checkbox v-model:checked="importVerify" class="acc-verify">
        {{ t('page.accounts.importVerify') }}
      </n-checkbox>
    </template>

    <template v-else-if="kind === 'scan'">
      <div class="acc-scan__bar">
        <p class="acc-hint acc-hint--flat">
          {{ scanLoading ? t('page.accounts.scanLoading') : scanSummaryText }}
        </p>
        <Btn variant="quiet" size="sm" :loading="scanLoading" @click="loadScan()">
          {{ t('page.accounts.scanRescan') }}
        </Btn>
      </div>
      <ErrorBlock v-if="scanError" :title="scanError" :retry="false" compact />
      <ul v-if="scanRows.length" class="acc-scan">
        <li v-for="row in scanRows" :key="row.file" class="acc-scan__row">
          <n-checkbox
            :checked="scanSelected.includes(row.file)"
            :disabled="Boolean(row.error) || row.inPool"
            @update:checked="(checked: boolean) => toggleScanRow(row.file, checked)"
          />
          <span class="acc-scan__name">{{ row.name || row.uid || row.file }}</span>
          <span class="acc-muted">
            {{
              row.error
                ? row.error
                : row.inPool
                  ? t('page.accounts.scanInPool')
                  : row.active
                    ? t('page.accounts.scanActive')
                    : ''
            }}<template v-if="row.expires">{{ t('page.accounts.scanExpires', { time: row.expires }) }}</template>
          </span>
        </li>
      </ul>
      <p class="acc-hint">{{ t('page.accounts.scanNotice') }}</p>
    </template>

    <template v-else-if="kind === 'phone'">
      <FormField :label="t('page.accounts.phoneNumber')" :error="phoneErrors.phone">
        <div class="acc-phone">
          <n-select v-model:value="phoneCountry" :options="countryOptions" class="acc-phone__country" />
          <n-input
            v-model:value="phoneNumber"
            :placeholder="t('page.accounts.phonePlaceholderNumber')"
            maxlength="20"
          />
        </div>
      </FormField>
      <FormField :label="t('page.accounts.phoneCode')" :error="phoneErrors.code">
        <div class="acc-phone">
          <n-input
            v-model:value="phoneCode"
            :placeholder="t('page.accounts.phonePlaceholderCode')"
            maxlength="8"
          />
          <Btn
            variant="default"
            :loading="phoneSending"
            :disabled="phoneCountdown > 0 || phoneSending"
            @click="onSendCode"
          >
            {{
              phoneCountdown > 0
                ? t('page.accounts.phoneResend', { seconds: phoneCountdown })
                : t('page.accounts.phoneGetCode')
            }}
          </Btn>
        </div>
      </FormField>
      <FormField
        v-if="phoneNeedsPassword"
        :label="t('page.accounts.phonePasswordLabel')"
        required
        :error="phoneErrors.password"
        :hint="t('page.accounts.phonePasswordHint')"
      >
        <n-input v-model:value="phonePassword" type="password" show-password-on="click" />
      </FormField>
      <p class="acc-hint">
        {{
          t('page.accounts.phoneNotice', {
            phone: maskPhone(phoneNumber) || t('page.accounts.phonePlaceholderNumber'),
          })
        }}
      </p>
      <!-- 一个手机号挂多个账号（个人号 + 企业号）时必须让用户选：
           上游默认回第一个，往往就是企业号 —— 直接采用等于替用户选了租户。 -->
      <n-modal
        v-model:show="phoneChoiceOpen"
        preset="card"
        class="acc-account-choice"
        :title="t('page.accounts.phoneChooseTitle')"
        :mask-closable="!phoneChoiceBusy"
        :closable="!phoneChoiceBusy"
      >
        <p class="acc-hint">{{ t('page.accounts.phoneChooseHint') }}</p>
        <div class="acc-account-choice__list">
          <button
            v-for="item in phoneChoices"
            :key="item.index"
            type="button"
            class="acc-account-choice__item"
            :disabled="phoneChoiceBusy"
            @click="onChooseAccount(item.index)"
          >
            <strong>{{ item.name }}</strong>
            <span v-if="item.hint">{{ item.hint }}</span>
          </button>
        </div>
      </n-modal>
    </template>

    <template v-else>
      <ol class="acc-steps">
        <li
          v-for="(step, index) in authSteps"
          :key="step"
          :class="{ 'is-done': index < authStep, 'is-active': index === authStep }"
        >
          <span class="acc-steps__index">{{ index + 1 }}</span>
          <span>{{ step }}</span>
        </li>
      </ol>
      <p class="acc-hint">
        {{ t('page.accounts.authStatus', { state: authStateText }) }}<template v-if="authView.message">
          · {{ authView.message }}</template>
      </p>
      <img v-if="authView.qrImage" class="acc-auth-qr" :src="authView.qrImage" :alt="t('page.accounts.authQr')" width="200" height="200" />
      <p v-if="authView.userCode" class="acc-hint">{{ t('page.accounts.authUserCode') }} <code class="mono">{{ authView.userCode }}</code></p>
      <div v-if="authView.url" class="acc-auth-url">
        <!-- 动作在地址上面：手机上一整条 QQ 授权地址有 5～6 行，
             把按钮放在它后面会被顶到屏幕外，用户只看到一串链接。 -->
        <div class="acc-auth-actions">
          <a
            class="acc-auth-open"
            :href="authView.url"
            :target="authOpenTarget"
            rel="noopener noreferrer"
          >
            {{ t('page.accounts.authOpen') }}
          </a>
          <Btn variant="quiet" size="sm" @click="copyAuthUrl()">{{ t('page.accounts.authCopy') }}</Btn>
          <Btn variant="quiet" size="sm" @click="pollAuthOnce()">{{ t('page.accounts.authCheckNow') }}</Btn>
        </div>
        <code class="mono acc-auth-link">{{ authView.url }}</code>
      </div>
      <p v-if="canSwitchManual" class="acc-hint">
        <Btn variant="quiet" size="sm" :loading="authBusy" @click="onBeginManual()">
          {{ t('page.accounts.authManualSwitch') }}
        </Btn>
      </p>
      <p class="acc-hint">{{ t('page.accounts.authNotice') }}</p>
      <section v-if="authFallbackVisible" class="acc-auth-fallback">
        <p class="acc-hint">{{ t(authFallbackHint) }}</p>
        <template v-if="authFallbackKind === 'password'">
          <FormField :label="t('page.accounts.authUsername')" required><n-input v-model:value="fallbackUsername" autocomplete="username" /></FormField>
          <FormField :label="t('page.accounts.authPassword')" required><n-input v-model:value="fallbackPassword" type="password" show-password-on="click" autocomplete="current-password" /></FormField>
        </template>
        <FormField v-else :label="t(`page.accounts.authFallbackLabel.${authFallbackKind}`)" required>
          <n-input v-model:value="fallbackValue" :type="authFallbackKind === 'cookie' ? 'password' : 'textarea'" show-password-on="click" autocomplete="off" />
        </FormField>
        <Btn :loading="authBusy" :disabled="!fallbackReady" @click="onSubmitAuthFallback">{{ t('page.accounts.authFallbackSubmit') }}</Btn>
      </section>
    </template>
  </FormDrawer>
</template>

<style scoped>
.acc-auth-fallback {
  display: grid;
  gap: var(--sp-3);
  margin-top: var(--sp-4);
  padding-top: var(--sp-3);
  border-top: 1px solid var(--border-soft);
}
.acc-auth-qr {
  display: block;
  width: 200px;
  height: 200px;
  max-width: 100%;
  object-fit: contain;
  margin: var(--sp-3) auto;
}
.acc-hint {
  margin: var(--sp-2) 0 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-muted);
}

.acc-hint--flat {
  margin: 0;
}

.acc-muted {
  color: var(--fg-muted);
  font-size: var(--fs-small);
}

.acc-json :deep(textarea) {
  font-family: var(--font-mono);
  font-size: var(--fs-small);
}

/* 「选 .info 文件」入口：导入的主路径，放在预览列表上方。 */
.acc-filebar {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: var(--sp-2);
  border: 1px dashed var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}

.acc-files {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: grid;
  gap: 2px;
}

.acc-files__row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 4px 6px;
  border-radius: 6px;
  background: var(--surface-2);
  font-size: var(--fs-small);
}

.acc-files__name {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.acc-paste-toggle {
  margin-top: var(--sp-2);
  padding: 0;
  border: 0;
  background: none;
  color: var(--brand);
  font-size: var(--fs-small);
  cursor: pointer;
}

.hidden-input {
  display: none;
}

.acc-verify {
  margin-top: var(--sp-3);
}

.acc-scan__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  margin-bottom: var(--sp-2);
}

.acc-scan {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: 0;
  display: grid;
  max-height: 300px;
  overflow: auto;
  border: 1px solid var(--border-soft);
  border-radius: var(--r-ctl);
}

.acc-scan__row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-height: var(--row-h-compact, 36px);
  padding: 0 var(--sp-3);
  font-size: var(--fs-small);
  border-bottom: 1px solid var(--border-soft);
}

.acc-scan__row:last-child {
  border-bottom: 0;
}

.acc-scan__row.is-invalid .acc-muted {
  color: var(--danger);
}

.acc-scan__name {
  color: var(--fg);
  min-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acc-phone {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  width: 100%;
}

.acc-phone__country {
  width: 168px;
  flex: none;
}

/* 多账号选择弹框：一行一个账号，名字为主、身份来源为副。 */
.acc-account-choice {
  max-width: 460px;
}

.acc-account-choice__list {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-top: var(--sp-3);
}

.acc-account-choice__item {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-md, 8px);
  background: var(--surface-2, transparent);
  cursor: pointer;
  text-align: left;
  transition: border-color 120ms ease, background 120ms ease;
}

.acc-account-choice__item:hover:not(:disabled),
.acc-account-choice__item:focus-visible {
  border-color: var(--accent);
}

.acc-account-choice__item:disabled {
  cursor: progress;
  opacity: 0.6;
}

.acc-account-choice__item strong {
  font-weight: 600;
}

.acc-account-choice__item span {
  color: var(--text-3);
  font-size: 12px;
}

.acc-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: var(--sp-2);
}

.acc-steps li {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--fs-small);
  color: var(--fg-muted);
}

.acc-steps__index {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  border: 1px solid var(--border-strong);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: var(--fs-tiny);
  color: var(--fg-muted);
  flex: none;
}

.acc-steps li.is-active {
  color: var(--fg);
}

.acc-steps li.is-active .acc-steps__index {
  border-color: var(--brand);
  color: var(--brand);
}

.acc-steps li.is-done {
  color: var(--ok);
}

.acc-steps li.is-done .acc-steps__index {
  border-color: var(--ok);
  color: var(--ok);
}

.acc-auth-url {
  display: grid;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
  font-size: var(--fs-small);
}

.acc-auth-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

/* 地址本身只留 3 行：完整地址在「复制」里，不靠肉眼读。 */
.acc-auth-link {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-all;
  color: var(--fg-muted);
}

/* 「打开授权页」：手机端这一条是同窗口跳转，交给安卓壳
   `shouldOverrideUrlLoading → external()` 唤起系统浏览器。
   做成按钮样式而不是纯链接 —— 它是这条流程里唯一必须点的东西。 */
.acc-auth-open {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 32px;
  padding: 0 var(--sp-3);
  border-radius: var(--r-ctl);
  border: 1px solid var(--border-soft);
  background: var(--bg-raised);
  color: var(--fg);
  font-size: var(--fs-small);
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
}

.acc-auth-open:hover,
.acc-auth-open:focus-visible {
  border-color: var(--accent);
  color: var(--accent);
}

.acc-auth-open:active {
  transform: translateY(1px);
}
</style>
