<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, post, put } from '../api'

const schema = ref<any>(null)
const config = ref<any>({})
const sources = ref<any>({})
const providers = ref<any[]>([])
const skills = ref<any[]>([])
const markets = ref<any[]>([])
const tab = ref('creative')
const saved = ref('')
const error = ref('')
const advanced = ref(false)
const saving = ref(false)
const providerDefaults = () => ({
  name: '', kind: 'llm', base_url: '', api_key: '', model: '', is_active: true,
  extra: { protocol: 'auto', models_endpoint_path: '/v1/models', reference_endpoint_path: '/v1/images/edits', reference_field: 'image[]', max_reference_images: 8 },
})
const provider = ref<any>(providerDefaults())
const skillKey = ref('')
const marketId = ref<number | null>(null)
const discoveredModels = ref<any[]>([])
const modelsLoading = ref(false)
const llmRouteOperations = [
  { key: 'prompt_rewrite', label: '提示词优化', kind: 'llm' },
  { key: 'drama_bible', label: '故事解析 / Bible', kind: 'llm' },
  { key: 'drama_shots', label: '分镜规划', kind: 'llm' },
  { key: 'zh_shot_improve', label: '单镜 AI 改稿与翻译', kind: 'llm' },
  { key: 'extension_director', label: '续写自动导演', kind: 'llm' },
  { key: 'image_client', label: '人物 / 场景 / 道具出图', kind: 'image' },
]


async function load() {
  const [s, e, p, sk, mk] = await Promise.all([
    api<any>('/api/v2/config/schema'), api<any>('/api/v2/config/effective'), api<any>('/api/v2/providers'),
    api<any>('/api/v2/skills'), api<any>('/api/v2/markets'),
  ])
  schema.value = s; config.value = structuredClone(e.config); sources.value = e.sources; providers.value = p.providers
  skills.value = sk.skills; markets.value = mk.markets
  skillKey.value ||= skills.value[0]?.skill_key || ''
  marketId.value ||= markets.value[0]?.id || null
}
function model(group: string, key: string) {
  config.value[group] ||= {}
  return {
    get value() { return config.value[group][key] },
    set value(value: any) { config.value[group][key] = value },
  }
}
async function save() {
  if (saving.value) return
  saved.value = ''; error.value = ''
  saving.value = true
  try {
    await put('/api/v2/config/profiles', { name: '个人创作默认值', scope: 'user', config: config.value })
    saved.value = '已保存。之后创建的任务会使用新配置，正在运行的任务不受影响。'
  } catch (e: any) { error.value = e.message }
  finally { saving.value = false }
}
function resetProvider() {
  provider.value = providerDefaults()
  discoveredModels.value = []
}
function editProvider(item: any) {
  provider.value = {
    ...providerDefaults(), ...item, api_key: '',
    extra: { ...providerDefaults().extra, ...(item.extra || {}) },
  }
  discoveredModels.value = provider.value.extra.discovered_models || []
}
function providerModels(item: any) {
  const models = item?.extra?.discovered_models
  return Array.isArray(models) ? models : []
}
async function fetchModels() {
  if (modelsLoading.value) return
  modelsLoading.value = true; error.value = ''
  try {
    const result = await post<any>('/api/v2/providers/models', {
      provider_id: provider.value.id || undefined,
      kind: provider.value.kind,
      base_url: provider.value.base_url,
      api_key: provider.value.api_key,
      endpoint_path: provider.value.extra.models_endpoint_path,
    })
    discoveredModels.value = result.models || []
    provider.value.extra.discovered_models = discoveredModels.value
    if (!provider.value.model && discoveredModels.value.length) {
      provider.value.model = discoveredModels.value[0].id
    }
    saved.value = `已获取 ${discoveredModels.value.length} 个可用模型`
  } catch (e: any) { error.value = e.message }
  finally { modelsLoading.value = false }
}
async function saveProvider() {
  try {
    provider.value.extra.discovered_models = discoveredModels.value
    await put('/api/v2/providers', provider.value)
    resetProvider(); await load(); saved.value = 'Provider 已保存'
  } catch (e: any) { error.value = e.message }
}
function routeConfig(operationKey: string) {
  config.value.operations ||= {}
  config.value.operations[operationKey] ||= {}
  return config.value.operations[operationKey]
}
function routeProviders(kind: string) { return providers.value.filter(item => item.kind === kind) }
function routeModels(operationKey: string) {
  const route = routeConfig(operationKey)
  const selected = providers.value.find(item => Number(item.id) === Number(route.provider_id))
  return providerModels(selected)
}
function routeModelsForAdult(operationKey: string) {
  const route = routeConfig(operationKey)
  const selected = providers.value.find(item => Number(item.id) === Number(route.adult_provider_id))
  return providerModels(selected)
}
const currentSkill = () => skills.value.find(x => x.skill_key === skillKey.value)
const currentMarket = () => markets.value.find(x => x.id === marketId.value)
async function saveSkill() {
  const item = currentSkill(); if (!item) return
  try { await put(`/api/v2/skills/${item.skill_key}`, item); saved.value = '提示词 / Skill 已保存'; await load() }
  catch (e: any) { error.value = e.message }
}
async function resetSkill() {
  if (!skillKey.value) return
  try { await post(`/api/v2/skills/${skillKey.value}/reset`); saved.value = '已恢复内置提示词'; await load() }
  catch (e: any) { error.value = e.message }
}
function setJsonField(opKey: string, fieldKey: string, value: string) {
  try {
    config.value.operations[opKey][fieldKey] = JSON.parse(value)
    error.value = ''
  } catch {
    error.value = `“${fieldKey}”不是合法 JSON，请检查逗号、引号和括号。`
  }
}
function poolText(key: string) { return (currentMarket()?.config?.[key] || []).join('\n') }
function setPool(key: string, value: string) {
  const item = currentMarket(); if (!item) return
  item.config ||= {}; item.config[key] = value.split('\n').map(x => x.trim()).filter(Boolean)
}
async function saveMarket() {
  const item = currentMarket(); if (!item) return
  try { await put('/api/v2/markets', item); saved.value = '灵感卡池已保存'; await load() }
  catch (e: any) { error.value = e.message }
}
onMounted(load)
</script>

<template>
  <div class="page settings-page">
    <section class="page-title"><span class="eyebrow">CONFIGURATION</span><h1>创作与系统配置</h1><p>表单显示当前实际生效值。每次任务都会保存配置快照，后续修改不会改变历史作品。</p></section>
    <div v-if="schema" class="settings-layout">
      <aside class="settings-nav">
        <button v-for="group in schema.groups" :key="group.key" :class="{active: tab===group.key}" @click="tab=group.key">{{ group.name }}</button>
        <button :class="{active: tab==='providers'}" @click="tab='providers'">AI Provider</button>
        <button :class="{active: tab==='skills'}" @click="tab='skills'">提示词 / Skill</button>
        <button :class="{active: tab==='markets'}" @click="tab='markets'">灵感卡池</button>
        <button :class="{active: tab==='operations'}" @click="tab='operations'">高级运行参数</button>
      </aside>
      <section class="settings-content panel">
        <template v-for="group in schema.groups" :key="group.key">
          <div v-if="tab===group.key"><span class="eyebrow">{{ group.key }}</span><h2>{{ group.name }}</h2>
            <div class="source-note">当前来源：{{ sources.user ? '个人覆盖' : sources.system ? '系统默认' : '安全内置值' }}</div>
            <div class="form-grid">
              <label v-for="field in group.fields" :key="field.key">{{ field.label }}
                <select v-if="field.widget==='select'" v-model="model(group.key, field.key).value"><option v-for="x in field.options" :key="x">{{ x }}</option></select>
                <span v-else-if="field.widget==='switch'" class="switch-row"><input type="checkbox" v-model="model(group.key, field.key).value"><i />{{ model(group.key, field.key).value ? '已启用' : '已关闭' }}</span>
                <input v-else type="number" v-model.number="model(group.key, field.key).value" :min="field.min" :max="field.max">
                <small v-if="field.unit">单位：{{ field.unit }}</small>
              </label>
            </div>
          </div>
        </template>
        <div v-if="tab==='providers'"><span class="eyebrow">AI CONNECTIONS</span><h2>AI Provider</h2><p>填写 Base URL 和 API Key 后可自动读取模型。密钥不会回传；留空密钥表示保留原值。</p>
          <div class="provider-list"><article v-for="item in providers" :key="item.id" @click="editProvider(item)"><span class="status-chip">{{ item.kind }}</span><b>{{ item.name }}</b><small>{{ item.model || '未填写默认模型' }} · {{ item.is_active ? '当前启用' : '未启用' }} · 点击编辑</small></article></div>
          <form class="provider-form" @submit.prevent="saveProvider"><input v-model="provider.name" placeholder="显示名称" required><select v-model="provider.kind"><option value="llm">LLM / 文本</option><option value="image">图像生成</option></select><select v-if="provider.kind==='llm'" v-model="provider.extra.protocol"><option value="auto">协议：自动识别</option><option value="openai_responses">OpenAI Responses（推荐推理模型）</option><option value="openai_chat_completions">OpenAI Chat Completions</option><option value="anthropic_messages">Anthropic Messages</option></select><input v-model="provider.base_url" placeholder="Base URL，例如 https://api.example.com" required><div class="inline-form"><input v-model="provider.model" placeholder="默认模型 ID"><button class="secondary" type="button" :disabled="modelsLoading || !provider.base_url || (!provider.api_key && !provider.id)" @click="fetchModels">{{ modelsLoading ? '获取中…' : '获取模型列表' }}</button></div><input v-model="provider.api_key" type="password" placeholder="API Key"><div v-if="discoveredModels.length" class="model-options"><small>已发现 {{ discoveredModels.length }} 个模型，可直接选择或输入自定义 ID</small><select v-model="provider.model"><option v-for="item in discoveredModels" :key="item.id" :value="item.id">{{ item.id }}{{ item.owned_by ? ` · ${item.owned_by}` : '' }}</option></select></div><input v-model="provider.extra.models_endpoint_path" placeholder="模型列表端点（默认 /v1/models）"><template v-if="provider.kind==='image'"><input v-model="provider.extra.reference_endpoint_path" placeholder="参考图端点，例如 /v1/images/edits"><input v-model="provider.extra.reference_field" placeholder="参考图字段，例如 image[]"><label>最多参考图片<input v-model.number="provider.extra.max_reference_images" type="number" min="1" max="16"></label></template><div class="toolbar"><button class="secondary" type="button" @click="resetProvider">新建 Provider</button><button class="primary">保存 Provider</button></div></form>
          <section class="route-editor"><div class="section-head"><div><span class="eyebrow">MODEL ROUTING</span><h3>按步骤选择模型</h3><p>为每个步骤分别配置普通模式和成人模式的 Provider / 模型。留空表示使用该类型当前启用 Provider 的默认模型；成人模式留空则回退到普通模式配置。配置会随任务保存快照。</p></div><button class="primary" type="button" @click="save">保存步骤模型配置</button></div><div class="route-list"><article v-for="op in llmRouteOperations" :key="op.key"><b>{{ op.label }}</b><div class="route-modes"><div class="route-mode-group"><small class="route-mode-label">🌟 普通模式</small><select v-model.number="routeConfig(op.key).provider_id"><option :value="null">使用当前启用 Provider</option><option v-for="item in routeProviders(op.kind)" :key="item.id" :value="item.id">{{ item.name }}{{ item.is_active ? ' · 当前启用' : '' }}</option></select><input v-model="routeConfig(op.key).model" :list="`models-${op.key}-normal`" placeholder="模型 ID（留空用 Provider 默认值）"><datalist :id="`models-${op.key}-normal`"><option v-for="item in routeModels(op.key)" :key="item.id" :value="item.id" /></datalist></div><div class="route-mode-group"><small class="route-mode-label">🔞 成人模式</small><select v-model.number="routeConfig(op.key).adult_provider_id"><option :value="null">与普通模式相同</option><option v-for="item in routeProviders(op.kind)" :key="item.id" :value="item.id">{{ item.name }}{{ item.is_active ? ' · 当前启用' : '' }}</option></select><input v-model="routeConfig(op.key).adult_model" :list="`models-${op.key}-adult`" placeholder="模型 ID（留空用成人 Provider 默认值）"><datalist :id="`models-${op.key}-adult`"><option v-for="item in routeModelsForAdult(op.key)" :key="item.id" :value="item.id" /></datalist></div></div></article></div></section>
        </div>
        <div v-if="tab==='skills'"><span class="eyebrow">PROMPT & SKILL</span><h2>提示词与导演规范</h2><p>每项都显示当前实际生效文本；个人覆盖不会影响其他用户。</p>
          <select v-model="skillKey"><option v-for="item in skills" :key="item.skill_key" :value="item.skill_key">{{ item.name }}</option></select>
          <div v-if="currentSkill()" class="skill-editor"><label>System Prompt<textarea v-model="currentSkill().system_prompt" rows="9" /></label><label>User Template<textarea v-model="currentSkill().user_template" rows="8" /></label><label>Guide / 官方参考<textarea v-model="currentSkill().guide_text" rows="12" /></label><label class="check-line"><input v-model="currentSkill().is_active" type="checkbox"> 启用此 Skill</label><div class="toolbar"><button class="secondary" @click="resetSkill">恢复内置</button><button class="primary" @click="saveSkill">保存覆盖</button></div></div>
        </div>
        <div v-if="tab==='markets'"><span class="eyebrow">INSPIRATION DECK</span><h2>灵感卡池</h2><p>每行一张卡，不需要编辑 JSON。灵感试镜会从五类卡片中组合完整镜头。</p>
          <select v-model="marketId"><option v-for="item in markets" :key="item.id" :value="item.id">{{ item.name }}</option></select>
          <div v-if="currentMarket()" class="market-editor"><div class="form-grid"><label>场景卡<textarea :value="poolText('scenes')" rows="7" @input="setPool('scenes',($event.target as HTMLTextAreaElement).value)" /></label><label>事件卡<textarea :value="poolText('events')" rows="7" @input="setPool('events',($event.target as HTMLTextAreaElement).value)" /></label><label>运镜卡<textarea :value="poolText('cameras')" rows="7" @input="setPool('cameras',($event.target as HTMLTextAreaElement).value)" /></label><label>声音卡<textarea :value="poolText('sounds')" rows="7" @input="setPool('sounds',($event.target as HTMLTextAreaElement).value)" /></label><label>音乐卡<textarea :value="poolText('music')" rows="7" @input="setPool('music',($event.target as HTMLTextAreaElement).value)" /></label></div><button class="primary" @click="saveMarket">保存灵感卡池</button></div>
        </div>
        <div v-if="tab==='operations'"><span class="eyebrow">ADVANCED</span><h2>高级运行参数</h2><p>这些参数会影响模型请求、资源占用和故障策略。创作者通常无需修改。</p>
          <label class="advanced-toggle"><input v-model="advanced" type="checkbox">我了解高级参数可能导致任务失败</label>
          <div v-if="advanced" class="operation-list"><details v-for="op in schema.operations" :key="op.key"><summary><b>{{ op.name }}</b><small>{{ op.group }} · {{ op.description }}</small></summary><div class="form-grid"><label v-for="field in op.fields" :key="field.key">{{ field.label }}<input v-if="field.widget==='number'" type="number" v-model.number="config.operations[op.key][field.key]"><span v-else-if="field.widget==='switch'" class="switch-row"><input type="checkbox" v-model="config.operations[op.key][field.key]"><i />{{ config.operations[op.key][field.key] ? '启用' : '关闭' }}</span><textarea v-else-if="['key-value','tags'].includes(field.widget)" :value="JSON.stringify(config.operations[op.key][field.key],null,2)" @change="setJsonField(op.key, field.key, ($event.target as HTMLTextAreaElement).value)"></textarea><input v-else v-model="config.operations[op.key][field.key]"><small>{{ field.help }}</small></label></div></details></div>
        </div>
        <div class="settings-footer"><span v-if="saved" class="save-ok">✓ {{ saved }}</span><span v-if="error" class="inline-error">{{ error }}</span><button v-if="schema.groups.some((group:any)=>group.key===tab) || tab==='operations'" class="primary" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存个人配置' }}</button></div>
      </section>
    </div>
  </div>
</template>
