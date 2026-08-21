<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, patch, post } from '../api'
import { useTaskStore } from '../stores/tasks'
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
type EditorTab = 'conversation' | 'structured' | 'refs'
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

// Pagination for world stage
const charPage = ref(0)
const locPage = ref(0)
const propPage = ref(0)
const PAGE_SIZE = 6

// Expanded prompt cards in world stage
const expandedCards = ref<Set<string>>(new Set())

const structuredFields = ['action','camera','duration','story_en','visual_en','psychology_en','dialogue_direction_en','director_notes','eyelines'] as const
const structuredDirty = computed(() => JSON.stringify(structuredForm.value) !== JSON.stringify(structuredOriginal.value))

// Asset generation updates the legacy story Bible on disk.  Prefer the
// server's freshly loaded story snapshot over the project document, which is
// only the Bible captured when story analysis finished.
const bible = computed(() => (props.project.story as any)?.bible || (props.project.document as any)?.bible || {})
const script = computed(() => (props.project.story as any)?.script || (props.project.document as any)?.script || {})
const shots = computed(() => (props.project.story as any)?.shots || (props.project.document as any)?.shots || [])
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
const finalShotVideos = computed(() => shotVideos.value.filter((asset: any) => {
  const provenanceStage = asset.provenance?.quality_stage
  const metadataStage = asset.metadata?.quality_stage
  return asset.kind !== 'shot_preview' && provenanceStage !== 'draft' && metadataStage !== 'draft'
}))
const finalTask = computed(() => (props.project.tasks || []).find((t: any) => t.operation === 'timeline.render' && t.status === 'succeeded'))
const videoSettings = computed(() => {
  const meta = (props.project.story as any)?.meta || {}
  const resolution = Array.isArray(meta.resolution) ? meta.resolution.join('×') : '864×480'
  return `${resolution} / ${meta.steps || 15} 步`
})

const stages = computed(() => ({
  story: { ready: !!bible.value?.characters?.length },
  world: { ready: !!(bible.value?.characters?.length || bible.value?.locations?.length || bible.value?.props?.length) },
  shots: { ready: !!shots.value.length },
  film: { ready: !!finalTask.value },
}))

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
const charTotalPages = computed(() => Math.ceil(visualCharacters.value.length / PAGE_SIZE))
const locTotalPages = computed(() => Math.ceil((bible.value?.locations?.length || 0) / PAGE_SIZE))
const propTotalPages = computed(() => Math.ceil((bible.value?.props?.length || 0) / PAGE_SIZE))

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
  const config = props.project.config as any
  const creative = config?.creative || {}
  const storyMeta = (props.project.story as any)?.meta || {}
  const inputs: Record<string, any> = {
    novel: novelDraft.value,
    style_preset: creative.style_preset || config?.style_preset || storyMeta.style_preset || '2d_comic',
    content_mode: creative.content_mode || config?.content_mode || storyMeta.content_mode || 'normal',
    resolution: outputResolution.value.split('x').map(Number),
  }
  if (inputs.style_preset === 'custom' && (creative.style_string || config?.style_string || storyMeta.style_string)) {
    inputs.style_string = creative.style_string || config.style_string || storyMeta.style_string
  }
  await createTask('story.analyze', inputs)
  editingNovel.value = false
}

async function saveOutputResolution() {
  if (!props.project.legacy_id || submitting.value || !resolutionDirty.value) return
  submitting.value = true
  errorMsg.value = ''
  try {
    const config = JSON.parse(JSON.stringify(props.project.config || {}))
    config.creative ||= {}
    config.creative.default_resolution = outputResolution.value
    await patch(`/api/v2/projects/${props.project.id}`, { config })
    resolutionTouched.value = false
    emit('reload')
  } catch (e: any) {
    showError(e?.message || '保存分辨率失败，请重试')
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

function videoFor(shotId: string) {
  const shot = shots.value.find((item: any) => item.id === shotId)
  if (!shot || shot.status !== 'done') return undefined
  return shotVideos.value.find((v: any) =>
    v.metadata?.shot_id === shotId || v.provenance?.legacy_shot_id === shotId
  )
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
  if (status === 'running' || status === 'pending') return 'status-running'
  if (status === 'failed' || status === 'error' || status === 'stale') return 'status-fail'
  return ''
}

async function analyze() {
  if (!novel.value.trim() || submitting.value) return
  if (!stylePreset.value) { showError('请先选择视觉风格'); return }
  if (stylePreset.value === 'custom' && !styleString.value.trim()) { showError('自定义风格需要填写风格描述'); return }
  submitting.value = true
  errorMsg.value = ''
  try {
    const inputs: Record<string, any> = {
      novel: novel.value,
      style_preset: stylePreset.value,
      content_mode: contentMode.value,
      resolution: outputResolution.value.split('x').map(Number),
    }
    if (stylePreset.value === 'custom' && styleString.value.trim()) {
      inputs.style_string = styleString.value.trim()
    }
    await post(`/api/v2/projects/${props.project.id}/tasks`, {
      operation: 'story.analyze',
      inputs,
    })
    emit('reload')
  } catch (e: any) { showError(e?.message || '分析故事失败，请重试') }
  finally { submitting.value = false }
}

async function createTask(operation: string, inputs: Record<string, any>): Promise<StudioTask | null> {
  if (submitting.value) return null
  submitting.value = true
  errorMsg.value = ''
  try {
    const task = await post<StudioTask>(`/api/v2/projects/${props.project.id}/tasks`, { operation, inputs })
    // Do not wait for the next global poll before showing the task.  This is
    // especially important for one-asset regeneration, whose modal closes
    // immediately after submission.
    taskStore.merge(task)
    taskStore.drawerOpen = true
    emit('reload')
    return task
  } catch (e: any) { showError(e?.message || `操作 ${operation} 失败，请重试`) }
  finally { submitting.value = false }
  return null
}

async function waitForTask(taskId: string): Promise<StudioTask | null> {
  const terminal = new Set(['succeeded', 'failed', 'cancelled'])
  const deadline = Date.now() + 10 * 60 * 1000
  while (Date.now() < deadline) {
    const current = taskStore.tasks.get(taskId)
    if (current && terminal.has(current.status)) return current
    await new Promise(resolve => window.setTimeout(resolve, 600))
    await taskStore.refresh().catch(() => undefined)
  }
  return taskStore.tasks.get(taskId) || null
}

function openPrompt(shot: any) {
  selectedShot.value = shot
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
  } catch (e: any) { showError(e?.message || '保存结构化修改失败') }
  finally { submitting.value = false }
}

async function uploadShotKeyframe(file: File) {
  if (!selectedShot.value) return
  submitting.value = true
  try {
    const fd = new FormData()
    fd.append('file', file)
    await api(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/keyframes`, {
      method: 'POST', body: fd,
    })
    emit('reload')
  } finally { submitting.value = false }
}

async function removeShotKeyframe(index: number) {
  if (!selectedShot.value) return
  const kfs = [...(selectedShot.value.keyframes || [])]
  kfs.splice(index, 1)
  submitting.value = true
  try {
    await post(`/api/v2/projects/${props.project.id}/shots/${selectedShot.value.id}/edit`, {
      keyframes: kfs,
    })
    emit('reload')
  } finally { submitting.value = false }
}

function anchorKeyframeUrl(shot: any) {
  const version = shot?.anchor_keyframe?.version || shot?.anchor_keyframe?.cache_key || ''
  return `/api/v2/projects/${props.project.id}/shots/${shot.id}/anchor-keyframe?v=${encodeURIComponent(version)}`
}

function anchorCandidateUrl(shot: any, candidate: any) {
  return `/api/v2/projects/${props.project.id}/shots/${shot.id}/anchor-keyframe?version=${encodeURIComponent(candidate.cache_key)}&v=${encodeURIComponent(candidate.version || '')}`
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
  } catch (e: any) { showError(e?.message || '切换锚点候选失败') }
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
  } catch (e: any) { showError(e?.message || '无法加载生成请求快照') }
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
      assetReferenceIds.value = (data?.selected_reference_ids || []).slice(0, data?.max_reference_images || 4)
    })
    .catch((e: any) => { showError(e?.message || '无法加载资产生成请求') })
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
  } catch (e: any) { showError(e?.message || '切换版本失败') }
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
  } catch (e: any) { showError(e?.message || '删除版本失败') }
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
    })
    taskStore.merge(task)
    taskStore.drawerOpen = true
    assetPromptOpen.value = false
    emit('reload')
  } catch (e: any) { showError(e?.message || '重新生成资产失败') }
  finally { submitting.value = false }
}

function dateLabel(ts: number | string) {
  const timestamp = Number(ts)
  if (!timestamp) return ''
  return new Date(timestamp * 1000).toLocaleString('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

watch(() => props.project, () => {
  if (!resolutionTouched.value) outputResolution.value = projectResolution()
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
}, { deep: true, immediate: true })
</script>

<template>
  <div class="story-workspace">
    <!-- Error Toast -->
    <Transition name="toast">
      <div v-if="errorMsg" class="error-toast" @click="errorMsg = ''">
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
            <button class="secondary" :disabled="submitting || !resolutionDirty" @click="saveOutputResolution">
              {{ submitting ? '保存中…' : resolutionDirty ? '应用分辨率' : '已应用' }}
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
          <p>确认每个角色和场景的视觉设定。点击卡片可查看和修改生成提示词。</p>
        </div>
        <button class="primary generate-all-btn" :disabled="submitting || !!activeTask" @click="createTask('asset.generate',{kind:'all'})">
          {{ submitting ? '⏳ 正在提交…' : '⚡ 一键生成全部资产' }}
        </button>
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
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'character')" :alt="item.name">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="assetStatus(item).className">{{ assetStatus(item).label }}</span>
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
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'location')" :alt="item.name">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="assetStatus(item).className">{{ assetStatus(item).label }}</span>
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
                <img v-if="item.asset?.file || item.asset?.local" :src="worldImage(item, 'prop')" :alt="item.name">
                <div class="world-placeholder" v-else><span>待生成</span></div>
                <span class="asset-status" :class="assetStatus(item).className">{{ assetStatus(item).label }}</span>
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

        <div v-if="!bible.characters?.length && !bible.locations?.length && !bible.props?.length" class="empty">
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
          <button class="secondary" :disabled="submitting || !!activeTask" @click="createTask('shots.plan',{shot_ids:[],force:false})">
            {{ shots.length ? '重新规划分镜' : '规划分镜' }}
          </button>
        </div>
      </div>

      <!-- One-click generate at TOP -->
      <div v-if="shots.length" class="batch-generate-top panel">
        <div class="batch-info">
          <b>⚡ 两阶段生成</b>
          <small>先用低清版快速检查提示词和动作，确认后再生成正式高清版。低清版不会进入最终时间线。</small>
        </div>
        <div class="batch-quality-actions">
          <button class="secondary" :disabled="submitting || !!activeTask" @click="createTask('shots.generate',{shot_ids:[],force:true,quality:'draft'})">
            {{ submitting ? '⏳ 正在提交…' : '⚡ 快速调试版（低清）' }}
          </button>
          <button class="primary" :disabled="submitting || !!activeTask" @click="createTask('shots.generate',{shot_ids:[],force:false,quality:'final'})">
            {{ submitting ? '⏳ 正在提交…' : '🎬 生成正式版（高清）' }}
          </button>
        </div>
      </div>

      <div v-if="!shots.length" class="empty">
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
              <span>{{ shot.status==='running' ? '⏳ 处理中' : shot.status==='failed' || shot.status==='error' ? '❌ 失败' : shot.status==='stale' ? '⚠ 需重新生成' : '🎬 未生成' }}</span>
            </div>
          </div>
          <div class="shot-copy">
            <div class="shot-head">
              <div class="shot-tags">
                <span class="status-chip" :class="shotStatusClass(shot.status)">{{ shot.status==='stale' ? '需重新生成' : shot.status || 'pending' }}</span>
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
              <span v-for="line in shot.dialogue" :key="line.line_no" class="dialogue-line">
                {{ bible.characters?.find((x:any)=>x.id===line.speaker_id)?.name }}："{{ line.text }}"
              </span>
            </p>
            <div class="shot-prompt-box">
              <span class="prompt-label">提示词</span>
              <p class="prompt-preview">{{ shot.prompt_zh || shot.prompt || '提示词将在生成前建立' }}</p>
            </div>
            <div class="shot-actions">
              <button class="secondary" @click="openRequest(shot)">📋 查看请求</button>
              <button class="primary" :disabled="!!activeTask" @click="openPrompt(shot)">✎ 编辑分镜</button>
              <button v-if="videoFor(shot.id) || shot.status==='stale'" class="secondary regen-btn" :disabled="submitting || !!activeTask" @click="openPrompt(shot)">🔄 重新生成</button>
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
          <button v-if="finalShotVideos.length && !finalTask" class="primary" :disabled="submitting || !!activeTask" @click="createTask('timeline.render',{})">
            {{ submitting ? '⏳ 合成中…' : '🎞️ 合成成片' }}
          </button>
        </div>
      </div>

      <!-- Final video player -->
      <div v-if="finalTask" class="final-player panel">
        <div class="final-video-wrap">
          <video :src="finalTask.result.url" controls autoplay/>
        </div>
        <div class="final-info">
          <div class="final-meta">
            <b>{{ finalTask.result.preview ? '📺 代理预览' : '🎬 最终成片' }}</b>
            <span class="status-chip status-ok">渲染完成</span>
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
      <div v-else class="empty">
        <span>▶</span><b>还没有片段或成片</b><small>请先在「分镜」中生成镜头视频。</small>
        <button v-if="shots.length" class="secondary" @click="stage = 'shots'">前往分镜 →</button>
      </div>
    </section>

    <!-- ==================== SHOT EDITOR MODAL ==================== -->
    <div v-if="promptOpen && selectedShot" class="modal-wrap" @click.self="promptOpen=false" @keydown.esc="promptOpen=false">
      <section class="shot-editor dialog-wide">
        <header class="modal-header">
          <div>
            <span class="eyebrow">SHOT EDITOR · 镜头编辑器</span>
            <h2><span class="shot-header-id">{{ selectedShot.id }}</span> · {{ selectedShot.action || '分镜编辑' }}</h2>
            <div class="shot-status-line">
              <span class="status-chip" :class="shotStatusClass(selectedShot.status)">{{ selectedShot.status || '待生成' }}</span>
              <span>{{ selectedShot.duration || '—' }} 秒</span>
              <span>{{ selectedShot.camera || '未指定机位' }}</span>
            </div>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" aria-label="关闭" @click="promptOpen=false">×</button>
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
              <span class="field-label">{{ f }}</span>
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
                        class="anchor-candidate" @click="selectAnchorCandidate(candidate)">
                  <img :src="anchorCandidateUrl(selectedShot, candidate)">
                </button>
              </div>
            </div>
          </div>
          <div class="shot-refs-grid">
            <div v-for="(kf,i) in (selectedShot.keyframes || [])" :key="i" class="shot-ref-thumb">
              <img :src="kf.url || kf">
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
      </section>
    </div>

    <!-- ==================== REQUEST VIEWER MODAL ==================== -->
    <div v-if="requestOpen" class="modal-wrap" @click.self="requestOpen=false" @keydown.esc="requestOpen=false">
      <section class="request-viewer dialog-wide">
        <header class="modal-header">
          <div>
            <span class="eyebrow">GENERATION AUDIT</span>
            <h2>{{ selectedShotId }} · 完整生成请求</h2>
            <p>展示模型实际接收的提示词、参数、参考图和 ComfyUI 请求。</p>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" @click="requestOpen=false">×</button>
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
            <p class="request-help">这些 Production Bible 参考图用于生成当前 I2V 首帧锚点；视频模型最终只接收合成后的这一张首帧。</p>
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
    <div v-if="assetPromptOpen && selectedAsset" class="modal-wrap" @click.self="assetPromptOpen=false" @keydown.esc="assetPromptOpen=false">
      <section class="asset-prompt-editor dialog-wide">
        <header class="modal-header">
          <div>
            <span class="eyebrow">ASSET GENERATION</span>
            <h2>{{ selectedAsset.name }} · 定妆 / 定景提示词</h2>
            <p>修改只影响当前资产。新图片生成成功前，系统保留现有图片。</p>
          </div>
          <div class="modal-header-actions">
            <span class="esc-hint">Esc 关闭</span>
            <button class="dialog-close" @click="assetPromptOpen=false">×</button>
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
                    <span>{{ dateLabel(Number(version.created_at || version.version)) }}</span>
                  </a>
                  <div class="asset-version-actions">
                    <button v-if="!isCurrentAssetVersion(version)" class="text-btn" @click="selectAssetVersion(version)">设为当前</button>
                    <span v-else class="version-current-tag">当前</span>
                    <button class="text-btn danger" @click="deleteAssetVersion(version)">删除</button>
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
                <span class="ref-count">{{ assetReferenceIds.length }} / {{ assetRequestData.max_reference_images }}</span>
              </div>
              <div class="asset-reference-grid">
                <label v-for="reference in assetRequestData.available_references" :key="reference.id" class="asset-reference-option">
                  <input v-model="assetReferenceIds" type="checkbox" :value="reference.id" :disabled="!assetReferenceIds.includes(reference.id) && assetReferenceIds.length >= assetRequestData.max_reference_images">
                  <img :src="reference.url">
                  <span>{{ reference.name || reference.role }}</span>
                </label>
              </div>
              <p class="reference-protocol-note">选择参考图后，系统会将图片文件真实提交给模型。</p>
            </div>

            <label class="prompt-editor-label">完整图片生成提示词
              <textarea v-model="assetPromptDraft" rows="18"/>
            </label>

            <button class="primary wide" :disabled="submitting || !assetPromptDraft.trim()" @click="regenerateAsset">
              {{ submitting ? '⏳ 正在提交…' : `🔄 使用 ${assetReferenceIds.length} 张参考图重新生成` }}
            </button>
          </div>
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
.final-video-wrap { background: #000; border-radius: 10px; overflow: hidden; }
.final-video-wrap video { width: 100%; max-height: 65vh; display: block; }
.final-info { display: flex; justify-content: space-between; align-items: center; padding: .85rem .25rem 0; }
.final-meta { display: flex; align-items: center; gap: .6rem; }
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
.anchor-candidate img { display: block; width: 120px; aspect-ratio: 16/9; object-fit: cover; }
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
