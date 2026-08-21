import { defineStore } from 'pinia'
import { api, post, setCsrfToken } from '../api'

interface User { id: number; username: string; display_name: string; role: string }

export const useSessionStore = defineStore('session', {
  state: () => ({ user: null as User | null, ready: false }),
  actions: {
    async restore() {
      try {
        const data = await api<{user: User; csrf_token: string}>('/api/v2/auth/me')
        this.user = data.user
        setCsrfToken(data.csrf_token)
      } catch {
        this.user = null
        setCsrfToken()
      }
      this.ready = true
    },
    async login(username: string, password: string) {
      const data = await post<{user: User; csrf_token: string}>('/api/v2/auth/login', { username, password })
      this.user = data.user
      setCsrfToken(data.csrf_token)
    },
    async logout() {
      try {
        await post('/api/v2/auth/logout')
      } finally {
        this.user = null
        setCsrfToken()
      }
    },
  },
})
