<script setup>
import { onMounted, onBeforeUnmount, provide, ref } from 'vue'
import App from './App.vue'
import http from './api/http'
const role = ref('')
provide('accessRole', role)
const token = ref('')
const message = ref('')
const loading = ref(true)
async function logout() {
  try { await http.delete('/session'); role.value = '' }
  catch { message.value = '退出失败，请重试' }
}
function expire() { role.value = '' }
async function login() {
  try {
    const result = await http.post('/session', { token: token.value })
    role.value = result.role
    token.value = ''
    message.value = ''
  } catch (error) { message.value = error.response?.data?.detail || '无法连接后端' }
}
onMounted(async () => {
  window.addEventListener('plant-session-expired', expire)
  try { role.value = (await http.get('/session')).role }
  catch (error) { if (error.response?.status !== 401) message.value = '无法连接后端' }
  finally { loading.value = false }
})
onBeforeUnmount(() => window.removeEventListener('plant-session-expired', expire))
</script>
<template>
  <template v-if="role">
    <div class="session-bar">{{ role === 'operator' ? '控制员' : '只读访问' }}
      <span v-if="message" role="alert">{{ message }}</span>
      <button @click="logout">退出</button>
    </div>
    <App />
  </template>
  <main v-else-if="!loading" class="content">
    <form class="card" @submit.prevent="login">
      <h1>植物养护系统登录</h1>
      <label>访问密钥 <input v-model="token" type="password" required autocomplete="current-password"></label>
      <button class="primary">登录</button>
      <p v-if="message" role="alert">{{ message }}</p>
    </form>
  </main>
</template>
