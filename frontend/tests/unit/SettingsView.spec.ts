import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import SettingsView from '../../src/views/SettingsView.vue'

/**
 * P0#2 regression: SettingsView.load() had no error handling, so any failed
 * request left `schema` null and the root `v-if="schema"` rendered a completely
 * blank page — no message, no retry, nothing but a console rejection.
 */

const router = createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: '/', component: { template: '<div/>' } },
    { path: '/settings', component: SettingsView },
  ],
})

let activeWrapper: any = null

const schemaPayload = {
  version: 1,
  groups: [{ key: 'creative', name: '创作默认值', fields: [
    { key: 'default_resolution', label: '默认分辨率', widget: 'select', options: ['1152x640'] },
    { key: 'default_duration', label: '默认镜头时长', widget: 'number', min: 4, max: 15 },
    { key: 'auto_optimize_prompt', label: '自动优化提示词', widget: 'switch' },
  ] }],
  operations: [{ key: 'prompt_rewrite', name: '提示词优化', group: 'llm',
                description: '', fields: [{ key: 'temperature', label: '温度', widget: 'number', type: 'number' }] }],
}

function ok(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200, headers: { 'content-type': 'application/json' },
  })
}

async function mountSettings(fetchImpl: any) {
  global.fetch = vi.fn(fetchImpl) as any
  await router.push('/')
  await router.push('/settings')
  const wrapper = mount(SettingsView, { global: { plugins: [router] } })
  activeWrapper = wrapper
  await flushPromises()
  return wrapper
}

const healthy = async (url: string) => {
  if (url === '/api/v2/config/schema') return ok(schemaPayload)
  if (url === '/api/v2/config/effective') {
    return ok({ config: { creative: { default_resolution: '1152x640', default_duration: 7.3, auto_optimize_prompt: true } },
                sources: { builtin: true, user: 'config_1' },
                overrides: ['creative.default_duration'] })
  }
  if (url === '/api/v2/providers') return ok({ providers: [] })
  if (url === '/api/v2/skills') return ok({ skills: [] })
  if (url === '/api/v2/markets') return ok({ markets: [] })
  return ok({})
}

beforeEach(() => setActivePinia(createPinia()))

afterEach(() => {
  activeWrapper?.unmount()
  activeWrapper = null
  vi.restoreAllMocks()
})

describe('P0#2 — settings load failures', () => {
  it('shows an actionable error instead of a blank page when one request 401s', async () => {
    const wrapper = await mountSettings(async (url: string) => {
      if (url === '/api/v2/skills') {
        return new Response(JSON.stringify({ summary: '请先登录' }),
          { status: 401, headers: { 'content-type': 'application/problem+json' } })
      }
      return healthy(url)
    })
    const text = wrapper.text()
    expect(text).toContain('配置加载失败')
    expect(text).toContain('请先登录')
    expect(wrapper.find('button').exists()).toBe(true)
    // The old symptom: nothing at all rendered.
    expect(wrapper.html()).not.toBe('<div class="page settings-page"></div>')
  })

  it('surfaces a total network outage rather than failing silently', async () => {
    const wrapper = await mountSettings(async () => { throw new TypeError('Failed to fetch') })
    expect(wrapper.text()).toContain('配置加载失败')
    expect(wrapper.text()).toContain('Failed to fetch')
  })

  it('renders the form once every endpoint answers', async () => {
    const wrapper = await mountSettings(healthy)
    expect(wrapper.text()).toContain('创作与系统配置')
    expect(wrapper.find('.workspace-error').exists()).toBe(false)
    expect(wrapper.text()).toContain('默认分辨率')
  })

  it('recovers after pressing 重试', async () => {
    let failing = true
    const wrapper = await mountSettings(async (url: string) => {
      if (failing && url === '/api/v2/markets') {
        return new Response(JSON.stringify({ summary: '数据库锁定' }),
          { status: 500, headers: { 'content-type': 'application/problem+json' } })
      }
      return healthy(url)
    })
    expect(wrapper.text()).toContain('数据库锁定')
    failing = false
    const retry = wrapper.findAll('button').find(b => b.text() === '重试')
    expect(retry).toBeTruthy()
    await retry!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.workspace-error').exists()).toBe(false)
    expect(wrapper.text()).toContain('默认分辨率')
  })
})

describe('P1#11 — a personal profile stays a patch', () => {
  it('PUTs only changed leaves with merge=true', async () => {
    const wrapper = await mountSettings(healthy)
    const vm = wrapper.vm as any
    vm.config.creative.default_duration = 11
    await vm.save()
    await flushPromises()

    const put = (global.fetch as any).mock.calls
      .find((c: any[]) => c[0] === '/api/v2/config/profiles')
    expect(put).toBeTruthy()
    expect(put[1].method).toBe('PUT')
    const body = JSON.parse(put[1].body)
    expect(body.merge).toBe(true)
    expect(body.config).toEqual({ creative: { default_duration: 11 } })
    // System/builtin values must not be copied into the personal profile.
    expect(JSON.stringify(body.config)).not.toContain('auto_optimize_prompt')
    expect(JSON.stringify(body.config)).not.toContain('1152x640')
  })

  it('does not issue a request when nothing was changed', async () => {
    const wrapper = await mountSettings(healthy)
    const vm = wrapper.vm as any
    ;(global.fetch as any).mockClear()
    await vm.save()
    const put = (global.fetch as any).mock.calls.filter((c: any[]) => c[0] === '/api/v2/config/profiles')
    expect(put).toHaveLength(0)
    expect(vm.saved).toContain('没有需要保存的修改')
  })
})

describe('A1 — clearing a single personal override', () => {
  function putCalls() {
    return (global.fetch as any).mock.calls
      .filter((c: any[]) => c[0] === '/api/v2/config/profiles' && c[1]?.method === 'PUT')
      .map(c => JSON.parse(c[1].body))
  }

  it('offers 恢复默认 only once a personal profile exists', async () => {
    const noProfile = await mountSettings(async (url: string) => {
      if (url === '/api/v2/config/schema') return ok(schemaPayload)
      if (url === '/api/v2/config/effective') {
        return ok({ config: { creative: {} }, sources: { builtin: true }, overrides: [] })
      }
      return healthy(url)
    })
    expect(noProfile.findAll('.field-reset').length).toBe(0)

    const withProfile = await mountSettings(healthy)
    expect(withProfile.findAll('.field-reset')).toHaveLength(1)
    expect(withProfile.text()).toContain('个人覆盖 1 项')
  })

  it('sends an unset path rather than a guessed inherited value', async () => {
    const wrapper = await mountSettings(healthy)
    ;(global.fetch as any).mockClear()
    await (wrapper.vm as any).restoreField('creative.default_duration')
    await flushPromises()

    const calls = putCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0].merge).toBe(true)
    expect(calls[0].config).toEqual({})
    expect(calls[0].unset).toEqual(['creative.default_duration'])
    // and the form is re-read from the server afterwards
    expect((global.fetch as any).mock.calls.some((c: any[]) => c[0] === '/api/v2/config/effective')).toBe(true)
  })

  it('reports the failure instead of pretending the reset happened', async () => {
    const wrapper = await mountSettings(healthy)
    const vm = wrapper.vm as any
    global.fetch = vi.fn(async (url: string, init: any = {}) => {
      if (init?.method === 'PUT') {
        return new Response(JSON.stringify({ summary: '配置已被其他页面更新' }),
          { status: 409, headers: { 'content-type': 'application/problem+json' } })
      }
      return healthy(url)
    }) as any
    await vm.restoreField('creative.default_duration')
    expect(vm.error).toContain('配置已被其他页面更新')
    expect(vm.saved).toBe('')
  })
})

describe('operations tab robustness', () => {
  it('renders operation fields without indexing a missing object', async () => {
    const wrapper = await mountSettings(async (url: string) => {
      if (url === '/api/v2/config/effective') {
        // A deliberately partial config: no `operations` bucket at all.
        return ok({ config: { creative: {} }, sources: { builtin: true } })
      }
      return healthy(url)
    })
    const vm = wrapper.vm as any
    vm.tab = 'operations'
    vm.advanced = true
    await flushPromises()
    expect(wrapper.find('.operation-list').exists()).toBe(true)
    expect(wrapper.text()).toContain('提示词优化')
  })
})
