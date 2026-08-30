import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createMemoryHistory } from 'vue-router'
import { defineComponent } from 'vue'
import ProjectView from '../../src/views/ProjectView.vue'
import type { Project } from '../../src/types'

/**
 * Component-level guard for the P0 timeline bugs. The pure helpers have their
 * own spec; these assert the *wiring*: the markup really emits '' rather than
 * the option label, a background poll really cannot roll back unsaved work, and
 * a story read failure really is reported instead of rendering as "empty".
 */

const calls: { url: string; init: any }[] = []

function projectFixture(overrides: Partial<Project> = {}): Project {
  return {
    id: 'project_1', name: '雨夜', kind: 'single_clip', status: 'draft',
    config: { creative: { default_resolution: '1152x640', default_duration: 7.3 } },
    document: {}, created_at: 1, updated_at: 1,
    assets: [
      { id: 'asset_bgm', project_id: 'project_1', kind: 'audio', name: '爵士配乐',
        mime_type: 'audio/mpeg', metadata: {}, provenance: {}, url: '/api/v2/assets/asset_bgm/file' },
    ],
    timeline: { version: 3, clips: [{ id: 'c1', asset_id: 'asset_bgm', name: '镜头一' }],
               subtitle: {}, bgm: { asset_id: 'asset_bgm' }, export: {} },
    tasks: [],
    ...overrides,
  } as any
}

let current: Project = projectFixture()

function jsonResponse(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200, headers: { 'content-type': 'application/json' },
  })
}

const router = createRouter({
  history: createMemoryHistory(),
  routes: [
    { path: '/', component: { template: '<div/>' } },
    { path: '/projects/:id', component: ProjectView },
  ],
})

const Host = defineComponent({ components: { ProjectView }, template: '<RouterView/>' })

// An unmounted ProjectView stops owning its onBeforeRouteLeave guard. Without
// this teardown a dirty component from the previous test vetoed the next test's
// navigation and the suite failed for entirely unrelated reasons.
let activeWrapper: any = null

async function mountView(next: Project = current) {
  current = next
  // Router and pinia are module-level: leaving the previous test on the same
  // route would hand back a still-mounted, still-dirty component.
  activeWrapper?.unmount()
  activeWrapper = null
  await router.push('/')
  await router.push(`/projects/${next.id}`)
  await router.isReady()
  const wrapper = mount(Host, {
    global: {
      plugins: [router],
      stubs: { StoryWorkspace: true },
    },
  })
  activeWrapper = wrapper
  await flushPromises()
  const vm = wrapper.findComponent(ProjectView).vm as any
  // The BGM/subtitle/export controls only exist on the 时间线 tab.
  vm.tab = 'timeline'
  await flushPromises()
  return { wrapper, vm }
}

beforeEach(async () => {
  setActivePinia(createPinia())
  calls.length = 0
  current = projectFixture()
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  class FakeEventSource {
    onopen: any = null
    onerror: any = null
    addEventListener() {}
    close() {}
  }
  ;(global as any).EventSource = FakeEventSource
  global.fetch = vi.fn(async (url: string, init: any = {}) => {
    calls.push({ url, init })
    if (url.startsWith('/api/v2/projects/') && url.includes('/timeline')) {
      return jsonResponse({ version: 4, ...current.timeline })
    }
    if (url === '/api/v2/h3/capabilities') {
      return jsonResponse({ duration: { min_seconds: 4, max_seconds: 15 },
                            reference_limits: { max_images: 9, max_videos: 3, max_audios: 3, max_files: 12 } })
    }
    if (url.startsWith('/api/v2/tasks')) return jsonResponse({ tasks: [] })
    if (url.startsWith('/api/v2/projects/')) return jsonResponse(current)
    return jsonResponse({})
  }) as any
})

afterEach(() => {
  activeWrapper?.unmount()
  activeWrapper = null
  vi.restoreAllMocks()
})

function bgmSelect(wrapper: any) {
  return wrapper.findAll('select').find((s: any) =>
    s.findAll('option').some((o: any) => o.text().includes('不使用背景音乐')))
}

describe('P0#1 — the "no BGM" option must never persist its label', () => {
  it('renders an explicit empty value on the "none" option', async () => {
    const { wrapper } = await mountView()
    const select = bgmSelect(wrapper)
    expect(select).toBeTruthy()
    const none = select!.findAll('option').find((o: any) => o.text().includes('不使用背景音乐'))
    expect(none!.attributes('value')).toBe('')
    // The regression wrote the Chinese label as the DOM value.
    expect((none!.element as HTMLOptionElement).value).toBe('')
  })

  it('normalises an already-corrupted stored asset_id to "" on load', async () => {
    const dirty = projectFixture()
    dirty.timeline!.bgm = { asset_id: '不使用背景音乐' }
    const { wrapper } = await mountView(dirty)
    const select = bgmSelect(wrapper)
    expect((select!.element as HTMLSelectElement).value).toBe('')
    expect((select!.element as HTMLSelectElement).selectedIndex).toBe(0)
  })

  it('sends null — not the label — when the user clears the selection', async () => {
    const { wrapper } = await mountView()
    const select = bgmSelect(wrapper)!
    const el = select.element as HTMLSelectElement
    el.value = ''
    el.dispatchEvent(new window.Event('change'))
    await flushPromises()

    await wrapper.findAll('button').find((b: any) => b.text().includes('保存时间线'))!
      .trigger('click')
    await flushPromises()

    const patchCall = calls.find(c => c.url.includes('/timeline'))
    expect(patchCall).toBeTruthy()
    const body = JSON.parse(patchCall!.init.body)
    expect(body.bgm.asset_id).toBe(null)
    expect(JSON.stringify(body)).not.toContain('不使用背景音乐')
  })
})

describe('P0#3 — polling cannot discard unsaved timeline work', () => {
  it('keeps the user\'s clip order across a background refresh', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const wrapper = await mountView()
    vi.useRealTimers()

    const vm = wrapper.vm as any
    vm.timeline.clips.unshift({ id: 'c9', asset_id: 'asset_bgm', name: '新顺序' })
    await flushPromises()
    expect(vm.timelineDirty).toBe(true)

    // Simulate the 6s poll landing a server copy that still has the old order.
    await vm.load(true)
    expect(vm.project.timeline.clips[0].id).toBe('c9')
    expect(vm.timelineDirty).toBe(true)
  })

  it('accepts the server timeline once there are no local edits', async () => {
    const { vm } = await mountView()
    expect(vm.timelineDirty).toBe(false)
    await vm.load(true)
    expect(vm.project.timeline.clips[0].id).toBe('c1')
  })

  it('flags the workspace so the save button advertises unsaved work', async () => {
    const { wrapper, vm } = await mountView()
    vm.timeline.bgm.gain = 0.9
    await flushPromises()
    expect(vm.timelineDirty).toBe(true)
    expect(wrapper.text()).toContain('未保存')
  })
})

describe('P0#4 — a story read failure is never shown as "nothing yet"', () => {
  it('renders an explicit error banner and does not claim the project is empty', async () => {
    const broken = projectFixture({ story_error: 'Bible 文件缺失' } as any)
    const { wrapper } = await mountView(broken)
    const banner = wrapper.find('.workspace-error')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('故事数据读取失败')
    expect(banner.text()).toContain('Bible 文件缺失')
    expect(banner.text()).toContain('请先不要重新分析')
  })

  it('leaves the banner hidden when the story loads fine', async () => {
    const { wrapper } = await mountView()
    expect(wrapper.find('.workspace-error').exists()).toBe(false)
  })
})

describe('leaving with unsaved timeline work', () => {
  it('asks before an in-app navigation would silently discard edits', async () => {
    const { vm } = await mountView()
    vm.timeline.clips[0].name = '改到一半'
    await flushPromises()
    expect(vm.timelineDirty).toBe(true)

    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await router.push('/')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalled()
    // The navigation was rejected: we are still on the project route.
    expect(router.currentRoute.value.path).toBe('/projects/project_1')
    confirmSpy.mockRestore()
  })

  it('lets a clean workspace navigate away without a prompt', async () => {
    const { vm } = await mountView()
    await flushPromises()
    expect(vm.timelineDirty).toBe(false)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    await router.push('/')
    await flushPromises()
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(router.currentRoute.value.path).toBe('/')
    confirmSpy.mockRestore()
  })
})

describe('A2 — re-adopting global defaults', () => {
  it('posts to the revert endpoint and re-seeds the frozen form fields', async () => {
    const { vm } = await mountView()
    expect(vm.resolution).toBe('1152x640')
    ;(global.fetch as any).mockClear()
    // The next project read returns the newly adopted snapshot.
    current = projectFixture({
      config: { creative: { default_resolution: '1920x1080', default_duration: 9 } },
    } as any)
    ;(global.fetch as any).mockImplementation(async (url: string) => {
      if (url.startsWith('/api/v2/h3/capabilities')) {
        return jsonResponse({ duration: { min_seconds: 4, max_seconds: 15 }, reference_limits: {} })
      }
      if (url.startsWith('/api/v2/tasks')) return jsonResponse({ tasks: [] })
      return jsonResponse(current)
    })

    await vm.revertToDefaults()
    await flushPromises()

    const post = (global.fetch as any).mock.calls
      .find((c: any[]) => c[0].includes('/config/revert-defaults'))
    expect(post).toBeTruthy()
    expect(post[1].method).toBe('POST')
    // the point of the button: the inspector picks up the new defaults
    expect(vm.resolution).toBe('1920x1080')
    expect(vm.duration).toBe(9)
  })

  it('does nothing when the user backs out of the confirmation', async () => {
    vi.stubGlobal('confirm', vi.fn(() => false))
    const { vm } = await mountView()
    ;(global.fetch as any).mockClear()
    await vm.revertToDefaults()
    expect((global.fetch as any).mock.calls
      .some((c: any[]) => c[0].includes('/config/revert-defaults'))).toBe(false)
    vi.unstubAllGlobals()
  })

  it('surfaces a failure to sync', async () => {
    vi.stubGlobal('confirm', vi.fn(() => true))
    const { vm } = await mountView()
    global.fetch = vi.fn(async (url: string) => {
      if (url.includes('/config/revert-defaults')) {
        return new Response(JSON.stringify({ summary: '项目不存在' }),
          { status: 404, headers: { 'content-type': 'application/problem+json' } })
      }
      return new Response(JSON.stringify(url.endsWith('/h3/capabilities')
        ? { duration: {}, reference_limits: {} } : { tasks: [] }),
        { status: 200, headers: { 'content-type': 'application/json' } })
    }) as any
    await vm.revertToDefaults()
    expect(vm.error).toContain('项目不存在')
    vi.unstubAllGlobals()
  })
})

describe('load failure feedback', () => {
  it('shows the backend summary instead of "undefined" when the project is gone', async () => {
    global.fetch = vi.fn(async () => new Response(
      JSON.stringify({ summary: '项目不存在' }),
      { status: 404, headers: { 'content-type': 'application/problem+json' } })) as any
    await router.push('/projects/project_missing')
    await router.isReady()
    const wrapper = mount(Host, {
      global: { plugins: [router], stubs: { StoryWorkspace: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('项目不存在')
    expect(wrapper.text()).not.toContain('undefined')
  })
})

describe('字幕上传入口与标签中文化', () => {
  it('素材页提供「时间线字幕 SRT」并把 accept 限制为 .srt', async () => {
    const { wrapper, vm } = await mountView()
    vm.tab = 'assets'
    await flushPromises()
    const select = wrapper.findAll('select').find((s: any) =>
      s.findAll('option').some((o: any) => o.text().includes('时间线字幕')))
    expect(select).toBeTruthy()
    vm.uploadKind = 'subtitle'
    await flushPromises()
    expect(vm.uploadAccept).toBe('.srt,text/plain')
    expect(vm.uploadHint).toContain('.srt')
  })

  it('带着素材页专属 kind 切回创作页时重置为 reference', async () => {
    const { vm } = await mountView()
    vm.tab = 'assets'
    vm.uploadKind = 'subtitle'
    await flushPromises()
    vm.tab = 'create'
    await flushPromises()
    expect(vm.uploadKind).toBe('reference')
  })

  it('项目状态与素材类型显示中文标签而不是原始枚举值', async () => {
    const withVideo = projectFixture({ status: 'needs_assets' } as any)
    withVideo.assets = [...(withVideo.assets || []), {
      id: 'asset_v', project_id: 'project_1', kind: 'generated_video', name: 'shot_001_final.mp4',
      mime_type: 'video/mp4', metadata: {}, provenance: {}, url: '/api/v2/assets/asset_v/file',
    }]
    const { wrapper, vm } = await mountView(withVideo)
    expect(wrapper.text()).toContain('待生成素材')
    expect(wrapper.text()).not.toContain('needs_assets')
    vm.tab = 'assets'
    await flushPromises()
    expect(wrapper.text()).toContain('镜头视频')
    expect(wrapper.text()).not.toContain('generated_video')
  })

  it('只有 timeline.render 才能被叫作“最终成片”', async () => {
    const { vm } = await mountView()
    expect(vm.outputLabel({ operation: 'timeline.render', result: { preview: true } }))
      .toBe('时间线代理预览')
    expect(vm.outputLabel({ operation: 'timeline.render', result: {} }))
      .toBe('最终成片')
    expect(vm.outputLabel({ operation: 'video.generate', result: {} }))
      .toBe('生成的镜头')
  })

  it('启用字幕但项目里还没有 SRT 时给出上传指引', async () => {
    const clean = projectFixture()
    clean.timeline = { version: 3, clips: [{ id: 'c1', asset_id: 'asset_bgm', name: '镜头一' }],
      subtitle: { enabled: true }, bgm: {}, export: {} } as any
    const { wrapper } = await mountView(clean)
    expect(wrapper.text()).toContain('可在「素材」页上传 SRT')
  })
})
