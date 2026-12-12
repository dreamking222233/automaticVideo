<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { NAlert, NButton, NEmpty, NInput, NProgress, NRadioButton, NRadioGroup, NSpin, NTag, useDialog, useMessage } from 'naive-ui'
import { fmt } from '../api'
import { toolsApi, type ToolCapabilities, type ToolKind, type ToolTask } from '../tools-api'

const message = useMessage()
const dialog = useDialog()
const tools: { kind: ToolKind; name: string; description: string }[] = [
  { kind: 'audio', name: '音频转文字', description: '录音、访谈与会议音频' },
  { kind: 'video', name: '视频处理', description: '识别文字或提取音频' },
  { kind: 'image', name: '图片转文字', description: '照片、截图与扫描件' },
  { kind: 'link', name: '链接转文字', description: '抖音、小红书视频分享' },
]
const kind = ref<ToolKind>('audio')
const action = ref('transcribe')
const file = ref<File | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const link = ref('')
const capabilities = ref<ToolCapabilities | null>(null)
const tasks = ref<ToolTask[]>([])
const selected = ref<ToolTask | null>(null)
const loading = ref(true)
const submitting = ref(false)
const busyId = ref('')
const progress = ref(0)
const error = ref('')
const refreshError = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let disposed = false
let selectionVersion = 0

const accept = computed(() => ({ audio: '.mp3,.wav,.m4a,.aac,.flac,.ogg,.opus,.wma,.amr', video: '.mp4,.mov,.m4v,.mkv,.avi,.webm', image: '.jpg,.jpeg,.png,.webp,.bmp', link: '' })[kind.value])
const limit = computed(() => kind.value === 'image' ? 10 * 1024 * 1024 : 512 * 1024 * 1024)
const unavailable = computed(() => {
  const caps = capabilities.value
  if (!caps) return '正在获取服务状态'
  if (kind.value === 'link') return caps.douyin.available || caps.redbook.available ? '' : caps.redbook.reason
  const cap = caps[kind.value]
  if (!cap.available) return cap.reason
  if (kind.value === 'video' && action.value === 'transcribe' && !caps.transcribe.available) return caps.transcribe.reason
  return ''
})
const canSubmit = computed(() => !submitting.value && !unavailable.value && (kind.value === 'link' ? !!link.value.trim() : !!file.value))
const statusText: Record<string, string> = { uploading: '上传中', queued: '排队中', running: '处理中', done: '已完成', error: '失败', interrupted: '已中断' }
const kindText: Record<string, string> = { audio: '音频转文字', video: '视频转文字', image: '图片转文字', douyin: '抖音转文字', redbook: '小红书转文字' }
const active = (task: ToolTask) => ['uploading', 'queued', 'running'].includes(task.status)
const retryable = (task: ToolTask) => ['error', 'interrupted'].includes(task.status)

function switchTool(value: ToolKind) {
  kind.value = value
  action.value = 'transcribe'
  file.value = null
  error.value = ''
  if (fileInput.value) fileInput.value.value = ''
}

function chooseFile(event: Event) {
  const chosen = (event.target as HTMLInputElement).files?.[0]
  error.value = ''
  file.value = null
  if (!chosen) return
  if (chosen.size > limit.value) {
    error.value = `文件超过 ${kind.value === 'image' ? '10' : '512'} MB 上限`
    return
  }
  file.value = chosen
}

async function selectTask(task: ToolTask) {
  const version = ++selectionVersion
  selected.value = task
  try {
    const result = await toolsApi.detail(task.id)
    if (!disposed && version === selectionVersion) selected.value = result
  } catch (e) {
    message.error((e as Error).message)
  }
}

async function refresh() {
  try {
    const [rows, caps] = await Promise.all([toolsApi.tasks(), toolsApi.capabilities()])
    if (disposed) return
    tasks.value = rows
    capabilities.value = caps
    refreshError.value = ''
    if (selected.value) {
      const current = rows.find(t => t.id === selected.value?.id)
      if (!current) selected.value = null
      else if (active(selected.value) || current.status !== selected.value.status ||
               JSON.stringify(current.files) !== JSON.stringify(selected.value.files)) await selectTask(current)
    }
  } catch (e) {
    if (!disposed) refreshError.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function poll() {
  await refresh()
  if (!disposed) timer = setTimeout(poll, 3000)
}

async function submit() {
  if (!canSubmit.value) return
  submitting.value = true
  progress.value = 0
  error.value = ''
  try {
    const task = kind.value === 'link'
      ? await toolsApi.link(link.value.trim())
      : await toolsApi.upload(kind.value, action.value, file.value!, value => { progress.value = Math.round(value * 100) })
    await refresh()
    await selectTask(task)
    file.value = null
    link.value = ''
    if (fileInput.value) fileInput.value.value = ''
    message.success('任务已提交，可在下方查看结果')
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    submitting.value = false
  }
}

async function retry(task: ToolTask) {
  busyId.value = task.id
  try {
    const result = await toolsApi.retry(task.id)
    await refresh()
    await selectTask(result)
  } catch (e) {
    message.error((e as Error).message)
  } finally {
    busyId.value = ''
  }
}

function remove(task: ToolTask) {
  dialog.warning({
    title: '删除任务', content: `删除“${task.filename}”及其文件？`, positiveText: '删除', negativeText: '取消',
    onPositiveClick: async () => {
      busyId.value = task.id
      try {
        await toolsApi.delete(task.id)
        if (selected.value?.id === task.id) { selectionVersion++; selected.value = null }
        await refresh()
      } catch (e) {
        message.error((e as Error).message)
      } finally {
        busyId.value = ''
      }
    },
  })
}

async function copyText() {
  if (!selected.value?.text) return
  try {
    await navigator.clipboard.writeText(selected.value.text)
    message.success('文字已复制')
  } catch {
    message.error('复制失败，请选中文字手动复制')
  }
}

onMounted(poll)
onBeforeUnmount(() => { disposed = true; selectionVersion++; clearTimeout(timer) })
</script>

<template>
  <section class="tools-page">
    <div class="page-heading"><h1>工具集</h1><p>上传文件或粘贴分享链接，提取需要的文字与音频。</p></div>
    <div class="tool-picker" aria-label="选择工具">
      <button v-for="tool in tools" :key="tool.kind" class="tool-option" :class="{ chosen: kind === tool.kind }" :aria-pressed="kind === tool.kind" :disabled="submitting" @click="switchTool(tool.kind)">
        <strong>{{ tool.name }}</strong><span>{{ tool.description }}</span>
      </button>
    </div>

    <form class="studio-card tool-form" @submit.prevent="submit">
      <NRadioGroup v-if="kind === 'video'" v-model:value="action" name="处理方式" class="action-choice" :disabled="submitting">
        <NRadioButton value="transcribe">视频转文字</NRadioButton><NRadioButton value="extract">提取 MP3 音频</NRadioButton>
      </NRadioGroup>
      <template v-if="kind === 'link'">
        <label class="field-label" for="share-link">视频分享链接</label>
        <NInput id="share-link" v-model:value="link" type="textarea" :rows="4" :maxlength="5000" :disabled="submitting" placeholder="粘贴抖音或小红书分享文案，包含链接即可" />
        <div v-if="capabilities" class="platform-status">
          <span>抖音 · {{ capabilities.douyin.available ? '可使用' : capabilities.douyin.reason }}</span>
          <span>小红书 · {{ capabilities.redbook.available ? '可使用' : capabilities.redbook.reason }}</span>
        </div>
      </template>
      <template v-else>
        <label class="file-picker" :class="{ disabled: submitting }">
          <input ref="fileInput" type="file" :accept="accept" :disabled="submitting" @change="chooseFile" />
          <span class="file-icon" aria-hidden="true">↑</span>
          <strong>{{ file ? file.name : '选择文件' }}</strong>
          <span>{{ file ? fmt.size(file.size) : kind === 'image' ? 'JPG、PNG、WEBP、BMP · 最大 10 MB' : kind === 'video' ? 'MP4、MOV、MKV 等 · 最大 512 MB，30 分钟' : 'MP3、WAV、M4A 等 · 最大 512 MB，30 分钟' }}</span>
        </label>
      </template>
      <NAlert v-if="unavailable" type="warning" :show-icon="false">{{ unavailable }}</NAlert>
      <NAlert v-if="error" type="error" :show-icon="false">{{ error }}</NAlert>
      <NProgress v-if="submitting && kind !== 'link'" type="line" :percentage="progress" :indicator-placement="'inside'" />
      <div class="submit-row"><span class="muted">任务在后台处理，可稍后回来查看。</span><NButton type="primary" attr-type="submit" :loading="submitting" :disabled="!canSubmit">{{ submitting ? '正在提交' : '开始处理' }}</NButton></div>
    </form>

    <p class="muted">文件保留 7 天，过期后仍可查看和复制识别文字。</p>
    <div class="history-heading"><h2>最近任务</h2><NButton size="small" quaternary @click="refresh">刷新</NButton></div>
    <NAlert v-if="refreshError" type="error" class="refresh-error">{{ refreshError }}</NAlert>
    <NSpin :show="loading">
      <div class="task-workspace" :class="{ 'has-detail': !!selected }">
        <div class="studio-card task-list">
          <NEmpty v-if="!tasks.length" description="还没有工具任务" class="empty-tasks" />
          <button v-for="task in tasks" :key="task.id" class="task-row" :class="{ selected: selected?.id === task.id }" @click="selectTask(task)">
            <div class="task-name">{{ task.filename }}</div>
            <div class="task-meta"><span>{{ task.action === 'extract' ? '提取音频' : kindText[task.kind] }}</span><span>{{ fmt.time(task.created_at) }}</span></div>
            <div class="task-status"><NTag size="small" :bordered="false" :type="task.status === 'error' ? 'error' : task.status === 'done' ? 'success' : 'default'">{{ statusText[task.status] }}</NTag><span v-if="active(task)">{{ task.stage }}</span></div>
          </button>
        </div>
        <section v-if="selected" class="studio-card task-detail" aria-label="任务结果">
          <div class="detail-heading"><div><h3>{{ selected.filename }}</h3><p>{{ selected.stage }}<span v-if="selected.duration"> · {{ fmt.dur(selected.duration) }}</span></p></div><NButton quaternary size="small" @click="selectionVersion++; selected = null">关闭</NButton></div>
          <NAlert v-if="selected.message" type="error" :show-icon="false">{{ selected.message }}</NAlert>
          <div v-if="active(selected)" class="processing"><NSpin size="small" /><span>{{ selected.status === 'queued' ? '等待空闲处理位置' : selected.stage }}</span></div>
          <template v-if="selected.status === 'done'">
            <img v-if="selected.kind === 'image' && selected.files.source" class="source-image" :src="selected.files.source" :alt="selected.filename" />
            <video v-else-if="selected.kind !== 'audio' && selected.files.source" class="source-video" :key="selected.files.source" :src="selected.files.source" controls preload="metadata" />
            <audio v-if="selected.files.audio" :key="selected.files.audio" :src="selected.files.audio" controls preload="none" />
            <div v-if="selected.action === 'transcribe'" class="text-result">
              <div class="result-actions"><strong>识别文字</strong><NButton size="small" :disabled="!selected.text" @click="copyText">复制文字</NButton><a v-if="selected.files.text" :href="selected.files.text + '?download=true'">下载 TXT</a></div>
              <pre v-if="selected.text">{{ selected.text }}</pre><p v-else class="muted">未识别到文字</p>
            </div>
          </template>
          <div class="detail-actions">
            <a v-if="selected.files.audio" :href="selected.files.audio + '?download=true'">下载音频</a>
            <a v-if="selected.files.source" :href="selected.files.source + '?download=true'">下载原文件</a>
            <NButton v-if="retryable(selected)" size="small" :loading="busyId === selected.id" @click="retry(selected)">重试</NButton>
            <NButton size="small" quaternary type="error" :disabled="['running', 'uploading'].includes(selected.status)" :loading="busyId === selected.id" @click="remove(selected)">删除任务</NButton>
          </div>
        </section>
      </div>
    </NSpin>
  </section>
</template>

<style scoped>
.page-heading h1 { margin: 0; font-size: 26px; font-weight: 650; letter-spacing: -0.04em; }
.page-heading p { color: #71717a; margin: 8px 0 24px; font-size: 14px; }
.tool-picker { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 18px; }
.tool-option { text-align: left; font: inherit; background: #fff; border: 1px solid #e4e4e7; border-radius: 12px; padding: 19px 18px; cursor: pointer; transition: border-color .15s, background .15s; }
.tool-option strong { display: block; font-size: 15px; font-weight: 600; }
.tool-option span { display: block; margin-top: 7px; color: #71717a; font-size: 12px; }
.tool-option.chosen { border-color: #18181b; background: #18181b; color: #fff; }
.tool-option.chosen span { color: #c4c4ca; }
.tool-option:focus-visible, .task-row:focus-visible { outline: 2px solid #71717a; outline-offset: 3px; }
.tool-form { padding: 24px; display: flex; flex-direction: column; gap: 16px; }
.action-choice { align-self: flex-start; }
.field-label { font-weight: 600; font-size: 14px; }
.file-picker { position: relative; border: 1px dashed #c9c9cf; background: #fafafa; border-radius: 12px; padding: 26px 20px; display: flex; align-items: center; flex-direction: column; gap: 9px; cursor: pointer; overflow: hidden; }
.file-picker input { position: absolute; inset: 0; opacity: 0; width: 100%; height: 100%; cursor: pointer; }
.file-picker:focus-within { outline: 2px solid #71717a; }
.file-picker strong { max-width: 100%; overflow-wrap: anywhere; text-align: center; font-weight: 500; }
.file-picker span:last-child { color: #71717a; font-size: 12px; text-align: center; }
.file-icon { font-size: 25px; line-height: 1; color: #71717a; }
.disabled { opacity: .6; }
.submit-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; font-size: 12px; }
.platform-status { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: #71717a; }
.history-heading { display: flex; align-items: center; justify-content: space-between; margin-top: 30px; margin-bottom: 12px; }
.history-heading h2 { font-size: 17px; font-weight: 600; margin: 0; }
.task-workspace { display: grid; grid-template-columns: 1fr; gap: 18px; align-items: start; }
.task-workspace.has-detail { grid-template-columns: minmax(250px, .8fr) minmax(0, 1.4fr); }
.task-list { overflow: hidden; }
.empty-tasks { padding: 45px 20px; }
.task-row { display: block; border: 0; background: transparent; width: 100%; text-align: left; font: inherit; padding: 17px 20px; cursor: pointer; border-bottom: 1px solid #f0f0f2; }
.task-row:last-child { border-bottom: 0; }
.task-row:hover, .task-row.selected { background: #f9f9fb; }
.task-row.selected { box-shadow: inset 3px 0 #18181b; }
.task-name { font-weight: 550; font-size: 14px; overflow-wrap: anywhere; }
.task-meta { display: flex; flex-wrap: wrap; gap: 5px 12px; color: #71717a; font-size: 11px; margin-top: 7px; }
.task-status { display: flex; gap: 10px; align-items: center; margin-top: 9px; font-size: 12px; color: #71717a; }
.task-detail { min-width: 0; padding: 22px; display: flex; flex-direction: column; gap: 18px; }
.detail-heading { display: flex; justify-content: space-between; gap: 12px; align-items: flex-start; }
.detail-heading h3 { font-size: 15px; margin: 0; overflow-wrap: anywhere; }
.detail-heading p { margin: 6px 0 0; font-size: 12px; color: #71717a; }
.processing { display: flex; align-items: center; gap: 12px; padding: 24px 0; color: #71717a; font-size: 13px; }
.task-detail audio { width: 100%; height: 40px; }
.source-image, .source-video { display: block; width: 100%; max-height: 320px; object-fit: contain; border-radius: 8px; background: #f4f4f5; }
.result-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; font-size: 13px; }
.result-actions strong { margin-right: auto; font-weight: 600; }
.text-result pre { white-space: pre-wrap; overflow-wrap: anywhere; font-family: inherit; font-size: 14px; line-height: 1.85; max-height: 460px; overflow: auto; margin: 14px 0 0; }
.detail-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; border-top: 1px solid #f0f0f2; padding-top: 16px; font-size: 12px; }
a { color: #3f3f46; text-underline-offset: 3px; }
.refresh-error { margin-bottom: 12px; }
@media (max-width: 768px) {
  .tool-picker { grid-template-columns: repeat(2, 1fr); gap: 10px; }
  .tool-option { padding: 15px 14px; }
  .tool-form { padding: 18px; }
  .task-workspace.has-detail { grid-template-columns: 1fr; }
  .task-detail { grid-row: 1; padding: 18px; }
  .submit-row { align-items: flex-end; }
  .submit-row .muted { max-width: 55%; }
}
</style>
