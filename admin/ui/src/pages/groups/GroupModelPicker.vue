<script setup lang="ts">
/**
 * 分组编辑 · 模型勾选器（替换 naive-ui 的 NTransfer）。
 *
 * ## 为什么要换掉穿梭框
 *
 * 用户报的原话：「随便选一个直接全选了有问题，全选框并没有在上方」。
 *
 * NTransfer 的「全选」在**列表底部**的 footer 里，而列表有 200+ 项、还在滚动容器
 * 内 —— 点一项被理解成「全选了」，同时用户找不到那个全选框在哪。这类
 * 「控件位置与直觉相反」的问题无法靠改文案解决，只能换成一个结构明确的控件：
 *
 *   · 全选 / 清空 / 搜索 **固定在顶部**（不随列表滚动）；
 *   · 一行一个 checkbox，点哪行选哪行，没有索引映射，不可能「选一带全」；
 *   · 全选只作用于**当前筛选结果**（标题里写明数量），想选全部就清空搜索再全选；
 *   · 已选数量常驻顶部，随时知道选了多少。
 *
 * 值仍然是上游模型 id（`GroupModelOption.value`），与 `buildGroupEditorOptions` 一致。
 */
import { computed, ref } from 'vue'
import { NCheckbox, NInput } from 'naive-ui'
import { Search } from 'lucide-vue-next'
import { Badge } from '@/components'
import { useI18n } from '@/i18n'
import type { GroupModelOption } from '@/api/groups'

const props = withDefaults(
  defineProps<{
    /** 候选模型（含已停用 / 目录里找不到的旧值）。 */
    options: GroupModelOption[]
    /** 已选中的上游模型 id。 */
    modelValue: string[]
    /** 列表高度（px）。 */
    height?: number
  }>(),
  { height: 340 },
)

const emit = defineEmits<{ (event: 'update:modelValue', value: string[]): void }>()

const { t } = useI18n()

const keyword = ref('')
const onlySelected = ref(false)

const optionIndex = computed(() => {
  const map = new Map<string, GroupModelOption>()
  for (const option of props.options) map.set(option.value, option)
  return map
})

function matches(option: GroupModelOption, needle: string): boolean {
  if (!needle) return true
  const haystack = [option.label, option.value, option.modelId, option.platform, ...option.platforms]
    .filter(Boolean)
    .join(' ')
    .toLowerCase()
  return haystack.includes(needle)
}

/** 搜索 + 「只看已选」之后的可见列表。 */
const visible = computed(() => {
  const needle = keyword.value.trim().toLowerCase()
  const selected = new Set(props.modelValue)
  return props.options.filter((option) => {
    if (onlySelected.value && !selected.has(option.value)) return false
    return matches(option, needle)
  })
})

const selectedSet = computed(() => new Set(props.modelValue))
const visibleSelectedCount = computed(
  () => visible.value.filter((option) => selectedSet.value.has(option.value)).length,
)
/** 全选框状态：全选 / 部分 / 未选（当前可见范围内）。 */
const allChecked = computed(
  () => visible.value.length > 0 && visibleSelectedCount.value === visible.value.length,
)
const someChecked = computed(
  () => visibleSelectedCount.value > 0 && visibleSelectedCount.value < visible.value.length,
)

function emitValue(next: Iterable<string>): void {
  // 去重 + 保持候选顺序：提交给后端的是集合语义（PUT 全量覆盖），顺序不影响结果，
  // 但稳定顺序能让「保存前后对比」这类 diff 读起来不乱。
  const wanted = new Set(next)
  const ordered: string[] = []
  for (const option of props.options) {
    if (wanted.has(option.value)) {
      ordered.push(option.value)
      wanted.delete(option.value)
    }
  }
  // 目录里没有的旧值（理论上不会出现）也要保留，否则 PUT 会静默删授权。
  for (const value of wanted) ordered.push(value)
  emit('update:modelValue', ordered)
}

function toggle(value: string, checked: boolean): void {
  const next = new Set(props.modelValue)
  if (checked) next.add(value)
  else next.delete(value)
  emitValue(next)
}

function onVisibleChange(checked: boolean): void {
  const next = new Set(props.modelValue)
  for (const option of visible.value) {
    if (checked) next.add(option.value)
    else next.delete(option.value)
  }
  emitValue(next)
}

function clearAll(): void {
  emitValue([])
}

function selectedLabel(option: GroupModelOption): string {
  return option.label.replace(/\s*·\s*/g, ' · ')
}
</script>

<template>
  <div class="pk">
    <div class="pk-toolbar">
      <NInput
        v-model:value="keyword"
        size="small"
        clearable
        :placeholder="t('page.groups.transfer.searchPlaceholder')"
        class="pk-search"
      >
        <template #prefix>
          <Search :size="14" />
        </template>
      </NInput>
      <NCheckbox
        class="pk-all"
        :checked="allChecked"
        :indeterminate="someChecked"
        :disabled="!visible.length"
        @update:checked="onVisibleChange"
      >
        {{ t('page.groups.picker.selectAll', { count: visible.length }) }}
      </NCheckbox>
      <button
        type="button"
        class="pk-link"
        :disabled="!modelValue.length"
        @click="clearAll"
      >
        {{ t('page.groups.picker.clear') }}
      </button>
    </div>

    <div class="pk-summary">
      <Badge tone="brand">{{ t('page.groups.picker.selected', { count: modelValue.length }) }}</Badge>
      <NCheckbox v-model:checked="onlySelected" size="small">
        {{ t('page.groups.picker.onlySelected') }}
      </NCheckbox>
      <span class="pk-hint">
        {{ t('page.groups.picker.hint', { shown: visible.length, total: options.length }) }}
      </span>
    </div>

    <ul class="pk-list" :style="{ maxHeight: height + 'px' }">
      <li v-for="option in visible" :key="option.value" class="pk-row">
        <NCheckbox
          size="small"
          :checked="selectedSet.has(option.value)"
          @update:checked="(checked: boolean) => toggle(option.value, checked)"
        >
          <span class="pk-row__label" :class="{ 'pk-row__label--off': !option.enabled }">
            {{ selectedLabel(option) }}
          </span>
        </NCheckbox>
      </li>
      <li v-if="!visible.length" class="pk-empty">
        {{ keyword.trim() ? t('page.groups.picker.noMatch') : t('page.groups.picker.empty') }}
      </li>
    </ul>
  </div>
</template>

<style scoped>
.pk {
  display: grid;
  gap: var(--sp-2);
  min-width: 0;
}

/* 全选 / 清空 / 搜索固定在顶部，不随列表滚动 —— 用户找「全选框」就在这里。 */
.pk-toolbar {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: var(--sp-2);
  border: 1px solid var(--border-soft);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
  position: sticky;
  top: 0;
  z-index: 2;
}

.pk-search {
  flex: 1 1 200px;
  min-width: 160px;
}

.pk-all {
  flex: none;
  font-weight: 600;
  white-space: nowrap;
}

.pk-link {
  flex: none;
  border: 0;
  background: none;
  padding: 0;
  color: var(--brand);
  font-size: var(--fs-small);
  cursor: pointer;
}

.pk-link:disabled {
  color: var(--fg-muted);
  cursor: not-allowed;
}

.pk-summary {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  font-size: var(--fs-small);
}

.pk-hint {
  color: var(--fg-muted);
}

.pk-list {
  margin: 0;
  padding: var(--sp-1) var(--sp-2);
  list-style: none;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-1);
}

.pk-row {
  padding: 4px 2px;
  border-radius: 6px;
}

.pk-row:hover {
  background: var(--surface-2);
}

.pk-row__label {
  font-size: var(--fs-small);
  line-height: var(--lh-small);
}

.pk-row__label--off {
  color: var(--fg-muted);
}

.pk-empty {
  padding: var(--sp-4);
  text-align: center;
  color: var(--fg-muted);
  font-size: var(--fs-small);
}
</style>
