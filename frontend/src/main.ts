import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router'
import { useSessionStore } from './stores/session'
import './styles.css'

const app = createApp(App)
const pinia = createPinia()
app.use(pinia)
app.use(router)

const session = useSessionStore(pinia)
router.beforeEach(async to => {
  if (!session.ready) await session.restore()
  if (!to.meta.public && !session.user) return '/login'
  if (to.path === '/login' && session.user) return '/'
})

// 等初始导航守卫完成（含会话恢复）后再挂载，确保 App 挂载时 user 已就绪，
// 任务 SSE / 轮询不会因为会话恢复尚未完成而被跳过。
router.isReady().then(() => app.mount('#app'))

