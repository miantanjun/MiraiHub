/**
 * 公开入口「授权中」不该同时显示「验证会话已结束」（2026-12-02 报障）。
 *
 * 用户截图：WorkBuddy · 官方登录页，上面写着「等待授权确认 5:57 后过期」，
 * 下方又冒出一块「验证已结束，重新开始即可获取新的验证会话」+ 一个大二维码图标。
 *
 * 根因是模板里的 v-if 链断了：「改用官方授权登录」那个按钮用的是 `v-if`，
 * 它和上面的短信 `form` 不在同一条链上，于是自己开了一条新链。紧跟其后的
 * `v-else-if` / `v-else` 都挂在这条新链上 —— 只要 stage 不是 sms/code/select/done，
 * 就会落到最后的 `v-else`（"验证已结束"）。authorize 与 qr 阶段正好命中，
 * 所以**每个授权页底部都多一块假过期**。
 *
 * 这条 spec 钉死：授权中 / 选平台 都不许出现过期块；真过期时只显示过期块。
 */
import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { computed, ref } from 'vue'

/** 受控的 useJoin 状态（每个用例自己改 stage）。 */
const state = {
  stage: ref('choose'),
  platforms: ref([{ id: 'workbuddy', label: 'WorkBuddy', modes: ['official'] }]),
  copy: ref({}),
  loading: ref(false),
  busy: ref(false),
  error: ref(''),
  selected: ref({ id: 'workbuddy', label: 'WorkBuddy', modes: ['official'] }),
  mode: ref('official'),
  qr: ref(''),
  authUrl: ref('https://example.com/official'),
  userCode: ref(''),
  needCallback: ref(false),
  callback: ref(''),
  country: ref('86'),
  mobile: ref(''),
  code: ref(''),
  password: ref(''),
  needPassword: ref(false),
  accounts: ref([]),
  accountName: ref(''),
  seconds: ref(357),
  retrySeconds: ref(0),
}

vi.mock('@/join/useJoin', () => ({
  useJoin: () => ({
    ...state,
    choose: vi.fn(),
    back: vi.fn(),
    load: vi.fn(),
    sendSms: vi.fn(),
    verify: vi.fn(),
    submitCallback: vi.fn(),
    selectAccount: vi.fn(),
  }),
}))

vi.mock('@/theme/useTheme', () => ({
  useTheme: () => ({ effectiveTheme: ref('dark'), setMode: vi.fn() }),
}))

vi.mock('@/theme/useAppearance', () => ({
  appearance: { decorationsEnabled: false },
}))

import JoinPage from '@/join/JoinPage.vue'

function mountPage(stage: string) {
  state.stage.value = stage
  return mount(JoinPage, {
    global: {
      stubs: {
        OrbitScene: true,
        PlatformLogo: true,
      },
    },
  })
}

describe('公开入口 · 授权页与过期提示互斥', () => {
  it('官方授权中（auth）：只有等待提示，没有「验证会话已结束」', () => {
    const wrapper = mountPage('auth')
    const text = wrapper.text()
    expect(text).toContain('等待授权确认')
    expect(text).toContain('打开官方登录页')
    expect(text).not.toContain('验证会话已结束')
    expect(text).not.toContain('重新开始')
  })

  it('扫码中（qr）：同样不该出现过期块', () => {
    state.qr.value = 'data:image/png;base64,AAAA'
    const wrapper = mountPage('qr')
    const text = wrapper.text()
    expect(text).toContain('扫码')
    expect(text).not.toContain('验证会话已结束')
    state.qr.value = ''
  })

  it('选择平台（choose）：只有平台列表，没有过期块', () => {
    const wrapper = mountPage('choose')
    const text = wrapper.text()
    expect(text).toContain('WorkBuddy')
    expect(text).not.toContain('验证会话已结束')
  })

  it('真过期（expired）：显示过期说明与「重新开始」，且不再显示等待提示', () => {
    const wrapper = mountPage('expired')
    const text = wrapper.text()
    expect(text).toContain('验证会话已结束')
    expect(text).toContain('重新开始')
    expect(text).not.toContain('等待授权确认')
  })

  it('短信阶段仍然保留「改用官方授权登录」入口', () => {
    const wrapper = mountPage('sms')
    expect(wrapper.text()).toContain('改用官方授权登录')
    expect(wrapper.text()).not.toContain('验证会话已结束')
  })

  it('拿不到授权地址时给出可执行的下一步，而不是一个光秃秃的图标', () => {
    state.authUrl.value = ''
    const wrapper = mountPage('auth')
    expect(wrapper.text()).toContain('重新开始')
    state.authUrl.value = 'https://example.com/official'
  })
})
