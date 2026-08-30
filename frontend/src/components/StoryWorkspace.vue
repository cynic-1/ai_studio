<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, errorMessage, patch, post, upload } from '../api'
import { useTaskStore } from '../stores/tasks'
import { releaseFocusTrap, trapFocus } from '../modalFocus'
import { shotStatusLabel } from '../labels'
import type { Project, StudioTask } from '../types'

const props = defineProps<{ project: Project; activeTask?: StudioTask | null }>()
const emit = defineEmits<{ reload: [] }>()
const taskStore = useTaskStore()

const novel = ref('')
const novelDraft = ref('')
const editingNovel = ref(false)
const submitting = ref(false)
const stylePreset = ref('')
const styleString = ref('')
const contentMode = ref('normal')
const outputResolution = ref('1152x640')
const resolutionTouched = ref(false)
const outputSteps = ref(12)
const stepsTouched = ref(false)
const resolutionOptions = [
  { value: '1920x1080', label: '超高清横屏 · 1920×1080' },
  { value: '1152x640', label: '电影横屏 · 1152×640' },
  { value: '864x480', label: '快速横屏 · 864×480' },
  { value: '720x1280', label: '竖屏短视频 · 720×1280' },
]
type StoryStage = 'story' | 'world' | 'shots' | 'film'
const stage = ref<StoryStage>('story')
const promptOpen = ref(false)
const requestOpen = ref(false)
const assetPromptOpen = ref(false)
const selectedShot = ref<any>(null)
const selectedShotId = ref('')
const selectedAsset = ref<any>(null)
const instruction = ref('')
const promptDraft = ref('')
type ShotQuality = 'draft' | 'final'
const regenerateQuality = ref<ShotQuality>('draft')
const submittedMessage = ref('')
const requestLoading = ref(false)
const requestData = ref<any>(null)
const assetRequestLoading = ref(false)
const assetRequestData = ref<any>(null)
const assetPromptDraft = ref('')
const assetReferenceIds = ref<string[]>([])
// —— 可选生图模型（角色 · 场景 · 道具）——
// 选择通过任务创建时的 config_overrides.operations.image_client 通道下发：
// 它会进入任务自己的配置快照（execute 以 runtime overrides 应用，且重试时复用），
// 因此只影响这些生成任务，不会改动系统设置。'' = 跟随系统「出图」配置。
const imageProviders = ref<any[]>([])
const assetModelChoice = ref('')
type EditorTab = 'conversation' | 'structured' | 'refs' | 'quality'
const editorTab = ref<EditorTab>('conversation')
const structuredForm = ref<Record<string, any>>({})
const structuredOriginal = ref<Record<string, any>>({})
const structuredFocused = ref<string | null>(null)
const errorMsg = ref('')
const previousReadiness = ref({ bible: false, shots: false })

function showError(msg: string) {
  errorMsg.value = msg
  setTimeout(() => { if (errorMsg.value === msg) errorMsg.value = '' }, 6000)
}

function projectResolution() {
  const meta = (props.project.story as any)?.meta || {}
  if (Array.isArray(meta.resolution) && meta.resolution.length === 2) {
    return `${meta.resolution[0]}x${meta.resolution[1]}`
  }
  return (props.project.config as any)?.creative?.default_resolution || '1152x640'
}

const resolutionDirty = computed(() => outputResolution.value !== projectResolution())

function projectSteps() {
  const meta = (props.project.story as any)?.meta || {}
  const configured = (props.project.config as any)?.creative?.default_steps
  return Number(meta.steps ?? configured ?? 12)
}

const stepsDirty = computed(() => Number(outputSteps.value) !== projectSteps())
const renderSettingsDirty = computed(() => resolutionDirty.value || stepsDirty.value)

// Pagination for world stage
const charPage = ref(0)
const locPage = ref(0)
const propPage = ref(0)
const PAGE_SIZE = 6

// Expanded prompt cards in world stage
const expandedCards = ref<Set<string>>(new Set())

const structuredFields = ['action','camera','duration','story_en','visual_en','psychology_en','dialogue_direction_en','director_notes','eyelines'] as const
const fieldLabels: Record<string, string> = {
  action: '动作 / Action', camera: '机位与运镜 / Camera', duration: '时长（秒）/ Duration',
  story_en: '剧情梗概（英）/ Story EN', visual_en: '画面描述（英）/ Visual EN',
  psychology_en: '心理活动（英）/ Psychology EN',
  dialogue_direction_en: '对白指导（英）/ Dialogue EN',
  director_notes: '导演备注 / Director Notes', eyelines: '视线关系 / Eyelines',
}
const structuredDirty = computed(() => JSON.stringify(structuredForm.value) !== JSON.stringify(structuredOriginal.value))

// Asset generation updates the legacy story Bible on disk.  Prefer the
// server's freshly loaded story snapshot over the project document, which is
// only the Bible captured when story analysis finished.
const bible = computed(() => (props.project.story as any)?.bible || (props.project.document as any)?.bible || {})
const script = computed(() => (props.project.story as any)?.script || (props.project.document as any)?.script || {})
const shots = computed(() => (props.project.story as any)?.shots || (props.project.document as any)?.shots || [])
const anchorStats = computed(() => {
  const ready = shots.value.filter((shot: any) =>
    shot.anchor_keyframe?.local && (shot.anchor_keyframe?.status || 'ready') === 'ready' &&
    (shot.anchor_keyframe?.qa?.status || '') === 'passed').length
  return { ready, total: shots.value.length, missing: Math.max(0, shots.value.length - ready) }
})
// Shot planning is the one story step whose wait is dominated by a single AI
// call, so the task row now carries per-chunk counts. Surface them here instead
// of leaving the user staring at a spinner with no idea whether anything is
// moving. Indeterminate phases (no counts) still show the message, just no bar.
const planTask = computed(() => {
  const task = props.activeTask as StudioTask | null | undefined
  return task && task.operation === 'shots.plan' &&
    !['succeeded', 'failed', 'cancelled'].includes(task.status) ? task : null
})
const planProgress = computed(() => {
  const task = planTask.value
  const current = task?.progress?.current
  const total = task?.progress?.total
  if (!task || typeof current !== 'number' || typeof total !== 'number' || total <= 0) {
    return null
  }
  return Math.max(0, Math.min(100, Math.round(current / total * 100)))
})
// V3 stores generated shot clips as `generated_video`; older UI code looked
// for `shot_video`, and the shot ID is persisted in provenance rather than
// metadata.  Accept both shapes so already-generated clips remain playable.
const shotVideos = computed(() => {
  const statusByShot = new Map(shots.value.map((shot: any) => [shot.id, shot.status]))
  return (props.project.assets || []).filter((a: any) => {
    if (!['shot_video', 'generated_video'].includes(a.kind)) return false
    const shotId = a.provenance?.legacy_shot_id || a.metadata?.shot_id
    // Do not surface an old file while its shot is stale/pending after an
    // upstream continuity frame changed.
    return !!shotId && statusByShot.get(shotId) === 'done'
  })
})
// `videoFor()` used to scan the whole asset list 2-3 times per shot card, which
// is O(shots x videos) on every re-render of a 12-shot page.
const videoByShot = computed(() => {
  const map = new Map<string, any>()
  for (const video of shotVideos.value) {
    const shotId = video.provenance?.legacy_shot_id || video.metadata?.shot_id
    if (shotId && !map.has(shotId)) map.set(shotId, video)
  }
  return map
})
const finalShotVideos = computed(() => shotVideos.value.filter((asset: any) => {
  const provenanceStage = asset.provenance?.quality_stage
  const metadataStage = asset.metadata?.quality_stage
  return provenanceStage !== 'draft' && metadataStage !== 'draft'
}))
// `tasks` arrives newest-first. A proxy preview must not be mistaken for the
// finished film: it used to hide the 「合成成片」 button permanently.
const renderTasks = computed(() => (props.project.tasks || [])
  .filter((t: any) => t.operation === 'timeline.render' && t.status === 'succeeded'))
const finalTask = computed(() => renderTasks.value.find((t: any) => !t.result?.preview) || null)
const previewTask = computed(() => renderTasks.value.find((t: any) => t.result?.preview) || null)
const videoSettings = computed(() => {
  const meta = (props.project.story as any)?.meta || {}
  const resolution = Array.isArray(meta.resolution) ? meta.resolution.join('×') : '1152×640'
  return `${resolution} / ${meta.steps || 12} 步`
})

const stages = computed(() => ({
  story: { ready: !!bible.value?.characters?.length },
  world: { ready: !!(bible.value?.characters?.length || bible.value?.locations?.length || bible.value?.props?.length) },
  shots: { ready: !!shots.value.length },
  film: { ready: !!finalTask.value },
}))

// The backend reports an unreadable Bible via ``story_error`` and simply omits
// ``story``. Without this the workspace rendered confident "nothing yet" empty
// states and invited the user to re-analyse and overwrite real work.
const storyUnavailable = computed(() => Boolean(props.project.story_error))

const reviews = ref<Record<string, { confirmed: boolean }>>({})

function isVisualCharacter(character: any) {
  if (character?.visual_required === false || character?.voice_only === true) return false
  const marker = [
    character?.appearance, character?.visual_role, character?.role,
    character?.notes, ...(character?.aliases || []),
  ].filter(Boolean).join(' ').toLowerCase()
  return !/(voice\s*[-_]?(only|over)|no\s+visual|audio\s*[-_]?only|仅声音|只有声音|无视觉|画外音|旁白|对讲机声音|不出镜)/i.test(marker)
}

const visualCharacters = computed(() => (bible.value?.characters || []).filter(isVisualCharacter))
const voiceCharacters = computed(() => (bible.value?.characters || []).filter((item: any) => !isVisualCharacter(item)))
const assetStats = computed(() => {
  const entries = [
    ...visualCharacters.value,
    ...(bible.value?.locations || []),
    ...(bible.value?.props || []),
  ]
  const ready = entries.filter((item: any) => item.asset?.file || item.asset?.local).length
  return { ready, total: entries.length, missing: Math.max(0, entries.length - ready) }
})

// 状态徽标以前每张卡片调用 assetStatus() 两次（class + label）；这里按 id 预算一次。
const assetStatusById = computed(() => {
  const map = new Map<string, { label: string; className: string }>()
  const entries = [
    ...visualCharacters.value,
    ...(bible.value?.locations || []),
    ...(bible.value?.props || []),
  ]
  for (const item of entries) {
    if (item?.id) map.set(item.id, assetStatus(item))
  }
  return map
})
function statusOf(item: any) {
  return assetStatusById.value.get(item?.id) || { label: '待生成', className: 'pending' }
}

// Paginated lists
const pagedCharacters = computed(() => {
  const chars = visualCharacters.value
  return chars.slice(charPage.value * PAGE_SIZE, (charPage.value + 1) * PAGE_SIZE)
})
const pagedLocations = computed(() => {
  const locs = bible.value?.locations || []
  return locs.slice(locPage.value * PAGE_SIZE, (locPage.value + 1) * PAGE_SIZE)
})
const pagedProps = computed(() => {
  const p = bible.value?.props || []
  return p.slice(propPage.value * PAGE_SIZE, (propPage.value + 1) * PAGE_SIZE)
})
function clampPage(page: { value: number }, totalPages: { value: number }) {
  if (page.value > 0 && (totalPages.value || 1) <= page.value) page.value = Math.max(0, totalPages.value - 1)
}
const charTotalPages = computed(() => Math.ceil(visualCharacters.value.length / PAGE_SIZE))
const locTotalPages = computed(() => Math.ceil((bible.value?.locations?.length || 0) / PAGE_SIZE))
const propTotalPages = computed(() => Math.ceil((bible.value?.props?.length || 0) / PAGE_SIZE))

watch([charTotalPages, locTotalPages, propTotalPages], () => {
  clampPage(charPage, charTotalPages)
  clampPage(locPage, locTotalPages)
  clampPage(propPage, propTotalPages)
})

// Story stats
const storyStats = computed(() => {
  const b = bible.value
  return {
    characters: b?.characters?.length || 0,
    locations: b?.locations?.length || 0,
    props: b?.props?.length || 0,
    shots: shots.value.length,
  }
})
const extractionSummary = computed(() => {
  const b = bible.value as any
  const s = script.value as any
  return b?.summary || b?.synopsis || b?.overview || s?.summary || s?.synopsis || 'AI 已完成故事拆解，并提取角色、场景、道具与剧情节拍。'
})

function assetStatus(item: any) {
  const status = item.asset?.status || item.asset?.generation_status || item.status || ''
  const qa = item.asset?.qa?.status
  if (qa === 'failed' || qa === 'stale' || status === 'stale') return { label: '需自动修复', className: 'failed' }
  if (qa === 'unavailable') return { label: '等待视觉质检', className: 'pending' }
  if (['running', 'pending', 'queued', 'processing'].includes(status)) return { label: '生成中', className: 'running' }
  if (['failed', 'error'].includes(status)) return { label: '生成失败', className: 'failed' }
  if (item.asset?.file || item.asset?.local) return { label: '已生成', className: 'generated' }
  return { label: '待生成', className: 'pending' }
}

function beginNovelEdit() {
  novelDraft.value = (props.project.document as any)?.novel || ''
  editingNovel.value = true
}

async function saveNovel() {
  if (!novelDraft.value.trim() || submitting.value) return
  if (!window.confirm('保存会用新原文重新建立剧本与世界设定，现有分镜和资产引用可能失效。确定继续吗？')) return
  const config = props.project.config as any
  const creative = config?.creative || {}
  const storyMeta = (props.project.story as any)?.meta || {}
  const inputs: Record<string, any> = {
    novel: novelDraft.value,
    style_preset: creative.style_preset || config?.style_preset || storyMeta.style_preset || '2d_comic',
    content_mode: creative.content_mode || config?.content_mode || storyMeta.content_mode || 'normal',
    resolution: outputResolution.value.split('x').map(Number),
    steps: Number(outputSteps.value),
  }
  if (inputs.style_preset === 'custom' && (creative.style_string || config?.style_string || storyMeta.style_string)) {
    inputs.style_string = creative.style_string || config.style_string || storyMeta.style_string
  }
  // createTask() swallows failures and returns null; closing the editor on that
  // path destroyed the user's pasted novel with no message at all.
  const task = await createTask('story.analyze', inputs)
  if (task) editingNovel.value = false
}

async function saveOutputResolution() {
  if (!props.project.legacy_id || submitting.value || !renderSettingsDirty.value) return
  submitting.value = true
  errorMsg.value = ''
  try {
    const config = JSON.parse(JSON.stringify(props.project.config || {}))
    config.creative ||= {}
    config.creative.default_resolution = outputResolution.value
    config.creative.default_steps = Number(outputSteps.value)
    await patch(`/api/v2/projects/${props.project.id}`, { config })
    resolutionTouched.value = false
    stepsTouched.value = false
    emit('reload')
  } catch (e: any) {
    showError(errorMessage(e) || '保存分辨率失败，请重试')
  } finally {
    submitting.value = false
  }
}

// Style/mode labels
const styleLabel = computed(() => {
  const config = props.project.config as any
  const storyMeta = (props.project.story as any)?.meta || {}
  const preset = config?.creative?.style_preset || config?.style_preset || storyMeta.style_preset || ''
  const map: Record<string, string> = { '2d_comic': '🎨 2D 动漫', 'live_action': '🎬 真人实拍', 'custom': '✏️ 自定义风格' }
  return map[preset] || preset || '未选择'
})
const modeLabel = computed(() => {
  const config = props.project.config as any
  const storyMeta = (props.project.story as any)?.meta || {}
  const mode = config?.creative?.content_mode || config?.content_mode || storyMeta.content_mode || 'normal'
  return mode === 'adult' ? '🔞 成人模式' : '🌟 普通模式'
})

function confirmStage(s: string) {
  reviews.value[s] = { confirmed: !reviews.value[s]?.confirmed }
}

// ---------------------------------------------------------------------------
// Destructive-batch guards
//
// Every button below submits with force:true, which overwrites finished work
// (re-draws every bible image, resets every shot clip) and burns a lot of GPU
// / image quota. One accidental click must not start that; the one-click
// "生成剩余图片" (force:false) path stays unguarded on purpose.
// ---------------------------------------------------------------------------
function regenerateAllAssets() {
  if (!window.confirm('重新生成全部会覆盖所有角色 / 场景 / 道具的现有定妆图，并消耗大量出图额度。确定继续吗？')) return
  void createTask('asset.generate', { kind: 'all', force: true }, assetModelOverrides())
}
function planShotsFlow() {
  if (shots.value.length &&
      !window.confirm('重新规划分镜会丢弃当前全部分镜与逐镜提示词修改，AI 将基于最新剧本重建镜头表。确定继续吗？')) return
  void createTask('shots.plan', { shot_ids: [], force: false })
}
function batchGenerateFlow(quality: ShotQuality) {
  const finished = shots.value.filter((shot: any) => shot.status === 'done').length
  if (finished &&
      !window.confirm(`此按钮会重置全部 ${shots.value.length} 个镜头（含 ${finished} 个已完成）并重新生成，现有视频将被新结果覆盖。确定继续吗？`)) return
  void createTask('shots.generate', { shot_ids: [], force: true, quality })
}

function videoFor(shotId: string) {
  return videoByShot.value.get(shotId)
}

function worldImage(item: any, kind: string) {
  if (!item.asset?.file && !item.asset?.local) return ''
  const version = item.asset?.version != null ? `?v=${encodeURIComponent(item.asset.version)}` : ''
  return `/api/v2/projects/${props.project.id}/story-assets/${kind}/${item.id}/file${version}`
}

function toggleCardExpand(id: string) {
  if (expandedCards.value.has(id)) expandedCards.value.delete(id)
  else expandedCards.value.add(id)
}

function shotStatusClass(status: string) {
  if (status === 'succeeded' || status === 'done') return 'status-ok'
  if (status === 'running' || status === 'pending' || status === 'queued' || status === 'qa_retry') return 'status-running'
  if (status === 'failed' || status === 'error' || status === 'stale' || status === 'blocked') return 'status-fail'
  return ''
}

async function analyze() {
  if (!novel.value.trim() || submitting.value) return
  if (!stylePreset.value) { showError('请先选择视觉风格'); return }
  if (stylePreset.value === 'custom' && !styleString.value.trim()) { showError('自定义风格需要填写风格描述'); return }
  // createTask() owns submitting / error reporting / store.merge, so this path
  // now behaves like every other action (the task shows up immediately instead
  // of only after the next 8s poll).
  const inputs: Record<string, any> = {
    novel: novel.value,
    style_preset: stylePreset.value,
    content_mode: contentMode.value,
    resolution: outputResolution.value.split('x').map(Number),
    steps: Number(outputSteps.value),
  }
  if (stylePreset.value === 'custom' && styleString.value.trim()) {
    inputs.style_string = styleString.value.trim()
  }
  await createTask('story.analyze', inputs)
}

async function createTask(operation: string, inputs: Record<string, any>,
                          configOverrides: Record<string, any> = {}): Promise<StudioTask | null> {
  if (submitting.value) return null
  submitting.value = true
  errorMsg.value = ''
  try {
    const task = await post<StudioTask>(`/api/v2/projects/${props.project.id}/tasks`,
      { operation, inputs, config_overrides: configOverrides })
    // Do not wait for the next global poll before showing the task.  This is
    // especially important for one-asset regeneration, whose modal closes
    // immediately after submission.
    taskStore.merge(task)
    taskStore.drawerOpen = true
    emit('reload')
    return task
  } catch (e: any) { showError(errorMessage(e) || `操作 ${operation} 失败，请重试`) }
  finally { submitting.value = false }
  return null
}

// ---------------------------------------------------------------------------
// 可选生图模型：Provider × 模型下拉、任务级 config_overrides 构造
// ---------------------------------------------------------------------------

interface ImageModelOption { value: string; label: string }
interface ImageModelGroup { id: number; name: string; active: boolean; options: ImageModelOption[] }

function providerModelIds(provider: any): string[] {
  const discovered = provider?.extra?.discovered_models
  if (!Array.isArray(discovered)) return []
  const out: string[] = []
  for (const item of discovered) {
    const id = typeof item === 'string' ? item : item?.id
    if (id && !out.includes(id)) out.push(String(id))
  }
  return out
}

const imageModelGroups = computed<ImageModelGroup[]>(() => imageProviders.value.map((provider: any) => {
  const options: ImageModelOption[] = [{
    value: `${provider.id}::`,
    label: provider.model ? `默认模型 · ${provider.model}` : '默认模型（Provider 设置值）',
  }]
  for (const model of providerModelIds(provider)) options.push({ value: `${provider.id}::${model}`, label: model })
  return {
    id: Number(provider.id),
    name: provider.name || `Provider #${provider.id}`,
    active: !!provider.is_active,
    options,
  }
}))

/** '' → 跟随默认；否则 `<providerId>::<model>`（model 可为空串 = Provider 默认）。 */
const assetModelSelection = computed(() => {
  const choice = assetModelChoice.value
  const sep = choice.indexOf('::')
  if (!choice || sep <= 0) return null
  const group = imageModelGroups.value.find(item => String(item.id) === choice.slice(0, sep))
  if (!group) return null
  const model = choice.slice(sep + 2)
  return { providerId: group.id, model, label: `${group.name} · ${model || '默认模型'}` }
})

function assetModelOverrides(): Record<string, any> {
  const selection = assetModelSelection.value
  if (!selection) return {}
  // 显式选择同时钉住普通/成人路由：勾选「这次用这个模型」就必须按所选执行；
  // model 留空表示使用该 Provider 自己的默认模型，避免把系统路由里配置的
  // 每步模型 ID 泄漏到其他 Provider 上。
  return {
    operations: {
      image_client: {
        provider_id: selection.providerId, model: selection.model,
        adult_provider_id: selection.providerId, adult_model: selection.model,
      },
    },
  }
}

// 参考图上限跟着所选 Provider 走，与后端 _resolve_asset_references 的校验一致。
const assetRefLimit = computed(() => {
  const selection = assetModelSelection.value
  const providerExtra = selection
    ? imageProviders.value.find((item: any) => Number(item.id) === selection.providerId)?.extra || null
    : null
  const raw = providerExtra?.max_reference_images ?? assetRequestData.value?.max_reference_images ?? 8
  const limit = Math.trunc(Number(raw))
  return Number.isFinite(limit) && limit > 0 ? Math.min(16, limit) : 8
})

watch(assetRefLimit, (limit) => {
  if (assetReferenceIds.value.length > limit) assetReferenceIds.value = assetReferenceIds.value.slice(0, limit)
})

async function loadImageProviders() {
  try {
    const data = await api<any>('/api/v2/providers')
    // 没有 Base URL / Key 的 Provider 出不了图，列出来只会制造失败。
    imageProviders.value = (data?.providers || []).filter((item: any) =>
      item.kind === 'image' && item.base_url && (item.api_key || item.has_api_key))
  } catch { imageProviders.value = [] }
}

/** Bumped when the shot modal closes so an in-flight wait stops polling. */
let waitEpoch = 0
const TERMINAL_STATUSES = new Set(['succeeded', 'failed', 'cancelled'])

async function sleep(ms: number) { await new Promise(resolve => window.setTimeout(resolve, ms)) }

async function waitForTask(taskId: string): Promise<StudioTask | null> {
  const epoch = waitEpoch
  const deadline = Date.now() + 10 * 60 * 1000
  while (Date.now() < deadline && epoch === waitEpoch) {
    // Poll just this task instead of re-fetching the full 500-row list every
    // 600ms for up to ten minutes.
    const current = await taskStore.poll(taskId)
    if (epoch !== waitEpoch) break
    if (current && TERMINAL_STATUSES.has(current.status)) return current
    await sleep(2500)
  }
  return taskStore.tasks.get(taskId) || null
}

function openPrompt(shot: any) {
  selectedShot.value = shot
  // The watcher that re-points the dialog at the reloaded shot keys off this
  // id; without it the editor kept showing a keyframe that had been deleted.
  selectedShotId.value = shot.id
  const latestAssistant = [...(shot.prompt_conversation || [])]
    .reverse().find((message: any) => message.role === 'assistant')?.content
  // confirmed_prompt_zh is the exact text submitted by the user. For projects
  // generated before that field existed, recover the latest AI revision rather
  // than displaying a deterministic prompt that an old runner wrote over it.
  promptDraft.value = shot.confirmed_prompt_zh || latestAssistant || shot.prompt_zh || shot.prompt || ''
  regenerateQuality.value = 'draft'
  instruction.value = ''
  submittedMessage.value = ''
  editorTab.value = 'conversation'
  structuredForm.value = {}
  structuredOriginal.value = {}
  for (const f of structuredFields) {
    structuredForm.value[f] = shot[f] ?? ''
    structuredOriginal.value[f] = shot[f] ?? ''
  }
  promptOpen.value = true
}

/**
 * The structured tab carries an explicit 「未保存」 badge, so closing must not
 * silently destroy that work. Every close path (×, scrim, Esc) funnels here.
 */
function requestClosePrompt() {
  if (structuredDirty.value &&
      !window.confirm('结构化修改尚未保存，关闭会丢弃这些修改。确定关闭吗？')) return
  promptOpen.value = false
}

function openShotQuality(shot: any) {
  // Same dialog, straight onto the QA timeline — the bug-hunting shortcut.
  openPrompt(shot)
  editorTab.value = 'quality'
}

function focusStructured(field: string) {
  structuredFocused.value = field
}

async function askAi() {
  if (!instruction.value.trim() || submitting.value || !selectedShot.value) return
  const requestedInstruction = instruction.value.trim()
  submittedMessage.value = requestedInstruction
  instruction.value = ''
  const task = await createTask('shot.prompt.adjust', {
      shot_id: selectedShot.value.id,
      instruction: requestedInstruction,
  })
  if (!task) return
  const completed = await waitForTask(task.id)
  if (!completed) {
    showError('AI 导演处理超时，请在任务中心查看状态')
    return
  }
  if (completed.status !== 'succeeded') {
    showError(completed.error?.summary || completed.message || 'AI 改稿失败，请在任务中心查看详情')
    return
  }
  const revised = completed.result?.prompt_zh
  if (revised) {
    promptDraft.value = revised
    selectedShot.value = { ...selectedShot.value, prompt_zh: revised, prompt: revised }
  }
  emit('reload')
}

async function regenerate() {
  if (!promptDraft.value.trim() || submitting.value || !selectedShot.value) return
  const task = await createTask('shot.regenerate', {
      shot_id: selectedShot.value.id,
      prompt_zh: promptDraft.value,
      quality: regenerateQuality.value,
  })
  if (task) {
    promptOpen.value = false
    emit('reload')
  }
}

async function saveStructuredShot() {
  if (!selectedShot.value || !structuredDirty.value) return
  submitting.value = true
  errorMsg.value = ''
  try {
    const patch: Record<string, any> = {}
    for (const f of structuredFields) {
      if (structuredForm.value[f] !== structuredOriginal.value[f]) {
        patch[f] = structuredForm.value[f]
      }
    }
    await post(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/edit`, patch)
    structuredOriginal.value = { ...structuredForm.value }
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '保存结构化修改失败') }
  finally { submitting.value = false }
}

async function uploadShotKeyframe(file: File) {
  if (!selectedShot.value) return
  submitting.value = true
  errorMsg.value = ''
  try {
    const fd = new FormData()
    fd.append('file', file)
    await upload(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/keyframes`, fd)
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '关键帧上传失败') }
  finally { submitting.value = false }
}

async function removeShotKeyframe(index: number) {
  if (!selectedShot.value) return
  const kfs = [...(selectedShot.value.keyframes || [])]
  kfs.splice(index, 1)
  submitting.value = true
  errorMsg.value = ''
  try {
    await post(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/edit`, {
      keyframes: kfs,
    })
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '移除关键帧失败') }
  finally { submitting.value = false }
}

function keyframeSrc(shot: any, entry: any, index: number): string {
  // The legacy runner stores keyframes as project-relative strings; only the V3
  // route below can turn one into something the browser can actually load.
  const relative = typeof entry === 'string' ? entry
    : (entry && (entry.local || entry.file)) || ''
  if (relative) {
    return `/api/v2/projects/${props.project.id}/shots/${shot.id}/keyframes/${index}/file`
      + `?v=${encodeURIComponent(String(relative))}`
  }
  if (entry && entry.url) return String(entry.url)
  return ''
}

function anchorKeyframeUrl(shot: any) {
  const version = shot?.anchor_keyframe?.version || shot?.anchor_keyframe?.cache_key || ''
  return `/api/v2/projects/${props.project.id}/shots/${shot.id}/anchor-keyframe?v=${encodeURIComponent(version)}`
}

function anchorCandidateUrl(shot: any, candidate: any) {
  if (!shot?.id || !candidate?.cache_key) return ''
  const version = encodeURIComponent(String(candidate.version ?? ''))
  return `/api/v2/projects/${props.project.id}/shots/${shot.id}/anchor-keyframe?version=${encodeURIComponent(String(candidate.cache_key))}&v=${version}`
}

async function generateAnchorKeyframe() {
  if (!selectedShot.value || submitting.value) return
  const task = await createTask('shot.keyframe.generate', {
    shot_id: selectedShot.value.id,
    force: true,
  })
  if (!task) return
  const completed = await waitForTask(task.id)
  if (!completed || completed.status !== 'succeeded') {
    showError(completed?.error?.summary || completed?.message || '高清锚点生成失败')
    return
  }
  if (completed.result?.anchor_keyframe) {
    selectedShot.value = {
      ...selectedShot.value,
      anchor_keyframe: completed.result.anchor_keyframe,
      anchor_keyframe_versions: completed.result.anchor_keyframe_versions || [],
    }
  }
  emit('reload')
}

async function selectAnchorCandidate(candidate: any) {
  if (!selectedShot.value || submitting.value) return
  submitting.value = true
  try {
    const result = await post<any>(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/anchor-keyframe/select`, {
      cache_key: candidate.cache_key,
    })
    selectedShot.value = {
      ...selectedShot.value,
      anchor_keyframe: result.anchor_keyframe,
      anchor_keyframe_versions: result.anchor_keyframe_versions || [],
    }
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '切换锚点候选失败') }
  finally { submitting.value = false }
}

async function openRequest(shot: any) {
  selectedShotId.value = shot.id
  requestOpen.value = true
  requestLoading.value = true
  requestData.value = null
  errorMsg.value = ''
  try {
    requestData.value = await api(`/api/v2/projects/${props.project.id}/shots/${shot.id}/request`)
  } catch (e: any) { showError(errorMessage(e) || '无法加载生成请求快照') }
  finally { requestLoading.value = false }
}

function openAssetPrompt(kind: string, item: any) {
  selectedAsset.value = { ...item, _kind: kind }
  assetPromptOpen.value = true
  assetRequestLoading.value = true
  assetRequestData.value = null
  assetPromptDraft.value = ''
  assetReferenceIds.value = []
  errorMsg.value = ''
  api(`/api/v2/projects/${props.project.id}/story-assets/${kind}/${item.id}/request`)
    .then((data: any) => {
      assetRequestData.value = data
      assetPromptDraft.value = data?.prompt || ''
      assetReferenceIds.value = (data?.selected_reference_ids || []).slice(0, assetRefLimit.value)
    })
    .catch((e: any) => { showError(errorMessage(e) || '无法加载资产生成请求') })
    .finally(() => { assetRequestLoading.value = false })
}

function isCurrentAssetVersion(v: any) {
  return v.version === assetRequestData.value?.current_version
}

async function selectAssetVersion(v: any) {
  if (!selectedAsset.value) return
  submitting.value = true
  errorMsg.value = ''
  try {
    await post(`/api/v2/projects/${props.project.id}/story-assets/${selectedAsset.value._kind}/${selectedAsset.value.id}/versions/${encodeURIComponent(v.version)}/select`, {})
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '切换版本失败') }
  finally { submitting.value = false }
}

async function deleteAssetVersion(v: any) {
  if (!selectedAsset.value) return
  if (!confirm('确定删除此版本？此操作不可撤销。')) return
  submitting.value = true
  errorMsg.value = ''
  try {
    await api(`/api/v2/projects/${props.project.id}/story-assets/${selectedAsset.value._kind}/${selectedAsset.value.id}/versions/${encodeURIComponent(v.version)}`, { method: 'DELETE' })
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '删除版本失败') }
  finally { submitting.value = false }
}

async function regenerateAsset() {
  if (submitting.value || !selectedAsset.value) return
  if (!assetPromptDraft.value.trim()) {
    showError('图片生成提示词为空，请先补全提示词')
    return
  }
  submitting.value = true
  errorMsg.value = ''
  try {
    const task = await post<StudioTask>(`/api/v2/projects/${props.project.id}/tasks`, {
      operation: 'asset.generate',
      inputs: {
        kind: selectedAsset.value._kind,
        target_id: selectedAsset.value.id,
        prompt_override: assetPromptDraft.value,
        reference_ids: [...assetReferenceIds.value],
        force: true,
      },
      config_overrides: assetModelOverrides(),
    })
    taskStore.merge(task)
    taskStore.drawerOpen = true
    assetPromptOpen.value = false
    emit('reload')
  } catch (e: any) { showError(errorMessage(e) || '重新生成资产失败') }
  finally { submitting.value = false }
}

function dateLabel(ts: number | string) {
  const timestamp = Number(ts)
  if (!timestamp) return ''
  return new Date(timestamp * 1000).toLocaleString('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

// ---------------------------------------------------------------------------
// 质检档案（drama_visual_qa 多模态判定全程留痕，逐条可查）
// ---------------------------------------------------------------------------
const qaOpen = ref(false)
const qaLoading = ref(false)
const qaLog = ref<any>(null)
const qaScope = ref('')
const qaStatus = ref('')
const qaRun = ref('')
const qaExpanded = ref<Set<number>>(new Set())
let qaTimer: number | null = null

function storyFileUrl(path: string) {
  return `/api/v2/projects/${props.project.id}/story-file?path=${encodeURIComponent(path)}`
}

async function loadQaLog() {
  qaLoading.value = true
  try {
    const params = new URLSearchParams({ limit: '400' })
    if (qaScope.value) params.set('scope', qaScope.value)
    if (qaStatus.value) params.set('status', qaStatus.value)
    if (qaRun.value) params.set('run_id', qaRun.value)
    qaLog.value = await api<any>(`/api/v2/projects/${props.project.id}/qa-log?${params}`)
  } catch (e: any) { showError(errorMessage(e) || '无法读取质检档案') }
  finally { qaLoading.value = false }
}

function qaScopeLabel(scope: string) {  return ({
    character: '角色资产', location: '场景资产', prop: '道具资产',
    anchor: '首帧锚点', anchor_repair: '锚点尾帧修复', video: '镜头成片',
    rescan: '重新质检',
  } as Record<string, string>)[scope] || scope || '—'
}
const qaRunIds = computed<string[]>(() => {
  const seen = new Set<string>()
  for (const entry of ((qaLog.value?.entries || []) as any[])) {
    if (entry?.run_id) seen.add(String(entry.run_id))
  }
  return [...seen]
})
function qaStatusLabel(status: string) {
  return ({
    passed: '通过', failed: '未通过', unavailable: '模型不可用',
    budget_exhausted: '预算耗尽', stale: '已过期', skipped: '已跳过',
  } as Record<string, string>)[status] || status || '—'
}
function qaActionLabel(action: string) {
  return ({
    judge: '多模态判定', prompt_patch: '提示词校正', prompt_patch_skipped: '跳过校正（锁稿）',
    budget_exhausted: '预算阻断', unavailable: '模型缺失', extract_error: '抽帧失败',
    rescan: '只读复检',
  } as Record<string, string>)[action] || action || '—'
}
function toggleQaRow(index: number) {
  const next = new Set(qaExpanded.value)
  if (next.has(index)) next.delete(index)
  else next.add(index)
  qaExpanded.value = next
}
function openQaArchive() {
  qaOpen.value = true
  void loadQaLog()
  // 生成进行中打开档案时自动刷新，结束后停止，避免无意义的轮询。
  if (qaTimer === null) {
    qaTimer = window.setInterval(() => {
      if (!qaOpen.value) return
      if (props.activeTask) void loadQaLog()
    }, 6000)
  }
}
onBeforeUnmount(() => {
  if (qaTimer !== null) { window.clearInterval(qaTimer); qaTimer = null }
})

function qaMetrics(qa: any) {
  const metrics = qa?.metrics || {}
  return ['identity', 'wardrobe', 'scene', 'continuity']
    .filter(key => metrics[key] !== undefined && metrics[key] !== null)
    .map(key => ({
      key,
      label: ({ identity: '身份', wardrobe: '服装', scene: '场景', continuity: '连续性' } as Record<string, string>)[key],
      value: Number(metrics[key]),
    }))
}
function videoAttemptTimeline(shot: any) {
  return [...(shot?.video_candidates || [])].sort((a: any, b: any) => (a.attempt || 0) - (b.attempt || 0))
}
const shotQaSummary = computed(() => {
  const list: any[] = shots.value || []
  const judged = list.filter((shot: any) => shot.video_qa?.status)
  return {
    total: list.length,
    judged: judged.length,
    failed: judged.filter((shot: any) => shot.video_qa.status !== 'passed').length,
    retried: list.filter((shot: any) => (shot.video_candidates || []).length > 1).length,
  }
})

// The shot/asset objects held by the modals are snapshots taken when the modal
// opened. After a reload they must be re-pointed at the fresh data, otherwise
// the editor keeps showing a deleted keyframe or a superseded anchor image.
watch(shots, (list) => {
  if (!selectedShot.value || !selectedShotId.value) return
  const fresh = list.find((item: any) => item.id === selectedShotId.value)
  if (fresh) selectedShot.value = fresh
}, { flush: 'post' })

const bibleBucket: Record<string, string> = { character: 'characters', location: 'locations', prop: 'props' }
watch(bible, (source: any) => {
  const asset = selectedAsset.value
  if (!asset) return
  const bucket: any[] = source?.[bibleBucket[String(asset._kind)]] || []
  const fresh = bucket.find((item: any) => item.id === asset.id)
  if (fresh) selectedAsset.value = { ...fresh, _kind: asset._kind }
}, { flush: 'post' })

watch(promptOpen, (open) => { if (!open) waitEpoch += 1 })

// @keydown.esc on a plain <div> only fires while focus is inside it, so pressing
// Esc after clicking the scrim or a button did nothing. Handle it at the
// document level and close the top-most open dialog.
function onGlobalKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  if (qaOpen.value) qaOpen.value = false
  else if (assetPromptOpen.value) assetPromptOpen.value = false
  else if (requestOpen.value) requestOpen.value = false
  else if (promptOpen.value) requestClosePrompt()
}
const shotEditorEl = ref<HTMLElement | null>(null)
const requestViewerEl = ref<HTMLElement | null>(null)
const assetEditorEl = ref<HTMLElement | null>(null)
const qaArchiveEl = ref<HTMLElement | null>(null)

// role="dialog" on its own still lets Tab walk into the page behind the scrim,
// and closing left focus on whatever the last click had been.
watch([promptOpen, requestOpen, assetPromptOpen, qaOpen], () => {
  const open = qaOpen.value ? qaArchiveEl.value
    : assetPromptOpen.value ? assetEditorEl.value
    : requestOpen.value ? requestViewerEl.value
    : promptOpen.value ? shotEditorEl.value : null
  if (open) void nextTick(() => trapFocus(open))
  else releaseFocusTrap()
})

onMounted(() => document.addEventListener('keydown', onGlobalKeydown))
onMounted(loadImageProviders)
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onGlobalKeydown)
  releaseFocusTrap()
})

watch(() => props.project.story_error, (message) => {
  if (message) showError(`故事数据读取失败：${message}`)
})

watch(() => props.project, () => {
  if (!resolutionTouched.value) outputResolution.value = projectResolution()
  if (!stepsTouched.value) outputSteps.value = projectSteps()
  const hasBible = Boolean(bible.value?.characters?.length)
  const hasShots = shots.value.length > 0
  // Advance only when a stage becomes ready for the first time. A normal
  // project refresh must never override a page the user deliberately chose.
  if (!previousReadiness.value.bible && hasBible && stage.value === 'story') {
    stage.value = 'world'
  }
  if (!previousReadiness.value.shots && hasShots && stage.value === 'world') {
    stage.value = 'shots'
  }
  previousReadiness.value = { bible: hasBible, shots: hasShots }
  // Not `deep`: the parent hands over a brand-new object on every reload, so an
  // identity watch already covers every real change. Deep-walking a ~1MB
  // project document every 6s was pure waste.
}, { immediate: true })
</script>

<template>
  <div class="story-workspace">
    <!-- Error Toast -->
    <Transition name="toast">
      <div v-if="errorMsg" class="error-toast" role="status" aria-live="polite" @click="errorMsg = ''">
        <span class="error-icon">⚠</span>
        <span>{{ errorMsg }}</span>
        <button class="toast-close" @click.stop="errorMsg = ''">×</button>
      </div>
    </Transition>

    <!-- Stage Navigation -->
    <nav class="stage-nav">
      <button v-for="(info, key) in stages" :key="key"
        :class="{ active: stage === key, ready: info.ready }"
        @click="stage = key as any">
        <span class="nav-icon">{{ { story: '📖', world: '🌍', shots: '🎬', film: '🎞️' }[key as string] }}</span>
        <span class="nav-label">{{ { story: '故事', world: '世界', shots: '分镜', film: '成片' }[key as string] }}</span>
        <span v-if="info.ready" class="nav-check">✓</span>
      </button>
    </nav>

    <!-- ==================== STORY STAGE ==================== -->
    <section v-if="stage==='story'" class="review-stage">
      <div class="section-head">
        <div>
          <span class="eyebrow">ORIGINAL STORY</span>
          <h2>原始故事</h2>
          <p>粘贴小说或故事大纲，AI 将识别角色、场景、道具和对白。</p>
        </div>
      </div>

      <!-- Pre-analysis: Input Form -->
      <div v-if="!project.legacy_id" class="story-setup">
        <div class="setup-row">
          <div class="style-selector">
            <label class="eyebrow">VISUAL STYLE 视觉风格</label>
            <div class="style-options">
              <button type="button" class="style-option" :class="{ active: stylePreset === '2d_comic' }" @click="stylePreset = '2d_comic'">
                <span class="style-icon">🎨</span><strong>2D 动漫</strong><small>赛璐珞上色、墨线、漫画感</small>
              </button>
              <button type="button" class="style-option" :class="{ active: stylePreset === 'live_action' }" @click="stylePreset = 'live_action'">
                <span class="style-icon">🎬</span><strong>真人实拍</strong><small>电影质感、自然光影、浅景深</small>
              </button>
              <button type="button" class="style-option" :class="{ active: stylePreset === 'custom' }" @click="stylePreset = 'custom'">
                <span class="style-icon">✏️</span><strong>自定义风格</strong><small>用文字描述你想要的视觉风格</small>
              </button>
            </div>
            <textarea v-if="stylePreset === 'custom'" v-model="styleString" rows="2" placeholder="例如：90年代港片色调、王家卫风格、赛博朋克霓虹……" class="style-custom-input"/>
          </div>
          <div class="content-mode-selector">
            <label class="eyebrow">CONTENT MODE 内容模式</label>
            <div class="mode-options">
              <button type="button" class="mode-option" :class="{ active: contentMode === 'normal', 'mode-normal': contentMode === 'normal' }" @click="contentMode = 'normal'">
                <span class="mode-icon">🌟</span><strong>普通模式</strong><small>适合全年龄段观看</small>
              </button>
              <button type="button" class="mode-option" :class="{ active: contentMode === 'adult', 'mode-adult': contentMode === 'adult' }" @click="contentMode = 'adult'">
                <span class="mode-icon">🔞</span><strong>成人模式</strong><small>保留原作成熟内容</small>
              </button>
            </div>
          </div>
          <div class="resolution-selector">
            <label class="eyebrow">FINAL RESOLUTION 正式分辨率</label>
            <select v-model="outputResolution" @change="resolutionTouched = true">
              <option v-for="option in resolutionOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <label class="eyebrow story-steps-label">H3 STEPS 采样步数</label>
            <input v-model.number="outputSteps" type="number" min="1" max="100" step="1" @change="stepsTouched = true">
            <small>低清调试版会按此分辨率自动缩小；正式版使用这里的完整尺寸。</small>
          </div>
        </div>
        <div class="panel story-input">
          <h3>把原始故事交给 AI 制片团队</h3>
          <p>系统将识别人物、场景、道具、对白，并拆成视频能够承载的剧情节拍。</p>
          <textarea v-model="novel" rows="16" placeholder="粘贴小说、故事大纲或完整剧本……"/>
          <button class="primary" :disabled="submitting || !!activeTask || !novel.trim() || !stylePreset" @click="analyze">
            {{ submitting ? '正在提交…' : '分析故事并建立剧本' }}
          </button>
        </div>
      </div>

      <!-- Post-analysis: Show story content + metadata -->
      <div v-else class="story-analyzed">
        <div class="story-badges">
          <span class="badge badge-style">{{ styleLabel }}</span>
          <span class="badge badge-mode">{{ modeLabel }}</span>
        </div>

        <div class="panel output-settings">
          <div>
            <span class="eyebrow">FINAL VIDEO OUTPUT</span>
            <h3>正式成片分辨率</h3>
            <p>修改后会直接作用于后续正式高清分镜；已有视频不会自动重采样。</p>
          </div>
          <div class="output-settings-control">
            <select v-model="outputResolution" @change="resolutionTouched = true">
              <option v-for="option in resolutionOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
            </select>
            <input v-model.number="outputSteps" type="number" min="1" max="100" step="1" @change="stepsTouched = true">
            <button class="secondary" :disabled="submitting || !renderSettingsDirty" @click="saveOutputResolution">
              {{ submitting ? '保存中…' : renderSettingsDirty ? '应用成片参数' : '已应用' }}
            </button>
          </div>
        </div>

        <div class="story-stats-grid">
          <article class="stat-card">
            <small>角色 Characters</small>
            <b>{{ storyStats.characters }}</b>
          </article>
          <article class="stat-card">
            <small>场景 Locations</small>
            <b>{{ storyStats.locations }}</b>
          </article>
          <article class="stat-card">
            <small>道具 Props</small>
            <b>{{ storyStats.props }}</b>
          </article>
          <article class="stat-card">
            <small>分镜 Shots</small>
            <b>{{ storyStats.shots }}</b>
          </article>
        </div>

        <div class="panel story-content-panel">
          <div class="story-content-header">
            <div><h3>📖 原始故事内容</h3><span class="story-content-hint">分析后仍可校对原文；保存会重新建立剧本与世界设定</span></div>
            <button v-if="!editingNovel" class="secondary" @click="beginNovelEdit">✎ 编辑原文</button>
          </div>
          <textarea v-if="editingNovel" v-model="novelDraft" class="novel-text-editor" rows="14" />
          <pre v-else class="novel-text-full">{{ (project.document as any)?.novel || '（无原始故事文本）' }}</pre>
          <div v-if="editingNovel" class="novel-edit-actions">
            <button class="secondary" @click="editingNovel = false">取消</button>
            <button class="primary" :disabled="submitting || !novelDraft.trim()" @click="saveNovel">{{ submitting ? '正在保存…' : '保存并重新分析' }}</button>
          </div>
        </div>

        <div class="panel extraction-summary">
          <div><span class="eyebrow">EXTRACTION SUMMARY</span><h3>AI 提取摘要</h3></div>
          <p>{{ extractionSummary }}</p>
          <div class="summary-tags"><span>角色 {{ storyStats.characters }}</span><span>场景 {{ storyStats.locations }}</span><span>道具 {{ storyStats.props }}</span><span>剧情节拍 {{ (script as any)?.beats?.length || (script as any)?.scenes?.length || '—' }}</span></div>
        </div>

        <div class="story-next-hint panel">
          <span>✅ 剧本已建立</span>
          <p>切换到「世界」查看和编辑角色、场景、道具的视觉设定。</p>
          <button class="secondary" @click="stage = 'world'">前往世界设定 →</button>
        </div>
      </div>
    </section>

    <!-- ==================== WORLD STAGE ==================== -->
    <section v-if="stage==='world'" class="review-stage">
      <div class="section-head">
        <div>
          <span class="eyebrow">PRODUCTION BIBLE</span>
          <h2>角色 · 场景 · 道具</h2>
          <p>确认每个角色和场景的视觉设定。点击卡片可查看和修改生成提示词；「生图模型」可自选本次出图用的模型。</p>
        </div>
        <div class="section-actions">
          <span class="asset-progress">图片 {{ assetStats.ready }}/{{ assetStats.total }}</span>
          <label class="model-picker" title="为角色 · 场景 · 道具的定妆 / 定景图选择生图模型；未选择时沿用系统「人物 / 场景 / 道具出图」配置">
            <small>生图模型</small>
            <select v-model="assetModelChoice" aria-label="生图模型">
              <option value="">跟随系统配置</option>
              <optgroup v-for="group in imageModelGroups" :key="group.id" :label="group.name + (group.active ? '（当前启用）' : '')">
                <option v-for="option in group.options" :key="option.value" :value="option.value">{{ option.label }}</option>
              </optgroup>
            </select>
          </label>
          <button class="secondary" :disabled="submitting || !!activeTask || !assetStats.missing" @click="createTask('asset.generate',{kind:'all',force:false},assetModelOverrides())">
            {{ submitting ? '⏳ 正在提交…' : assetStats.missing ? `🖼 生成剩余图片（${assetStats.missing}）` : '✓ 图片已齐' }}
          </button>
          <button class="primary generate-all-btn" :disabled="submitting || !!activeTask" @click="regenerateAllAssets">
            {{ submitting ? '⏳ 正在提交…' : '⚡ 重新生成全部' }}
          </button>
          <button class="secondary" :disabled="submitting || !!activeTask" title="用多模态模型复检已挂载的角色 / 场景 / 道具图，只标记不删除"
                  @click="createTask('story.qa.rescan',{include_shots:false})">♻ 重新质检</button>
          <button class="secondary" title="逐条查看每次质检判定与提示词校正" @click="openQaArchive">📁 质检档案</button>
        </div>
      </div>

      <div class="world-sections">
        <!-- Characters -->
        <div v-if="visualCharacters.length" class="world-group">
          <div class="world-group-header">
            <h3 class="world-group-title"><span class="world-group-icon">👤</span>角色 Characters <span class="group-count">{{ visualCharacters.length }}</span></h3>
            <div v-if="charTotalPages > 1" class="pagination">
              <button :disabled="charPage === 0" @click="charPage--">‹</button>
              <span>{{ charPage + 1 }} / {{ charTotalPages }}</span>
              <button :disabled="charPage >= charTotalPages - 1" @click="charPage++">›</button>
            </div>
          </div>
          <div class="world-grid">
            <article v-for="item in pagedCharacters" :key="item.id" class="world-card panel" :class="{ 'has-image': item.asset?.file || item.asset?.local }">
              <div class="world-card-thumb">
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'character')" :alt="item.name" @error="($event.target as HTMLImageElement).style.display = 'none'">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="statusOf(item).className">{{ statusOf(item).label }}</span>
              </div>
              <div class="world-card-body">
                <span class="eyebrow">CHARACTER</span>
                <h3>{{ item.name }}</h3>
                <p class="world-card-desc">{{ item.appearance }}</p>
                <div class="world-card-meta">
                  <div class="meta-row"><span class="meta-label">服装</span><span class="meta-value">{{ item.outfit || '未定义' }}</span></div>
                  <div class="meta-row"><span class="meta-label">声音</span><span class="meta-value">{{ item.voice || '未定义' }}</span></div>
                  <div class="meta-row"><span class="meta-label">性格</span><span class="meta-value">{{ item.personality || '未定义' }}</span></div>
                </div>
                <div class="world-card-prompt" :class="{ expanded: expandedCards.has(item.id) }">
                  <div class="prompt-preview-text">{{ item.prompt || item.visual_prompt || '暂无提示词' }}</div>
                  <button class="expand-prompt-btn" @click="toggleCardExpand(item.id)">
                    {{ expandedCards.has(item.id) ? '收起提示词' : '展开提示词' }}
                  </button>
                </div>
                <button class="asset-prompt-btn primary-sm" @click="openAssetPrompt('character',item)">✎ 查看完整生成提示词</button>
              </div>
            </article>
          </div>
        </div>

        <div v-if="voiceCharacters.length" class="voice-character-note panel">
          <b>🎙️ 声音角色 {{ voiceCharacters.length }} 个</b>
          <span>{{ voiceCharacters.map((item:any) => item.name).join('、') }} 只通过对白、对讲机或画外音出场，不需要生成角色图片。</span>
        </div>

        <!-- Locations -->
        <div v-if="bible.locations?.length" class="world-group">
          <div class="world-group-header">
            <h3 class="world-group-title"><span class="world-group-icon">🏞</span>场景 Locations <span class="group-count">{{ bible.locations.length }}</span></h3>
            <div v-if="locTotalPages > 1" class="pagination">
              <button :disabled="locPage === 0" @click="locPage--">‹</button>
              <span>{{ locPage + 1 }} / {{ locTotalPages }}</span>
              <button :disabled="locPage >= locTotalPages - 1" @click="locPage++">›</button>
            </div>
          </div>
          <div class="world-grid">
            <article v-for="item in pagedLocations" :key="item.id" class="world-card panel" :class="{ 'has-image': item.asset?.file || item.asset?.local }">
              <div class="world-card-thumb">
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'location')" :alt="item.name" @error="($event.target as HTMLImageElement).style.display = 'none'">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="statusOf(item).className">{{ statusOf(item).label }}</span>
              </div>
              <div class="world-card-body">
                <span class="eyebrow">LOCATION</span>
                <h3>{{ item.name }}</h3>
                <p class="world-card-desc">{{ item.description }}</p>
                <div class="world-card-meta">
                  <div class="meta-row"><span class="meta-label">调色与镜头</span><span class="meta-value">{{ item.grade || '未定义' }}</span></div>
                  <div class="meta-row"><span class="meta-label">环境声音</span><span class="meta-value">{{ item.soundscape || '未定义' }}</span></div>
                </div>
                <div class="world-card-prompt" :class="{ expanded: expandedCards.has(item.id) }">
                  <div class="prompt-preview-text">{{ item.prompt || item.visual_prompt || '暂无提示词' }}</div>
                  <button class="expand-prompt-btn" @click="toggleCardExpand(item.id)">
                    {{ expandedCards.has(item.id) ? '收起提示词' : '展开提示词' }}
                  </button>
                </div>
                <button class="asset-prompt-btn primary-sm" @click="openAssetPrompt('location',item)">✎ 查看完整生成提示词</button>
              </div>
            </article>
          </div>
        </div>

        <!-- Props -->
        <div v-if="bible.props?.length" class="world-group">
          <div class="world-group-header">
            <h3 class="world-group-title"><span class="world-group-icon">🔧</span>道具 Props <span class="group-count">{{ bible.props.length }}</span></h3>
            <div v-if="propTotalPages > 1" class="pagination">
              <button :disabled="propPage === 0" @click="propPage--">‹</button>
              <span>{{ propPage + 1 }} / {{ propTotalPages }}</span>
              <button :disabled="propPage >= propTotalPages - 1" @click="propPage++">›</button>
            </div>
          </div>
          <div class="world-grid">
            <article v-for="item in pagedProps" :key="item.id" class="world-card panel" :class="{ 'has-image': item.asset?.file || item.asset?.local }">
              <div class="world-card-thumb">
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'prop')" :alt="item.name" @error="($event.target as HTMLImageElement).style.display = 'none'">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="statusOf(item).className">{{ statusOf(item).label }}</span>
              </div>
              <div class="world-card-body">
                <span class="eyebrow">PROP</span>
                <h3>{{ item.name }}</h3>
                <p class="world-card-desc">{{ item.description }}</p>
                <div v-if="item.sound" class="world-card-meta">
                  <div class="meta-row"><span class="meta-label">声音</span><span class="meta-value">{{ item.sound }}</span></div>
                </div>
                <div class="world-card-prompt" :class="{ expanded: expandedCards.has(item.id) }">
                  <div class="prompt-preview-text">{{ item.prompt || item.visual_prompt || '暂无提示词' }}</div>
                  <button class="expand-prompt-btn" @click="toggleCardExpand(item.id)">
                    {{ expandedCards.has(item.id) ? '收起提示词' : '展开提示词' }}
                  </button>
                </div>
                <button class="asset-prompt-btn primary-sm" @click="openAssetPrompt('prop',item)">✎ 查看完整生成提示词</button>
              </div>
            </article>
          </div>
        </div>

        <div v-if="storyUnavailable" class="empty" role="alert">
          <span>⚠</span><b>世界设定读取失败</b><small>{{ props.project.story_error }}</small>
        </div>
        <div v-else-if="!bible.characters?.length && !bible.locations?.length && !bible.props?.length" class="empty">
          <span>◇</span><b>还没有角色和场景</b><small>请先完成故事分析。</small>
        </div>
      </div>
    </section>

    <!-- ==================== SHOTS STAGE ==================== -->
    <section v-if="stage==='shots'" class="review-stage">
      <div class="section-head">
        <div>
          <span class="eyebrow">SHOTS & CLIPS</span>
          <h2>分镜与片段视频</h2>
          <p>每个镜头独立查看、编辑提示词、与 AI 对话改稿，并重新生成。</p>
        </div>
        <div class="section-actions">
          <button v-if="shots.length" class="review-confirm" :class="{confirmed:reviews.shots?.confirmed}" @click="confirmStage('shots')">
            {{ reviews.shots?.confirmed ? '✓ 分镜已确认' : '确认全部分镜' }}
          </button>
          <button class="secondary" :disabled="submitting || !!activeTask" @click="planShotsFlow">
            {{ shots.length ? '重新规划分镜' : '规划分镜' }}
          </button>
          <button v-if="shots.length" class="secondary" :disabled="submitting || !!activeTask" title="按 Bible/资产哈希审计失效依赖，不调用模型"
                  @click="createTask('story.consistency.audit',{shot_ids:[],force:false})">🩺 一致性检查</button>
          <button v-if="shots.length" class="secondary" :disabled="submitting || !!activeTask" title="自动重建失效资产并重置受影响的镜头（有重试上限）"
                  @click="createTask('story.consistency.repair',{shot_ids:[],force:false})">🔧 自动修复</button>
          <button v-if="shots.length" class="secondary" :disabled="submitting || !!activeTask" title="用多模态模型复检已挂载图片与已批准成片，只标记不删除"
                  @click="createTask('story.qa.rescan',{include_shots:true})">♻ 重新质检</button>
          <button v-if="shots.length" class="secondary" title="逐条查看每次质检判定、提示词校正与预算阻断" @click="openQaArchive">📁 质检档案</button>
        </div>
      </div>

      <!-- Live AI planning status: the wait is one long model call, so show the
           chunk counter and elapsed time rather than a bare spinner. -->
      <div v-if="planTask" class="plan-progress panel" role="status" aria-live="polite">
        <div class="plan-progress-head">
          <i class="spinner" />
          <b>{{ planTask.message || 'AI 正在规划分镜' }}</b>
        </div>
        <div v-if="planProgress !== null" class="plan-progress-bar">
          <div class="plan-progress-fill" :style="{width: planProgress + '%'}"
            role="progressbar" :aria-valuenow="planProgress" aria-valuemin="0" aria-valuemax="100" />
        </div>
        <small v-if="planProgress !== null">分镜导演进度 {{ planProgress }}%</small>
        <small v-else>正在等待 AI 返回，这一步只调用一次模型，可离开页面继续后台处理。</small>
      </div>

      <!-- One-click generate at TOP -->
      <div v-if="shots.length" class="batch-generate-top panel">
        <div class="batch-info">
          <b>① 先生成首帧锚点 · {{ anchorStats.ready }}/{{ anchorStats.total }}</b>
          <small>首帧由图片模型结合分镜、人物和场景资产生成；确认构图后，H3 才开始做 I2V/FL2V 动画。</small>
        </div>
        <button class="secondary" :disabled="submitting || !!activeTask" @click="createTask('shots.anchors',{shot_ids:[],force:false})">
          {{ submitting ? '⏳ 正在提交…' : anchorStats.missing ? '🖼 生成缺失首帧' : '🔄 刷新首帧状态' }}
        </button>
      </div>

      <div v-if="shots.length" class="batch-generate-top panel">
        <div class="batch-info">
          <b>② 再生成 H3 视频</b>
          <small>正式版会自动审计并修复失效资产、首帧和下游连续性；无需逐项手工处理。</small>
        </div>
        <div class="batch-quality-actions">
          <button class="secondary" :disabled="submitting || !!activeTask || !!anchorStats.missing" @click="batchGenerateFlow('draft')">
            {{ submitting ? '⏳ 正在提交…' : '⚡ 快速调试版（低清）' }}
          </button>
          <button class="primary" :disabled="submitting || !!activeTask" @click="batchGenerateFlow('final')">
            {{ submitting ? '⏳ 正在提交…' : '🎬 生成正式版（高清）' }}
          </button>
        </div>
        <small v-if="anchorStats.missing" class="resolution-note">正式版会自动补齐缺失或未通过质检的锚点。</small>
      </div>

      <!-- Multimodal QA coverage strip: how much of the shot list has been
           judged and how much automatic correction happened. -->
      <div v-if="shotQaSummary.judged" class="qa-summary panel" role="status">
        <b>🔍 多模态质检</b>
        <span>已判定 {{ shotQaSummary.judged }}/{{ shotQaSummary.total }}</span>
        <span v-if="shotQaSummary.failed" class="qa-fail">未通过 {{ shotQaSummary.failed }}</span>
        <span v-if="shotQaSummary.retried">自动重试过 {{ shotQaSummary.retried }} 镜</span>
        <button class="text-btn" @click="openQaArchive">查看质检档案 →</button>
      </div>

      <div v-if="storyUnavailable" class="empty" role="alert">
        <span>⚠</span><b>分镜读取失败</b><small>{{ props.project.story_error }}</small><small>请先不要点“规划分镜”，以免覆盖尚未读取到的内容。</small>
      </div>
      <div v-else-if="!shots.length" class="empty">
        <span>▱</span><b>还没有分镜</b><small>确认故事和角色场景后，点击"规划分镜"。</small>
      </div>

      <div v-else class="shot-list">
        <article v-for="(shot,index) in shots" :key="shot.id"
          class="shot-review-card panel"
          :class="[shotStatusClass(shot.status)]">
          <div class="shot-number">{{ String(Number(index)+1).padStart(2,'0') }}</div>
          <div class="shot-video">
            <video v-if="videoFor(shot.id)" :src="videoFor(shot.id)?.url" controls preload="metadata"/>
            <div v-else class="shot-pending" :class="shotStatusClass(shot.status)">
              <span>{{ shot.status==='qa_retry' ? '🔍 未通过质检，自动重试中' : shot.status==='blocked' ? '⛔ 一致性已阻断' : shot.status==='running' ? '⏳ 处理中' : shot.status==='failed' || shot.status==='error' ? '❌ 失败' : shot.status==='stale' ? '⚠ 自动重建待处理' : '🎬 未生成' }}</span>
            </div>
          </div>
          <div class="shot-copy">
            <div class="shot-head">
              <div class="shot-tags">
                <span class="status-chip" :class="shotStatusClass(shot.status)">{{ shotStatusLabel(shot.status) }}</span>
                <span v-if="shot.video_qa?.status" class="quality-chip" :class="shot.video_qa.status==='passed' ? 'status-ok' : 'status-fail'"
                      :title="`质检模型 ${shot.video_qa.model || '未知'} · 详见镜头编辑器「质检记录」`">质检 {{ shot.video_qa.status==='passed' ? '通过' : '未通过' }}{{ (shot.video_candidates || []).length > 1 ? `（${(shot.video_candidates || []).length} 次尝试）` : '' }}</span>
                <span v-if="shot.quality_stage==='draft'" class="quality-chip">低清调试版</span>
                <span class="split-chip">{{ shot.split_reason === "duration_limit" ? "⏱ 时长续接" : shot.split_reason === "scene_change" ? "🎬 场景切换" : "▶ 开场" }}</span>
              </div>
              <div class="shot-meta-line">
                <span>{{ Number(shot.duration) }}s</span>
                <span>·</span>
                <span>{{ shot.camera || '未指定机位' }}</span>
              </div>
            </div>
            <b class="shot-action-text">{{ shot.action || shot.id }}</b>
            <p v-if="shot.dialogue?.length" class="shot-dialogue">
              <span v-for="(line, li) in shot.dialogue" :key="`${shot.id}-${li}`" class="dialogue-line">
                {{ bible.characters?.find((x:any)=>x.id===line.speaker_id)?.name }}："{{ line.text }}"
              </span>
            </p>
            <div class="shot-prompt-box">
              <span class="prompt-label">提示词</span>
              <p class="prompt-preview">{{ shot.prompt_zh || shot.prompt || '提示词将在生成前建立' }}</p>
            </div>
            <div class="shot-actions">
              <button class="secondary" @click="openRequest(shot)">📋 查看请求</button>
              <button v-if="shot.video_qa?.status || (shot.video_candidates || []).length || shot.qa_patch_history?.length" class="secondary" @click="openShotQuality(shot)">🔍 质检记录</button>
              <button class="primary" :disabled="!!activeTask" title="打开编辑器：可改稿并重新生成" @click="openPrompt(shot)">✎ 编辑分镜</button>
            </div>
          </div>
        </article>
      </div>

      <!-- Bottom batch generate (also available) -->
      <div v-if="shots.length" class="batch-generate-bottom panel">
        <div class="batch-info">
          <b>生成未完成正式镜头</b>
          <small>正式版使用项目最终分辨率和步数；低清调试请使用上方按钮。</small>
        </div>
        <button class="secondary" :disabled="submitting || !!activeTask" @click="createTask('shots.generate',{shot_ids:[],force:false,quality:'final'})">
          {{ submitting ? '正在提交…' : '生成未完成镜头' }}
        </button>
      </div>
    </section>

    <!-- ==================== FILM STAGE ==================== -->
    <section v-if="stage==='film'" class="review-stage">
      <div class="section-head">
        <div>
          <span class="eyebrow">FINAL FILM</span>
          <h2>成片审阅</h2>
          <p>检查最终合成结果，也可以回到分镜阶段修改任意片段。</p>
        </div>
        <div class="section-actions">
          <button v-if="stages.film.ready" class="review-confirm" :class="{confirmed:reviews.film?.confirmed}" @click="confirmStage('film')">
            {{ reviews.film?.confirmed ? '✓ 成片已确认' : '确认最终成片' }}
          </button>
          <!-- A proxy preview used to count as a finished render, which hid this
               button for good once someone had only checked the rough cut. -->
          <button v-if="finalShotVideos.length" class="primary" :disabled="submitting || !!activeTask" @click="createTask('timeline.render',{preview:false})">
            {{ submitting ? '⏳ 合成中…' : finalTask ? '🎞️ 重新合成成片' : '🎞️ 合成成片' }}
          </button>
        </div>
      </div>

      <!-- Rough-cut preview, kept separate from the finished film -->
      <div v-if="previewTask" class="final-player panel preview-player">
        <div class="final-video-wrap">
          <video :src="previewTask.result.url" controls preload="metadata"/>
        </div>
        <div class="final-info">
          <div class="final-meta">
            <b>📺 代理预览（低清）</b>
            <span class="status-chip">节奏检查用</span>
          </div>
          <a class="secondary download-btn" :href="previewTask.result.url" download>⬇ 下载预览</a>
        </div>
      </div>

      <!-- Final video player -->
      <div v-if="finalTask" class="final-player panel">
        <div class="final-video-wrap">
          <video :src="finalTask.result.url" controls preload="metadata"/>
        </div>
        <div class="final-info">
          <div class="final-meta">
            <b>🎬 最终成片</b>
            <span class="status-chip status-ok">渲染完成</span>
            <span v-if="finalTask.result.settings?.crf" class="status-chip">CRF {{ finalTask.result.settings.crf }}</span>
          </div>
          <a class="primary download-btn" :href="finalTask.result.url" download>⬇ 下载视频</a>
        </div>
      </div>

      <!-- Shot videos grid (no final render yet) -->
      <div v-else-if="finalShotVideos.length" class="film-shots-grid panel">
        <div class="film-grid-header">
          <b>🎬 片段预览</b>
          <small>共 {{ finalShotVideos.length }} 个正式镜头视频。合成后可获得完整影片。</small>
        </div>
        <div class="film-grid">
          <div v-for="(video, idx) in finalShotVideos" :key="video.id" class="film-grid-item">
            <video :src="video.url" controls preload="metadata"/>
            <span class="film-grid-label">#{{ video.metadata?.shot_index || idx + 1 }}</span>
          </div>
        </div>
        <div class="film-compose-hint">
          <p>所有片段已就绪，点击「合成成片」将它们拼接为完整影片。</p>
        </div>
      </div>

      <!-- Empty state -->
      <div v-else-if="storyUnavailable" class="empty" role="alert">
        <span>⚠</span><b>片段数据读取失败</b><small>{{ props.project.story_error }}</small>
      </div>
      <div v-else class="empty">
        <span>▶</span><b>还没有片段或成片</b><small>请先在「分镜」中生成镜头视频。</small>
        <button v-if="shots.length" class="secondary" @click="stage = 'shots'">前往分镜 →</button>
      </div>
    </section>

    <!-- ==================== SHOT EDITOR MODAL ==================== -->
    <div v-if="promptOpen && selectedShot" class="modal-wrap" @click.self="requestClosePrompt">
      <section ref="shotEditorEl" class="shot-editor dialog-wide" role="dialog" aria-modal="true" tabindex="-1" :aria-label="`镜头编辑器 ${selectedShot.id}`">
        <header class="modal-header">
          <div>
            <span class="eyebrow">SHOT EDITOR · 镜头编辑器</span>
            <h2><span class="shot-header-id">{{ selectedShot.id }}</span> · {{ selectedShot.action || '分镜编辑' }}</h2>
            <div class="shot-status-line">
              <span class="status-chip" :class="shotStatusClass(selectedShot.status)">{{ shotStatusLabel(selectedShot.status) }}</span>
              <span>{{ selectedShot.duration || '—' }} 秒</span>
              <span>{{ selectedShot.camera || '未指定机位' }}</span>
            </div>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" aria-label="关闭" @click="requestClosePrompt">×</button>
          </div>
        </header>

        <div class="editor-tabs">
          <button :class="{active:editorTab==='conversation'}" @click="editorTab='conversation'">
            <span class="tab-icon">💬</span> AI 对话改稿
          </button>
          <button :class="{active:editorTab==='structured'}" @click="editorTab='structured'">
            <span class="tab-icon">📋</span> 结构化编辑<span v-if="structuredDirty" class="unsaved-dot"> · 未保存</span>
          </button>
          <button :class="{active:editorTab==='refs'}" @click="editorTab='refs'">
            <span class="tab-icon">🖼</span> 参考图片
          </button>
          <button :class="{active:editorTab==='quality'}" @click="editorTab='quality'">
            <span class="tab-icon">🔍</span> 质检记录<span v-if="selectedShot.video_qa?.status && selectedShot.video_qa.status!=='passed'" class="unsaved-dot"> · 未通过</span>
          </button>
        </div>

        <!-- Conversation Tab -->
        <div v-if="editorTab==='conversation'" class="editor-layout">
          <div class="conversation">
            <div v-if="!selectedShot.prompt_conversation?.length" class="conversation-empty">
              还没有改稿对话。告诉 AI 你希望画面、动作、运镜或声音如何变化。
            </div>
            <template v-for="(message,index) in selectedShot.prompt_conversation" :key="index">
              <div v-if="message.role!=='system'" class="message" :class="message.role">
                <b>{{ message.role==='user' ? '你' : 'AI 导演' }}</b>
                <p>{{ message.role==='assistant' ? '已生成一版新的完整导演稿，右侧内容已同步更新。' : message.content }}</p>
              </div>
            </template>
            <div v-if="submittedMessage" class="submitted">{{ submittedMessage }}</div>
            <label>告诉 AI 如何修改
              <textarea v-model="instruction" rows="4" placeholder="例如：镜头更紧张，改为低机位快速推进，但人物台词和参考图必须保持不变。"/>
            </label>
            <button class="secondary wide" :disabled="submitting || !instruction.trim() || !!activeTask" @click="askAi">
              {{ activeTask ? '项目正在处理中' : submitting ? '正在提交…' : '发送给 AI 导演' }}
            </button>
          </div>
          <div class="prompt-editor">
            <label>当前完整中文导演稿
              <textarea v-model="promptDraft" rows="24"/>
            </label>
            <small>你可以直接修改。建议先生成低清调试版确认动作和构图，再生成正式高清版；两者使用同一份提示词和参考图。</small>
            <div class="quality-picker">
              <span>生成档位</span>
              <button type="button" :class="{active:regenerateQuality==='draft'}" @click="regenerateQuality='draft'">⚡ 低清调试</button>
              <button type="button" :class="{active:regenerateQuality==='final'}" @click="regenerateQuality='final'">🎬 正式高清</button>
            </div>
            <button class="primary wide" :disabled="submitting || !promptDraft.trim() || !!activeTask" @click="regenerate">
              {{ submitting ? '正在提交…' : regenerateQuality==='draft' ? '⚡ 确认提示词并生成低清调试版' : '🔄 确认提示词并生成正式版' }}
            </button>
          </div>
        </div>

        <!-- Structured Editor Tab -->
        <div v-else-if="editorTab==='structured'" class="structured-editor">
          <div class="structured-grid">
            <label v-for="f in structuredFields" :key="f" @focusin="focusStructured(f)">
              <span class="field-label">{{ fieldLabels[f] || f }}</span>
              <input v-if="f==='duration'" v-model.number="structuredForm[f]" type="number" step="0.5">
              <textarea v-else v-model="structuredForm[f]" rows="2"/>
            </label>
          </div>
          <button class="primary wide" :disabled="submitting || !structuredDirty" @click="saveStructuredShot">
            {{ submitting ? '保存中…' : '保存结构化修改' }}
          </button>
        </div>

        <!-- References Tab -->
        <div v-else-if="editorTab==='refs'" class="shot-refs-section">
          <h3>关键帧 / 参考图</h3>
          <div class="anchor-card">
            <div v-if="selectedShot.anchor_keyframe?.local" class="anchor-preview">
              <img :src="anchorKeyframeUrl(selectedShot)">
              <div>
                <b>当前高清锚点</b>
                <p>{{ selectedShot.anchor_keyframe.width }}×{{ selectedShot.anchor_keyframe.height }} · 已锁定</p>
                <small>上一镜尾帧仅负责构图；角色、服装、场景和道具由 Production Bible 参考图恢复。</small>
              </div>
            </div>
            <p v-else>尚未生成高清锚点。生成视频时系统也会自动创建；你可以先生成并检查画面。</p>
            <button class="secondary" :disabled="submitting || !!activeTask" @click="generateAnchorKeyframe">
              {{ submitting ? '正在提交…' : selectedShot.anchor_keyframe?.local ? '重新生成高清锚点' : '生成高清锚点' }}
            </button>
            <small class="resolution-note">图片模型负责重建细节；H3 视频仍保持项目原有 {{ videoSettings }}，不会增加视频采样时间。</small>
            <div v-if="selectedShot.anchor_keyframe_versions?.length" class="anchor-candidates">
              <b>历史候选（点击切换）</b>
              <div class="shot-refs-grid">
                <button v-for="candidate in selectedShot.anchor_keyframe_versions" :key="candidate.cache_key"
                        class="anchor-candidate" :disabled="submitting || !!activeTask" @click="selectAnchorCandidate(candidate)">
                  <img v-if="anchorCandidateUrl(selectedShot, candidate)" :src="anchorCandidateUrl(selectedShot, candidate)" :alt="`锚点候选 ${candidate.cache_key}`">
                  <span v-else class="anchor-missing">缺缓存标识</span>
                </button>
              </div>
            </div>
          </div>
          <div class="shot-refs-grid">
            <div v-for="(kf,i) in (selectedShot.keyframes || [])" :key="i" class="shot-ref-thumb">
              <img :src="keyframeSrc(selectedShot, kf, Number(i))" :alt="`关键帧 ${Number(i) + 1}`">
              <button class="ref-remove" @click="removeShotKeyframe(Number(i))">×</button>
            </div>
          </div>
          <div class="shot-ref-upload">
            <label class="upload-btn secondary">
              📎 上传关键帧
              <input type="file" accept="image/*" hidden @change="($event.target as HTMLInputElement).files?.[0] && uploadShotKeyframe(($event.target as HTMLInputElement).files![0])">
            </label>
          </div>
        </div>

        <!-- Quality Inspection Tab -->
        <div v-else-if="editorTab==='quality'" class="qa-editor">
          <div class="qa-note">
            <b>🔍 多模态一致性质检</b>
            <small>每次成片尝试都会抽帧交给质检模型判定；未通过时系统自动按质检意见校正提示词并换种子重建锚点，重试次数受「自动一致性控制」上限约束。全部过程同步写入项目「质检档案」。</small>
          </div>

          <section class="qa-block">
            <h4>成片质检（{{ videoAttemptTimeline(selectedShot).length }} 次尝试）</h4>
            <p v-if="!videoAttemptTimeline(selectedShot).length" class="qa-empty">尚无质检记录：镜头还没有进入正式版成片质检阶段。</p>
            <article v-for="(attempt,i) in videoAttemptTimeline(selectedShot)" :key="i" class="qa-attempt" :class="attempt.qa?.status">
              <div class="qa-attempt-head">
                <b>第 {{ attempt.attempt }} 次成片</b>
                <span class="status-chip" :class="attempt.qa?.status==='passed' ? 'status-ok' : 'status-fail'">{{ qaStatusLabel(attempt.qa?.status) }}</span>
                <small>{{ dateLabel(attempt.created_at) }}</small>
                <small v-if="attempt.qa?.model">模型 {{ attempt.qa.model }}</small>
                <small v-if="attempt.qa?.provider_id">Provider #{{ attempt.qa.provider_id }}</small>
              </div>
              <div v-if="attempt.clip" class="qa-attempt-media">
                <video :src="storyFileUrl(attempt.clip)" controls preload="metadata"/>
                <img v-if="attempt.last_frame" :src="storyFileUrl(attempt.last_frame)" alt="尾帧">
              </div>
              <div v-if="qaMetrics(attempt.qa).length" class="qa-metrics">
                <span v-for="metric in qaMetrics(attempt.qa)" :key="metric.key">
                  {{ metric.label }} <b :class="metric.value>=0.85 ? 'score-ok' : 'score-bad'">{{ (metric.value*100).toFixed(0) }}</b>
                </span>
              </div>
              <ul v-if="attempt.qa?.critical_violations?.length" class="qa-list qa-list-bad">
                <li v-for="(v,vi) in attempt.qa.critical_violations" :key="vi">⛔ {{ v }}</li>
              </ul>
              <ul v-if="attempt.qa?.repair_directives?.length" class="qa-list">
                <li v-for="(d,di) in attempt.qa.repair_directives" :key="di">🔧 {{ d }}</li>
              </ul>
            </article>
          </section>

          <section v-if="selectedShot.qa_patch_history?.length" class="qa-block">
            <h4>自动提示词校正</h4>
            <div v-for="(patch,i) in selectedShot.qa_patch_history" :key="i" class="qa-patch">
              <span class="status-chip">第 {{ patch.attempt }} 次失败后 · {{ dateLabel(patch.created_at) }}</span>
              <p>{{ patch.patch }}</p>
            </div>
            <div v-if="selectedShot.qa_prompt_patch" class="qa-patch qa-patch-active">
              <span class="status-chip status-running">下一次生成将附带</span>
              <p>{{ selectedShot.qa_prompt_patch }}</p>
            </div>
          </section>

          <section class="qa-block">
            <h4>首帧锚点质检</h4>
            <template v-if="selectedShot.anchor_keyframe?.qa">
              <div class="qa-attempt-head">
                <b>当前锚点</b>
                <span class="status-chip" :class="(selectedShot.anchor_keyframe.qa.status||'')==='passed' ? 'status-ok' : 'status-fail'">{{ qaStatusLabel(selectedShot.anchor_keyframe.qa.status) }}</span>
                <small v-if="selectedShot.anchor_keyframe.qa.model">模型 {{ selectedShot.anchor_keyframe.qa.model }}</small>
              </div>
              <div v-if="qaMetrics(selectedShot.anchor_keyframe.qa).length" class="qa-metrics">
                <span v-for="metric in qaMetrics(selectedShot.anchor_keyframe.qa)" :key="metric.key">
                  {{ metric.label }} <b :class="metric.value>=0.85 ? 'score-ok' : 'score-bad'">{{ (metric.value*100).toFixed(0) }}</b>
                </span>
              </div>
              <ul v-if="selectedShot.anchor_keyframe.qa.critical_violations?.length" class="qa-list qa-list-bad">
                <li v-for="(v,vi) in selectedShot.anchor_keyframe.qa.critical_violations" :key="vi">⛔ {{ v }}</li>
              </ul>
            </template>
            <p v-else class="qa-empty">当前锚点没有质检记录（旧数据或在质检上线前生成）。</p>
            <div v-if="selectedShot.anchor_keyframe_candidates?.length" class="qa-rejected">
              <b>被拒绝的锚点候选（{{ selectedShot.anchor_keyframe_candidates.length }}）</b>
              <div class="shot-refs-grid">
                <figure v-for="(c,ci) in ((selectedShot.anchor_keyframe_candidates || []) as any[])" :key="ci" class="anchor-candidate qa-thumb">
                  <img v-if="c.local" :src="storyFileUrl(c.local)" :alt="`被拒锚点 ${ci+1}`">
                  <figcaption>
                    <span class="status-chip status-fail">{{ qaStatusLabel(c.qa?.status) }}</span>
                    <small>{{ (c.qa?.critical_violations || [])[0] || '' }}</small>
                  </figcaption>
                </figure>
              </div>
            </div>
          </section>

          <section v-if="selectedShot.status==='blocked'" class="qa-block qa-block-bad">
            <h4>⛔ 阻断原因</h4>
            <p>{{ selectedShot.error || '未通过视觉一致性质检' }}</p>
            <small>处理建议：打开「质检档案」查看模型判定明细；可在「🔍 查看请求」中核对提示词与参考图，或用「AI 对话改稿」手动修正后重新生成。</small>
          </section>
        </div>
      </section>
    </div>

    <!-- ==================== REQUEST VIEWER MODAL ==================== -->
    <div v-if="requestOpen" class="modal-wrap" @click.self="requestOpen=false">
      <section ref="requestViewerEl" class="request-viewer dialog-wide" role="dialog" aria-modal="true" tabindex="-1" aria-label="完整生成请求">
        <header class="modal-header">
          <div>
            <span class="eyebrow">GENERATION AUDIT</span>
            <h2>{{ selectedShotId }} · 完整生成请求</h2>
            <p>展示模型实际接收的提示词、参数、参考图和 ComfyUI 请求。</p>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" aria-label="关闭" @click="requestOpen=false">×</button>
          </div>
        </header>
        <div v-if="requestLoading" class="empty compact"><span class="spinner"/><b>正在读取请求快照</b></div>
        <template v-else-if="requestData">
          <div class="capture-note" :class="{exact:requestData.request.capture_source==='exact_submission'}">
            <b>{{ requestData.request.capture_source==='exact_submission' ? '✓ 原始请求快照' : '⚠ 历史请求重建' }}</b>
            <span>{{ requestData.request.capture_note || '这是该镜头提交到视频引擎时保存的完整请求。' }}</span>
          </div>
          <div class="request-summary">
            <article v-for="(value,key) in requestData.request.parameters" :key="key">
              <small>{{ key }}</small><b>{{ value }}</b>
            </article>
          </div>
          <section class="request-section"><h3>完整模型提示词</h3><pre>{{ requestData.prompt }}</pre></section>
          <section class="request-section"><h3>中文导演稿</h3><pre>{{ requestData.prompt_zh }}</pre></section>
          <section class="request-section">
            <h3>参考图片 · {{ requestData.references.length }}</h3>
            <div class="request-refs">
              <article v-for="ref in requestData.references" :key="ref.picture_idx">
                <img :src="ref.url"><b>&lt;Picture {{ ref.picture_idx }}&gt;</b><span>{{ ref.role }}</span><small>{{ ref.file }}</small>
              </article>
            </div>
          </section>
          <section v-if="requestData.anchor_references?.length" class="request-section">
            <h3>锚点生成参考图 · {{ requestData.anchor_references.length }}</h3>
            <p class="request-help">这些 Production Bible 参考图参与首帧构图；生成阶段会把首帧作为 Picture 1，并把身份与姿态参考作为额外不可变参考传给 H3。</p>
            <div class="request-refs">
              <article v-for="ref in requestData.anchor_references" :key="`anchor-${ref.index || ref.picture_idx}`">
                <img v-if="ref.url" :src="ref.url"><b>&lt;Anchor {{ ref.index || ref.picture_idx }}&gt;</b><span>{{ ref.role }} · {{ ref.target_id }}</span><small>{{ ref.file }}</small>
              </article>
            </div>
          </section>
          <details class="request-json"><summary>查看完整 ComfyUI 请求 JSON</summary><pre>{{ JSON.stringify(requestData.request.graph,null,2) }}</pre></details>
        </template>
      </section>
    </div>

    <!-- ==================== ASSET PROMPT EDITOR MODAL ==================== -->
    <div v-if="assetPromptOpen && selectedAsset" class="modal-wrap" @click.self="assetPromptOpen=false">
      <section ref="assetEditorEl" class="asset-prompt-editor dialog-wide" role="dialog" aria-modal="true" tabindex="-1" :aria-label="`资产生成提示词 ${selectedAsset.name}`">
        <header class="modal-header">
          <div>
            <span class="eyebrow">ASSET GENERATION</span>
            <h2>{{ selectedAsset.name }} · 定妆 / 定景提示词</h2>
            <p>修改只影响当前资产。新图片生成成功前，系统保留现有图片。</p>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" aria-label="关闭" @click="assetPromptOpen=false">×</button>
          </div>
        </header>

        <div v-if="assetRequestLoading" class="empty compact"><span class="spinner"/><b>正在读取资产请求</b></div>

        <div v-else-if="assetRequestData" class="asset-editor-layout">
          <!-- Left: Image + Versions -->
          <div class="asset-left-col">
            <div class="capture-note" :class="{exact:assetRequestData.request.capture_source==='exact_submission'}">
              <b>{{ assetRequestData.request.capture_source==='exact_submission' ? '✓ 原始请求快照' : '⚠ 历史提示词重建' }}</b>
              <span>{{ assetRequestData.request.capture_note || '这是当前图片生成时提交的请求。' }}</span>
            </div>
            <img v-if="assetRequestData.image_url" class="asset-current-image" :src="assetRequestData.image_url" :alt="selectedAsset.name">

            <div v-if="assetRequestData.versions?.length" class="asset-version-history">
              <div class="asset-reference-head">
                <div><b>历史版本</b><small>点击可查看大图</small></div>
                <span>{{ assetRequestData.versions.length }} 个版本</span>
              </div>
              <div class="asset-version-grid">
                <article v-for="version in assetRequestData.versions" :key="version.version" class="asset-version-card" :class="{current: isCurrentAssetVersion(version)}">
                  <a class="asset-version-image" :href="version.url" target="_blank" rel="noopener">
                    <img :src="version.url" :alt="`${assetRequestData.name} 历史版本`">
                    <span>{{ version.created_at ? dateLabel(Number(version.created_at)) : `版本 v${version.version}` }}</span>
                  </a>
                  <div class="asset-version-actions">
                    <span v-if="version.qa?.status" class="quality-chip" :class="version.qa.status==='passed' ? 'status-ok' : 'status-fail'">质检{{ version.qa.status==='passed' ? '✓' : '✗' }}</span>
                    <button v-if="!isCurrentAssetVersion(version)" class="text-btn" @click="selectAssetVersion(version)">设为当前</button>
                    <span v-else class="version-current-tag">当前</span>
                    <button class="text-btn danger" @click="deleteAssetVersion(version)">删除</button>
                  </div>
                </article>
              </div>
            </div>

            <!-- 质检结果：当前挂载版本的多模态判定明细 -->
            <div v-if="assetRequestData.qa" class="asset-qa-block">
              <div class="asset-reference-head">
                <div><b>🔍 质检结果（当前版本）</b><small>多模态模型对照 Production Bible 契约的判定</small></div>
                <span class="status-chip" :class="assetRequestData.qa.status==='passed' ? 'status-ok' : 'status-fail'">{{ qaStatusLabel(assetRequestData.qa.status) }}</span>
              </div>
              <div v-if="qaMetrics(assetRequestData.qa).length" class="qa-metrics">
                <span v-for="metric in qaMetrics(assetRequestData.qa)" :key="metric.key">
                  {{ metric.label }} <b :class="metric.value>=0.85 ? 'score-ok' : 'score-bad'">{{ (metric.value*100).toFixed(0) }}</b>
                </span>
              </div>
              <ul v-if="assetRequestData.qa.critical_violations?.length" class="qa-list qa-list-bad">
                <li v-for="(v,vi) in assetRequestData.qa.critical_violations" :key="vi">⛔ {{ v }}</li>
              </ul>
              <ul v-if="assetRequestData.qa.repair_directives?.length" class="qa-list">
                <li v-for="(d,di) in assetRequestData.qa.repair_directives" :key="di">🔧 {{ d }}</li>
              </ul>
              <small v-if="assetRequestData.qa.model || assetRequestData.qa.checked_at" class="qa-meta">
                <template v-if="assetRequestData.qa.model">模型 {{ assetRequestData.qa.model }} · </template>
                <template v-if="assetRequestData.qa.checked_at">{{ dateLabel(assetRequestData.qa.checked_at) }}</template>
              </small>
            </div>

            <!-- 被拒绝的候选：每一次生成尝试的图片、原因与当时的提示词 -->
            <div v-if="assetRequestData.candidate_history?.length" class="asset-qa-block">
              <div class="asset-reference-head">
                <div><b>未通过的候选（{{ assetRequestData.candidate_history.length }}）</b><small>质检拒绝的候选已存档，不挂载为正式参考图</small></div>
                <span class="quality-chip">重试上限内自动校正提示词</span>
              </div>
              <div class="asset-version-grid">
                <article v-for="(c,ci) in ((assetRequestData.candidate_history || []) as any[])" :key="ci" class="asset-version-card qa-rejected-card">
                  <a v-if="c.local" class="asset-version-image" :href="storyFileUrl(c.local)" target="_blank" rel="noopener">
                    <img :src="storyFileUrl(c.local)" :alt="`被拒候选 ${ci+1}`">
                    <span>第 {{ c.attempt }} 次 · {{ dateLabel(c.version) }}</span>
                  </a>
                  <div class="asset-version-actions">
                    <span class="status-chip status-fail">{{ qaStatusLabel(c.qa?.status) }}</span>
                    <small class="qa-reject-reason" :title="(c.qa?.critical_violations || []).join('；')">
                      {{ (c.qa?.critical_violations || [])[0] || ((c.qa?.repair_directives || [])[0] || '见质检档案') }}
                    </small>
                  </div>
                </article>
              </div>
            </div>
          </div>

          <!-- Right: Prompt + References -->
          <div class="asset-right-col">
            <div v-if="assetRequestData.available_references?.length" class="asset-reference-section">
              <div class="asset-reference-head">
                <div><b>🖼 参考图片</b><small>只选择正确、可信的形象。未勾选的图片不会发送给模型。</small></div>
                <span class="ref-count">{{ assetReferenceIds.length }} / {{ assetRefLimit }}</span>
              </div>
              <div class="asset-reference-grid">
                <label v-for="reference in assetRequestData.available_references" :key="reference.id" class="asset-reference-option">
                  <input v-model="assetReferenceIds" type="checkbox" :value="reference.id" :disabled="!assetReferenceIds.includes(reference.id) && assetReferenceIds.length >= assetRefLimit">
                  <img :src="reference.url">
                  <span>{{ reference.name || reference.role }}</span>
                </label>
              </div>
              <p class="reference-protocol-note">选择参考图后，系统会将图片文件真实提交给模型。</p>
            </div>

            <label class="prompt-editor-label">生图模型
              <select v-model="assetModelChoice" class="model-select" aria-label="生图模型">
                <option value="">跟随系统配置</option>
                <optgroup v-for="group in imageModelGroups" :key="group.id" :label="group.name + (group.active ? '（当前启用）' : '')">
                  <option v-for="option in group.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                </optgroup>
              </select>
              <small class="model-hint">只影响这次生成（随任务快照保存），并同步「世界」页的批量按钮；留空沿用系统「人物 / 场景 / 道具出图」配置。</small>
            </label>

            <label class="prompt-editor-label">完整图片生成提示词
              <textarea v-model="assetPromptDraft" rows="18"/>
            </label>

            <button class="primary wide" :disabled="submitting || !assetPromptDraft.trim()" @click="regenerateAsset">
              {{ submitting ? '⏳ 正在提交…' : `🔄 使用 ${assetReferenceIds.length} 张参考图重新生成` }}
              <small v-if="assetModelSelection" class="model-tag">🎨 {{ assetModelSelection.label }}</small>
            </button>
          </div>
        </div>
      </section>
    </div>

    <!-- ==================== QA ARCHIVE MODAL ==================== -->
    <div v-if="qaOpen" class="modal-wrap" @click.self="qaOpen=false">
      <section ref="qaArchiveEl" class="qa-archive dialog-wide" role="dialog" aria-modal="true" tabindex="-1" aria-label="质检档案">
        <header class="modal-header">
          <div>
            <span class="eyebrow">VISUAL QA ARCHIVE · 质检档案</span>
            <h2>🔍 多模态质检全程记录</h2>
            <p>每一条判定、提示词校正和预算阻断都有留痕；点开行可看完整 JSON。</p>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" aria-label="关闭" @click="qaOpen=false">×</button>
          </div>
        </header>

        <div class="qa-archive-bar">
          <label>对象类型
            <select v-model="qaScope" @change="loadQaLog()">
              <option value="">全部</option>
              <option value="character">角色资产</option>
              <option value="location">场景资产</option>
              <option value="prop">道具资产</option>
              <option value="anchor">首帧锚点</option>
              <option value="anchor_repair">锚点尾帧修复</option>
              <option value="video">镜头成片</option>
              <option value="rescan">重新质检</option>
            </select>
          </label>
          <label>判定结果
            <select v-model="qaStatus" @change="loadQaLog()">
              <option value="">全部</option>
              <option value="passed">通过</option>
              <option value="failed">未通过</option>
              <option value="unavailable">模型不可用</option>
              <option value="budget_exhausted">预算耗尽</option>
              <option value="stale">已过期</option>
              <option value="skipped">已跳过</option>
            </select>
          </label>
          <label v-if="qaRunIds.length">运行批次
            <select v-model="qaRun" @change="loadQaLog()">
              <option value="">全部</option>
              <option v-for="run in qaRunIds" :key="run" :value="run">{{ run }}</option>
            </select>
          </label>
          <button class="secondary" :disabled="qaLoading" @click="loadQaLog()">{{ qaLoading ? '刷新中…' : '🔄 刷新' }}</button>
        </div>

        <div v-if="qaLog" class="qa-archive-stats">
          <span>通过 {{ qaLog.counts?.passed || 0 }}</span>
          <span class="qa-fail">未通过 {{ (qaLog.counts?.failed || 0) }}</span>
          <span>不可用 {{ qaLog.counts?.unavailable || 0 }}</span>
          <span>校正 {{ qaLog.counts?.prompt_patch || 0 }}</span>
          <span v-if="qaLog.counts?.budget_exhausted" class="qa-fail">预算阻断 {{ qaLog.counts.budget_exhausted }}</span>
          <small v-if="qaLog.budget">质检预算：每次运行最多 {{ qaLog.budget.max_qa_calls_per_run }} 次模型调用</small>
          <small v-if="qaLog.attempts">重试上限：资产 {{ qaLog.attempts.asset_attempts }} · 锚点 {{ qaLog.attempts.anchor_attempts }} · 镜头 {{ qaLog.attempts.shot_attempts }}</small>
        </div>

        <div v-if="qaLoading && !qaLog" class="empty compact"><span class="spinner"/><b>正在读取质检档案</b></div>
        <div v-else-if="!qaLog?.entries?.length" class="empty compact">
          <span>◇</span><b>还没有质检记录</b><small>生成正式版镜头或资产后，每次多模态判定都会出现在这里。</small>
        </div>
        <div v-else class="qa-archive-table-wrap">
          <table class="qa-archive-table">
            <thead><tr><th>时间</th><th>类型</th><th>对象</th><th>动作</th><th>判定</th><th>分数 / 摘要</th><th>模型</th></tr></thead>
            <tbody>
              <template v-for="(entry,i) in [...qaLog.entries].reverse()" :key="i">
                <tr class="qa-row" :class="{active: qaExpanded.has(i)}" @click="toggleQaRow(i)">
                  <td class="qa-time">{{ dateLabel(entry.ts) }}</td>
                  <td>{{ qaScopeLabel(entry.scope) }}</td>
                  <td><code>{{ entry.target_id || entry.target_kind || '—' }}</code><span v-if="entry.attempt !== null && entry.attempt !== undefined" class="qa-attempt-tag">#{{ entry.attempt }}</span></td>
                  <td>{{ qaActionLabel(entry.action) }}</td>
                  <td><span class="status-chip" :class="entry.status==='passed' ? 'status-ok' : (entry.status==='failed' ? 'status-fail' : '')">{{ qaStatusLabel(entry.status) }}</span></td>
                  <td class="qa-brief">
                    <template v-if="entry.metrics && Object.keys(entry.metrics).length">
                      <span v-for="(v,k) in entry.metrics" :key="k" :class="Number(v)>=0.85?'score-ok':'score-bad'">{{ k }} {{ Number(v).toFixed(2) }}</span>
                    </template>
                    <span v-if="entry.critical_violations?.length" class="qa-fail">{{ entry.critical_violations[0] }}</span>
                    <span v-else-if="entry.patch" class="qa-patch-brief">{{ entry.patch }}</span>
                    <span v-else-if="entry.error" class="qa-fail">{{ entry.error }}</span>
                  </td>
                  <td class="qa-model-cell">{{ entry.model || '—' }}</td>
                </tr>
                <tr v-if="qaExpanded.has(i)" class="qa-detail-row">
                  <td colspan="7">
                    <pre class="qa-json">{{ JSON.stringify(entry, null, 2) }}</pre>
                    <div v-if="entry.images?.length" class="qa-detail-images">
                      <a v-for="(img,ii) in ((entry.images || []) as any[])" :key="ii" :href="storyFileUrl(img)" target="_blank" rel="noopener">
                        <img :src="storyFileUrl(img)" :alt="`质检图片 ${ii+1}`">
                      </a>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.story-workspace { display: flex; flex-direction: column; gap: 1.5rem; position: relative; }

/* Error Toast */
.error-toast { position: sticky; top: 0; z-index: 50; display: flex; align-items: center; gap: .6rem; padding: .7rem 1rem; background: rgba(255,80,60,.12); border: 1px solid rgba(255,80,60,.3); border-radius: 10px; color: #ff9a8a; font-size: .85rem; cursor: pointer; backdrop-filter: blur(8px); }
.error-toast:hover { background: rgba(255,80,60,.18); }
.error-icon { font-size: 1rem; flex-shrink: 0; }
.toast-close { background: none; border: none; color: rgba(255,154,138,.6); font-size: 1.1rem; cursor: pointer; margin-left: auto; padding: 0 .2rem; }
.toast-enter-active, .toast-leave-active { transition: all .3s ease; }
.toast-enter-from, .toast-leave-to { opacity: 0; transform: translateY(-10px); }

/* ===== Stage Navigation ===== */
.stage-nav { display: flex; justify-content: center; gap: .6rem; margin-bottom: 1rem; padding: .5rem; background: rgba(255,255,255,.02); border-radius: 12px; }
.stage-nav button { display: flex; align-items: center; gap: .4rem; padding: .6rem 1.3rem; border: 1px solid rgba(255,255,255,.1); background: transparent; color: rgba(255,255,255,.45); border-radius: 8px; cursor: pointer; transition: all .2s; font-size: .88rem; }
.stage-nav button:hover { border-color: rgba(255,255,255,.25); color: rgba(255,255,255,.7); }
.stage-nav button.active { background: rgba(255,255,255,.08); color: #fff; border-color: rgba(255,255,255,.25); }
.stage-nav button.ready { color: rgba(255,255,255,.7); }
.nav-icon { font-size: 1rem; }
.nav-label { font-weight: 500; }
.nav-check { color: #55d6a5; font-size: .75rem; margin-left: .2rem; }

/* ===== Section Head ===== */
.section-head { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 1.25rem; gap: 1rem; }
.section-head h2 { margin: .25rem 0; font-size: 1.4rem; }
.section-head p { color: rgba(255,255,255,.55); margin: .25rem 0 0; font-size: .88rem; }
.section-actions { display: flex; gap: .5rem; flex-shrink: 0; }

/* ===== Common ===== */
.panel { background: rgba(255,255,255,.035); border: 1px solid rgba(255,255,255,.07); border-radius: 12px; padding: 1.25rem; }
.empty { text-align: center; padding: 3rem; opacity: .5; }
.empty span { font-size: 2rem; display: block; margin-bottom: .5rem; }
.empty button { margin-top: 1rem; }

/* ===== Story Stage ===== */
.story-setup { display: flex; flex-direction: column; gap: 1rem; }
.setup-row { display: flex; gap: 1.5rem; align-items: flex-start; flex-wrap: wrap; }
.style-selector { flex: 2; min-width: 280px; }
.style-selector .eyebrow { display: block; margin-bottom: .5rem; }
.style-options { display: flex; gap: .5rem; flex-wrap: wrap; }
.style-option { display: flex; flex-direction: column; align-items: center; gap: .2rem; padding: .6rem .85rem; border: 1px solid rgba(255,255,255,.1); border-radius: 10px; background: transparent; color: inherit; cursor: pointer; min-width: 120px; transition: all .2s; }
.style-option:hover { border-color: rgba(255,255,255,.3); background: rgba(255,255,255,.03); }
.style-option.active { border-color: #6c5ce7; background: rgba(108,92,231,.12); }
.style-icon { font-size: 1.3rem; }
.style-option strong { font-size: .82rem; }
.style-option small { font-size: .7rem; opacity: .65; text-align: center; }
.style-custom-input { width: 100%; margin-top: .5rem; padding: .5rem .7rem; border: 1px solid rgba(255,255,255,.1); border-radius: 8px; background: rgba(0,0,0,.3); color: #fff; font-family: inherit; resize: vertical; box-sizing: border-box; font-size: .85rem; }
.content-mode-selector { flex: 1; min-width: 200px; }
.content-mode-selector .eyebrow { display: block; margin-bottom: .5rem; }
.resolution-selector { flex: 1; min-width: 220px; }
.resolution-selector .eyebrow { display: block; margin-bottom: .5rem; }
.resolution-selector select { width: 100%; }
.resolution-selector small { display: block; margin-top: .45rem; color: rgba(255,255,255,.45); font-size: .72rem; line-height: 1.45; }
.mode-options { display: flex; gap: .5rem; flex-wrap: wrap; }
.mode-option { display: flex; flex-direction: column; align-items: center; gap: .2rem; padding: .6rem .85rem; border: 1px solid rgba(255,255,255,.1); border-radius: 10px; background: transparent; color: inherit; cursor: pointer; min-width: 130px; transition: all .2s; }
.mode-option:hover { border-color: rgba(255,255,255,.3); }
.mode-option.active.mode-normal { border-color: #2ecc71; background: rgba(46,204,113,.1); }
.mode-option.active.mode-adult { border-color: #e74c3c; background: rgba(231,76,60,.1); }
.mode-icon { font-size: 1.3rem; }
.mode-option strong { font-size: .82rem; }
.mode-option small { font-size: .7rem; opacity: .65; text-align: center; }
.story-input textarea { width: 100%; background: rgba(0,0,0,.3); border: 1px solid rgba(255,255,255,.1); color: #fff; border-radius: 10px; padding: .85rem; font-size: .95rem; resize: vertical; margin: .75rem 0; line-height: 1.7; }
.story-input h3 { margin: 0 0 .35rem; }
.story-input p { color: rgba(255,255,255,.55); margin: 0; font-size: .88rem; }
.story-input button { margin-top: .5rem; }

/* Story Analyzed State */
.story-analyzed { display: flex; flex-direction: column; gap: 1.25rem; }
.story-badges { display: flex; gap: .6rem; flex-wrap: wrap; }
.badge { display: inline-flex; align-items: center; gap: .3rem; padding: .35rem .85rem; border-radius: 999px; font-size: .82rem; font-weight: 500; }
.badge-style { background: rgba(108,92,231,.12); border: 1px solid rgba(108,92,231,.3); color: #b9adff; }
.badge-mode { background: rgba(46,204,113,.1); border: 1px solid rgba(46,204,113,.25); color: #7de8b8; }
.story-stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: .75rem; }
.stat-card { background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.06); border-radius: 10px; padding: 1rem; text-align: center; }
.stat-card small { display: block; color: rgba(255,255,255,.45); font-size: .75rem; margin-bottom: .3rem; }
.stat-card b { display: block; font-size: 1.8rem; color: #fff; }
.story-content-panel { display: flex; flex-direction: column; gap: .5rem; }
.story-content-header { display: flex; justify-content: space-between; align-items: center; }
.story-content-header h3 { margin: 0; font-size: 1rem; }
.story-content-hint { display: block; color: rgba(255,255,255,.4); font-size: .75rem; margin-top: .25rem; }
.novel-text-full { white-space: pre-wrap; word-break: break-word; font-family: inherit; font-size: .9rem; line-height: 1.8; color: rgba(255,255,255,.75); margin: 0; max-height: 50vh; overflow-y: auto; padding: .75rem; background: rgba(0,0,0,.2); border-radius: 8px; }
.novel-text-editor { min-height: 280px; margin-top: .5rem; font-size: .9rem; line-height: 1.8; }
.novel-edit-actions { display: flex; justify-content: flex-end; gap: .5rem; margin-top: .75rem; }
.extraction-summary { display: flex; flex-direction: column; gap: .5rem; }
.extraction-summary h3 { margin: .25rem 0 0; }
.extraction-summary p { margin: 0; color: rgba(255,255,255,.7); line-height: 1.7; }
.summary-tags { display: flex; flex-wrap: wrap; gap: .45rem; }
.summary-tags span { padding: .3rem .65rem; border-radius: 999px; background: rgba(185,173,255,.1); color: rgba(255,255,255,.65); font-size: .75rem; }
.story-next-hint { display: flex; flex-direction: column; gap: .35rem; align-items: flex-start; }
.story-next-hint span { color: #55d6a5; font-weight: 600; }
.story-next-hint p { margin: 0; color: rgba(255,255,255,.55); font-size: .88rem; }
.output-settings { display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
.output-settings h3 { margin: .25rem 0; }
.output-settings p { margin: 0; color: rgba(255,255,255,.5); font-size: .78rem; }
.output-settings-control { display: flex; align-items: center; gap: .55rem; min-width: 330px; }
.output-settings-control select { flex: 1; }

/* ===== World Stage ===== */
.world-sections { display: flex; flex-direction: column; gap: 2rem; }
.world-group { display: flex; flex-direction: column; gap: .75rem; }
.world-group-header { display: flex; justify-content: space-between; align-items: center; padding-bottom: .5rem; border-bottom: 1px solid rgba(255,255,255,.06); }
.world-group-title { display: flex; align-items: center; gap: .5rem; font-size: 1rem; font-weight: 600; color: rgba(255,255,255,.85); margin: 0; }
.world-group-icon { font-size: 1.1rem; }
.voice-character-note { display: flex; flex-direction: column; gap: .3rem; border-color: rgba(185,173,255,.16); background: rgba(185,173,255,.045); }
.voice-character-note b { color: #d9d2ff; font-size: .86rem; }
.voice-character-note span { color: rgba(255,255,255,.52); font-size: .78rem; line-height: 1.5; }
.group-count { background: rgba(255,255,255,.08); padding: .1rem .5rem; border-radius: 999px; font-size: .72rem; color: rgba(255,255,255,.5); font-weight: 400; }
.pagination { display: flex; align-items: center; gap: .5rem; }
.pagination button { width: 28px; height: 28px; border: 1px solid rgba(255,255,255,.12); background: transparent; color: rgba(255,255,255,.6); border-radius: 6px; cursor: pointer; font-size: .9rem; }
.pagination button:disabled { opacity: .3; cursor: not-allowed; }
.pagination span { font-size: .8rem; color: rgba(255,255,255,.5); min-width: 3em; text-align: center; }
.generate-all-btn { white-space: nowrap; }
.world-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(460px, 1fr)); gap: 1rem; }
.world-card { display: flex; gap: 1.25rem; align-items: stretch; padding: 1.25rem; transition: border-color .2s; }
.world-card:hover { border-color: rgba(255,255,255,.15); }
.world-card-thumb { flex-shrink: 0; width: 140px; position: relative; }
.world-card-thumb img { width: 140px; height: 190px; object-fit: cover; border-radius: 10px; display: block; }
.world-placeholder { width: 140px; height: 190px; background: rgba(255,255,255,.03); border: 1px dashed rgba(255,255,255,.1); border-radius: 10px; display: flex; align-items: center; justify-content: center; color: rgba(255,255,255,.25); font-size: .82rem; }
.asset-status { position: absolute; bottom: .4rem; left: .4rem; right: .4rem; text-align: center; padding: .2rem; border-radius: 4px; font-size: .68rem; font-weight: 600; backdrop-filter: blur(6px); }
.asset-status.generated { background: rgba(85,214,165,.2); color: #55d6a5; }
.asset-status.pending { background: rgba(255,255,255,.1); color: rgba(255,255,255,.5); }
.asset-status.running { background: rgba(244,201,93,.2); color: #f4c95d; }
.asset-status.failed { background: rgba(255,114,114,.2); color: #ff7272; }
.world-card-body { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.world-card-body h3 { margin: .25rem 0 .35rem; font-size: 1.05rem; }
.world-card-desc { font-size: .85rem; color: rgba(255,255,255,.6); line-height: 1.55; margin: 0 0 .5rem; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
.world-card-meta { display: flex; flex-direction: column; gap: .25rem; margin-bottom: .5rem; }
.meta-row { display: flex; gap: .5rem; font-size: .78rem; line-height: 1.45; }
.meta-label { flex-shrink: 0; color: rgba(255,255,255,.35); min-width: 5em; }
.meta-value { color: rgba(255,255,255,.7); word-break: break-word; }
.world-card-prompt { margin-bottom: .5rem; }
.prompt-preview-text { font-size: .78rem; color: rgba(255,255,255,.45); line-height: 1.5; max-height: 2.4em; overflow: hidden; word-break: break-word; transition: max-height .3s; }
.world-card-prompt.expanded .prompt-preview-text { max-height: 12em; overflow-y: auto; }
.expand-prompt-btn { background: none; border: none; color: rgba(255,255,255,.4); font-size: .72rem; cursor: pointer; padding: .15rem 0; }
.expand-prompt-btn:hover { color: rgba(255,255,255,.7); }
.asset-prompt-btn { margin-top: auto; align-self: flex-start; background: transparent; border: 1px solid rgba(255,255,255,.12); color: rgba(255,255,255,.55); padding: .4rem .85rem; border-radius: 6px; cursor: pointer; font-size: .78rem; transition: all .2s; }
.asset-prompt-btn:hover { border-color: rgba(255,255,255,.3); color: rgba(255,255,255,.85); }
.primary-sm { background: rgba(255,255,255,.08); border-color: rgba(255,255,255,.15); color: rgba(255,255,255,.8); }
.primary-sm:hover { background: rgba(255,255,255,.12); }

/* ===== Shots Stage ===== */
.batch-generate-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 1rem; border-color: rgba(255,107,44,.2); background: rgba(255,107,44,.04); }
.batch-quality-actions { display: flex; gap: .5rem; flex-wrap: wrap; justify-content: flex-end; }
.batch-info b { display: block; margin-bottom: .2rem; }
.batch-info small { color: rgba(255,255,255,.45); font-size: .78rem; }
.batch-generate-bottom { display: flex; justify-content: space-between; align-items: center; opacity: .7; }
.plan-progress { display: flex; flex-direction: column; gap: .5rem; margin-bottom: 1rem; padding: .85rem 1rem; border-color: rgba(255,107,44,.28); background: rgba(255,107,44,.05); }
.plan-progress-head { display: flex; align-items: center; gap: .55rem; }
.plan-progress-head b { font-size: .9rem; font-weight: 600; }
.plan-progress-bar { height: 5px; border-radius: 10px; background: rgba(255,255,255,.08); overflow: hidden; }
.plan-progress-fill { height: 100%; border-radius: 10px; background: linear-gradient(90deg, #ff6b2c, #ffa06b); transition: width .45s ease; }
.plan-progress small { color: rgba(255,255,255,.45); font-size: .76rem; }
.quality-picker { display: flex; align-items: center; gap: .45rem; margin: .65rem 0 .8rem; color: rgba(255,255,255,.55); font-size: .78rem; }
.quality-picker button { border: 1px solid rgba(255,255,255,.15); border-radius: 7px; padding: .38rem .6rem; background: transparent; color: rgba(255,255,255,.65); cursor: pointer; font-size: .72rem; }
.quality-picker button.active { border-color: #b9adff; background: rgba(185,173,255,.12); color: #d9d2ff; }
.shot-list { display: flex; flex-direction: column; gap: .85rem; }
.shot-review-card { display: flex; gap: 1rem; align-items: flex-start; transition: border-color .2s; }
.shot-review-card.status-ok { border-left: 3px solid #55d6a5; }
.shot-review-card.status-running { border-left: 3px solid #f4c95d; }
.shot-review-card.status-fail { border-left: 3px solid #ff7272; }
.shot-number { font-size: 1.6rem; font-weight: 700; opacity: .18; min-width: 2.5rem; text-align: center; padding-top: .2rem; }
.shot-video { width: 220px; flex-shrink: 0; }
.shot-video video { width: 100%; border-radius: 8px; background: #000; }
.shot-pending { width: 220px; height: 124px; background: rgba(255,255,255,.03); border-radius: 8px; display: flex; align-items: center; justify-content: center; font-size: .82rem; }
.shot-pending.status-running { border: 1px solid rgba(244,201,93,.2); color: #f4c95d; }
.shot-pending.status-fail { border: 1px solid rgba(255,114,114,.2); color: #ff7272; }
.shot-copy { flex: 1; min-width: 0; }
.shot-head { display: flex; justify-content: space-between; align-items: center; gap: .5rem; margin-bottom: .3rem; }
.shot-tags { display: flex; gap: .3rem; flex-wrap: wrap; }
.quality-chip { display: inline-block; padding: .15rem .55rem; border-radius: 4px; font-size: .72rem; background: rgba(244,201,93,.12); color: #f4c95d; }
.status-chip { display: inline-block; padding: .15rem .55rem; border-radius: 4px; font-size: .72rem; background: rgba(255,255,255,.06); }
.status-chip.status-ok { background: rgba(85,214,165,.12); color: #55d6a5; }
.status-chip.status-running { background: rgba(244,201,93,.12); color: #f4c95d; }
.status-chip.status-fail { background: rgba(255,114,114,.12); color: #ff7272; }
.split-chip { display: inline-block; padding: .15rem .55rem; border-radius: 4px; font-size: .72rem; background: rgba(255,255,255,.04); color: rgba(255,255,255,.5); }
.shot-meta-line { display: flex; gap: .3rem; font-size: .78rem; color: rgba(255,255,255,.45); }
.shot-action-text { display: block; font-size: .95rem; margin-bottom: .3rem; color: rgba(255,255,255,.9); }
.shot-dialogue { font-size: .85rem; color: rgba(255,255,255,.7); margin: .25rem 0; }
.dialogue-line { display: block; padding: .1rem 0; }
.shot-prompt-box { background: rgba(0,0,0,.15); border-radius: 6px; padding: .5rem .65rem; margin: .4rem 0; }
.prompt-label { display: block; font-size: .68rem; color: rgba(255,255,255,.35); margin-bottom: .2rem; text-transform: uppercase; letter-spacing: .08em; }
.prompt-preview { font-size: .8rem; color: rgba(255,255,255,.55); white-space: pre-wrap; max-height: 100px; overflow-y: auto; margin: 0; line-height: 1.55; }
.shot-actions { display: flex; gap: .4rem; margin-top: .5rem; flex-wrap: wrap; }
.regen-btn { font-size: .78rem; }

/* ===== Film Stage ===== */
.final-player { max-width: 960px; margin: 0 auto; }
/* The rough cut is secondary: keep it visibly smaller than the finished film. */
.preview-player { max-width: 640px; opacity: .85; }
.preview-player .final-video-wrap video { max-height: 34vh; }
.final-video-wrap { background: #000; border-radius: 10px; overflow: hidden; }
.final-video-wrap video { width: 100%; max-height: 65vh; display: block; }
.final-info { display: flex; justify-content: space-between; align-items: center; padding: .85rem .25rem 0; }
.final-meta { display: flex; align-items: center; gap: .6rem; flex-wrap: wrap; }
.download-btn { text-decoration: none; }
.film-shots-grid { display: flex; flex-direction: column; gap: 1rem; }
.film-grid-header b { display: block; margin-bottom: .2rem; }
.film-grid-header small { color: rgba(255,255,255,.45); }
.film-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: .75rem; }
.film-grid-item { position: relative; background: #000; border-radius: 8px; overflow: hidden; }
.film-grid-item video { width: 100%; aspect-ratio: 16/9; display: block; }
.film-grid-label { position: absolute; top: .4rem; left: .4rem; background: rgba(0,0,0,.7); padding: .15rem .45rem; border-radius: 4px; font-size: .72rem; color: #fff; }
.film-compose-hint { text-align: center; padding: .75rem; color: rgba(255,255,255,.5); font-size: .88rem; }

/* ===== Modals ===== */
.modal-wrap { position: fixed; inset: 0; background: rgba(0,0,0,.68); backdrop-filter: blur(12px); display: flex; align-items: center; justify-content: center; z-index: 100; padding: 1rem; animation: modal-in .2s ease-out; }
@keyframes modal-in { from { opacity: 0; } to { opacity: 1; } }
.dialog-wide { position: relative; background: linear-gradient(145deg, rgba(28,28,31,.98), rgba(18,18,20,.98)); border: 1px solid rgba(255,255,255,.1); box-shadow: 0 24px 80px rgba(0,0,0,.5); border-radius: 16px; width: 100%; max-width: 1100px; max-height: 90vh; overflow-y: auto; padding: 1.5rem; }
.modal-header { display: flex; justify-content: space-between; gap: 1rem; padding-right: 2.5rem; margin-bottom: 1rem; }
.modal-header h2 { margin: .25rem 0 .35rem; font-size: 1.15rem; }
.modal-header p { margin: 0; color: rgba(255,255,255,.5); font-size: .85rem; }
.modal-header-actions { display: flex; align-items: flex-start; gap: .75rem; flex-shrink: 0; }
.esc-hint { color: rgba(255,255,255,.3); font-size: .7rem; white-space: nowrap; padding-top: .4rem; }
.shot-header-id { color: #b9adff; }
.shot-status-line { display: flex; gap: .8rem; align-items: center; margin-top: .5rem; color: rgba(255,255,255,.45); font-size: .78rem; }
.dialog-close { position: absolute; top: 1rem; right: 1rem; background: none; border: none; color: rgba(255,255,255,.4); font-size: 1.5rem; cursor: pointer; transition: color .2s; }
.dialog-close:hover { color: #fff; }

/* Editor Tabs */
.editor-tabs { display: flex; gap: .25rem; margin-bottom: 1rem; border-bottom: 1px solid rgba(255,255,255,.06); position: sticky; top: 0; z-index: 2; background: rgba(26,26,26,.95); padding-top: .25rem; }
.editor-tabs button { display: inline-flex; align-items: center; gap: .4rem; padding: .65rem 1rem; background: transparent; border: none; border-bottom: 2px solid transparent; color: rgba(255,255,255,.45); cursor: pointer; font-size: .88rem; transition: all .2s; }
.editor-tabs button:hover { color: rgba(255,255,255,.75); }
.editor-tabs button.active { color: #fff; border-bottom-color: #b9adff; }
.tab-icon { font-size: .95rem; }
.unsaved-dot { color: #f4c95d; }

/* Conversation */
.editor-layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.15fr); gap: 1.5rem; }
.conversation { display: flex; flex-direction: column; gap: .75rem; max-height: 62vh; overflow-y: auto; padding: .25rem .35rem .5rem 0; scroll-behavior: smooth; }
.message, .submitted { max-width: 88%; padding: .7rem .85rem; border-radius: 12px; font-size: .88rem; line-height: 1.55; }
.message b { display: block; margin-bottom: .2rem; font-size: .72rem; color: rgba(255,255,255,.45); }
.message p { margin: 0; white-space: pre-wrap; }
.message.user { align-self: flex-end; background: rgba(108,92,231,.18); border-bottom-right-radius: 4px; }
.message.assistant { align-self: flex-start; background: rgba(100,200,255,.08); border-bottom-left-radius: 4px; }
.submitted { align-self: flex-end; background: rgba(255,200,100,.08); font-size: .82rem; opacity: .75; }
.conversation-empty { padding: 1rem; border: 1px dashed rgba(255,255,255,.1); border-radius: 10px; color: rgba(255,255,255,.4); line-height: 1.6; font-size: .88rem; }

/* Structured Editor */
.structured-editor { padding: .5rem 0; }
.structured-grid { display: grid; grid-template-columns: 1fr 1fr; gap: .75rem; margin-bottom: 1rem; }
.structured-grid label { display: flex; flex-direction: column; gap: .25rem; }
.field-label { font-size: .78rem; opacity: .5; }
.structured-grid input, .structured-grid textarea { font-size: .85rem; }

/* Shot Refs */
.shot-refs-section { padding: .5rem 0; }
.shot-refs-section h3 { margin: 0 0 .75rem; font-size: .95rem; opacity: .8; }
.anchor-card { padding: .8rem; margin-bottom: 1rem; border: 1px solid var(--border); border-radius: 10px; }
.anchor-preview { display: flex; gap: .8rem; align-items: center; margin-bottom: .75rem; }
.anchor-preview img { width: 180px; aspect-ratio: 16/9; object-fit: cover; border-radius: 7px; }
.anchor-preview p { margin: .2rem 0; }
.resolution-note { display: block; margin-top: .55rem; opacity: .7; }
.anchor-candidates { margin-top: .8rem; }
.anchor-candidates > b { display: block; margin-bottom: .45rem; font-size: .82rem; }
.anchor-candidate { padding: 0; border: 2px solid transparent; border-radius: 7px; overflow: hidden; background: none; cursor: pointer; }
.anchor-candidate:hover { border-color: var(--accent); }
.anchor-candidate:disabled { cursor: not-allowed; opacity: .45; }
.anchor-candidate img { display: block; width: 120px; aspect-ratio: 16/9; object-fit: cover; }
.anchor-missing { display: grid; place-items: center; width: 120px; aspect-ratio: 16/9; font-size: .7rem; color: rgba(255,255,255,.45); background: rgba(255,255,255,.05); }
.shot-refs-grid { display: flex; gap: .5rem; flex-wrap: wrap; margin-bottom: 1rem; }
.shot-ref-thumb { position: relative; width: 80px; height: 80px; border-radius: 6px; overflow: hidden; }
.shot-ref-thumb img { width: 100%; height: 100%; object-fit: cover; }
.ref-remove { position: absolute; top: 2px; right: 2px; background: rgba(0,0,0,.7); color: #fff; border: none; border-radius: 50%; width: 20px; height: 20px; cursor: pointer; font-size: 12px; line-height: 20px; text-align: center; padding: 0; }
.shot-ref-upload { display: flex; flex-direction: column; gap: .5rem; }
.upload-btn { display: inline-flex; align-items: center; gap: .5rem; cursor: pointer; }

/* Request Viewer */
.request-viewer pre { background: rgba(0,0,0,.3); border: 1px solid rgba(255,255,255,.05); padding: 1rem; border-radius: 8px; overflow-x: auto; font-size: .8rem; white-space: pre-wrap; line-height: 1.6; font-family: 'SF Mono', 'Fira Code', monospace; }
.request-section { margin-top: 1.25rem; }
.request-section h3 { display: flex; align-items: center; gap: .5rem; margin: 0 0 .5rem; font-size: .92rem; }
.request-section h3::before { content: ''; width: 3px; height: 1em; border-radius: 3px; background: #b9adff; }
.request-refs { display: grid; grid-template-columns: repeat(auto-fill, minmax(115px, 1fr)); gap: .75rem; }
.request-refs article { display: flex; flex-direction: column; gap: .25rem; text-align: left; color: rgba(255,255,255,.55); font-size: .72rem; }
.request-refs img { width: 100%; aspect-ratio: 1.4; object-fit: cover; border-radius: 8px; }
.request-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: .6rem; margin: .9rem 0; }
.request-summary article { display: flex; flex-direction: column; gap: .2rem; background: rgba(255,255,255,.04); border: 1px solid rgba(255,255,255,.05); padding: .6rem .75rem; border-radius: 8px; }
.request-summary small { color: rgba(255,255,255,.38); }
.request-json { margin-top: 1rem; border-top: 1px solid rgba(255,255,255,.06); padding-top: .75rem; }
.request-json summary { cursor: pointer; color: rgba(255,255,255,.6); font-size: .82rem; }
.capture-note { padding: .5rem .75rem; border-radius: 8px; margin-bottom: .75rem; font-size: .82rem; }
.capture-note.exact { background: rgba(100,255,100,.06); }
.capture-note:not(.exact) { background: rgba(255,200,100,.06); }

/* Asset Editor */
.asset-editor-layout { display: grid; grid-template-columns: minmax(280px, .85fr) minmax(0, 1.15fr); gap: 1.5rem; align-items: start; }
.asset-left-col, .asset-right-col { min-width: 0; }
.asset-current-image { width: 100%; max-width: 360px; aspect-ratio: 1.15; object-fit: cover; border-radius: 10px; border: 1px solid rgba(255,255,255,.08); }
.asset-version-grid { display: flex; gap: .6rem; overflow-x: auto; padding: .25rem 0 .6rem; margin: .5rem 0; }
.asset-version-card { flex: 0 0 112px; position: relative; }
.asset-version-card.current { outline: 2px solid #b9adff; outline-offset: 2px; border-radius: 8px; }
.asset-version-image { display: block; position: relative; }
.asset-version-image img { width: 100%; height: 80px; object-fit: cover; border-radius: 6px; }
.asset-version-image span { position: absolute; bottom: .2rem; left: .2rem; right: .2rem; background: rgba(0,0,0,.65); border-radius: 3px; padding: .12rem; font-size: .6rem; text-align: center; }
.asset-version-actions { display: flex; justify-content: space-between; align-items: center; gap: .2rem; margin-top: .2rem; }
.version-current-tag { font-size: .68rem; color: #b9adff; }
.asset-reference-section { margin-bottom: 1rem; padding-bottom: .8rem; border-bottom: 1px solid rgba(255,255,255,.06); }
.asset-reference-head { display: flex; justify-content: space-between; gap: .75rem; align-items: flex-start; margin-bottom: .5rem; }
.asset-reference-head small { display: block; color: rgba(255,255,255,.4); margin-top: .15rem; font-size: .75rem; }
.ref-count { font-size: .82rem; color: #b9adff; font-weight: 600; white-space: nowrap; }
.asset-reference-grid { display: flex; gap: .5rem; flex-wrap: wrap; margin: .5rem 0; }
.asset-reference-option { position: relative; padding: .25rem; border: 1px solid transparent; border-radius: 8px; display: flex; flex-direction: column; align-items: center; gap: .25rem; cursor: pointer; transition: all .2s; }
.asset-reference-option:has(input:checked) { border-color: #b9adff; background: rgba(108,92,231,.1); }
.asset-reference-option input { position: absolute; z-index: 1; top: .4rem; left: .4rem; accent-color: #b9adff; }
.asset-reference-option img { width: 72px; height: 72px; object-fit: cover; border-radius: 6px; }
.asset-reference-option span { font-size: .7rem; color: rgba(255,255,255,.5); max-width: 72px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.reference-protocol-note { color: rgba(255,255,255,.35); font-size: .72rem; line-height: 1.5; margin: .35rem 0; }
.prompt-editor-label { display: block; margin-bottom: .5rem; }
.asset-editor-layout textarea { min-height: 300px; font-size: .92rem; line-height: 1.6; }

/* 可选生图模型（世界面板 + 资产弹窗共享同一选择） */
.model-picker { display: flex; flex-direction: column; gap: .25rem; justify-content: center; min-width: 200px; }
.model-picker > small { color: rgba(255,255,255,.4); font-size: .68rem; margin-top: 0; }
.model-picker select { width: 100%; padding: .5rem .6rem; font-size: .8rem; }
.model-select { margin-top: .4rem; font-size: .85rem; }
.model-hint { color: rgba(255,255,255,.38); font-size: .7rem; margin-top: .4rem; }
.model-tag { display: block; font-weight: 400; font-size: .72rem; opacity: .8; margin-top: .15rem; }

/* Common Buttons */
.primary { background: #fff; color: #000; border: none; padding: .55rem 1.2rem; border-radius: 8px; cursor: pointer; font-weight: 600; font-size: .85rem; transition: opacity .2s; }
.primary:hover { opacity: .9; }
.primary:disabled { opacity: .35; cursor: not-allowed; }
.secondary { background: transparent; border: 1px solid rgba(255,255,255,.15); color: rgba(255,255,255,.8); padding: .5rem 1rem; border-radius: 8px; cursor: pointer; font-size: .85rem; transition: all .2s; }
.secondary:hover { border-color: rgba(255,255,255,.3); }
.secondary:disabled { opacity: .35; cursor: not-allowed; }
.wide { width: 100%; }
.review-confirm { background: rgba(100,255,100,.08); border: 1px solid rgba(100,255,100,.25); color: rgba(100,255,100,.75); padding: .45rem .85rem; border-radius: 8px; cursor: pointer; font-size: .82rem; transition: all .2s; }
.review-confirm.confirmed { background: rgba(100,255,100,.15); color: #6f6; border-color: rgba(100,255,100,.4); }
.text-btn { background: none; border: none; color: rgba(255,255,255,.5); cursor: pointer; font-size: .75rem; }
.text-btn.danger { color: rgba(255,100,100,.6); }
.spinner { display: inline-block; width: 1em; height: 1em; border: 2px solid rgba(255,255,255,.15); border-top-color: #fff; border-radius: 50%; animation: spin .6s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

/* Textarea */
textarea { width: 100%; background: rgba(0,0,0,.25); border: 1px solid rgba(255,255,255,.08); color: #fff; border-radius: 8px; padding: .6rem; font-size: .85rem; resize: vertical; line-height: 1.6; }
textarea:focus { border-color: rgba(185,173,255,.3); outline: none; }

/* ===== 多模态质检（QA） ===== */
.quality-chip.status-ok { background: rgba(85,214,165,.12); color: #55d6a5; }
.quality-chip.status-fail { background: rgba(255,114,114,.12); color: #ff7272; }
.qa-fail { color: #ff7272; }
.qa-summary { display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; padding: .7rem 1rem; font-size: .85rem; }
.qa-summary b { color: #b9adff; }
.qa-editor { display: flex; flex-direction: column; gap: 1.2rem; padding-top: .4rem; }
.qa-note { background: rgba(185,173,255,.06); border: 1px solid rgba(185,173,255,.16); border-radius: 10px; padding: .7rem .9rem; display: flex; flex-direction: column; gap: .3rem; }
.qa-note b { color: #b9adff; font-size: .9rem; }
.qa-note small, .qa-empty { color: rgba(255,255,255,.5); font-size: .78rem; }
.qa-block { border: 1px solid rgba(255,255,255,.08); border-radius: 10px; padding: .8rem 1rem; display: flex; flex-direction: column; gap: .6rem; }
.qa-block h4 { margin: 0; font-size: .92rem; color: rgba(255,255,255,.85); }
.qa-block-bad { border-color: rgba(255,114,114,.35); background: rgba(255,114,114,.06); }
.qa-block-bad small { color: rgba(255,255,255,.55); }
.qa-attempt { border: 1px solid rgba(255,255,255,.08); border-left: 3px solid rgba(255,255,255,.15); border-radius: 8px; padding: .6rem .8rem; display: flex; flex-direction: column; gap: .45rem; }
.qa-attempt.passed { border-left-color: #55d6a5; }
.qa-attempt.failed { border-left-color: #ff7272; }
.qa-attempt-head { display: flex; align-items: center; gap: .6rem; flex-wrap: wrap; font-size: .82rem; }
.qa-attempt-head small { color: rgba(255,255,255,.45); }
.qa-attempt-media { display: flex; gap: .6rem; align-items: flex-start; flex-wrap: wrap; }
.qa-attempt-media video { width: 280px; max-width: 100%; border-radius: 8px; background: #000; }
.qa-attempt-media img { width: 150px; max-width: 100%; border-radius: 8px; border: 1px solid rgba(255,255,255,.1); }
.qa-metrics { display: flex; gap: .9rem; flex-wrap: wrap; font-size: .78rem; color: rgba(255,255,255,.55); }
.qa-metrics b { margin-left: .15rem; }
.score-ok { color: #55d6a5; }
.score-bad { color: #ff7272; }
.qa-list { margin: 0; padding-left: 1.1rem; display: flex; flex-direction: column; gap: .2rem; font-size: .8rem; color: rgba(255,255,255,.75); }
.qa-list-bad li { color: #ff9a8a; }
.qa-patch { background: rgba(244,201,93,.06); border: 1px solid rgba(244,201,93,.2); border-radius: 8px; padding: .5rem .7rem; }
.qa-patch p { margin: .35rem 0 0; font-size: .8rem; line-height: 1.5; color: #f4c95d; word-break: break-word; }
.qa-patch-active { border-color: rgba(85,214,165,.4); background: rgba(85,214,165,.06); }
.qa-patch-active p { color: #55d6a5; }
.qa-rejected { margin-top: .5rem; display: flex; flex-direction: column; gap: .5rem; }
.qa-rejected > b { font-size: .82rem; color: rgba(255,255,255,.7); }
.qa-thumb { cursor: default; }
.qa-thumb figcaption { display: flex; flex-direction: column; gap: .25rem; padding: .35rem; font-size: .72rem; color: rgba(255,255,255,.55); }
.asset-qa-block { border: 1px solid rgba(255,255,255,.08); border-radius: 10px; padding: .7rem .9rem; display: flex; flex-direction: column; gap: .5rem; }
.asset-qa-block .qa-metrics { margin-top: .1rem; }
.qa-meta { color: rgba(255,255,255,.45); font-size: .72rem; }
.qa-rejected-card { border: 1px dashed rgba(255,114,114,.35); }
.qa-reject-reason { display: block; font-size: .7rem; color: #ff9a8a; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }

/* 质检档案弹窗 */
.qa-archive { display: flex; flex-direction: column; gap: 1rem; max-height: 84vh; overflow: hidden; }
.qa-archive-bar { display: flex; gap: 1rem; align-items: flex-end; flex-wrap: wrap; }
.qa-archive-bar label { display: flex; flex-direction: column; gap: .25rem; font-size: .75rem; color: rgba(255,255,255,.55); }
.qa-archive-bar select { background: rgba(0,0,0,.3); color: #fff; border: 1px solid rgba(255,255,255,.12); border-radius: 6px; padding: .35rem .5rem; min-width: 130px; }
.qa-archive-stats { display: flex; gap: .9rem; align-items: center; flex-wrap: wrap; font-size: .8rem; color: rgba(255,255,255,.7); }
.qa-archive-stats small { color: rgba(255,255,255,.45); margin-left: auto; }
.qa-archive-table-wrap { overflow: auto; border: 1px solid rgba(255,255,255,.08); border-radius: 10px; }
.qa-archive-table { width: 100%; border-collapse: collapse; font-size: .8rem; }
.qa-archive-table th { position: sticky; top: 0; background: #17141f; text-align: left; padding: .5rem .6rem; color: rgba(255,255,255,.55); font-weight: 500; border-bottom: 1px solid rgba(255,255,255,.1); }
.qa-archive-table td { padding: .5rem .6rem; border-bottom: 1px solid rgba(255,255,255,.05); vertical-align: top; }
.qa-row { cursor: pointer; }
.qa-row:hover td { background: rgba(255,255,255,.03); }
.qa-row.active td { background: rgba(185,173,255,.07); }
.qa-time { white-space: nowrap; color: rgba(255,255,255,.55); }
.qa-attempt-tag { margin-left: .3rem; color: rgba(255,255,255,.45); }
.qa-brief { max-width: 420px; }
.qa-brief span { display: inline-block; margin-right: .6rem; }
.qa-patch-brief { color: #f4c95d; }
.qa-model-cell { color: rgba(255,255,255,.5); white-space: nowrap; }
.qa-detail-row td { background: rgba(0,0,0,.25); }
.qa-json { margin: 0; padding: .6rem; background: rgba(0,0,0,.35); border-radius: 8px; font-size: .72rem; line-height: 1.5; max-height: 260px; overflow: auto; white-space: pre-wrap; word-break: break-all; }
.qa-detail-images { display: flex; gap: .5rem; flex-wrap: wrap; margin-top: .5rem; }
.qa-detail-images img { width: 110px; height: 74px; object-fit: cover; border-radius: 6px; border: 1px solid rgba(255,255,255,.15); }

/* Responsive */
@media (max-width: 760px) {
  .editor-layout, .asset-editor-layout { grid-template-columns: 1fr; }
  .dialog-wide { padding: 1rem; }
  .esc-hint { display: none; }
  .world-grid { grid-template-columns: 1fr; }
  .story-stats-grid { grid-template-columns: repeat(2, 1fr); }
  .shot-review-card { flex-direction: column; }
  .shot-video, .shot-pending { width: 100%; }
  .film-grid { grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); }
  .output-settings { align-items: flex-start; flex-direction: column; }
  .output-settings-control { width: 100%; min-width: 0; }
}
</style>
