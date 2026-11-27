<script setup lang="ts">
import { NButton, NModal, NProgress } from 'naive-ui'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api, fmt, type ExportUrlItem } from '../api'
import { acquireWakeLock, canShareVideoFiles, isWeChat, releaseWakeLock } from '../mobile'

const props = defineProps<{
  show: boolean
  batchId: string
  videoId?: string
}>()

const emit = defineEmits<{
  (e: 'update:show', val: boolean): void
}>()

interface Group {
  index: number
  items: ExportUrlItem[]
  totalSize: number
}

const MAX_FILES_PER_GROUP = 6
const MAX_BYTES_PER_GROUP = 240 * 1024 * 1024

const phase = ref<'idle' | 'loading' | 'downloading' | 'ready' | 'done' | 'error'>('idle')
const errorMsg = ref('')
const groups = ref<Group[]>([])
const activeGroupIdx = ref(0)
const savedGroups = ref<Set<number>>(new Set())
const loadedBytes = ref<number[]>([])
const cachedFiles = ref<File[]>([])
const startedAt = ref(0)
const wechatEnv = isWeChat()
const shareSupported = canShareVideoFiles()

let activeXhrs: XMLHttpRequest[] = []
let lockHeld = false

const activeGroup = computed(() => groups.value[activeGroupIdx.value] ?? null)

const dlProgress = computed(() => {
  const grp = activeGroup.value
  if (!grp) return { done: 0, total: 0, pct: 0, rate: 0 }
  const total = grp.totalSize || grp.items.reduce((s, x) => s + (x.size || 0), 0)
  const done = loadedBytes.value.reduce((s, x) => s + x, 0)
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0
  const elapsed = startedAt.value > 0 ? Math.max(0.4, (Date.now() - startedAt.value) / 1000) : 1
  return { done, total, pct, rate: done / elapsed }
})

function buildGroups(items: ExportUrlItem[]): Group[] {
  const out: Group[] = []
  let cur: ExportUrlItem[] = []
  let curBytes = 0
  for (const item of items) {
    const sz = item.size || 0
    const exceedCount = cur.length >= MAX_FILES_PER_GROUP
    const exceedSize = cur.length > 0 && curBytes + sz > MAX_BYTES_PER_GROUP
    if (exceedCount || exceedSize) {
      out.push({ index: out.length, items: cur, totalSize: curBytes })
      cur = []
      curBytes = 0
    }
    cur.push(item)
    curBytes += sz
  }
  if (cur.length) {
    out.push({ index: out.length, items: cur, totalSize: curBytes })
  }
  return out
}

function abortAll() {
  for (const x of activeXhrs) {
    try {
      x.abort()
    } catch {
      /* 忽略中止异常 */
    }
  }
  activeXhrs = []
}

async function ensureLock() {
  if (!lockHeld) {
    lockHeld = true
    await acquireWakeLock()
  }
}

async function freeLock() {
  if (lockHeld) {
    lockHeld = false
    await releaseWakeLock()
  }
}

function cleanupState() {
  abortAll()
  cachedFiles.value = []
  loadedBytes.value = []
  groups.value = []
  savedGroups.value = new Set()
  activeGroupIdx.value = 0
  phase.value = 'idle'
  errorMsg.value = ''
  freeLock()
}

function fetchBlob(url: string, idx: number): Promise<Blob> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    activeXhrs.push(xhr)
    xhr.open('GET', url)
    xhr.responseType = 'blob'
    xhr.onprogress = (e) => {
      if (e.lengthComputable || e.loaded > 0) {
        loadedBytes.value[idx] = e.loaded
      }
    }
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300 && xhr.response instanceof Blob) {
        loadedBytes.value[idx] = xhr.response.size
        resolve(xhr.response)
      } else {
        reject(new Error(`拉取成片失败（HTTP ${xhr.status}）`))
      }
    }
    xhr.onerror = () => reject(new Error('拉取成片时网络中断'))
    xhr.onabort = () => reject(new Error('已取消拉取'))
    xhr.send()
  })
}

async function prepareGroup(idx: number) {
  const grp = groups.value[idx]
  if (!grp) return
  abortAll()
  activeGroupIdx.value = idx
  cachedFiles.value = []
  loadedBytes.value = new Array<number>(grp.items.length).fill(0)
  startedAt.value = Date.now()
  phase.value = 'downloading'
  errorMsg.value = ''

  try {
    const CONCURRENCY = 4
    const results = new Array<File>(grp.items.length)
    let cursor = 0

    async function worker() {
      while (cursor < grp.items.length) {
        const i = cursor++
        const item = grp.items[i]
        const blob = await fetchBlob(item.url, i)
        results[i] = new File([blob], item.filename, { type: 'video/mp4', lastModified: Date.now() })
      }
    }

    await Promise.all(Array.from({ length: Math.min(CONCURRENCY, grp.items.length) }, worker))
    cachedFiles.value = results
    phase.value = 'ready'

    // 若在极短时间内拉取完成且浏览器允许，尝试直接呼出系统分享菜单；超时则交由按钮同步触发
    if (shareSupported && Date.now() - startedAt.value < 1050) {
      await triggerShare(true)
    }
  } catch (e) {
    const msg = (e as Error).message
    if (msg !== '已取消拉取') {
      phase.value = 'error'
      errorMsg.value = msg
    }
  }
}

async function triggerShare(fromAuto = false) {
  if (!cachedFiles.value.length) return
  try {
    // 重要：iOS Safari 仅在只传 { files }（不混入 title/text/url）时才展示「存储 X 个视频」到相册
    await navigator.share({ files: cachedFiles.value })
    savedGroups.value = new Set(savedGroups.value).add(activeGroupIdx.value)
    if (savedGroups.value.size >= groups.value.length) {
      phase.value = 'done'
    } else {
      phase.value = 'ready'
    }
  } catch (e) {
    const err = e as Error
    if (err.name === 'AbortError') {
      phase.value = 'ready'
      return
    }
    if (fromAuto && err.name === 'NotAllowedError') {
      phase.value = 'ready'
      return
    }
    phase.value = 'error'
    errorMsg.value = err.message || '调起系统相册保存菜单失败'
  }
}

async function openAndFetch() {
  if (wechatEnv) return
  phase.value = 'loading'
  errorMsg.value = ''
  await ensureLock()
  try {
    const res = await api.exportUrls(props.batchId, props.videoId || '')
    groups.value = buildGroups(res.items)
    if (!groups.value.length) {
      throw new Error('还没有可保存的成片')
    }
    await prepareGroup(0)
  } catch (e) {
    phase.value = 'error'
    errorMsg.value = (e as Error).message
  }
}

watch(
  () => props.show,
  (val) => {
    if (val) {
      openAndFetch()
    } else {
      cleanupState()
    }
  },
)

onBeforeUnmount(() => cleanupState())
</script>

<template>
  <NModal
    :show="show"
    preset="card"
    :title="videoId ? '保存成片到手机相册' : '批量存入手机相册'"
    style="width: min(440px, 92vw)"
    @update:show="emit('update:show', $event)"
  >
    <div v-if="wechatEnv" class="album-box">
      <div class="wx-tip">
        <div class="tip-title">微信内置浏览器不支持直接批量写入相册</div>
        <div class="tip-desc">
          请点击微信右上角 <strong>···</strong> 菜单，选择 <strong>「在默认浏览器中打开」</strong>（Safari）后，再点击存入相册即可一键保存全部成片。
        </div>
      </div>
      <NButton block type="primary" size="large" @click="emit('update:show', false)">知道了</NButton>
    </div>

    <div v-else class="album-box">
      <!-- 多分组切换（超过 6 条或 240MB 时自动分段防止手机内存不足） -->
      <div v-if="groups.length > 1" class="group-tabs">
        <button
          v-for="g in groups"
          :key="g.index"
          type="button"
          class="g-tab"
          :class="{ active: activeGroupIdx === g.index, saved: savedGroups.has(g.index) }"
          :disabled="phase === 'downloading'"
          @click="prepareGroup(g.index)"
        >
          第 {{ g.index + 1 }} 组 ({{ g.items.length }}条){{ savedGroups.has(g.index) ? ' ✓' : '' }}
        </button>
      </div>

      <div v-if="phase === 'loading'" class="state-msg">正在获取成片高速直链…</div>

      <template v-else-if="phase === 'downloading'">
        <div class="dl-head">
          <span>正在并发拉取成片（{{ activeGroup?.items.length }} 条）</span>
          <span class="dl-rate">{{ fmt.size(dlProgress.rate) }}/s</span>
        </div>
        <NProgress type="line" :percentage="dlProgress.pct" :height="6" />
        <div class="dl-sub">
          <span>{{ fmt.size(dlProgress.done) }} / {{ fmt.size(dlProgress.total) }}</span>
          <span>请保持屏幕常亮，准备就绪后即可写入相册</span>
        </div>
      </template>

      <template v-else-if="phase === 'ready'">
        <div class="ready-card">
          <div class="ready-title">成片已就绪（共 {{ cachedFiles.length }} 条 · {{ fmt.size(dlProgress.total) }}）</div>
          <div class="ready-guide">
            点击下方按钮后，在苹果分享菜单中选择 <strong>「存储 {{ cachedFiles.length }} 个视频」</strong>，即可直接写入系统相册。
          </div>
        </div>
        <NButton
          v-if="shareSupported"
          type="primary"
          size="large"
          block
          class="save-btn"
          @click="triggerShare(false)"
        >
          存入手机相册（{{ cachedFiles.length }} 条）
        </NButton>
        <div v-else class="fallback-links">
          <div class="tip-desc">当前浏览器不支持批量直存系统相册，请使用 iPhone Safari 打开，或逐条保存下方成片：</div>
          <a
            v-for="item in activeGroup?.items"
            :key="item.id"
            :href="`/api/videos/${item.id}/output?download=1`"
            class="dl-row"
          >
            <span>{{ item.filename }}</span>
            <span class="muted">下载</span>
          </a>
        </div>
        <NButton
          v-if="groups.length > 1 && savedGroups.has(activeGroupIdx) && activeGroupIdx + 1 < groups.length"
          size="large"
          block
          @click="prepareGroup(activeGroupIdx + 1)"
        >
          继续准备第 {{ activeGroupIdx + 2 }} 组
        </NButton>
      </template>

      <template v-else-if="phase === 'done'">
        <div class="ready-card">
          <div class="ready-title">已完成当前批次相册保存</div>
          <div class="ready-guide">请打开 iPhone「照片」App 查看已剪辑好的全部成片。</div>
        </div>
        <div class="done-actions">
          <NButton block size="large" @click="triggerShare(false)">再次呼出保存菜单</NButton>
          <NButton block size="large" type="primary" @click="emit('update:show', false)">完成</NButton>
        </div>
      </template>

      <template v-else-if="phase === 'error'">
        <div class="err-box">{{ errorMsg }}</div>
        <NButton type="primary" size="large" block @click="openAndFetch">重试拉取</NButton>
      </template>
    </div>
  </NModal>
</template>

<style scoped>
.album-box {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.group-tabs {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.g-tab {
  border: 1px solid #e4e4e7;
  background: #ffffff;
  color: #3f3f46;
  border-radius: 999px;
  padding: 5px 12px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.g-tab.active {
  background: #18181b;
  color: #ffffff;
  border-color: #18181b;
}
.g-tab.saved:not(.active) {
  background: #f4f4f5;
  color: #18181b;
}
.state-msg {
  padding: 18px 0;
  text-align: center;
  font-size: 13px;
  color: #71717a;
}
.dl-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  font-weight: 600;
  color: #18181b;
}
.dl-rate {
  color: #71717a;
  font-weight: 500;
}
.dl-sub {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12px;
  color: #71717a;
}
.ready-card,
.wx-tip {
  background: #f4f4f5;
  border-radius: 12px;
  padding: 14px 16px;
}
.ready-title,
.tip-title {
  font-size: 14px;
  font-weight: 600;
  color: #18181b;
}
.ready-guide,
.tip-desc {
  margin-top: 6px;
  font-size: 13px;
  line-height: 1.55;
  color: #52525b;
}
.save-btn {
  height: 46px;
  font-weight: 600;
}
.done-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.fallback-links {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.dl-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 12px;
  background: #f4f4f5;
  border-radius: 10px;
  text-decoration: none;
  color: #18181b;
  font-size: 13px;
}
.err-box {
  padding: 12px 14px;
  border-radius: 10px;
  background: rgba(225, 29, 72, 0.08);
  color: #be123c;
  font-size: 13px;
}
</style>
