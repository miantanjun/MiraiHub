/**
 * 分组管理 · 模型勾选器（2026-12-02 报障回归）。
 *
 * 用户原话：「随便选一个直接全选了有问题，全选框并没有在上方」。
 * 旧的 NTransfer 把「全选」放在列表**底部** footer 里，列表 200+ 项还在滚动容器内，
 * 于是「点一项 → 看起来全选了」+「找不到全选框」。这个 spec 钉死三件事：
 *
 *   1. 全选控件在**列表上方**（DOM 顺序上先于列表，且不在滚动容器内）；
 *   2. 勾一行只改变那一行的值（不可能「选一带全」）；
 *   3. 全选只作用于**当前筛选结果**，清空搜索后再全选才是全部。
 */
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import GroupModelPicker from '@/pages/groups/GroupModelPicker.vue'
import type { GroupModelOption } from '@/api/groups'

function option(value: string, extra: Partial<GroupModelOption> = {}): GroupModelOption {
  return {
    value,
    label: 'WorkBuddy · ' + value,
    platform: 'workbuddy',
    platformLabel: 'WorkBuddy',
    platforms: ['WorkBuddy'],
    modelId: value,
    upstreamId: value,
    free: false,
    enabled: true,
    known: true,
    ...extra,
  }
}

const OPTIONS = [
  option('hy3'),
  option('glm-5.3'),
  option('deepseek-v4.1-flash'),
  option('kimi-k2.8-preview'),
]

function mountPicker(modelValue: string[] = []) {
  return mount(GroupModelPicker, {
    props: { options: OPTIONS, modelValue, height: 300 },
  })
}

/** 列表里第 index 行的复选框（naive-ui 的 NCheckbox 用 div[role=checkbox]，不是原生 input）。 */
function rowCheckbox(wrapper: ReturnType<typeof mountPicker>, index: number) {
  const rows = wrapper.findAll('.pk-list .pk-row')
  return rows[index].find('.n-checkbox')
}

describe('GroupModelPicker：模型勾选', () => {
  it('全选框在列表上方，且不在滚动容器里', () => {
    const wrapper = mountPicker()
    const toolbar = wrapper.find('.pk-toolbar')
    expect(toolbar.exists()).toBe(true)
    expect(toolbar.find('.pk-all').exists()).toBe(true)
    // 工具栏在列表之前（DOM 顺序 = 视觉顺序）
    const html = wrapper.html()
    expect(html.indexOf('pk-toolbar')).toBeLessThan(html.indexOf('pk-list'))
    // 全选框不能落在可滚动的列表容器内
    expect(wrapper.find('.pk-list .pk-all').exists()).toBe(false)
  })

  it('勾一行只勾一行（不会「选一带全」）', async () => {
    const wrapper = mountPicker()
    await rowCheckbox(wrapper, 1).trigger('click')
    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    expect(emitted!.at(-1)![0]).toEqual(['glm-5.3'])

    // 再勾一行：提交的是「上一轮结果 + 这一行」，不是全部四个
    await wrapper.setProps({ modelValue: ['glm-5.3'] })
    await rowCheckbox(wrapper, 3).trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual(['glm-5.3', 'kimi-k2.8-preview'])
  })

  it('已选项回填后，取消一行只去掉那一行', async () => {
    const wrapper = mountPicker(['hy3', 'glm-5.3'])
    expect(wrapper.find('.pk-summary').text()).toContain('2')
    await rowCheckbox(wrapper, 0).trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual(['glm-5.3'])
  })

  it('全选只作用于当前筛选结果', async () => {
    const wrapper = mountPicker()
    await wrapper.find('.pk-search input').setValue('glm')
    // 筛选后只剩 1 项，标题里的数量跟着变
    expect(wrapper.findAll('.pk-list .pk-row')).toHaveLength(1)
    await wrapper.find('.pk-all').trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual(['glm-5.3'])

    // 清空搜索再全选 → 才是全部四项
    await wrapper.setProps({ modelValue: ['glm-5.3'] })
    await wrapper.find('.pk-search input').setValue('')
    await wrapper.find('.pk-all').trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual([
      'hy3',
      'glm-5.3',
      'deepseek-v4.1-flash',
      'kimi-k2.8-preview',
    ])
  })

  it('清空按钮把已选一次去掉', async () => {
    const wrapper = mountPicker(['hy3', 'glm-5.3'])
    await wrapper.find('.pk-link').trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual([])
  })

  it('「只看已选」只留已勾的候选', async () => {
    const wrapper = mountPicker(['hy3'])
    const boxes = wrapper.findAll('.pk-summary .n-checkbox')
    await boxes[0].trigger('click')
    const rows = wrapper.findAll('.pk-list .pk-row')
    expect(rows).toHaveLength(1)
    expect(rows[0].text()).toContain('hy3')
  })

  it('空目录给出可执行提示（去模型页同步），不是空白', () => {
    const wrapper = mount(GroupModelPicker, {
      props: { options: [], modelValue: [], height: 200 },
    })
    expect(wrapper.find('.pk-empty').text().length).toBeGreaterThan(0)
  })
})
