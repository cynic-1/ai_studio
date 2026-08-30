<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, del, errorMessage, post } from '../api'
import { projectStatusLabel } from '../labels'
import type { Project, ProjectKind } from '../types'

const router = useRouter()
const projects = ref<Project[]>([])
const loading = ref(true)
const readiness = ref<any>(null)
const dialog = ref<{kind: ProjectKind; title: string} | null>(null)
const projectName = ref('')
const creating = ref(false)
const error = ref('')
const loadError = ref('')
const deleteTarget = ref<Project | null>(null)
const deleteError = ref('')
const deleting = ref(false)

const templates: Array<{kind: ProjectKind; icon: string; title: string; kicker: string; desc: string; result: string}> = [
  { kind: 'single_clip', icon: '✦', title: '从文字创作镜头', kicker: 'TEXT TO VIDEO', desc: '描述画面、动作、对白与声音，生成 5–15 秒完整镜头。', result: '适合广告、氛围片、创意试镜' },
  { kind: 'reference', icon: '◈', title: '用参考素材创作', kicker: 'CONSISTENT VIDEO', desc: '上传人物、场景、首尾帧或视频，让角色和视觉保持一致。', result: '适合角色演绎、产品与风格复刻' },
  { kind: 'story', icon: '▤', title: '从故事制作成片', kicker: 'STORY TO FILM', desc: '从小说或故事开始，完成剧本、资产、分镜、逐镜生成和合成。', result: '适合漫剧、短片与连续剧集' },
  { kind: 'continuation', icon: '↝', title: '从成片继续创作', kicker: 'CONTINUE A FILM', desc: '上传已有镜头或成片作为参考素材，顺着它继续生成后续画面。', result: '适合续集、扩写与多版本探索' },
]

const regularProjects = computed(() => projects.value.filter(x => x.kind !== 'library'))
const library = computed(() => projects.value.find(x => x.kind === 'library'))

function coverIsVideo(project: Project) {
  return Boolean(project.cover_url && project.cover_mime_type?.startsWith('video/'))
}
function coverIsImage(project: Project) {
  return Boolean(project.cover_url && project.cover_mime_type?.startsWith('image/'))
}
/** CSS url() is not HTML: a cover URL containing ) or a quote would break out
 * of the declaration. Quote-escape it even though the value is server-made. */
function cssUrl(value: string) {
  return `url("${value.replace(/[\\"'()\s]/g, (c) => '\\' + c)}")`
}
function coverStyle(project: Project) {
  return project.cover_url && !project.cover_mime_type
    ? { backgroundImage: cssUrl(project.cover_url) }
    : {}
}
function dateLabel(seconds: number) {
  const value = Number(seconds)
  if (!Number.isFinite(value) || value <= 0) return ''
  return new Date(value * 1000).toLocaleDateString()
}

async function load() {
  loading.value = true; loadError.value = ''
  try {
    const [p, r] = await Promise.all([api<{projects: Project[]}>('/api/v2/projects'), api('/api/v2/readiness')])
    projects.value = p.projects; readiness.value = r
  } catch (e) {
    loadError.value = errorMessage(e) || '无法读取作品列表'
  } finally { loading.value = false }
}
function openCreate(template: typeof templates[number]) {
  dialog.value = { kind: template.kind, title: template.title }
  projectName.value = template.kind === 'story' ? '我的新影片' : '未命名作品'
  error.value = ''
}
async function create() {
  if (!dialog.value) return
  creating.value = true; error.value = ''
  try {
    const project = await post<Project>('/api/v2/projects', { name: projectName.value, kind: dialog.value.kind, template: dialog.value.kind })
    router.push(`/projects/${project.id}`)
  } catch (e) { error.value = errorMessage(e) || '创建失败' }
  finally { creating.value = false }
}
async function removeProject() {
  if (!deleteTarget.value) return
  deleting.value = true; deleteError.value = ''
  try {
    await del(`/api/v2/projects/${deleteTarget.value.id}`)
    projects.value = projects.value.filter(x => x.id !== deleteTarget.value?.id)
    deleteTarget.value = null
  } catch (e) { deleteError.value = errorMessage(e) || '删除失败' }
  finally { deleting.value = false }
}
onMounted(load)
</script>

<template>
  <div class="page dashboard">
    <section class="hero">
      <div><span class="eyebrow">CREATE A NEW FILM</span><h1>今天，想创作什么？</h1><p>选择结果，而不是选择模型。系统会根据素材自动安排正确的视频流程。</p></div>
      <div v-if="readiness" class="readiness" :class="{blocked: !readiness.ready}">
        <span class="live-dot" :class="{active: readiness.ready}" />
        <div><b>{{ readiness.ready ? '视频引擎已就绪' : '视频引擎未就绪' }}</b><small>{{ readiness.ready ? '可以开始生成视频' : readiness.services.video.message }}</small></div>
      </div>
    </section>
    <section class="template-grid">
      <button v-for="template in templates" :key="template.kind" class="template-card" @click="openCreate(template)">
        <div class="template-icon">{{ template.icon }}</div><span class="eyebrow">{{ template.kicker }}</span>
        <h2>{{ template.title }}</h2><p>{{ template.desc }}</p><small>{{ template.result }}</small><span class="card-arrow">→</span>
      </button>
    </section>
    <div v-if="loadError" class="workspace-error"><b>作品列表加载失败</b><span>{{ loadError }}</span><button class="secondary" @click="load">重试</button></div>
    <section class="project-section">
      <div class="section-head"><div><span class="eyebrow">YOUR WORK</span><h2>最近作品</h2></div><button v-if="library" class="secondary" @click="router.push(`/projects/${library.id}`)">历史素材库</button></div>
      <div v-if="loading" class="project-grid"><div v-for="n in 3" :key="n" class="project-card skeleton" /></div>
      <div v-else-if="!regularProjects.length" class="empty"><span>◇</span><b>还没有作品</b><small>从上面的创作模板开始，第一支影片会出现在这里。</small></div>
      <div v-else class="project-grid">
        <article v-for="project in regularProjects" :key="project.id" class="project-card">
          <button class="project-open" @click="router.push(`/projects/${project.id}`)"><div class="project-cover" :style="coverStyle(project)">
            <video v-if="coverIsVideo(project)" :src="project.cover_url || ''" muted preload="metadata" playsinline />
            <img v-else-if="coverIsImage(project)" :src="project.cover_url || ''" alt="" @error="($event.target as HTMLImageElement).style.display = 'none'" />
            <span v-else-if="!project.cover_url">{{ project.kind === 'story' ? '▤' : project.kind === 'reference' ? '◈' : '✦' }}</span>
            <div v-if="project.active_task" class="cover-status"><span class="spinner" />{{ project.active_task.message }}</div>
          </div>
          <div class="project-meta"><b>{{ project.name }}</b><span>{{ dateLabel(project.updated_at) }} · {{ projectStatusLabel(project.status) }}</span></div></button>
          <button class="project-delete" title="删除作品" aria-label="删除作品" @click="deleteTarget=project">删除</button>
        </article>
      </div>
    </section>
    <div v-if="dialog" class="modal-wrap" @click.self="dialog=null">
      <form class="dialog" @submit.prevent="create"><button type="button" class="dialog-close" @click="dialog=null">×</button>
        <span class="eyebrow">NEW PROJECT</span><h2>{{ dialog.title }}</h2><p>先为作品命名，画幅、风格和模型参数可以进入项目后调整。</p>
        <label>作品名称<input v-model="projectName" autofocus maxlength="120"></label>
        <div v-if="error" class="inline-error">{{ error }}</div>
        <button class="primary wide" :disabled="creating || !projectName.trim()">{{ creating ? '正在创建…' : '创建并开始' }}</button>
      </form>
    </div>
    <div v-if="deleteTarget" class="modal-wrap" @click.self="deleteTarget=null"><section class="dialog"><button class="dialog-close" @click="deleteTarget=null">×</button><span class="eyebrow">DELETE PROJECT</span><h2>删除“{{ deleteTarget.name }}”？</h2><p>作品会立即从列表移除。当前采用可恢复删除，不会立刻清空原始视频和素材文件；有后台任务时系统会阻止删除。</p><div v-if="deleteError" class="inline-error" role="alert">{{ deleteError }}</div><div class="dialog-actions"><button class="secondary" @click="deleteTarget=null">取消</button><button class="danger-btn" :disabled="deleting" @click="removeProject">{{ deleting ? '正在删除…' : '确认删除作品' }}</button></div></section></div>
  </div>
</template>
