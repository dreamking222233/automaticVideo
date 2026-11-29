<script setup lang="ts">
import {
  NAlert, NButton, NEmpty, NInput, NModal, NPopconfirm, NProgress, NSpace, NTooltip, useMessage,
} from 'naive-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api, fmt, STATUS_TEXT, uploadReference, uploadVideo, type Overview, type Pause, type Snapshot, type Span, type VideoView } from '../api'
import AlbumSaveModal from '../components/AlbumSaveModal.vue'
import { acquireWakeLock, canShareVideoFiles, consumePendingFiles, consumePendingRefFile, isIOS, isMobileDevice, releaseWakeLock } from '../mobile'

const props = defineProps<{ id: string }>()
const router = useRouter()
const message = useMessage()

const snap = ref<Snapshot | null>(null)
const overview = ref<Overview | null>(null)
const scriptDraft = ref('')
const scriptDirty = ref(false)
interface UploadItem {
  uid: string
  name: string
  size: number
  progress: number
  error: string
  file: File
}

const uploads = ref<UploadItem[]>([])
const refUpload = ref<{ name: string; size: number; progress: number; error: string } | null>(null)
const showRefMedia = ref(false)
const uploadStartAt = ref(0)
const playing = ref<VideoView | null>(null)
const dragOver = ref(false)
const showScriptPreview = ref(false)
const showImportDrawer = ref(false)
const showAlbumModal = ref(false)
const albumVideoId = ref('')
const mobileMode = isMobileDevice() || isIOS()
const allowAlbumSave = computed(() => canShareVideoFiles() || isIOS())
const reconnecting = ref(false)
let source: EventSource | null = null
let unmounted = false
let reconnectTimer: number | null = null
let syncing = false
let wasRunning = false

const busy = computed(() => !!snap.value?.running)
const overallPct = computed(() => snap.value?.progress ?? 0)
const uploading = computed(() => uploads.value.some((u) => u.progress < 1 && !u.error))
const uploadStats = computed(() => {
  const active = uploads.value.filter((u) => !u.error)
  const totalBytes = active.reduce((s, u) => s + u.size, 0)
  const doneBytes = active.reduce((s, u) => s + u.size * u.progress, 0)
  const pct = totalBytes > 0 ? Math.min(100, Math.round((doneBytes / totalBytes) * 100)) : 0
  const elapsed = uploadStartAt.value > 0 ? Math.max(0.5, (Date.now() - uploadStartAt.value) / 1000) : 1
  const rate = doneBytes / elapsed
  return { count: active.length, pct, rate }
})
const hasResults = computed(() => !!snap.value?.videos.some((v) => v.has_cutlist))
const hasOutputs = computed(() => !!snap.value?.videos.some((v) => v.has_output))
const outputCount = computed(() => snap.value?.videos.filter((v) => v.has_output).length ?? 0)
const analysed = computed(() => !!snap.value?.script.sentences.length)
const isRefVideo = computed(() =>
  ['.mov', '.mp4', '.m4v', '.webm'].includes((snap.value?.reference?.ext || '').toLowerCase()),
)

function openAlbumModal(vid = '') {
  albumVideoId.value = vid
  showAlbumModal.value = true
}

const batchStats = computed(() => {
  const vs = snap.value?.videos ?? []
  const total = vs.length
  const done = vs.filter((v) => v.status === 'done').length
  const asrDone = vs.filter((v) => v.has_asr).length
  const decDone = vs.filter((v) => v.has_decision).length
  const cutDone = vs.filter((v) => v.has_cutlist).length
  const outDone = vs.filter((v) => v.has_output).length

  const rawTotal = vs.reduce((s, v) => s + (v.raw_duration || 0), 0)
  const outTotal = vs.reduce((s, v) => s + (v.out_duration || 0), 0)
  const trimmedTotal = Math.max(0, rawTotal - outTotal)
  const trimPct = rawTotal > 0 && outTotal > 0 ? Math.round((trimmedTotal / rawTotal) * 100) : 0

  let totalCuts = 0
  let spliceCuts = 0
  let pauseCuts = 0
  let keptUnits = 0
  let droppedUnits = 0
  const reasonCounts: Record<string, number> = {}

  for (const v of vs) {
    totalCuts += v.cuts ?? 0
    for (const p of v.pauses || []) {
      if (p.kind === '收紧停顿') pauseCuts += 1
      else spliceCuts += 1
    }
    const ds = v.decision_summary
    if (ds) {
      keptUnits += ds.kept || 0
      droppedUnits += ds.dropped || 0
      for (const [k, cnt] of Object.entries(ds.reasons || {})) {
        reasonCounts[k] = (reasonCounts[k] || 0) + cnt
      }
    }
  }

  const topReasons = Object.entries(reasonCounts).sort((a, b) => b[1] - a[1])

  return {
    total,
    done,
    asrDone,
    decDone,
    cutDone,
    outDone,
    rawTotal,
    outTotal,
    trimmedTotal,
    trimPct,
    totalCuts,
    spliceCuts,
    pauseCuts,
    keptUnits,
    droppedUnits,
    topReasons,
  }
})

const pipelineStages = computed(() => {
  const st = batchStats.value
  const total = st.total || 0
  const vs = snap.value?.videos ?? []
  const msg = snap.value?.batch.message || ''
  const sents = snap.value?.script.sentences.length || 0

  const stageState = (doneCount: number, isWorking: boolean): 'done' | 'active' | 'pending' => {
    if (total > 0 && doneCount >= total) return 'done'
    if (busy.value && (isWorking || doneCount > 0)) return 'active'
    if (doneCount > 0) return 'active'
    return 'pending'
  }

  const inPhaseA = vs.some((v) => v.status === 'working' && ['读取视频', '提取音频', '语音转文字'].includes(v.stage))
  const inDecide = vs.some((v) => v.status === 'working' && v.stage === 'AI 判断剪辑点') || msg.includes('判断剪辑点')
  const inPlan = msg.includes('统计节奏')
  const inRender = vs.some((v) => v.status === 'working' && ['排队导出', '导出成片'].includes(v.stage)) || msg.includes('导出成片')

  return [
    { no: '01', mode: '并行', title: '豆包语音转写', state: stageState(st.asrDone, inPhaseA), progress: `${st.asrDone}/${total}` },
    { no: '02', mode: '整批', title: '还原标准稿', state: sents > 0 ? 'done' : busy.value && msg.includes('整理稿子') ? 'active' : 'pending', progress: sents > 0 ? `${sents}句` : '—' },
    { no: '03', mode: '并行', title: 'AI 去留判断', state: stageState(st.decDone, inDecide), progress: `${st.decDone}/${total}` },
    { no: '04', mode: '整批', title: '停顿基准算刀', state: stageState(st.cutDone, inPlan), progress: `${st.cutDone}/${total}` },
    { no: '05', mode: '导出', title: '渲染成片 MP4', state: stageState(st.outDone, inRender), progress: `${st.outDone}/${total}` },
  ]
})

function videoStepNodes(v: VideoView) {
  const s1 = v.has_asr ? 'done' : v.status === 'working' && ['读取视频', '提取音频', '语音转文字'].includes(v.stage) ? 'active' : 'pending'
  const s2 = v.has_decision ? 'done' : v.status === 'working' && v.stage === 'AI 判断剪辑点' ? 'active' : 'pending'
  const s3 = v.has_cutlist ? 'done' : v.status === 'working' && v.stage === '等待整批分析' ? 'active' : 'pending'
  const s4 = v.has_output && !v.stale ? 'done' : v.status === 'working' && ['排队导出', '导出成片'].includes(v.stage) ? 'active' : 'pending'
  return [
    { label: '转写', state: s1 },
    { label: '决策', state: s2 },
    { label: '算刀', state: s3 },
    { label: '成片', state: s4 },
  ]
}

interface VideoBladeCard {
  index: number
  cutStart: number
  cutEnd: number
  cutDur: number
  kind: string
  pauseBefore: number | null
  pauseAfter: number | null
  norm: number | null
  leftPct: number
  widthPct: number
}

function buildVideoTrack(v: VideoView) {
  const raw = v.raw_duration || 0
  const spans: Span[] = v.spans || []
  const pauses: Pause[] = v.pauses || []
  if (!raw || !spans.length) {
    return { keptBlocks: [], cutBlocks: [], headPct: 0, tailPct: 0, tailLeftPct: 100 }
  }

  const pauseMap = new Map<string, Pause>()
  for (const p of pauses) {
    pauseMap.set(`${p.unit_before}:${p.unit_after}`, p)
  }

  const keptBlocks = spans.map((sp, i) => ({
    index: i + 1,
    start: sp.start,
    end: sp.end,
    dur: +(sp.end - sp.start).toFixed(2),
    leftPct: (sp.start / raw) * 100,
    widthPct: Math.max(0.4, ((sp.end - sp.start) / raw) * 100),
  }))

  const cutBlocks: VideoBladeCard[] = []
  for (let i = 0; i < spans.length - 1; i++) {
    const cur = spans[i]
    const nxt = spans[i + 1]
    const p = pauseMap.get(`${cur.unit_to}:${nxt.unit_from}`) ?? pauses[i]
    const cutStart = cur.end
    const cutEnd = nxt.start
    const cutDur = Math.max(0, +(cutEnd - cutStart).toFixed(2))
    cutBlocks.push({
      index: i + 1,
      cutStart,
      cutEnd,
      cutDur,
      kind: p?.kind || '接缝',
      pauseBefore: p?.before ?? null,
      pauseAfter: p?.after ?? null,
      norm: p?.norm != null ? +p.norm.toFixed(2) : null,
      leftPct: (cutStart / raw) * 100,
      widthPct: Math.max(0.65, ((cutEnd - cutStart) / raw) * 100),
    })
  }

  const headPct = Math.max(0, (spans[0].start / raw) * 100)
  const lastEnd = spans[spans.length - 1].end
  const tailLeftPct = (lastEnd / raw) * 100
  const tailPct = Math.max(0, ((raw - lastEnd) / raw) * 100)

  return { keptBlocks, cutBlocks, headPct, tailPct, tailLeftPct }
}

function videoTrimPct(v: VideoView): number {
  if (!v.raw_duration || !v.out_duration) return 0
  return Math.max(0, Math.round(((v.raw_duration - v.out_duration) / v.raw_duration) * 100))
}

const maxPauseNorm = computed(() => {
  if (!overview.value) return 1.5
  const vals = overview.value.pause_after.filter((x): x is number => x != null)
  return Math.max(1.5, ...vals)
})

function apply(s: Snapshot) {
  const finished = wasRunning && !s.running && s.batch.status === 'done'
  wasRunning = !!s.running
  snap.value = s
  const doneCount = s.videos.filter((v) => v.status === 'done').length
  if (s.running) {
    document.title = `剪辑中 ${s.progress ?? 0}% (${doneCount}/${s.videos.length}) · ${s.batch.name}`
  } else if (s.batch.status === 'done') {
    document.title = `已完成 · ${s.batch.name}`
  } else {
    document.title = `${s.batch.name} · 智能口播剪辑`
  }
  if (!scriptDirty.value) scriptDraft.value = s.batch.script_text
  // 若尚未产生任何剪辑结果，自动展开上传区便于导入视频
  if (!s.videos.some((v) => v.has_cutlist)) {
    showImportDrawer.value = true
  }
  if (finished) {
    message.success('本批视频已全部剪辑完成，可直接存入手机相册')
  }
}

function scheduleReconnect() {
  if (unmounted || reconnectTimer !== null) return
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    if (!unmounted && document.visibilityState === 'visible') {
      syncOnWake(true)
    }
  }, 2500)
}

function connect() {
  if (unmounted) return
  if (source) {
    source.close()
    source = null
  }
  const es = new EventSource(`/api/batches/${props.id}/events`)
  source = es
  es.onmessage = (e) => {
    reconnecting.value = false
    apply(JSON.parse(e.data))
  }
  es.addEventListener('gone', () => {
    es.close()
    source = null
    router.replace('/')
  })
  es.onerror = () => {
    // iPhone 锁屏或切回微信时，系统会暂停并断开长连接；唤醒或回到页面时立即重拉并重连
    es.close()
    if (source === es) source = null
    if (snap.value?.running) {
      reconnecting.value = true
    }
    scheduleReconnect()
  }
}

async function syncOnWake(silent = true) {
  if (unmounted || syncing) return
  syncing = true
  try {
    const latest = await api.batch(props.id)
    apply(latest)
    if (latest.videos.some((v) => v.has_cutlist)) {
      api.overview(props.id).then((ov) => {
        if (!unmounted) overview.value = ov
      }).catch(() => {})
    }
    reconnecting.value = false
  } catch (e) {
    if (!silent) message.error((e as Error).message)
  } finally {
    syncing = false
    if (!unmounted && (!source || source.readyState === EventSource.CLOSED)) {
      connect()
    }
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    syncOnWake(true)
  }
}

function onWakeEvent() {
  syncOnWake(true)
}

const overviewKey = computed(() =>
  snap.value ? snap.value.videos.map((v) => `${v.id}:${v.has_cutlist}:${v.cuts}:${v.out_duration}`).join('|') : '',
)
watch(overviewKey, async () => {
  if (!hasResults.value) return (overview.value = null)
  try {
    overview.value = await api.overview(props.id)
  } catch {
    /* 处理过程中总览暂时取不到，不提示 */
  }
})

async function run(fn: () => Promise<unknown>, ok?: string) {
  try {
    await fn()
    if (ok) message.success(ok)
  } catch (e) {
    message.error((e as Error).message)
  }
}

async function saveScript() {
  await run(async () => {
    apply(await api.patchBatch(props.id, '', scriptDraft.value))
    scriptDirty.value = false
  }, '稿子已保存')
}

let uploadUidSeq = 0

async function addFiles(files: FileList | File[] | null) {
  if (!files) return
  const list = Array.from(files)
  if (!list.length) return
  if (!uploading.value) {
    uploadStartAt.value = Date.now()
  }

  // 先将本批选择的文件全部加入队列，再同时并行启动（最多 10 文件协同全局分片调度）
  const jobs = list.map((file) => {
    const row: UploadItem = { uid: `${++uploadUidSeq}-${file.name}`, name: file.name, size: file.size, progress: 0, error: '', file }
    uploads.value.push(row)
    return { file, row: uploads.value[uploads.value.length - 1] }
  })

  await acquireWakeLock()
  try {
    const FILE_CONCURRENCY = 10
    let cursor = 0
    async function worker() {
      while (cursor < jobs.length) {
        const { file, row } = jobs[cursor++]
        try {
          await uploadVideo(props.id, file, (p) => (row.progress = p))
          row.progress = 1
        } catch (e) {
          row.error = (e as Error).message
        }
      }
    }
    await Promise.all(Array.from({ length: Math.min(FILE_CONCURRENCY, jobs.length) }, worker))
    uploads.value = uploads.value.filter((u) => u.error || u.progress < 1)
  } finally {
    await releaseWakeLock()
  }
}

async function retryUpload(row: UploadItem) {
  row.error = ''
  row.progress = 0
  await acquireWakeLock()
  try {
    await uploadVideo(props.id, row.file, (p) => (row.progress = p))
    row.progress = 1
    uploads.value = uploads.value.filter((u) => u.error || u.progress < 1)
  } catch (e) {
    row.error = (e as Error).message
  } finally {
    await releaseWakeLock()
  }
}

function onBeforeUnload(ev: BeforeUnloadEvent) {
  if (uploading.value) {
    ev.preventDefault()
    ev.returnValue = ''
  }
}

function onFilePick(ev: Event) {
  const el = ev.target as HTMLInputElement
  // 在 WebKit / iOS 下先拷贝 File[] 再清空 input，避免异步上传时 FileList 引用被置空
  const picked = el.files ? Array.from(el.files) : []
  el.value = ''
  addFiles(picked)
}

function onDrop(e: DragEvent) {
  dragOver.value = false
  addFiles(e.dataTransfer?.files ?? null)
}

async function uploadRefFile(file: File) {
  refUpload.value = { name: file.name, size: file.size, progress: 0, error: '' }
  showRefMedia.value = false
  await acquireWakeLock()
  try {
    const info = await uploadReference(props.id, file, (p) => {
      if (refUpload.value) refUpload.value.progress = p
    })
    if (snap.value) snap.value.reference = info
    refUpload.value = null
    message.success('标准示范已上传，点击「开始剪辑 / 继续处理」按示范对齐剪辑')
  } catch (e) {
    if (refUpload.value) refUpload.value.error = (e as Error).message
  } finally {
    await releaseWakeLock()
  }
}

function onRefPick(ev: Event) {
  const el = ev.target as HTMLInputElement
  const f = el.files?.[0] ?? null
  el.value = ''
  if (f) uploadRefFile(f)
}

const removeRef = () =>
  run(async () => {
    await api.deleteReference(props.id)
    showRefMedia.value = false
    if (snap.value) snap.value.reference = null
  }, '已移除标准示范')

const start = (force = false) =>
  run(async () => {
    if (scriptDirty.value) await saveScript()
    apply(await api.startBatch(props.id, force))
    if (mobileMode) {
      message.info('已交由云端自动剪辑，现在可随时锁屏或切回微信')
    }
  })
const removeVideo = (v: VideoView) => run(() => api.deleteVideo(v.id), `已移除 ${v.filename}`)
const clean = () => run(async () => message.success(`已清理，释放 ${fmt.size((await api.cleanBatch(props.id)).freed)}`))
const removeBatch = () =>
  run(async () => {
    await api.deleteBatch(props.id)
    router.replace('/')
  })

function cellClass(status: string) {
  return { ok: status === '一遍过', redo: status === '重读', miss: status === '漏读' }
}

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('pageshow', onWakeEvent)
  window.addEventListener('online', onWakeEvent)
  window.addEventListener('beforeunload', onBeforeUnload)
  await run(async () => apply(await api.batch(props.id)))
  connect()
  const pending = consumePendingFiles()
  const pendingRef = consumePendingRefFile()
  if (pending.length || pendingRef) {
    showImportDrawer.value = true
  }
  if (pendingRef) {
    uploadRefFile(pendingRef)
  }
  if (pending.length) {
    addFiles(pending)
  }
})
onBeforeUnmount(() => {
  unmounted = true
  if (reconnectTimer !== null) {
    clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
  source?.close()
  source = null
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('pageshow', onWakeEvent)
  window.removeEventListener('online', onWakeEvent)
  window.removeEventListener('beforeunload', onBeforeUnload)
  document.title = '智能口播剪辑'
})
</script>

<template>
  <template v-if="snap">
    <!-- 顶部操作栏 -->
    <header class="page-head">
      <div class="head-left">
        <button type="button" class="back-btn" @click="router.push('/')">← 全部批次</button>
        <div class="title-row">
          <h1>{{ snap.batch.name }}</h1>
          <span class="status-pill">
            <i
              class="status-dot"
              :class="{
                done: snap.batch.status === 'done',
                run: snap.batch.status === 'running',
                err: snap.batch.status === 'error',
              }"
            />
            {{ STATUS_TEXT[snap.batch.status] ?? snap.batch.status }}
          </span>
          <span v-if="snap.batch.message" class="head-msg">{{ snap.batch.message }}</span>
        </div>
      </div>

      <NSpace align="center">
        <template v-if="hasOutputs">
          <NButton v-if="allowAlbumSave" type="primary" :disabled="busy" @click="openAlbumModal('')">
            存入手机相册 ({{ outputCount }}条)
          </NButton>
          <NButton
            :type="allowAlbumSave ? 'default' : 'primary'"
            tag="a"
            :href="`/api/batches/${id}/download`"
            :disabled="busy"
          >
            {{ allowAlbumSave ? '下载 (.zip)' : '全部下载 (.zip)' }}
          </NButton>
        </template>
        <NPopconfirm @positive-click="clean">
          <template #trigger><NButton :disabled="busy">清理中间文件</NButton></template>
          删掉原片副本、音频和预览小样，只留成片。清理后这一批不能再调整或重新导出。
        </NPopconfirm>
        <NPopconfirm @positive-click="removeBatch">
          <template #trigger><NButton quaternary type="error" :disabled="busy">删除批次</NButton></template>
          删除这个批次的全部文件？
        </NPopconfirm>
      </NSpace>
    </header>

    <NAlert v-if="snap.batch.status === 'error'" type="error" class="block" :title="snap.batch.message" />

    <!-- 一体化批次概览与协同流水线主卡（收敛为一个完整面板，减少碎卡堆叠） -->
    <section class="studio-card master-panel block">
      <!-- 第一层：核心数据指标横栏 -->
      <div class="kpi-row">
        <div class="kpi-cell">
          <div class="kpi-label">批次进度</div>
          <div class="kpi-num">
            <template v-if="busy">{{ overallPct }}% <span class="kpi-denom">({{ batchStats.done }}/{{ batchStats.total }} 条)</span></template>
            <template v-else>{{ batchStats.done }} <span class="kpi-denom">/ {{ batchStats.total }} 条</span></template>
          </div>
          <div class="kpi-sub">
            <template v-if="batchStats.total && batchStats.done === batchStats.total">已全部完成分析与导出</template>
            <template v-else-if="busy">{{ snap.batch.message || '正在协同处理中…' }}</template>
            <template v-else>等待处理</template>
          </div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-label">时长精简</div>
          <div class="kpi-num">
            <template v-if="batchStats.outTotal > 0">-{{ batchStats.trimPct }}%</template>
            <template v-else>—</template>
          </div>
          <div class="kpi-sub" v-if="batchStats.rawTotal > 0">
            {{ fmt.dur(batchStats.rawTotal) }} → {{ fmt.dur(batchStats.outTotal || 0) }}
            <template v-if="batchStats.trimmedTotal > 0"> · 省 {{ fmt.dur(batchStats.trimmedTotal) }}</template>
          </div>
          <div class="kpi-sub" v-else>分析完成后显示省时对比</div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-label">精准下刀</div>
          <div class="kpi-num">{{ batchStats.totalCuts }} <span class="kpi-denom">刀</span></div>
          <div class="kpi-sub">内容接缝 {{ batchStats.spliceCuts }} · 停顿收紧 {{ batchStats.pauseCuts }}</div>
        </div>

        <div class="kpi-cell">
          <div class="kpi-label">AI 片段筛选</div>
          <div class="kpi-num">
            {{ batchStats.keptUnits }} <span class="kpi-denom">留 / {{ batchStats.droppedUnits }} 剪</span>
          </div>
          <div class="kpi-sub" v-if="batchStats.topReasons.length">
            {{ batchStats.topReasons.slice(0, 3).map(([r, c]) => `${r} ${c}`).join(' · ') }}
          </div>
          <div class="kpi-sub" v-else>完成逐段决策后展示分类占比</div>
        </div>
      </div>

      <!-- 第二层：五阶段协同流水线 & 快捷操作栏 -->
      <div class="pipe-bar">
        <div class="stepper">
          <div v-for="st in pipelineStages" :key="st.no" class="step-item" :class="st.state">
            <span class="step-check" :class="st.state">
              <template v-if="st.state === 'done'">✓</template>
              <template v-else>{{ st.no }}</template>
            </span>
            <div class="step-info">
              <div class="step-title">{{ st.title }}</div>
              <div class="step-meta">{{ st.mode }} · {{ st.progress }}</div>
            </div>
          </div>
        </div>

        <div class="pipe-actions">
          <NButton v-if="analysed" size="small" quaternary @click="showScriptPreview = !showScriptPreview">
            {{ showScriptPreview ? '收起标准稿' : `标准稿 (${snap.script.sentences.length}句)` }}
          </NButton>
          <NButton size="small" quaternary @click="showImportDrawer = !showImportDrawer">
            {{ showImportDrawer ? '收起导入' : '导入 / 改稿' }}
          </NButton>
          <NButton size="small" type="primary" :disabled="busy || uploading || !snap.videos.length" :loading="busy" @click="start(false)">
            {{ busy ? '处理中…' : hasResults ? '继续处理' : '开始剪辑' }}
          </NButton>
          <NPopconfirm v-if="hasResults" @positive-click="start(true)">
            <template #trigger><NButton size="small" :disabled="busy">AI 重判</NButton></template>
            会丢掉这一批里你手动调整过的保留/剪掉，重新判断每一条。语音转文字的结果会复用。
          </NPopconfirm>
        </div>
      </div>

      <!-- 实时总剪辑进度条 + 云端后台运行提示（手机锁屏或切回微信不中断处理） -->
      <div v-if="busy && !uploading" class="cloud-run-tip">
        <div class="cloud-top">
          <i class="cloud-dot" />
          <strong class="cloud-pct">总剪辑进度 {{ overallPct }}%</strong>
          <span class="cloud-stage">{{ snap.batch.message || '正在协同处理中' }}</span>
          <span v-if="reconnecting" class="cloud-sync-tag">正在同步最新进度…</span>
          <span v-else class="cloud-count">已完成 {{ batchStats.done }}/{{ batchStats.total }} 条</span>
        </div>
        <NProgress
          type="line"
          :percentage="overallPct"
          :height="6"
          :show-indicator="false"
          color="#18181b"
        />
        <div class="cloud-text">
          云端正在自动剪辑 · 现在可随时锁屏或切回微信，回到页面会自动同步最新进度（完成后即可存入相册）
        </div>
      </div>

      <!-- 展开区 A：还原后的标准稿 -->
      <div v-if="showScriptPreview && analysed" class="drawer-box">
        <div class="drawer-head">
          <span>
            {{
              snap.script.source === 'provided'
                ? '用户提供标准稿'
                : snap.script.source === 'reference'
                  ? '根据标准示范音视频提取'
                  : 'AI 综合全班朗读还原的标准稿'
            }}
          </span>
          <span class="muted">共 {{ snap.script.sentences.length }} 句</span>
        </div>
        <div class="sp-list">
          <span v-for="(s, i) in snap.script.sentences" :key="i" class="sp-item">
            <em>{{ i + 1 }}</em>{{ s }}
          </span>
        </div>
      </div>

      <!-- 展开区 B：上传视频、标准示范与稿件设定 -->
      <div v-if="showImportDrawer" class="drawer-box">
        <div class="upload-grid">
          <div>
            <label
              class="drop"
              :class="{ over: dragOver, disabled: busy }"
              @dragover.prevent="dragOver = true"
              @dragleave="dragOver = false"
              @drop.prevent="onDrop"
            >
              <div>{{ mobileMode ? '点击下方直接从手机相册多选视频' : '将同一篇稿子的视频拖入此处，或' }}</div>
              <span class="pick">
                {{ mobileMode ? '从相册多选视频' : '选择本地文件' }}
              </span>
              <input
                type="file"
                multiple
                accept="video/*,.mov,.mp4,.m4v"
                :disabled="busy"
                @change="onFilePick"
              />
              <div class="drop-hint">支持 .mov / .mp4 / .m4v · 可同时选中全班视频</div>
            </label>
            <div v-if="uploading" class="upload-summary">
              <span>正在并行上传 {{ uploadStats.count }} 条</span>
              <span class="us-sep">·</span>
              <span>{{ fmt.size(uploadStats.rate) }}/s</span>
              <span class="us-sep">·</span>
              <span>总进度 {{ uploadStats.pct }}%</span>
            </div>
            <div v-if="uploading && mobileMode" class="wakelock-tip">
              上传时建议保持页面在前台；若临时切回微信，已传分片会自动保留，回到页面自动续传
            </div>
            <div v-for="u in uploads" :key="u.uid" class="uploading">
              <span class="up-name">{{ u.name }}</span>
              <template v-if="u.error">
                <span class="err">{{ u.error }}</span>
                <NButton size="tiny" quaternary @click="retryUpload(u)">重试</NButton>
              </template>
              <template v-else>
                <NProgress type="line" :percentage="Math.round(u.progress * 100)" :show-indicator="false" :height="4" style="width: 180px" />
                <span class="up-pct">{{ Math.round(u.progress * 100) }}%</span>
              </template>
            </div>
          </div>

          <div class="right-import-col">
            <div>
              <div class="field-label">稿子原文 <span class="opt">可选 · 留空则由示范或全班自动还原</span></div>
              <NInput
                v-model:value="scriptDraft"
                type="textarea"
                :autosize="{ minRows: 3, maxRows: 6 }"
                :disabled="busy"
                placeholder="把这一批的稿子贴在这里"
                @update:value="scriptDirty = true"
              />
              <div v-if="scriptDirty" class="dirty-tip">稿子有改动，点击「开始 / 继续处理」时自动保存</div>
            </div>

            <div class="ref-card">
              <div class="ref-head">
                <span class="field-label" style="margin-bottom: 0">
                  标准示范音视频 <span class="opt">可选 · 自动保护道具声与拟声词</span>
                </span>
                <span v-if="snap.reference?.anchors_count" class="ref-badge">
                  {{ snap.reference.anchors_count }} 处音效锚点
                </span>
              </div>

              <div v-if="refUpload" class="ref-uploading">
                <div class="ref-up-top">
                  <span class="up-name">{{ refUpload.name }}</span>
                  <span v-if="refUpload.error" class="err">{{ refUpload.error }}</span>
                  <span v-else class="up-pct">{{ Math.round(refUpload.progress * 100) }}%</span>
                </div>
                <NProgress v-if="!refUpload.error" type="line" :percentage="Math.round(refUpload.progress * 100)" :show-indicator="false" :height="4" />
              </div>

              <div v-else-if="snap.reference" class="ref-existing">
                <div class="ref-info">
                  <span class="ref-fn">{{ snap.reference.filename }}</span>
                  <span class="ref-meta">
                    <template v-if="snap.reference.duration">{{ fmt.dur(snap.reference.duration) }} · </template>
                    {{ fmt.size(snap.reference.size) }} · {{ snap.reference.stage }}
                  </span>
                </div>
                <div v-if="snap.reference.error" class="err" style="font-size: 12px">{{ snap.reference.error }}</div>
                <div class="ref-actions">
                  <NButton v-if="snap.reference.has_media" size="tiny" quaternary @click="showRefMedia = !showRefMedia">
                    {{ showRefMedia ? '收起试听' : '试听示范' }}
                  </NButton>
                  <label class="ref-replace" :class="{ disabled: busy }">
                    替换
                    <input
                      type="file"
                      accept="audio/*,video/*,.mp3,.m4a,.wav,.aac,.ogg,.flac,.caf,.mov,.mp4,.m4v"
                      :disabled="busy"
                      @change="onRefPick"
                    />
                  </label>
                  <NButton size="tiny" quaternary :disabled="busy" @click="removeRef">移除</NButton>
                </div>
                <div v-if="showRefMedia && snap.reference.has_media" class="ref-player-wrap">
                  <video
                    v-if="isRefVideo"
                    :src="`/api/batches/${id}/reference/media?t=${snap.reference.uploaded_at || 0}`"
                    controls
                    playsinline
                    webkit-playsinline
                    class="ref-video"
                  />
                  <audio
                    v-else
                    :src="`/api/batches/${id}/reference/media?t=${snap.reference.uploaded_at || 0}`"
                    controls
                    class="ref-audio"
                  />
                </div>
              </div>

              <label v-else class="ref-drop" :class="{ disabled: busy }">
                <span>+ 上传老师示范录音或视频（.m4a / .mp3 / .wav / .mov）</span>
                <input
                  type="file"
                  accept="audio/*,video/*,.mp3,.m4a,.wav,.aac,.ogg,.flac,.caf,.mov,.mp4,.m4v"
                  :disabled="busy"
                  @change="onRefPick"
                />
              </label>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- 专业音轨列表视图（Studio Track List）：单张大白卡内部按三栏整洁排布，横纵时间轴对齐对比 -->
    <section class="studio-card tracks-panel block">
      <div class="tracks-head">
        <div class="th-left">
          <h2>剪辑轨道与刀口分布</h2>
          <span class="th-count">{{ snap.videos.length }} 条视频</span>
        </div>
        <div class="th-legend">
          <span><i class="lg keep" />保留语音</span>
          <span><i class="lg cut" />内容切口</span>
          <span><i class="lg pause" />停顿收紧</span>
          <span><i class="lg trim" />首尾修剪</span>
        </div>
      </div>

      <div v-if="!snap.videos.length" class="empty-box">
        <NEmpty description="还没有上传视频，请点击上方「导入 / 改稿」拖入视频" />
      </div>

      <div v-else class="track-table">
        <div v-for="(v, vIdx) in snap.videos" :key="v.id" class="t-row">
          <!-- 左栏：序号 + 文件名 + 时长精简 + 刀数 -->
          <div class="t-info">
            <div class="ti-top">
              <span class="ti-idx">{{ String(vIdx + 1).padStart(2, '0') }}</span>
              <span class="ti-name">{{ v.filename }}</span>
              <span v-if="v.status === 'working'" class="ti-state working">{{ v.stage }}</span>
              <NTooltip v-else-if="v.status === 'error'">
                <template #trigger><span class="ti-state err">失败</span></template>
                {{ v.message }}
              </NTooltip>
              <span v-else-if="v.status !== 'done'" class="ti-state idle">{{ v.stage }}</span>
              <span v-if="v.stale" class="ti-state warn">待重导出</span>
            </div>

            <div class="ti-meta" v-if="v.raw_duration">
              <span>{{ fmt.dur(v.raw_duration) }}</span>
              <template v-if="v.out_duration != null">
                <span>→</span>
                <strong>{{ fmt.dur(v.out_duration) }}</strong>
                <span v-if="videoTrimPct(v) > 0" class="ti-save">-{{ videoTrimPct(v) }}%</span>
              </template>
              <span class="ti-sep">·</span>
              <span class="ti-cuts" :class="{ zero: !v.cuts }">
                {{ v.cuts ? `${v.cuts} 刀` : '无切口' }}
              </span>
            </div>

            <div v-if="v.status !== 'done'" class="mini-steps">
              <span v-for="node in videoStepNodes(v)" :key="node.label" class="mini-step" :class="node.state">
                <i class="m-dot" />{{ node.label }}
              </span>
            </div>

            <div v-if="v.status === 'working' && v.stage === '导出成片'" class="render-bar">
              <NProgress type="line" :percentage="Math.round(v.progress * 100)" :height="3" />
            </div>
          </div>

          <!-- 中栏：深钛灰极简时间轴 + 刀口胶囊 -->
          <div class="t-timeline">
            <template v-if="v.has_cutlist && v.raw_duration">
              <div class="tl-box">
                <div class="tl-ruler">
                  <span>0:00</span>
                  <span>{{ fmt.clock(v.raw_duration * 0.5) }}</span>
                  <span>{{ fmt.clock(v.raw_duration) }}</span>
                </div>
                <div class="track-bar">
                  <div
                    v-if="buildVideoTrack(v).headPct > 0.2"
                    class="seg seg-trim"
                    :style="{ left: '0%', width: buildVideoTrack(v).headPct + '%' }"
                    title="片头空白修剪"
                  />

                  <NTooltip v-for="kb in buildVideoTrack(v).keptBlocks" :key="'k' + kb.index" placement="top">
                    <template #trigger>
                      <div
                        class="seg seg-keep"
                        :style="{ left: kb.leftPct + '%', width: kb.widthPct + '%' }"
                        @click="router.push(`/video/${v.id}`)"
                      />
                    </template>
                    保留段 #{{ kb.index }} · {{ fmt.clock(kb.start) }} – {{ fmt.clock(kb.end) }}（{{ kb.dur }}s）
                  </NTooltip>

                  <NTooltip v-for="cb in buildVideoTrack(v).cutBlocks" :key="'c' + cb.index" placement="top">
                    <template #trigger>
                      <div
                        class="seg seg-cut"
                        :class="{ pause: cb.kind === '收紧停顿' }"
                        :style="{ left: cb.leftPct + '%', width: cb.widthPct + '%' }"
                        @click="router.push({ path: `/video/${v.id}`, query: { blade: String(cb.index) } })"
                      >
                        <span class="blade-pin" :class="{ pause: cb.kind === '收紧停顿' }">{{ cb.index }}</span>
                      </div>
                    </template>
                    <div>
                      <strong>第 {{ cb.index }} 刀（{{ cb.kind }}）</strong><br />
                      {{ fmt.clock(cb.cutStart) }} → {{ fmt.clock(cb.cutEnd) }}（减 {{ cb.cutDur }}s）
                      <template v-if="cb.kind === '收紧停顿' && cb.pauseBefore != null">
                        <br />停顿 {{ cb.pauseBefore }}s → {{ cb.pauseAfter }}s
                      </template>
                    </div>
                  </NTooltip>

                  <div
                    v-if="buildVideoTrack(v).tailPct > 0.2"
                    class="seg seg-trim"
                    :style="{ left: buildVideoTrack(v).tailLeftPct + '%', width: buildVideoTrack(v).tailPct + '%' }"
                    title="片尾空白修剪"
                  />
                </div>
              </div>

              <div v-if="buildVideoTrack(v).cutBlocks.length" class="blade-foot">
                <button
                  v-for="cb in buildVideoTrack(v).cutBlocks"
                  :key="'bp' + cb.index"
                  type="button"
                  class="blade-chip"
                  @click="router.push({ path: `/video/${v.id}`, query: { blade: String(cb.index) } })"
                >
                  <i class="bc-dot" :class="{ pause: cb.kind === '收紧停顿' }" />
                  <span class="bc-idx">第{{ cb.index }}刀</span>
                  <span class="bc-time">{{ fmt.clock(cb.cutStart) }}–{{ fmt.clock(cb.cutEnd) }}</span>
                  <span class="bc-detail">
                    <template v-if="cb.kind === '收紧停顿'">停顿{{ cb.pauseBefore ?? '?' }}s→{{ cb.pauseAfter ?? '?' }}s</template>
                    <template v-else>-{{ cb.cutDur }}s</template>
                  </span>
                </button>
                <span class="v-reasons-inline" v-if="Object.keys(v.decision_summary?.reasons || {}).length">
                  {{ Object.entries(v.decision_summary.reasons).map(([r, c]) => `${r} ${c}`).join(' · ') }}
                </span>
              </div>
            </template>
            <div v-else class="tl-empty">等待分析生成时间轴…</div>
          </div>

          <!-- 右栏：克制操作区 -->
          <div class="t-ops">
            <NButton v-if="v.has_cutlist" size="small" type="primary" @click="router.push(`/video/${v.id}`)">
              精修
            </NButton>
            <NButton v-if="v.has_output" size="small" quaternary @click="playing = v">播放</NButton>
            <NButton v-if="v.has_output && allowAlbumSave" size="small" quaternary @click="openAlbumModal(v.id)">
              存相册
            </NButton>
            <NButton v-if="v.has_output" size="small" quaternary tag="a" :href="`/api/videos/${v.id}/output?download=1`">下载</NButton>
            <NPopconfirm v-if="!busy" @positive-click="removeVideo(v)">
              <template #trigger><NButton size="small" quaternary>移除</NButton></template>
              从这一批里移除 {{ v.filename }}？
            </NPopconfirm>
          </div>
        </div>
      </div>
    </section>

    <!-- 全班协同总览矩阵：无绿极简横线表 -->
    <section v-if="overview && analysed" class="studio-card matrix-card block">
      <div class="tracks-head">
        <div>
          <h2>全班协同朗读与停顿基准</h2>
          <span class="th-sub">
            {{ overview.source === 'provided' ? '用户提供标准稿' : overview.source === 'reference' ? '标准示范音视频' : 'AI 综合全班还原' }} · 悬停单元格查看保留与剪除原话
          </span>
        </div>
        <div class="th-legend">
          <span><i class="ml-dot ok" />一遍过</span>
          <span><i class="ml-dot redo" />重读 / 师=老师提示</span>
          <span><i class="ml-dot miss" />漏读</span>
        </div>
      </div>

      <div class="scroll">
        <table class="overview">
          <thead>
            <tr>
              <th class="sent">标准稿句段</th>
              <th class="pause">全班停顿基准</th>
              <th v-for="c in overview.videos" :key="c.video_id">
                <a @click="router.push(`/video/${c.video_id}`)">{{ c.filename.replace(/\.[^.]+$/, '') }}</a>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(s, i) in overview.sentences" :key="i">
              <td class="sent"><span class="sent-no">{{ i + 1 }}</span>{{ s }}</td>
              <td class="pause">
                <div v-if="overview.pause_after[i] != null" class="pause-bar-cell">
                  <div class="pause-bar-bg">
                    <div
                      class="pause-bar-fill"
                      :style="{ width: Math.min(100, (overview.pause_after[i]! / maxPauseNorm) * 100) + '%' }"
                    />
                  </div>
                  <span class="pause-val">{{ overview.pause_after[i]!.toFixed(2) }}s</span>
                </div>
                <span v-else class="muted">—</span>
              </td>
              <td v-for="c in overview.videos" :key="c.video_id">
                <NTooltip :disabled="!c.rows[i].dropped.length && !c.rows[i].kept" placement="top" style="max-width: 420px">
                  <template #trigger>
                    <span class="m-badge" :class="cellClass(c.rows[i].status)" @click="router.push(`/video/${c.video_id}`)">
                      <template v-if="c.rows[i].status === '一遍过'">✓</template>
                      <template v-else-if="c.rows[i].status === '漏读'">漏</template>
                      <template v-else>{{ c.rows[i].redo || '' }}{{ c.rows[i].teacher ? '师' : '' }}</template>
                    </span>
                  </template>
                  <div v-if="c.rows[i].kept"><strong>保留：</strong>{{ c.rows[i].kept }}</div>
                  <div v-if="c.rows[i].dropped.length"><strong>剪掉：</strong>{{ c.rows[i].dropped.join(' / ') }}</div>
                </NTooltip>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <NModal :show="!!playing" preset="card" :title="playing?.filename" style="width: min(780px, 94vw)" @update:show="playing = null">
      <video v-if="playing" :src="`/api/videos/${playing.id}/output?t=${playing.out_duration}`" controls autoplay playsinline webkit-playsinline class="player" />
    </NModal>

    <AlbumSaveModal v-model:show="showAlbumModal" :batch-id="id" :video-id="albumVideoId" />
  </template>
</template>

<style scoped>
.block {
  margin-bottom: 18px;
}

/* 顶部导航头 */
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}
.back-btn {
  border: none;
  background: transparent;
  padding: 0;
  font-size: 13px;
  color: #52525b;
  cursor: pointer;
  margin-bottom: 6px;
  font-weight: 500;
}
.back-btn:hover {
  color: #18181b;
}
.title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
h1 {
  margin: 0;
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: #18181b;
  line-height: 1.2;
}
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #3f3f46;
  background: #ffffff;
  border: 1px solid rgba(0, 0, 0, 0.06);
  padding: 3px 10px;
  border-radius: 999px;
}
.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #a1a1aa;
}
.status-dot.done {
  background: #18181b;
}
.status-dot.run {
  background: #3b82f6;
}
.status-dot.err {
  background: #e11d48;
}
.head-msg {
  font-size: 13px;
  color: #71717a;
}

/* 一体化概览面板 */
.master-panel {
  overflow: hidden;
}
.kpi-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}
.kpi-cell {
  padding: 18px 22px;
  border-right: 1px solid #f0f0f3;
}
.kpi-cell:last-child {
  border-right: none;
}
.kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: #71717a;
  margin-bottom: 6px;
}
.kpi-num {
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: #18181b;
  line-height: 1.1;
}
.kpi-denom {
  font-size: 13px;
  font-weight: 500;
  color: #71717a;
}
.kpi-sub {
  margin-top: 6px;
  font-size: 12px;
  color: #71717a;
}

/* 流水线横条 */
.pipe-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 13px 22px;
  border-top: 1px solid #f0f0f3;
  background: #fafafa;
}
.stepper {
  display: flex;
  align-items: center;
  gap: 22px;
  flex-wrap: wrap;
  flex: 1;
}
.step-item {
  display: flex;
  align-items: center;
  gap: 8px;
}
.step-check {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  font-size: 10px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: #e4e4e7;
  color: #71717a;
}
.step-check.done {
  background: #18181b;
  color: #ffffff;
}
.step-check.active {
  background: #3b82f6;
  color: #ffffff;
}
.step-title {
  font-size: 12px;
  font-weight: 600;
  color: #18181b;
  line-height: 1.2;
}
.step-meta {
  font-size: 11px;
  color: #71717a;
}
.pipe-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.cloud-run-tip {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 22px;
  border-top: 1px solid #f0f0f3;
  background: #fafafa;
  font-size: 12px;
  color: #3f3f46;
}
.cloud-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.cloud-pct {
  color: #18181b;
  font-size: 13px;
  font-weight: 600;
}
.cloud-stage {
  color: #52525b;
}
.cloud-count,
.cloud-sync-tag {
  margin-left: auto;
  font-size: 11px;
  color: #71717a;
}
.cloud-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #3b82f6;
  flex-shrink: 0;
  animation: cloud-pulse 1.6s ease-in-out infinite;
}
.cloud-text {
  line-height: 1.5;
  color: #71717a;
}
@keyframes cloud-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

.drawer-box {
  padding: 16px 22px;
  border-top: 1px solid #f0f0f3;
  background: #ffffff;
}
.drawer-head {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 600;
  color: #18181b;
  margin-bottom: 10px;
}
.sp-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.sp-item {
  font-size: 12px;
  background: #f4f4f5;
  border-radius: 8px;
  padding: 5px 10px;
  color: #18181b;
}
.sp-item em {
  font-style: normal;
  font-weight: 600;
  color: #71717a;
  margin-right: 6px;
}

.upload-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 18px;
}
.drop {
  display: block;
  cursor: pointer;
  border: 1.5px dashed #d4d4d8;
  border-radius: 12px;
  padding: 20px 16px;
  text-align: center;
  line-height: 1.9;
  font-size: 13px;
  color: #3f3f46;
  background: #f4f4f5;
  transition: 0.15s;
}
.drop input {
  display: none;
}
.drop.over {
  border-color: #18181b;
  background: #ededf0;
}
.drop.disabled {
  opacity: 0.5;
  pointer-events: none;
}
.pick {
  display: inline-block;
  margin-top: 4px;
  padding: 4px 16px;
  background: #18181b;
  color: #ffffff;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.wakelock-tip {
  margin-top: 4px;
  font-size: 11px;
  color: #71717a;
}
.drop-hint {
  margin-top: 4px;
  font-size: 12px;
  color: #71717a;
}
.upload-summary {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 10px;
  font-size: 12px;
  font-weight: 500;
  color: #18181b;
}
.us-sep {
  color: #a1a1aa;
}
.uploading {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 7px;
  font-size: 12px;
}
.up-name {
  min-width: 72px;
  color: #3f3f46;
}
.up-pct {
  color: #71717a;
  font-size: 11px;
  min-width: 34px;
}
.err {
  color: #e11d48;
}
.field-label {
  font-size: 12px;
  font-weight: 500;
  color: #3f3f46;
  margin-bottom: 6px;
}
.opt {
  color: #71717a;
  font-weight: 400;
}
.dirty-tip {
  margin-top: 6px;
  font-size: 12px;
  color: #d97706;
}
.right-import-col {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.ref-card {
  background: #fafafa;
  border: 1px solid #f0f0f3;
  border-radius: 12px;
  padding: 11px 13px;
}
.ref-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.ref-badge {
  font-size: 11px;
  font-weight: 600;
  color: #18181b;
  background: #ffffff;
  border: 1px solid rgba(0, 0, 0, 0.08);
  padding: 1px 8px;
  border-radius: 999px;
  white-space: nowrap;
}
.ref-drop {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 10px 12px;
  border: 1px dashed #d4d4d8;
  border-radius: 9px;
  background: #ffffff;
  font-size: 12px;
  font-weight: 500;
  color: #3f3f46;
  cursor: pointer;
  transition: all 0.15s;
}
.ref-drop:hover {
  border-color: #18181b;
}
.ref-drop.disabled,
.ref-replace.disabled {
  opacity: 0.5;
  pointer-events: none;
}
.ref-drop input,
.ref-replace input {
  display: none;
}
.ref-uploading {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ref-up-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
}
.ref-existing {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.ref-info {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.ref-fn {
  font-size: 13px;
  font-weight: 600;
  color: #18181b;
}
.ref-meta {
  font-size: 11px;
  color: #71717a;
}
.ref-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ref-replace {
  font-size: 12px;
  color: #3f3f46;
  background: #ffffff;
  border: 1px solid rgba(0, 0, 0, 0.08);
  padding: 2px 10px;
  border-radius: 999px;
  cursor: pointer;
}
.ref-player-wrap {
  margin-top: 4px;
}
.ref-audio {
  width: 100%;
  height: 36px;
}
.ref-video {
  width: 100%;
  max-height: 220px;
  border-radius: 8px;
  background: #000;
}

/* 专业音轨列表 */
.tracks-panel,
.matrix-card {
  padding: 18px 22px;
}
.tracks-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 14px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
.th-left {
  display: flex;
  align-items: baseline;
  gap: 10px;
}
h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: #18181b;
}
.th-count,
.th-sub {
  font-size: 12px;
  color: #71717a;
}
.th-sub {
  margin-left: 10px;
}
.th-legend {
  display: flex;
  align-items: center;
  gap: 14px;
  font-size: 12px;
  color: #71717a;
  flex-wrap: wrap;
}
.th-legend span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.lg {
  width: 9px;
  height: 9px;
  border-radius: 2px;
  display: inline-block;
}
.lg.keep {
  background: #27272a;
}
.lg.cut {
  background: rgba(225, 29, 72, 0.24);
  border: 1px solid #e11d48;
}
.lg.pause {
  background: rgba(217, 119, 6, 0.25);
  border: 1px solid #d97706;
}
.lg.trim {
  background: #d4d4d8;
}
.empty-box {
  padding: 44px 0;
}

.track-table {
  display: flex;
  flex-direction: column;
}
.t-row {
  display: grid;
  grid-template-columns: 235px minmax(0, 1fr) 210px;
  gap: 20px;
  align-items: center;
  padding: 16px 6px;
  border-top: 1px solid #f2f2f5;
}
.t-row:hover {
  background: #fafafa;
}
.t-info {
  min-width: 0;
}
.ti-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ti-idx {
  font-size: 11px;
  font-weight: 600;
  color: #a1a1aa;
}
.ti-name {
  font-size: 14px;
  font-weight: 600;
  color: #18181b;
}
.ti-state {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  font-weight: 500;
}
.ti-state.working {
  background: rgba(59, 130, 246, 0.1);
  color: #2563eb;
}
.ti-state.err {
  background: rgba(225, 29, 72, 0.1);
  color: #e11d48;
}
.ti-state.warn {
  background: rgba(217, 119, 6, 0.12);
  color: #b45309;
}
.ti-state.idle {
  background: #f4f4f5;
  color: #71717a;
}

.ti-meta {
  margin-top: 5px;
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  font-size: 12px;
  color: #71717a;
}
.ti-meta strong {
  color: #18181b;
}
.ti-save {
  font-size: 11px;
  color: #18181b;
  background: #f4f4f5;
  padding: 0 5px;
  border-radius: 4px;
  font-weight: 600;
}
.ti-sep {
  color: #d4d4d8;
}
.ti-cuts {
  font-weight: 600;
  color: #18181b;
}
.ti-cuts.zero {
  font-weight: 400;
  color: #a1a1aa;
}

.mini-steps {
  margin-top: 6px;
  display: flex;
  gap: 7px;
  font-size: 11px;
  color: #a1a1aa;
}
.mini-step {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.m-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #d4d4d8;
}
.mini-step.done {
  color: #3f3f46;
}
.mini-step.done .m-dot {
  background: #18181b;
}
.mini-step.active {
  color: #2563eb;
  font-weight: 600;
}
.mini-step.active .m-dot {
  background: #2563eb;
}
.render-bar {
  margin-top: 6px;
}

/* 中栏：深钛灰时间轴 */
.t-timeline {
  min-width: 0;
}
.tl-box {
  padding-top: 12px;
}
.tl-ruler {
  display: flex;
  justify-content: space-between;
  font-size: 10px;
  color: #a1a1aa;
  margin-bottom: 3px;
}
.track-bar {
  position: relative;
  height: 14px;
  background: #f0f0f3;
  border-radius: 4px;
}
.seg {
  position: absolute;
  top: 0;
  bottom: 0;
}
.seg-trim {
  background: rgba(161, 161, 170, 0.24);
  border-radius: 3px;
}
.seg-keep {
  background: #27272a;
  border-radius: 3px;
  cursor: pointer;
  transition: background 0.14s;
}
.seg-keep:hover {
  background: #3f3f46;
}
.seg-cut {
  background: rgba(225, 29, 72, 0.14);
  border-left: 1.5px solid #e11d48;
  border-right: 1.5px solid #e11d48;
  cursor: pointer;
  z-index: 2;
}
.seg-cut.pause {
  background: rgba(217, 119, 6, 0.16);
  border-left-color: #d97706;
  border-right-color: #d97706;
}
.blade-pin {
  position: absolute;
  top: -15px;
  left: 50%;
  transform: translateX(-50%);
  min-width: 15px;
  height: 14px;
  padding: 0 4px;
  border-radius: 999px;
  background: #e11d48;
  color: #ffffff;
  font-size: 9px;
  font-weight: 600;
  line-height: 14px;
  text-align: center;
}
.blade-pin.pause {
  background: #d97706;
}

.blade-foot {
  margin-top: 8px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.blade-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: none;
  background: #f4f4f5;
  color: #18181b;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 11px;
  cursor: pointer;
  transition: background 0.14s;
}
.blade-chip:hover {
  background: #e4e4e7;
}
.bc-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #e11d48;
}
.bc-dot.pause {
  background: #d97706;
}
.bc-idx {
  font-weight: 600;
}
.bc-time {
  color: #71717a;
}
.bc-detail {
  color: #18181b;
  font-weight: 500;
}
.v-reasons-inline {
  margin-left: auto;
  font-size: 11px;
  color: #71717a;
}
.tl-empty {
  font-size: 12px;
  color: #a1a1aa;
}

.t-ops {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  flex-wrap: wrap;
}

/* 总览矩阵：无绿极简表 */
.ml-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  display: inline-block;
}
.ml-dot.ok {
  background: #71717a;
}
.ml-dot.redo {
  background: #d97706;
}
.ml-dot.miss {
  background: #e11d48;
}

.scroll {
  overflow-x: auto;
}
.overview {
  width: 100%;
  border-collapse: collapse;
}
.overview th,
.overview td {
  border-bottom: 1px solid #f0f0f3;
  padding: 9px 10px;
  font-size: 13px;
  text-align: center;
}
.overview th {
  color: #71717a;
  font-weight: 500;
  font-size: 12px;
}
.overview th a {
  cursor: pointer;
  color: #18181b;
  text-decoration: none;
  font-weight: 600;
}
.overview th a:hover {
  text-decoration: underline;
}
.overview .sent {
  text-align: left;
  min-width: 300px;
  color: #18181b;
}
.sent-no {
  display: inline-block;
  width: 22px;
  color: #a1a1aa;
  font-size: 12px;
  font-weight: 600;
}
.overview .pause {
  white-space: nowrap;
  min-width: 136px;
}
.pause-bar-cell {
  display: flex;
  align-items: center;
  gap: 8px;
}
.pause-bar-bg {
  flex: 1;
  height: 4px;
  background: #f0f0f3;
  border-radius: 999px;
  overflow: hidden;
}
.pause-bar-fill {
  height: 100%;
  background: #27272a;
  border-radius: 999px;
}
.pause-val {
  font-size: 12px;
  color: #52525b;
  width: 38px;
  text-align: right;
}
.m-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  height: 23px;
  padding: 0 7px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.m-badge.ok {
  background: #f4f4f5;
  color: #52525b;
}
.m-badge.redo {
  background: rgba(217, 119, 6, 0.12);
  color: #b45309;
}
.m-badge.miss {
  background: rgba(225, 29, 72, 0.1);
  color: #be123c;
}

.player {
  width: 100%;
  max-height: 70vh;
  background: #000;
  border-radius: 10px;
}

@media (max-width: 1024px) {
  .kpi-row {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .kpi-cell {
    border-bottom: 1px solid #f0f0f3;
  }
  .t-row {
    grid-template-columns: 1fr;
    gap: 10px;
  }
  .t-ops {
    justify-content: flex-start;
  }
  .upload-grid {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 768px) {
  h1 {
    font-size: 20px;
  }
  .kpi-cell {
    padding: 13px 14px;
  }
  .kpi-num {
    font-size: 21px;
  }
  .pipe-bar {
    padding: 12px 14px;
    gap: 12px;
  }
  .cloud-run-tip {
    padding: 9px 14px;
  }
  .stepper {
    flex-wrap: nowrap;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    scrollbar-width: none;
    gap: 16px;
    padding-bottom: 2px;
  }
  .stepper::-webkit-scrollbar {
    display: none;
  }
  .step-item {
    flex-shrink: 0;
  }
  .pipe-actions {
    width: 100%;
    justify-content: flex-start;
  }
  .drawer-box,
  .tracks-panel,
  .matrix-card {
    padding: 14px 16px;
  }
  .t-row {
    padding: 14px 0;
  }
  .t-ops {
    gap: 6px;
  }
}
</style>
