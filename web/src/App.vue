<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { createWorkflowSync } from './workflowSync.mjs'
import { uploadPapers, type UploadStatus } from './batchUpload.mjs'
import { createIdempotencyKeys } from './idempotency.mjs'
type Activity = { stage: string; detail: string; status: string; started_at: number; duration_ms?: number; elapsed_ms?: number }
type Task = { id: string; worker: string; goal: string; depends_on: string[]; status: string; result?: string; error?: string; activities?: Activity[]; calls?: {id?: string; name?: string; status: string; error?: string}[] }
type Workflow = { question: string; status: string; tasks: Task[]; revision?: number; result?: string; error?: string; trace?: unknown[]; control_requested?: string }
const token = ref('')
const authReady = ref(false)
const authMode = ref<'login' | 'register'>('login')
const authUsername = ref('')
const authPassword = ref('')
const authError = ref('')
const authNotice = ref('')
const authBusy = ref(false)
const username = ref('')
const role = ref('')
const view = ref<'research' | 'admin'>('research')
const sessions = ref<{id: string; title: string; updated_at: number}[]>([])
const sessionError = ref('')
const sessionBusy = ref(false)
const adminError = ref('')
const adminUsers = ref<{id: string; username: string; role: string; enabled: boolean}[]>([])
const adminEvents = ref<{id: string; actor_id: string; actor_username: string; user_id: string; username: string; enabled: boolean; created_at: string}[]>([])
const adminPage = ref(0)
const currentPassword = ref('')
const newPassword = ref('')
const passwordMessage = ref('')
const session = ref<string>(crypto.randomUUID())
const sync = createWorkflowSync()
const idempotencyKeys = createIdempotencyKeys()
const provider = ref('deepseek')
const question = ref('')
const workflow = ref<Workflow | null>(null)
const messages = ref<{role: string; content: string}[]>([])
const error = ref('')
const busy = ref(false)
const now = ref(Date.now())
const controlBusy = ref(false)
const confirming = ref(false)
const syncError = ref('')
let pollInFlight = false
let pollTimer: ReturnType<typeof setInterval> | undefined
const corpusBusy = ref(false)
const pdfs = ref<File[]>([])
const pdfInput = ref<HTMLInputElement | null>(null)
const batchSelection = ref(false)
const uploadResults = ref<{ name: string; status: 'pending' | UploadStatus['status']; detail: string }[]>([])
const ccfRank = ref('')
const paperTitle = ref('')
const paperAuthors = ref('')
const paperDoi = ref('')
const paperVenue = ref('')
const paperYear = ref('')
const paperMonth = ref('')
const ccfSource = ref('')
const ccfVersion = ref('')
const ccfVerified = ref(false)
const papers = ref<{id: string; title: string; authors: string | string[]; doi: string; source: string; venue?: string; paperlist_metadata?: Record<string, unknown>; year?: number | null; month?: number | null; date_source?: string; content_scope?: string; page_count?: number | null; ccf_rank?: string | null; status?: string; error?: string | null}[]>([])
const corpusLoaded = ref(false)
const notice = ref('')
function definiteClientFailure(status: number) { return status >= 400 && status < 500 && status !== 409 && status !== 429 }
function paperlistDetails(metadata?: Record<string, unknown>): string {
  if (!metadata) return ''
  const values: string[] = []
  const topics = metadata.topics ?? metadata.keywords ?? metadata.subjects ?? metadata.categories ?? metadata.topic
  const topicText = Array.isArray(topics) ? topics.filter((v): v is string => typeof v === 'string').join('、') : typeof topics === 'string' ? topics : ''
  if (topicText) values.push(`主题：${topicText}`)
  const kind = metadata.acceptance_type ?? metadata.presentation_type ?? metadata.track
  if (typeof kind === 'string' && kind) values.push(`录用类型：${kind}`)
  const count = metadata.citation_count ?? metadata.citationCount ?? metadata.citations
  if (typeof count === 'number' && Number.isFinite(count) && count >= 0) values.push(`引用数：${count}`)
  return values.join(' · ')
}
async function loadSessions() {
  const activeToken = token.value
  try {
    const response = await fetch('/api/sessions', { headers: { Authorization: `Bearer ${activeToken}` } })
    if (token.value !== activeToken) return
    if (response.status === 401) { clearAuth(); return }
    if (!response.ok) throw new Error('无法加载会话列表')
    const data = await response.json()
    if (token.value !== activeToken) return
    sessions.value = data
    sessionError.value = ''
  } catch (e) {
    if (token.value === activeToken) sessionError.value = e instanceof Error ? e.message : '无法加载会话列表'
  }
}
function clearAuth() {
  token.value = ''; username.value = ''; role.value = ''; sessions.value = []
  workflow.value = null; messages.value = []; papers.value = []; corpusLoaded.value = false; view.value = 'research'
  adminUsers.value = []; adminEvents.value = []; adminError.value = ''
  currentPassword.value = ''; newPassword.value = ''; passwordMessage.value = ''
  question.value = ''; error.value = ''; syncError.value = ''; notice.value = ''
  pdfs.value = []; uploadResults.value = []; batchSelection.value = false; corpusBusy.value = false; sessionBusy.value = false
  session.value = crypto.randomUUID()
  try { sessionStorage.removeItem('paperagent_token'); sessionStorage.removeItem('paperagent_session') } catch { /* Optional storage. */ }
}
async function establishSession(value: string) {
  const response = await fetch('/api/auth/me', { headers: { Authorization: `Bearer ${value}` } })
  if (!response.ok) throw new Error('登录状态已失效，请重新登录。')
  const account = await response.json()
  token.value = value; username.value = account.username; role.value = account.role
  try { sessionStorage.setItem('paperagent_token', value) } catch { /* The session remains in memory. */ }
  await loadSessions()
  if (token.value !== value) return
  if (sessions.value.length) {
    session.value = sessions.value[0].id
    await act('load')
  } else {
    await newSession()
  }
  try {
    const settings = await fetch('/api/settings', { headers: { Authorization: `Bearer ${value}` } })
    if (settings.ok) {
      const data = await settings.json()
      if (token.value === value) provider.value = data.default_provider
    }
  } catch { /* Keep the default provider. */ }
}
function validPassword(value: string) {
  return value.length >= 8 && value.length <= 72 && new TextEncoder().encode(value).length <= 72 &&
    /[A-Za-z]/.test(value) && /[0-9]/.test(value)
}
async function submitAuth() {
  authError.value = ''; authNotice.value = ''
  if (!/^[A-Za-z0-9_.-]{3,64}$/.test(authUsername.value)) {
    authError.value = '账号名需为 3 至 64 位字母、数字、点、下划线或短横线。'; return
  }
  if (authMode.value === 'register' && !validPassword(authPassword.value)) {
    authError.value = '密码需至少 8 位、包含字母和数字，UTF-8 编码不超过 72 字节。'; return
  }
  authBusy.value = true
  try {
    const response = await fetch(`/api/auth/${authMode.value}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: authUsername.value, password: authPassword.value }),
    })
    if (!response.ok) {
      if (response.status === 409) throw new Error('账号名已存在，请登录或使用其他账号。')
      if (response.status === 429) throw new Error('请求过于频繁，请稍后再试。')
      throw new Error(authMode.value === 'login' ? '账号或密码错误，或账号已停用。' : '注册失败，请检查输入后重试。')
    }
    if (authMode.value === 'register') {
      authMode.value = 'login'; authPassword.value = ''; authNotice.value = '注册成功，请登录。'
    } else {
      const data = await response.json()
      await establishSession(data.accessToken)
      authPassword.value = ''
    }
  } catch (e) { authError.value = e instanceof Error ? e.message : '无法连接服务。' }
  finally { authBusy.value = false }
}
async function logout() {
  const current = token.value
  try { await fetch('/api/auth/logout', { method: 'POST', headers: { Authorization: `Bearer ${current}` } }) }
  finally { clearAuth() }
}
async function loadAdmin(page = 0) {
  const activeToken = token.value
  adminError.value = ''
  try {
    const headers = { Authorization: `Bearer ${activeToken}` }
    const [users, events] = await Promise.all([
      fetch(`/api/admin/users?page=${page}`, { headers }),
      fetch('/api/admin/account-events?page=0', { headers }),
    ])
    if (token.value !== activeToken) return
    if (!users.ok || !events.ok) throw new Error('无法加载管理数据，请检查管理员权限。')
    const userData = await users.json(); const eventData = await events.json()
    if (token.value !== activeToken) return
    adminUsers.value = userData; adminEvents.value = eventData; adminPage.value = page
  } catch (e) {
    if (token.value === activeToken) adminError.value = e instanceof Error ? e.message : '管理数据加载失败'
  }
}
async function setUserEnabled(user: {id: string; enabled: boolean}) {
  const activeToken = token.value
  try {
    const path = `/api/admin/users/${encodeURIComponent(user.id)}`
    const body = JSON.stringify({ enabled: !user.enabled })
    const receipt = await idempotencyKeys.acquire(username.value, 'PATCH', path, body)
    if (token.value !== activeToken) throw new Error('登录状态已改变。')
    const response = await fetch(path, {
      method: 'PATCH', headers: { Authorization: `Bearer ${activeToken}`, 'Content-Type': 'application/json', 'Idempotency-Key': receipt.key },
      body,
    })
    if (token.value !== activeToken) throw new Error('登录状态已改变。')
    if (!response.ok) {
      if (definiteClientFailure(response.status)) receipt.release()
      throw new Error(response.status === 409 ? '请求正在执行或结果未确认，请先刷新账号状态。' : '操作失败，请检查账号状态和权限。')
    }
    receipt.release()
    await loadAdmin(adminPage.value)
  } catch (e) { adminError.value = e instanceof Error ? e.message : '操作失败' }
}
async function changePassword() {
  passwordMessage.value = ''
  if (!validPassword(newPassword.value)) {
    passwordMessage.value = '新密码需至少 8 位、包含字母和数字，UTF-8 编码不超过 72 字节。'; return
  }
  try {
    const response = await fetch('/api/auth/password', {
      method: 'PUT', headers: { Authorization: `Bearer ${token.value}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ currentPassword: currentPassword.value, newPassword: newPassword.value }),
    })
    if (!response.ok) throw new Error('修改失败，请检查当前密码。')
    currentPassword.value = ''; newPassword.value = ''; clearAuth(); authNotice.value = '密码已更新，请重新登录。'
  } catch (e) { passwordMessage.value = e instanceof Error ? e.message : '修改失败。' }
}
async function newSession() {
  if (sessionBusy.value) return
  const activeToken = token.value
  sessionBusy.value = true; sessionError.value = ''
  try {
    const receipt = await idempotencyKeys.acquire(username.value, 'POST', '/api/sessions', '{}')
    if (token.value !== activeToken) return
    const response = await fetch('/api/sessions', {
      method: 'POST', headers: { Authorization: `Bearer ${activeToken}`, 'Content-Type': 'application/json', 'Idempotency-Key': receipt.key },
      body: '{}',
    })
    if (token.value !== activeToken) return
    if (!response.ok && definiteClientFailure(response.status)) receipt.release()
    if (response.status === 401) { clearAuth(); return }
    if (!response.ok) throw new Error(response.status === 409 ? '创建请求正在执行或结果未确认，请先查看会话列表。' : '创建会话失败，请稍后重试。')
    const data = await response.json()
    if (typeof data.id !== 'string') throw new Error('创建会话结果无效，请先检查会话列表。')
    receipt.release()
    if (token.value !== activeToken) return
    session.value = data.id
    question.value = ''; view.value = 'research'
    await loadSessions()
  } catch (e) {
    if (token.value === activeToken) sessionError.value = e instanceof Error ? e.message : '创建会话失败。'
  }
  finally { sessionBusy.value = false }
}
async function selectSession(id: string) {
  if (busy.value) return
  session.value = id; view.value = 'research'; await act('load')
}
onMounted(async () => {
  try {
    const saved = sessionStorage.getItem('paperagent_token')
    if (saved) await establishSession(saved)
  } catch { clearAuth() }
  finally { authReady.value = true }
  pollTimer = setInterval(() => {
    now.value = Date.now()
    if (token.value && (busy.value || ['planning', 'running'].includes(workflow.value?.status || ''))) {
      void refreshWorkflow()
    }
  }, 1500)
})
async function corpusRequest(path: string, body?: BodyInit, method?: string, activeToken = token.value) {
  if (token.value !== activeToken) throw new Error('登录状态已改变。')
  const headers: Record<string, string> = { Authorization: `Bearer ${activeToken}` }
  const verb = method || (body ? 'POST' : 'GET')
  const receipt = verb === 'DELETE' ? await idempotencyKeys.acquire(username.value, verb, `/api/corpus${path}`) : null
  if (token.value !== activeToken) throw new Error('登录状态已改变。')
  if (receipt) headers['Idempotency-Key'] = receipt.key
  const response = await fetch(`/api/corpus${path}`, { method: verb, headers, body })
  const data = await response.json().catch(() => ({ detail: `服务请求失败（HTTP ${response.status}）` }))
  if (token.value !== activeToken) throw new Error('登录状态已改变。')
  if (!response.ok && definiteClientFailure(response.status)) receipt?.release()
  if (response.status === 401) clearAuth()
  if (!response.ok) throw new Error(response.status === 401 ? '登录状态已失效，请重新登录。' :
    response.status === 409 && receipt ? '请求正在执行或结果未确认，请先刷新查看文献库。' : data.detail || '请求失败')
  receipt?.release()
  return data
}
async function corpusAction(action: 'load' | 'upload' | 'delete', id = '') {
  const activeToken = token.value
  corpusBusy.value = true; error.value = ''; notice.value = ''
  try {
    if (action === 'upload' && pdfs.value.length) {
      const selected = [...pdfs.value]
      const isBatch = batchSelection.value
      const metadata = {
        ccf_rank: ccfRank.value, title: paperTitle.value, authors: paperAuthors.value, doi: paperDoi.value,
        venue: paperVenue.value, year: paperYear.value.trim(), month: paperMonth.value.trim(),
        ccf_source: ccfSource.value, ccf_version: ccfVersion.value, ccf_verified: String(ccfVerified.value),
      }
      uploadResults.value = selected.map(file => ({ name: file.name, status: 'pending', detail: '等待上传' }))
      const outcomes = await uploadPapers(selected, async file => {
        const form = new FormData()
        form.append('file', file)
        if (!isBatch) {
          for (const [key, value] of Object.entries(metadata)) {
            if (value || (key !== 'year' && key !== 'month')) form.append(key, value)
          }
        }
        return corpusRequest('/upload', form, undefined, activeToken)
      }, (index, status) => {
        let detail = '正在上传和建库'
        if (status.status === 'created') detail = `已导入，生成 ${status.result.chunks} 个分块`
        if (status.status === 'duplicate') detail = '该论文已经导入'
        if (status.status === 'failed') detail = `失败：${status.error}`
        if (token.value === activeToken) uploadResults.value[index] = { name: selected[index].name, status: status.status, detail }
      })
      if (token.value !== activeToken) return
      const failed = selected.filter((_, index) => outcomes[index].status === 'failed')
      pdfs.value = failed
      if (pdfInput.value) pdfInput.value.value = ''
      notice.value = `处理完成，共 ${selected.length} 个文件，${failed.length} 个失败${failed.length ? '，可重试失败文件' : ''}`
      if (!failed.length) {
        batchSelection.value = false
        ccfRank.value = ''; paperTitle.value = ''; paperAuthors.value = ''; paperDoi.value = ''
        paperVenue.value = ''; paperYear.value = ''; paperMonth.value = ''; ccfSource.value = ''; ccfVersion.value = ''; ccfVerified.value = false
      }
    }
    if (action === 'delete') {
      await corpusRequest(`/${encodeURIComponent(id)}`, undefined, 'DELETE', activeToken)
      notice.value = '论文及其向量已删除'
    }
    const loaded = await corpusRequest('', undefined, undefined, activeToken)
    if (token.value !== activeToken) return
    papers.value = loaded
    corpusLoaded.value = true
  } catch (e) {
    if (token.value === activeToken) error.value = e instanceof Error ? e.message : '语料库请求失败'
  } finally {
    if (token.value === activeToken) corpusBusy.value = false
  }
}
function deletePaper(id: string, title: string) {
  if (window.confirm(`确认删除论文《${title}》及其检索索引？`)) void corpusAction('delete', id)
}
function choosePdf(event: Event) {
  pdfs.value = Array.from((event.target as HTMLInputElement).files || [])
  batchSelection.value = pdfs.value.length > 1
  uploadResults.value = []
}
function elapsed(activity: Activity) {
  const milliseconds = activity.duration_ms ?? activity.elapsed_ms ?? Math.max(0, now.value - activity.started_at * 1000)
  return (milliseconds / 1000).toFixed(1) + ' 秒'
}
const names: Record<string,string> = { ingestion: '数据接入', analysis: '推理分析', retrieval: '文献检索', delivery: '生成交付', evaluation: '测评运维' }
const labels: Record<string,string> = { pending: '等待中', running: '执行中', completed: '已完成', failed: '失败', awaiting_approval: '等待确认', cancelled: '已取消', paused: '已暂停', planning: '规划中', interrupted: '已中断' }
async function request(path: string, body?: object, reload = false) {
  const sessionId = session.value
  const activeToken = token.value
  const requestId = sync.begin(sessionId, reload)
  const url = `/api/sessions/${encodeURIComponent(sessionId)}${path}`
  const payload = body ? JSON.stringify(body) : undefined
  const receipt = body ? await idempotencyKeys.acquire(username.value, 'POST', url, payload) : null
  if (token.value !== activeToken) throw new Error('登录状态已改变。')
  const headers: Record<string, string> = { Authorization: `Bearer ${activeToken}`, 'Content-Type': 'application/json' }
  if (receipt) headers['Idempotency-Key'] = receipt.key
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET', headers,
    body: payload,
    signal: body ? undefined : AbortSignal.timeout(10000),
  })
  let parsed = false
  const data = await response.json().then(value => { parsed = true; return value }).catch(() => ({ detail: `服务请求失败（HTTP ${response.status}）` }))
  if (token.value !== activeToken) throw new Error('登录状态已改变。')
  if (!response.ok && definiteClientFailure(response.status)) receipt?.release()
  if (response.status === 401) clearAuth()
  if (!response.ok) throw new Error(response.status === 401 ? '登录状态已失效，请重新登录。' :
    response.status === 409 && receipt ? '请求正在执行或结果未确认，请先刷新查看会话状态。' : data.detail || '请求失败')
  if (parsed) receipt?.release()
  return { data, sessionId, requestId }
}
function applyWorkflow(result: { sessionId: string; requestId: number }, next: Workflow | null) {
  if (session.value !== result.sessionId || !sync.accept(result.sessionId, next, result.requestId)) return
  workflow.value = next
  if (next && next.status !== 'awaiting_approval') confirming.value = false
}
watch(session, (id) => {
  sync.begin(id)
  workflow.value = null
  messages.value = []
  syncError.value = ''
  confirming.value = false
  try { sessionStorage.setItem('paperagent_session', id) } catch { /* Session ID can be entered manually. */ }
}, { flush: 'sync', immediate: true })
onUnmounted(() => { if (pollTimer) clearInterval(pollTimer) })
async function refreshWorkflow() {
  if (pollInFlight) return
  pollInFlight = true
  const expectedSession = session.value
  try {
    const result = await request('')
    if (session.value !== result.sessionId) return
    messages.value = (result.data.messages || []).filter((item: {role: string; content: unknown}) =>
      ['user', 'assistant'].includes(item.role) && typeof item.content === 'string')
    if (result.data.workflow) {
      applyWorkflow(result, result.data.workflow)
      syncError.value = ''
    } else if (workflow.value) {
      syncError.value = '后端未找到该会话的任务状态，请刷新会话列表。'
    }
  } catch (e) {
    if (session.value === expectedSession) {
      syncError.value = `无法同步后端状态：${e instanceof Error ? e.message : '网络连接失败'}`
    }
  } finally {
    pollInFlight = false
  }
}
async function control(action: 'pause' | 'cancel') {
  controlBusy.value = true; error.value = ''
  try {
    const result = await request(`/${action}`, {})
    applyWorkflow(result, result.data)
  } catch (e) {
    error.value = e instanceof Error ? e.message : '控制请求失败'
    await refreshWorkflow()
  } finally {
    controlBusy.value = false
  }
}
async function act(action: 'plan' | 'resume' | 'load') {
  busy.value = true; error.value = ''; syncError.value = ''
  if (action === 'resume') confirming.value = true
  try {
    if (action === 'plan') {
      const result = await request('/plan', { question: question.value, provider: provider.value })
      applyWorkflow(result, result.data)
      question.value = ''
      await loadSessions()
    } else if (action === 'resume') {
      const result = await request('/resume', { provider: provider.value })
      applyWorkflow(result, result.data)
    }
    const result = await request('', undefined, action === 'load')
    applyWorkflow(result, result.data.workflow || null)
    if (session.value === result.sessionId) {
      messages.value = (result.data.messages || []).filter((item: {role: string; content: unknown}) =>
        ['user', 'assistant'].includes(item.role) && typeof item.content === 'string')
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : '请求失败'
    await refreshWorkflow()
  } finally {
    confirming.value = false
    busy.value = false
  }
}
</script>
<template>
  <div v-if="!authReady" class="auth-screen"><p>正在恢复登录状态…</p></div>
  <div v-else-if="!token" class="auth-screen">
    <form class="auth-card" @submit.prevent="submitAuth">
      <div class="auth-brand"><span class="mark">P</span><span>Paper Lab</span></div>
      <h1>{{ authMode === 'login' ? '登录研究工作台' : '创建账号' }}</h1>
      <p class="muted">{{ authMode === 'login' ? '欢迎回来。没有账号？请先注册。' : '注册后即可保存和查看研究会话。' }}</p>
      <label>账号名<input v-model.trim="authUsername" autocomplete="username" required></label>
      <label>密码<input v-model="authPassword" type="password" :autocomplete="authMode === 'login' ? 'current-password' : 'new-password'" required></label>
      <small>密码至少 8 位，须包含字母和数字。</small>
      <div v-if="authError" class="error" role="alert">{{ authError }}</div>
      <p v-if="authNotice" class="corpus-notice">{{ authNotice }}</p>
      <button :disabled="authBusy">{{ authBusy ? '处理中…' : authMode === 'login' ? '登录' : '注册' }}</button>
      <button type="button" class="secondary" @click="authMode = authMode === 'login' ? 'register' : 'login'; authError = ''; authNotice = ''">{{ authMode === 'login' ? '没有账号？注册' : '已有账号？返回登录' }}</button>
    </form>
  </div>
  <div v-else class="layout"><aside class="sidebar"><div class="brand"><span class="mark">P</span><div>Paper Lab<small>RESEARCH WORKSPACE</small></div></div><div class="side-label">工作空间</div><button class="side-action" @click="view = 'research'">研究工作台</button><button v-if="role === 'ADMIN'" class="side-action" @click="view = 'admin'; loadAdmin()">用户管理</button>
  <div class="side-label sessions-label">历史会话</div><button class="side-action new-session" :disabled="busy || sessionBusy" @click="newSession">＋ 新建会话</button>
  <div v-if="sessionError" class="side-error">{{ sessionError }} <button class="side-action" @click="loadSessions">重试</button></div>
  <div class="session-list"><button v-for="item in sessions" :key="item.id" class="session-item" :class="{ selected: item.id === session }" :disabled="busy" @click="selectSession(item.id)">{{ item.title }}</button></div>
  <div class="side-bottom">{{ username }} · {{ role === 'ADMIN' ? '管理员' : '普通用户' }}<button class="side-action" @click="logout">退出登录</button></div></aside>
  <main><header><div><div class="eyebrow">RESEARCH WORKSPACE</div><h1>{{ view === 'admin' ? '用户管理' : '研究工作台' }}</h1><p>规划研究任务，追踪证据与执行进度。</p></div><span class="header-tag">SUPERVISOR / WORKERS</span></header>
  <div v-if="view === 'admin' && role === 'ADMIN'" class="card">
    <div class="card-head"><div><h2>用户账号</h2><p>查看账号并启用或停用普通用户。</p></div><button class="secondary" @click="loadAdmin(adminPage)">刷新</button></div>
    <div v-if="adminError" class="error">{{ adminError }}</div>
    <div v-for="user in adminUsers" :key="user.id" class="corpus-item"><span>{{ user.username }} · {{ user.role === 'ADMIN' ? '管理员' : '普通用户' }} · {{ user.enabled ? '已启用' : '已停用' }}</span><button v-if="user.username !== username" class="secondary" @click="setUserEnabled(user)">{{ user.enabled ? '停用' : '启用' }}</button></div>
    <div class="actions"><button class="secondary" :disabled="adminPage === 0" @click="loadAdmin(adminPage - 1)">上一页</button><button class="secondary" :disabled="adminUsers.length < 50" @click="loadAdmin(adminPage + 1)">下一页</button></div>
    <details><summary>修改当前管理员密码</summary><form class="password-form" @submit.prevent="changePassword"><label>当前密码<input v-model="currentPassword" type="password" autocomplete="current-password" required></label><label>新密码<input v-model="newPassword" type="password" autocomplete="new-password" required></label><button>更新密码</button><p v-if="passwordMessage">{{ passwordMessage }}</p></form></details>
    <details><summary>最近的账号状态操作</summary><div v-for="event in adminEvents" :key="event.id" class="activity-row">{{ event.created_at }} · {{ event.actor_username }} {{ event.enabled ? '启用' : '停用' }}了 {{ event.username }}</div></details>
  </div>
  <div v-else class="workspace"><section class="primary">
    <div class="card"><div class="card-head"><div><h2>论文语料库</h2><p>上传 PDF 自动提取与分块。</p></div><button class="secondary" :disabled="corpusBusy || !token" @click="corpusAction('load')">查看已导入</button></div>
      <div class="corpus-row"><input ref="pdfInput" type="file" accept="application/pdf,.pdf" multiple :disabled="corpusBusy" @change="choosePdf"><select v-if="!batchSelection" v-model="ccfRank" aria-label="CCF 等级"><option value="">CCF 未核验</option><option value="A">CCF-A</option><option value="B">CCF-B</option><option value="C">CCF-C</option><option value="无类别">无类别</option></select><button :disabled="corpusBusy || !token || !pdfs.length" @click="corpusAction('upload')">{{ uploadResults.some(item => item.status === 'failed') ? `重试失败文件（${pdfs.length}）` : '上传并建库' }}</button></div>
      <p v-if="batchSelection" class="corpus-notice">批量上传将从各 PDF 提取元数据。单篇手工填写的元数据不会应用到批量文件。</p>
      <details v-if="!batchSelection"><summary>补充论文元数据（可选）</summary><div class="metadata-fields"><label>标题<input v-model="paperTitle"></label><label>作者<input v-model="paperAuthors" placeholder="多位作者用逗号分隔"></label><label>DOI<input v-model="paperDoi"></label><label>期刊或会议<input v-model="paperVenue"></label><label>发表年份<input v-model="paperYear" inputmode="numeric" placeholder="例如 2024"></label><label>发表月份<input v-model="paperMonth" inputmode="numeric" placeholder="1–12，需填写年份"></label><label>CCF 来源<input v-model="ccfSource"></label><label>CCF 版本<input v-model="ccfVersion"></label><label class="checkbox"><input v-model="ccfVerified" type="checkbox"> 已根据来源和版本核验 CCF 等级</label></div></details>
      <ul v-if="uploadResults.length" class="upload-results" aria-live="polite"><li v-for="(item, index) in uploadResults" :key="index" :class="{ 'upload-failed': item.status === 'failed' }"><span>{{ item.name }}</span><span>{{ item.detail }}</span></li></ul>
      <p v-if="notice" class="corpus-notice">{{ notice }}</p><p v-if="corpusLoaded" class="corpus-notice">当前个人语料已导入 {{ papers.length }} 篇论文。</p>
      <details v-if="papers.length"><summary>已导入 {{ papers.length }} 篇论文</summary><div v-for="paper in papers" :key="paper.id" class="corpus-item"><div><strong>{{ paper.title }}</strong><small>{{ (Array.isArray(paper.authors) ? paper.authors.join('、') : paper.authors) || '作者未知' }} · {{ paper.doi || 'DOI 未知' }}</small><small>{{ paper.year ? (paper.date_source === 'arxiv_published' ? 'arXiv 首次公开 ' : paper.date_source === 'paperlist_conference_year' ? '会议年份 ' : paper.date_source === 'paperlist_published_at' ? 'Paperlist 日期 ' : '发表 ') + paper.year + (paper.month ? '-' + String(paper.month).padStart(2, '0') : '') : '日期未知' }} · {{ paper.source }} · {{ paper.page_count ? paper.page_count + ' 页' : '页数未知' }} · {{ paper.ccf_rank ? 'CCF ' + paper.ccf_rank : 'CCF 未核验' }} · {{ paper.status || '可用' }}</small><small v-if="paper.venue">会议：{{ paper.venue }}</small><small v-if="paperlistDetails(paper.paperlist_metadata)">{{ paperlistDetails(paper.paperlist_metadata) }}</small><small v-if="paper.content_scope === 'abstract'">仅摘要，未导入全文</small><small v-if="paper.content_scope === 'metadata_only'">仅题录，无摘要和全文</small><small v-if="paper.error">{{ paper.error }}</small></div><button class="secondary" :disabled="corpusBusy" @click="deletePaper(paper.id, paper.title)">删除</button></div></details>
    </div>
    <div v-if="messages.length" class="card"><h2>最近对话</h2><p class="muted">较早的上下文以摘要形式保留。</p><div v-for="(message, index) in messages" :key="index" class="conversation-message"><strong>{{ message.role === 'user' ? '我' : '研究助手' }}</strong><p>{{ message.content }}</p></div></div>
    <div class="card"><div class="card-head"><div><h2>开始研究</h2><p>描述你的研究问题，先生成可审阅的任务计划。</p></div><select v-model="provider"><option value="deepseek">DeepSeek</option><option value="openai">OpenAI</option></select></div><textarea v-model="question" placeholder="例如：比较混合检索与重排序的作用，并整理证据来源。"></textarea><div class="prompt-footer"><span>计划生成后需要确认才会执行</span><button :disabled="busy || !token || !question.trim()" @click="act('plan')">{{ busy ? '处理中…' : '生成计划 →' }}</button></div></div>
    <div v-if="error" class="error">{{ error }}</div><div v-if="syncError" class="error">{{ syncError }}</div>
    <div v-if="workflow" class="card"><div class="card-head"><div><div class="eyebrow">WORKFLOW</div><h2>任务计划</h2><p>{{ workflow.question }}</p></div><span class="status">{{ workflow.control_requested === 'cancel' ? '正在取消' : workflow.control_requested === 'pause' ? '正在暂停' : confirming && workflow.status === 'awaiting_approval' ? '正在提交执行请求' : labels[workflow.status] || workflow.status }}</span></div><div v-for="task in workflow.tasks" :key="task.id" class="task"><div class="task-indicator" :class="task.status"></div><div class="task-body"><div class="task-top"><strong>{{ names[task.worker] || task.worker }}</strong><span>{{ labels[task.status] || task.status }}</span></div><p>{{ task.goal }}</p><small v-if="task.depends_on.length">依赖 {{ task.depends_on.join('、') }}</small><p v-if="task.status === 'running' && task.activities?.length" class="activity-current">{{ task.activities[task.activities.length - 1].detail }} · {{ elapsed(task.activities[task.activities.length - 1]) }}</p><details v-if="task.activities?.length"><summary>查看步骤耗时</summary><div v-for="(activity, index) in task.activities" :key="index" class="activity-row">{{ activity.detail }} · {{ elapsed(activity) }} · {{ labels[activity.status] || activity.status }}</div></details><p v-if="task.error" class="error">子任务失败原因：{{ task.error }}</p><div v-for="(call, index) in (task.calls || []).filter(item => item.status === 'failed')" :key="call.id || index" class="error">工具 {{ call.name || '未知工具' }} 调用失败：{{ call.error || '未提供错误详情' }}</div><details v-if="task.result"><summary>查看结果</summary><pre>{{ task.result }}</pre></details></div></div><details v-if="workflow.trace?.length"><summary>查看执行追踪</summary><pre>{{ JSON.stringify(workflow.trace, null, 2) }}</pre></details><div v-if="workflow.error" class="error" role="alert">任务停止原因：{{ workflow.error }}</div><div v-else-if="workflow.status === 'failed'" class="error" role="alert">任务执行失败，后端没有提供详细原因，请检查服务日志。</div><p v-if="workflow.status === 'awaiting_approval' && !confirming" class="workflow-hint">计划已生成，请确认执行或取消计划。</p><p v-if="confirming && workflow.status === 'awaiting_approval'" class="workflow-hint">正在向后端提交执行请求，等待状态更新。</p><p v-if="workflow.control_requested" class="workflow-hint">请求已收到，正在等待当前模型或工具调用结束。</p><div v-if="workflow.status !== 'completed' && workflow.status !== 'cancelled'" class="actions"><button class="secondary" :disabled="controlBusy || !!workflow.control_requested" @click="control('cancel')">{{ workflow.status === 'running' ? '取消任务' : '取消计划' }}</button><button v-if="workflow.status === 'running'" class="secondary" :disabled="controlBusy || !!workflow.control_requested" @click="control('pause')">暂停</button><button v-if="['awaiting_approval', 'paused', 'failed'].includes(workflow.status) && workflow.tasks.length" :disabled="busy || controlBusy" @click="act('resume')">{{ workflow.status === 'awaiting_approval' ? '确认并执行 →' : '继续执行 →' }}</button></div><div v-if="workflow.result" class="result"><div class="eyebrow">RESEARCH OUTPUT</div><h3>研究结果</h3><pre>{{ workflow.result }}</pre></div></div>
  </section><aside class="right"><div class="card"><div class="eyebrow">AGENT TEAM</div><h2>研究团队</h2><p class="muted">每个角色负责不同的研究环节。</p><div v-for="(name, key) in names" :key="key" class="worker"><span class="worker-icon">✳</span><div><strong>{{ name }}</strong><small>{{ key }}</small></div></div></div><div class="note"><strong>会话与追踪</strong><p>执行计划和阶段结果保存在当前会话中。加载相同会话可继续查看。</p></div></aside></div></main></div>
</template>
