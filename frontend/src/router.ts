import { createRouter, createWebHistory } from 'vue-router'
import DashboardView from './views/DashboardView.vue'
import LoginView from './views/LoginView.vue'
import NotFoundView from './views/NotFoundView.vue'
import ProjectView from './views/ProjectView.vue'
import SettingsView from './views/SettingsView.vue'

export default createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', component: LoginView, meta: { public: true } },
    { path: '/', component: DashboardView },
    { path: '/projects/:id', component: ProjectView },
    { path: '/settings', component: SettingsView },
    // Without this, an unknown URL matched no route and RouterView rendered
    // nothing at all: a blank page with no explanation. Kept auth-gated so an
    // anonymous visitor is still sent to the login screen first.
    { path: '/:pathMatch(.*)*', component: NotFoundView },
  ],
})

