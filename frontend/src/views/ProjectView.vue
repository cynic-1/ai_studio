<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, patch, post } from '../api'
import StoryWorkspace from '../components/StoryWorkspace.vue'
import { useTaskStore } from '../stores/tasks'
import type { Asset, Project, StudioTask, Timeline } from '../types'

const route = useRoute()
const router = useRouter()
const taskStore = useTaskStore()
const project = ref<Project | null>(null)
const loading = ref(true)
const tab = ref('create')
const error = ref('')
const prompt = ref('')
const duration = ref(5)
const resolution = ref('1152x640')
const steps = ref(20)
const seed = ref('random')
const uploading = ref(false)
const uploadKind = ref('reference')
const h3Capabilities = ref<Record<string, any> | null>(null)
const savingTimeline = ref(false)
const submitting = ref(false)
const initialized = ref(false)
let refreshTimer = 0

const projectId = computed(() => String(route.params.id))
const isStory = computed(() => project.value?.kind === 'story')
const assets = computed(() => project.value?.assets || [])
const videos = computed(() => assets.value.filter(x => x.mime_type.startsWith('video/')))
const audios = computed(() => assets.value.filter(x => x.mime_type.startsWith('audio/') && x.kind !== 'reference_audio'))
const subtitles = computed(() => assets.value.filter(x => x.kind === 'subtitle'))
const timeline = computed(() => project.value?.timeline)
const firstFrame = computed(() => assets.value.find(x => x.kind === 'first_frame'))
const lastFrame = computed(() => assets.value.find(x => x.kind === 'last_frame'))
const referenceAssets = computed(() => assets.value.filter(x => ['reference','character','location','prop','reference_audio'].includes(x.kind)))
const referenceImages = computed(() => referenceAssets.value.filter(x => x.mime_type.startsWith('image/')))
const referenceVideos = computed(() => referenceAssets.value.filter(x => x.mime_type.startsWith('video/')))
const referenceAudios = computed(() => referenceAssets.value.filter(x => x.kind === 'reference_audio' && x.mime_type.startsWith('audio/')))
const projectTasks = computed(() => taskStore.ordered.filter(x => x.project_id === projectId.value))
const activeTask = computed(() => projectTasks.value.find(x => !['succeeded','failed','cancelled'].includes(x.status)))
const optimized = computed(() => projectTasks.value.find(x => x.operation === 'prompt.optimize' && x.status === 'succeeded' && x.result?.enhanced))
const latestOutput = computed(() => projectTasks.value.find(x => x.result?.url && x.status === 'succeeded'))
const modeLabel = computed(() => {
  const mode = inferredMode()
  const spec = h3Capabilities.value?.modes?.[mode]
  return spec ? `${spec.official_name} · ${spec.label}` : mode.toUpperCase()
})
const durationMin = computed(() => Number(h3Capabilities.value?.duration?.min_seconds || 4))
const durationMax = computed(() => Number(h3Capabilities.value?.duration?.max_seconds || 15))
const uploadAccept = computed(() => {
  if (uploadKind.value === 'first_frame' || uploadKind.value === 'last_frame') return 'image/*'
  if (uploadKind.value === 'reference_audio' || uploadKind.value === 'audio') return 'audio/*'
  return 'image/*,video/*,audio/*'
})
const uploadHint = computed(() => {
  if (uploadKind.value === 'first_frame' || uploadKind.value === 'last_frame') return '仅接受图片'
  if (uploadKind.value === 'reference_audio' || uploadKind.value === 'audio') return '仅接受音频'
  return '可选择图片、视频或音频'
})
const preflightIssues = computed(() => {
  const issues: string[] = []
  const limits = h3Capabilities.value?.reference_limits || {max_images:9,max_videos:3,max_audios:3,max_files:12}
  const hasKeyframes = !!firstFrame.value || !!lastFrame.value
  if (hasKeyframes && referenceAssets.value.length) issues.push('首/尾帧不能与全能参考素材混用')
  if (inferredMode() === 'r2v' && !referenceImages.value.length && !referenceVideos.value.length) issues.push('不能只用参考音频，请至少加入一张图或一个视频')
  if (referenceImages.value.length > limits.max_images) issues.push(`参考图片最多 ${limits.max_images} 张`)
  if (referenceVideos.value.length > limits.max_videos) issues.push(`参考视频最多 ${limits.max_videos} 个`)
  if (referenceAudios.value.length > limits.max_audios) issues.push(`参考音频最多 ${limits.max_audios} 个`)
  if (referenceAssets.value.length > limits.max_files) issues.push(`参考文件合计最多 ${limits.max_files} 个`)
  if (duration.value < durationMin.value || duration.value > durationMax.value) issues.push(`时长必须在 ${durationMin.value}–${durationMax.value} 秒`)
  const engineMissing = [...referenceAssets.value, firstFrame.value, lastFrame.value].filter(Boolean).filter((x:any) => !x.metadata?.comfy_ref)
  if (engineMissing.length) issues.push(`${engineMissing.length} 个素材尚未被视频引擎接收`)
  return issues
})

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    project.value = await api<Project>(`/api/v2/projects/${projectId.value}`)
    if (!h3Capabilities.value) h3Capabilities.value = await api<Record<string, any>>('/api/v2/h3/capabilities')
    if (project.value.timeline) {
      project.value.timeline.bgm ||= {}
      project.value.timeline.subtitle ||= {}
      project.value.timeline.export ||= {}
      project.value.timeline.clips ||= []
    }
    // 只在首次加载时把项目默认值填到表单；后续轮询/静默刷新不覆盖用户正在调整的镜头设置。
    if (!initialized.value) {
      const creative = project.value.config?.creative || {}
      const generation = project.value.config?.operations?.h3_generation || {}
      resolution.value = creative.default_resolution || resolution.value
      duration.value = Math.min(durationMax.value, Math.max(durationMin.value, Number(creative.default_duration || duration.value)))
      steps.value = Number(generation.default_steps || steps.value)
      initialized.value = true
    }
  }
  catch (e: any) {
    // A silent background refresh must not replace a usable workspace with a
    // transient browser/network "Failed to fetch" banner. The next poll and
    // task stream will retry automatically.
    if (!silent) error.value = e?.message === 'Failed to fetch'
      ? '暂时无法连接服务，正在自动重试'
      : e.message
  }
  finally { loading.value = false }
}
async function createTask(operation: string, inputs: Record<string, any>) {
  error.value = ''
  try {
    const task = await post<StudioTask>(`/api/v2/projects/${projectId.value}/tasks`, { operation, inputs, config_overrides: {} })
    taskStore.merge(task); taskStore.drawerOpen = true
  } catch (e: any) { error.value = e.message }
}
async function optimize() {
  if (!prompt.value.trim() || submitting.value) return
  if (preflightIssues.value.length) { error.value = preflightIssues.value.join('；'); return }
  submitting.value = true
  try {
    const mode = inferredMode()
    const promptImages = mode === 'r2v'
      ? referenceImages.value
      : [firstFrame.value, lastFrame.value].filter(Boolean) as Asset[]
    await createTask('prompt.optimize', { mode: inferredMode(), prompt: prompt.value, duration: duration.value,
      ref_images: promptImages.map(x => ({name:x.name,note:x.kind})),
      ref_videos: referenceVideos.value.map(x => ({name:x.name,note:x.kind,use_audio:true})),
      ref_audios: referenceAudios.value.map(x => ({name:x.name,note:x.kind})),
    })
  } finally { submitting.value = false }
}
function applyOptimized() { if (optimized.value) prompt.value = optimized.value.result.enhanced }
function inferredMode() {
  if (firstFrame.value && lastFrame.value) return 'fl2v'
  if (firstFrame.value) return 'i2v'
  if (lastFrame.value) return 'l2v'
  if (referenceAssets.value.length) return 'r2v'
  return project.value?.kind === 'reference' ? 'r2v' : 't2v'
}
async function generate() {
  if (!prompt.value.trim() || submitting.value) { error.value = error.value || '请先描述想要的画面'; return }
  if (preflightIssues.value.length) { error.value = preflightIssues.value.join('；'); return }
  submitting.value = true
  try {
    const [width, height] = resolution.value.split('x').map(Number)
    await createTask('video.generate', {
      mode: inferredMode(), prompt: prompt.value, width, height, duration: duration.value, steps: steps.value,
      seed: seed.value || 'random', first_frame: firstFrame.value?.metadata.comfy_ref, last_frame: lastFrame.value?.metadata.comfy_ref,
      ref_images: referenceImages.value.map(x => x.metadata.comfy_ref).filter(Boolean),
      ref_videos: referenceVideos.value.map(x => ({file:x.metadata.comfy_ref,use_audio:true})).filter(x=>x.file),
      ref_audios: referenceAudios.value.map(x => ({file:x.metadata.comfy_ref})).filter(x=>x.file),
      ref_image_size: 'match',
    })
  } finally { submitting.value = false }
}
async function upload(event: Event) {
  const input = event.target as HTMLInputElement
  if (!input.files?.length) return
  uploading.value = true; error.value = ''
  try {
    for (const file of [...input.files]) {
      const data = new FormData(); data.append('file', file); data.append('kind', uploadKind.value)
      await api(`/api/v2/projects/${projectId.value}/assets`, { method: 'POST', body: data })
    }
    await load(true)
  } catch (e: any) { error.value = e.message }
  finally { uploading.value = false; input.value = '' }
}
async function saveTimeline() {
  if (!timeline.value) return
  savingTimeline.value = true
  try {
    project.value!.timeline = await patch<Timeline>(`/api/v2/projects/${projectId.value}/timeline`, timeline.value)
  } catch (e: any) { error.value = e.message }
  finally { savingTimeline.value = false }
}
function moveClip(index: number, delta: number) {
  const clips = timeline.value?.clips
  if (!clips) return
  const target = index + delta
  if (target < 0 || target >= clips.length) return
  ;[clips[index], clips[target]] = [clips[target], clips[index]]
}
function assetFor(id: string) { return assets.value.find(x => x.id === id) }
async function rename() {
  const name = window.prompt('作品名称', project.value?.name || '')
  if (name?.trim()) { project.value = {...project.value!, ...(await patch<Project>(`/api/v2/projects/${projectId.value}`, {name}))} }
}
onMounted(async () => {
  await load()
  // App 挂载时可能还未完成会话恢复；这里兜底确保任务状态流和轮询一定启动。
  if (!taskStore.connected && !taskStore.stream) {
    taskStore.connect()
  } else {
    await taskStore.refresh()
  }
  refreshTimer = window.setInterval(() => load(true), 6000)
})
onBeforeUnmount(() => clearInterval(refreshTimer))
watch(() => taskStore.ordered.map(x => `${x.id}:${x.status}`).join('|'), () => {
  if (projectTasks.value.some(x => x.status === 'succeeded')) load(true)
})
</script>

<template>
  <div v-if="loading" class="page"><div class="workspace-skeleton skeleton" /></div>
  <div v-else-if="project" class="project-workspace">
    <header class="project-header">
      <button class="back-btn" @click="router.push('/')">← 作品</button>
      <div class="project-identity"><span class="eyebrow">{{ project.kind.replace('_',' ') }}</span><h1 @dblclick="rename">{{ project.name }}</h1></div>
      <div class="project-status"><span v-if="activeTask" class="status-chip active"><i class="spinner" />{{ activeTask.message }}</span><span v-else class="status-chip">{{ project.status }}</span></div>
    </header>
    <nav class="workspace-tabs">
      <button :class="{active:tab==='create'}" @click="tab='create'">创作</button>
      <button :class="{active:tab==='assets'}" @click="tab='assets'">素材 <span>{{ assets.length }}</span></button>
      <button :class="{active:tab==='timeline'}" @click="tab='timeline'">时间线 <span>{{ timeline?.clips?.length || 0 }}</span></button>
      <button :class="{active:tab==='output'}" @click="tab='output'">成片</button>
    </nav>
    <div v-if="error" class="workspace-error"><b>暂时无法继续</b><span>{{ error }}</span><button @click="error=''">×</button></div>

    <section v-if="tab==='create' && !isStory" class="creation-layout">
      <div class="creation-main">
        <div class="panel brief-panel"><div class="panel-title"><div><span class="eyebrow">CREATIVE BRIEF</span><h2>描述你想看到的镜头</h2></div><span class="mode-badge">系统已选择：{{ modeLabel }}</span></div>
          <textarea v-model="prompt" class="creative-input" rows="9" placeholder="例如：雨夜便利店，穿黄色雨衣的女孩推门进来，对店员说“来一杯热可可”。镜头从全景缓慢推近，玻璃上有雨滴，室内爵士乐与冰柜低鸣交织。" />
          <div v-if="optimized" class="optimized-card"><div><b>AI 已整理为专业镜头描述</b><small>{{ optimized.result.validation?.valid ? '✓ 已通过 H3 官方结构校验' : `⚠ 发现 ${optimized.result.validation?.errors?.length || 0} 个结构问题` }} · {{ optimized.result.engine === 'llm' ? `使用 ${optimized.result.model || '创意助手'}` : '使用规则模板' }}</small></div><button class="secondary" @click="applyOptimized">替换当前描述</button></div>
          <div class="brief-actions"><button class="secondary" :disabled="!prompt.trim() || submitting" @click="optimize">{{ submitting ? '正在整理…' : '✦ 让 AI 优化描述' }}</button><span>优化会保留中文对白，并补全镜头、声音和连续性。</span></div>
        </div>
        <div class="panel reference-strip"><div class="panel-title"><div><span class="eyebrow">MULTIMODAL REFERENCES</span><h2>H3 参考素材 <small>可选</small></h2></div><div class="upload-control"><select v-model="uploadKind"><option value="reference">人物 / 场景 / 动作参考</option><option value="reference_audio">音色 / 音乐 / 节奏参考</option><option value="first_frame">首帧</option><option value="last_frame">尾帧</option></select><label class="secondary upload-btn" :title="uploadHint">{{ uploading ? '上传中…' : '添加素材' }}<input type="file" :accept="uploadAccept" multiple hidden @change="upload"></label></div><small class="upload-hint">{{ uploadHint }}</small></div>
          <div v-if="!assets.length" class="drop-empty"><span>＋</span><div><b>没有参考也可以生成</b><small>加入人物、场景或关键帧后，系统会自动切换为一致性创作。</small></div></div>
          <div v-else class="asset-row"><article v-for="asset in assets.slice(0,8)" :key="asset.id" class="asset-mini"><video v-if="asset.mime_type.startsWith('video/')" :src="asset.url" muted /><img v-else-if="asset.mime_type.startsWith('image/')" :src="asset.url"><span>{{ asset.kind }}</span><b>{{ asset.name }}</b></article><button class="asset-more" @click="tab='assets'">查看全部</button></div>
        </div>
      </div>
      <aside class="inspector panel"><span class="eyebrow">SHOT SETTINGS</span><h2>镜头设置</h2>
        <label>画幅与分辨率<select v-model="resolution"><option value="1152x640">电影横屏 · 1152×640</option><option value="1920x1080">高清横屏 · 1920×1080</option><option value="720x1280">竖屏短视频 · 720×1280</option><option value="864x480">快速预览 · 864×480</option></select></label>
        <label>镜头时长 <b>{{ duration }} 秒</b><input v-model.number="duration" type="range" :min="durationMin" :max="durationMax"></label>
        <details class="advanced"><summary>高级参数</summary><label>采样步数<input v-model.number="steps" type="number" min="1" max="100"></label><label>随机种子<input v-model="seed"></label><p>除非需要复现画面，否则保持 random。</p></details>
        <div class="preflight"><b>{{ preflightIssues.length ? '需要处理后才能生成' : 'H3 提交检查已通过' }}</b><ul v-if="preflightIssues.length"><li v-for="issue in preflightIssues" :key="issue">{{ issue }}</li></ul><ul v-else><li>{{ modeLabel }}，时长 {{ duration }} 秒</li><li>参考图 {{ referenceImages.length }}/9 · 视频 {{ referenceVideos.length }}/3 · 音频 {{ referenceAudios.length }}/3</li><li>生成时会保存完整请求与参考素材关系</li></ul></div>
        <button class="primary generate" :disabled="!!activeTask || submitting || !prompt.trim() || !!preflightIssues.length" @click="generate">{{ activeTask ? '项目正在处理中' : submitting ? '正在提交…' : preflightIssues.length ? '请先修正素材组合' : '生成这个镜头' }}</button><small class="leave-note">提交后可以离开页面，任务会在后台继续。</small>
      </aside>
    </section>

    <div v-if="tab==='create' && isStory" class="story-workspace-wrap"><StoryWorkspace :project="project" :active-task="activeTask" @reload="load(true)" /></div>

    <section v-if="tab==='assets'" class="asset-library page-inner"><div class="section-head"><div><span class="eyebrow">PROJECT MEDIA</span><h2>项目素材</h2></div><div class="upload-control"><select v-model="uploadKind"><option value="reference">H3 图片 / 视频参考</option><option value="reference_audio">H3 音频参考</option><option value="first_frame">首帧</option><option value="last_frame">尾帧</option><option value="audio">时间线音乐 / 声音</option></select><label class="primary upload-btn" :title="uploadHint">添加素材<input type="file" :accept="uploadAccept" multiple hidden @change="upload"></label></div></div>
      <div v-if="!assets.length" class="empty"><span>＋</span><b>项目里还没有素材</b><small>上传人物、场景、关键帧、视频或声音。</small></div>
      <div v-else class="asset-grid"><article v-for="asset in assets" :key="asset.id"><div class="asset-preview"><video v-if="asset.mime_type.startsWith('video/')" :src="asset.url" controls preload="metadata"/><img v-else-if="asset.mime_type.startsWith('image/')" :src="asset.url"><div v-else class="file-icon">♫</div></div><span class="status-chip">{{ asset.kind }}</span><b>{{ asset.name }}</b><small v-if="asset.metadata.upload_warning" class="warn">{{ asset.metadata.upload_warning }}</small></article></div>
    </section>

    <section v-if="tab==='timeline'" class="timeline-page page-inner"><div class="section-head"><div><span class="eyebrow">EDIT & ASSEMBLE</span><h2>镜头时间线</h2><p>拖动顺序前可使用箭头调整；修改采用版本保护，不会覆盖其他页面。</p></div><button class="primary" :disabled="savingTimeline" @click="saveTimeline">{{ savingTimeline ? '保存中…' : '保存时间线' }}</button></div>
      <div v-if="!timeline?.clips?.length" class="empty"><span>▱</span><b>时间线上还没有镜头</b><small>生成镜头后会自动加入；历史素材也可以在后续版本中添加。</small></div>
      <div v-else class="timeline"><article v-for="(clip,index) in timeline.clips" :key="clip.id" class="timeline-clip"><div class="clip-order">{{ String(index+1).padStart(2,'0') }}</div><video v-if="assetFor(clip.asset_id)" :src="assetFor(clip.asset_id)?.url" muted preload="metadata"/><div class="clip-info"><b>{{ clip.name || assetFor(clip.asset_id)?.name }}</b><small>{{ Number((clip.out || 0) - (clip.in || 0)).toFixed(1) }} 秒</small><div><label>音量 <input v-model.number="clip.gain" type="range" min="0" max="2" step="0.1"></label><label>转场 <select v-model="clip.transition"><option value="cut">直接切换</option><option value="fade">淡化</option><option value="black">黑场</option></select></label></div></div><div class="clip-actions"><button :disabled="index===0" @click="moveClip(index,-1)">←</button><button :disabled="index===timeline.clips.length-1" @click="moveClip(index,1)">→</button></div></article></div>
      <div v-if="timeline?.clips?.length" class="timeline-mix panel">
        <label>背景音乐<select v-model="timeline.bgm.asset_id"><option :value="undefined">不使用背景音乐</option><option v-for="audio in audios" :key="audio.id" :value="audio.id">{{ audio.name }}</option></select></label>
        <label v-if="timeline.bgm?.asset_id">音乐音量 <b>{{ Math.round((timeline.bgm.gain ?? .25) * 100) }}%</b><input v-model.number="timeline.bgm.gain" type="range" min="0" max="1" step="0.05"></label>
        <label class="check-line"><input v-model="timeline.subtitle.enabled" type="checkbox"> 启用字幕</label>
        <label v-if="timeline.subtitle.enabled">字幕文件<select v-model="timeline.subtitle.asset_id"><option :value="undefined">请选择 SRT</option><option v-for="subtitle in subtitles" :key="subtitle.id" :value="subtitle.id">{{ subtitle.name }}</option></select></label>
        <label v-if="timeline.subtitle.enabled" class="check-line"><input v-model="timeline.subtitle.burn_in" type="checkbox"> 烧录到画面</label>
      </div>
      <div v-if="timeline?.clips?.length" class="render-actions"><div><b>代理预览</b><small>低分辨率快速检查节奏与顺序</small><button class="secondary" @click="createTask('timeline.render',{preview:true})">渲染预览</button></div><div><b>最终成片</b><small>按项目画质合成 MP4</small><button class="primary" @click="createTask('timeline.render',{preview:false})">导出成片</button></div></div>
    </section>

    <section v-if="tab==='output'" class="output-page page-inner"><div class="section-head"><div><span class="eyebrow">FINAL OUTPUT</span><h2>预览与导出</h2></div></div>
      <div v-if="latestOutput" class="final-player panel"><video :src="latestOutput.result.url" controls autoplay/><div><b>{{ latestOutput.result.preview ? '时间线代理预览' : '最终成片' }}</b><a class="primary" :href="latestOutput.result.url" download>下载视频</a></div></div>
      <div v-else-if="videos.length" class="output-grid"><article v-for="video in videos" :key="video.id"><video :src="video.url" controls preload="metadata"/><b>{{ video.name }}</b><a class="secondary" :href="video.url" download>下载</a></article></div>
      <div v-else class="empty"><span>▶</span><b>还没有可播放的成片</b><small>完成镜头生成或在时间线中导出后，视频会出现在这里。</small></div>
    </section>
  </div>
  <div v-else class="page"><div class="empty"><span>⚠</span><b>{{ error || '项目加载失败' }}</b><small>请检查项目是否仍存在，或稍后重试。</small><button class="primary" @click="load()">重新加载</button></div></div>
</template>
