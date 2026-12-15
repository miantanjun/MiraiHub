<script setup lang="ts">
/**
 * 查看完整 Key（GET /api/keys/{id}/view）。
 *
 * fixlog_security §S5：这个接口就是 Key 的 reveal 接口，后端每次调用都会写审计
 * （时间 / 动作 / 目标 / IP / 会话前缀 / UA）。所以先说明「会记审计」，用户确认后才真正读取；
 * 读到的明文只放在这个弹窗里，关闭即清空，不进列表、不进路由。
 *
 * ## 410 不是「Key 过期」
 *
 * `key_full` 是 AES-GCM 密文，密钥由 ADMIN_SECRET_KEY（没配时回落 JWT secret）派生。
 * 轮换过 secret、或者这把 Key 建于「查看功能」上线之前，就解不开 → 后端回 410。
 * 但**鉴权只看 key_hash，Key 本身照常可用**，丢的只是「再显示一次明文」。
 * 所以这里把 410 单独渲染成一张说明卡：说清两种成因 + 给「重设 Key 值」按钮
 * （原地换值，分组 / 额度 / 账号绑定都不变），而不是让用户去删了重建。
 */
import { computed, onDeactivated, ref, watch } from 'vue'
import { NModal } from 'naive-ui'
import { Eye, RotateCcw, ShieldAlert } from 'lucide-vue-next'
import { Badge, Btn, Copyable, ErrorBlock, KV, type KvItem } from '@/components'
import { ApiError } from '@/api/http'
import { errorMessage } from '@/utils/error'
import { FMT_EMPTY, fmtFullTime } from '@/utils/format'
import { useI18n } from '@/i18n'
import { useConfirm, useKeepAliveSuspended, useToast } from '@/composables'
import {
  regenerateKey,
  viewKey,
  type KeyRegeneratePayload,
  type KeyRow,
  type KeyViewPayload,
} from '@/api/keys'

const props = defineProps<{
  show: boolean
  row: KeyRow | null
}>()

const emit = defineEmits<{
  (event: 'update:show', value: boolean): void
  /** 原地重设成功：父页面据此重拉列表（掩码 / 前缀都变了）。 */
  (event: 'rotated'): void
}>()

const { t } = useI18n()
const toast = useToast()
const confirm = useConfirm()
const loading = ref(false)
const error = ref('')
const data = ref<KeyViewPayload | null>(null)
/** 410：明文没存 / 存了但解不开。`null` = 没遇到。 */
const blocked = ref<{ reason: string; message: string; keyStillWorks: boolean } | null>(null)
/** 刚原地重设出来的新值（只此一次可见）。 */
const rotated = ref<KeyRegeneratePayload | null>(null)
const rotating = ref(false)

watch(
  () => [props.show, props.row?.id] as const,
  () => {
    // 每次打开 / 换 Key 都回到「先确认」状态，旧明文立即丢弃
    data.value = null
    error.value = ''
    blocked.value = null
    rotated.value = null
    loading.value = false
  },
)

async function reveal(): Promise<void> {
  const row = props.row
  if (!row || loading.value) return
  loading.value = true
  error.value = ''
  blocked.value = null
  try {
    data.value = await viewKey(row.id)
  } catch (err) {
    if (err instanceof ApiError && err.status === 410) {
      // 后端 detail 现在是 {reason, message, key_still_works}；老后端是纯字符串。
      const detail = err.detail as Record<string, unknown> | string | null
      if (detail && typeof detail === 'object') {
        blocked.value = {
          reason: String(detail.reason || ''),
          message: String(detail.message || err.message),
          keyStillWorks: detail.key_still_works !== false,
        }
      } else {
        blocked.value = { reason: '', message: errorMessage(err), keyStillWorks: true }
      }
    } else {
      error.value = errorMessage(err)
    }
  } finally {
    loading.value = false
  }
}

/** 原地重设：旧值立刻失效，新值只显示这一次。 */
async function rotate(): Promise<void> {
  const row = props.row
  if (!row || rotating.value) return
  const ok = await confirm({
    title: t('page.keys.reveal.rotateTitle'),
    message: t('page.keys.reveal.rotateConfirm', { name: row.name || '' }),
    okText: t('page.keys.reveal.rotate'),
    danger: true,
  })
  if (!ok) return
  rotating.value = true
  try {
    const payload = await regenerateKey(row.id)
    rotated.value = payload
    data.value = {
      id: payload.id,
      name: payload.name,
      key: payload.key,
      key_prefix: payload.key_prefix,
      created_at: null,
    }
    blocked.value = null
    toast.success(t('page.keys.reveal.rotated', { name: payload.name || '' }))
    // 新值只在本弹窗里显示一次：先留在 data 里让用户复制，再通知父页面刷新列表。
    emit('rotated')
  } catch (err) {
    toast.error(errorMessage(err))
  } finally {
    rotating.value = false
  }
}

const items = computed<KvItem[]>(() => [
  { label: t('page.keys.view.name'), value: props.row?.name || FMT_EMPTY },
  { label: t('page.keys.view.prefix'), value: props.row?.masked || FMT_EMPTY, mono: true },
  {
    label: t('page.keys.view.createdAt'),
    value: data.value?.created_at
      ? fmtFullTime(data.value.created_at)
      : props.row?.createdAt
        ? fmtFullTime(props.row.createdAt)
        : FMT_EMPTY,
  },
])

function close(): void {
  data.value = null
  blocked.value = null
  rotated.value = null
  emit('update:show', false)
}

/**
 * 第 5 轮：KeepAlive 离开页面时立即收起弹窗（Teleport 不随页面移走），并**直接关闭、丢弃明文**——
 * 完整 Key 不应在缓存页里留着，回来需要重新确认读取（会再记一次审计，符合预期）。
 */
const suspended = useKeepAliveSuspended()
onDeactivated(() => {
  if (props.show) close()
})
</script>

<template>
  <NModal
    :show="show && !suspended"
    preset="card"
    class="kr-modal"
    :title="t('page.keys.reveal.title')"
    :style="{ width: '560px', maxWidth: 'calc(100vw - 32px)' }"
    :mask-closable="true"
    @update:show="(value: boolean) => (value ? emit('update:show', true) : close())"
  >
    <div class="kr-body">
      <KV :items="items" label-width="72px" />
      <div class="kr-audit" role="note">
        <ShieldAlert :size="16" class="kr-audit__icon" />
        <p>{{ t('page.keys.reveal.audit') }}</p>
      </div>

      <!-- 410：说明「Key 没坏，只是明文取不出来」，并给出原地修复的入口。 -->
      <div v-if="blocked" class="kr-blocked" role="alert">
        <div class="kr-blocked__head">
          <Badge tone="warn">{{ t('page.keys.reveal.blockedTag') }}</Badge>
          <span v-if="blocked.keyStillWorks" class="kr-blocked__ok">
            {{ t('page.keys.reveal.stillWorks') }}
          </span>
        </div>
        <p class="kr-blocked__text">{{ blocked.message }}</p>
        <Btn
          variant="primary"
          size="sm"
          :icon="RotateCcw"
          :loading="rotating"
          @click="rotate"
        >
          {{ t('page.keys.reveal.rotate') }}
        </Btn>
      </div>

      <ErrorBlock
        v-if="error"
        compact
        :title="t('page.keys.reveal.error', { error })"
        @retry="reveal"
      />
      <div v-if="data" class="kr-value">
        <p v-if="rotated" class="kr-value__note">{{ t('page.keys.reveal.rotateDone') }}</p>
        <Copyable :value="data.key" />
      </div>
    </div>
    <template #footer>
      <div class="kr-footer">
        <Btn variant="quiet" @click="close">{{ t('common.close') }}</Btn>
        <Btn
          v-if="!data && !blocked"
          variant="primary"
          :icon="Eye"
          :loading="loading"
          :disabled="!row"
          @click="reveal"
        >
          {{ t('page.keys.reveal.confirm') }}
        </Btn>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.kr-body {
  display: grid;
  gap: var(--sp-3);
}

.kr-audit {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--border-soft);
  border-radius: var(--r-ctl);
  background: var(--warn-soft);
}

.kr-audit p {
  margin: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-2);
  text-wrap: pretty;
}

.kr-audit__icon {
  flex: none;
  margin-top: 1px;
  color: var(--warn);
}

/* 410 说明卡：与「读取失败」区分开 —— 这不是错误，是一个可修复的降级状态。 */
.kr-blocked {
  display: grid;
  gap: var(--sp-2);
  padding: var(--sp-3);
  border: 1px solid var(--warn);
  border-radius: var(--r-ctl);
  background: var(--warn-soft);
}

.kr-blocked__head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}

.kr-blocked__ok {
  font-size: var(--fs-small);
  color: var(--ok);
  font-weight: 600;
}

.kr-blocked__text {
  margin: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-2);
  text-wrap: pretty;
}

.kr-value {
  padding: var(--sp-3);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
  display: grid;
  gap: var(--sp-2);
}

.kr-value__note {
  margin: 0;
  font-size: var(--fs-small);
  color: var(--warn);
}

.kr-footer {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
</style>
