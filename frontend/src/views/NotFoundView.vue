<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'

const route = useRoute()
const router = useRouter()
</script>

<template>
  <div class="page">
    <div class="empty">
      <span>◇</span>
      <b>页面不存在</b>
      <small>没有找到 <code>{{ route.fullPath }}</code>，它可能已被删除或链接写错了。</small>
      <button class="primary" @click="router.push('/')">返回作品列表</button>
    </div>
  </div>
</template>
