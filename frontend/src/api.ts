// 后端接口的薄封装。出错时抛出带中文说明的 Error。

export interface DecisionSummary {
  total: number
  kept: number
  dropped: number
  edited: number
  reasons: Record<string, number>
}

export interface VideoView {
  id: string
  batch_id: string
  filename: string
  idx: number
  status: 'uploaded' | 'working' | 'done' | 'error'
  stage: string
  progress: number
  message: string
  raw_duration: number | null
  out_duration: number | null
  cuts: number | null
  stale: number
  has_source: boolean
  has_preview: boolean
  has_output: boolean
  has_cutlist: boolean
  has_asr: boolean
  has_decision: boolean
  spans: Span[]
  pauses: Pause[]
  decision_summary: DecisionSummary
}

export interface ReferenceAnchor {
  pos: number
  gap: number
  has_event: boolean
  event_dur: number
  sentence_idx: number | null
  snippet: string
}

export interface ReferenceInfo {
  filename: string
  ext: string
  size: number
  duration: number | null
  status: string
  stage: string
  error: string
  has_media: boolean
  has_asr: boolean
  anchors_count: number
  anchors: ReferenceAnchor[]
  uploaded_at: number | null
}

export interface Snapshot {
  batch: { id: string; name: string; script_text: string; status: string; message: string; created_at: number }
  running: boolean
  progress: number
  script: { sentences: string[]; source: string }
  reference: ReferenceInfo | null
  videos: VideoView[]
}

export interface BatchRow {
  id: string
  name: string
  status: string
  message: string
  created_at: number
  progress: number
  video_count: number
  done_count: number
  size: number
  total_raw_duration: number
  total_out_duration: number
  total_cuts: number
}

export interface Unit { id: number; start: number; end: number; text: string; is_main: boolean; gap_before?: number }
export interface Decision { id: number; keep: boolean; reason: string; note: string; edited?: boolean; covered?: boolean; ai_keep?: boolean }
export interface Span { start: number; end: number; unit_from: number; unit_to: number }
export interface Pause { kind: string; unit_before: number; unit_after: number; before: number | null; after: number; norm: number | null }
export interface DroppedUnit {
  id: number
  start: number
  end: number
  text: string
  is_main: boolean
  reason: string
  note: string
}
export interface EditDecisionsIn {
  keep?: Record<number, boolean>
  patch_pauses?: Record<string, boolean>
  keep_head?: boolean
  keep_tail?: boolean
  reset_all?: boolean
}
export interface BladeInfo {
  id: string
  index: number | null
  edge: '' | 'head' | 'tail'
  reverted: boolean
  has_sound_nearby?: boolean
  cut_start: number
  cut_end: number
  cut_duration: number
  out_time: number
  kind: string
  pause_before: number | null
  pause_after: number | null
  norm: number | null
  unit_before: number
  unit_after: number
  dropped_units: DroppedUnit[]
  undo_payload: EditDecisionsIn | null
  redo_payload: EditDecisionsIn | null
}
export interface VideoDetail {
  video: VideoView
  info: { duration: number; fps: number; width?: number; height?: number; hdr?: boolean }
  units: Unit[]
  decisions: Decision[]
  keep_pauses: [number, number][]
  keep_head: boolean
  keep_tail: boolean
  spans: Span[]
  pauses: Pause[]
  blades: BladeInfo[]
  head_trim: number
  tail_trim: number
}
export interface ExportUrlItem {
  id: string
  filename: string
  url: string
  size: number
}
export interface OverviewRow { status: string; redo: number; teacher: boolean; kept: string; dropped: string[] }
export interface Overview {
  sentences: string[]
  source: string
  videos: { video_id: string; filename: string; rows: OverviewRow[] }[]
  pause_after: (number | null)[]
}

export async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!res.ok) {
    if (res.status === 401 && !url.startsWith('/api/auth/')) {
      window.dispatchEvent(new CustomEvent('koubo:unauthorized'))
    }
    let detail = `请求失败（${res.status}）`
    try {
      detail = (await res.json()).detail ?? detail
    } catch {
      /* 不是 JSON 就用默认说明 */
    }
    throw new Error(detail)
  }
  return res.json()
}

export const api = {
  authStatus: () => request<{ enabled: boolean; authenticated: boolean }>('GET', '/api/auth/status'),
  login: (password: string) => request<{ ok: boolean }>('POST', '/api/auth/login', { password }),
  logout: () => request<{ ok: boolean }>('POST', '/api/auth/logout'),
  system: () => request<{ disk_free: number; storage_used: number }>('GET', '/api/system'),
  batches: () => request<BatchRow[]>('GET', '/api/batches'),
  createBatch: (name: string, script_text: string) => request<Snapshot>('POST', '/api/batches', { name, script_text }),
  batch: (id: string) => request<Snapshot>('GET', `/api/batches/${id}`),
  patchBatch: (id: string, name: string, script_text: string) =>
    request<Snapshot>('PATCH', `/api/batches/${id}`, { name, script_text }),
  deleteBatch: (id: string) => request<{ ok: boolean }>('DELETE', `/api/batches/${id}`),
  cleanBatch: (id: string) => request<{ freed: number }>('POST', `/api/batches/${id}/clean`),
  startBatch: (id: string, force = false) => request<Snapshot>('POST', `/api/batches/${id}/start`, { force }),
  overview: (id: string) => request<Overview>('GET', `/api/batches/${id}/overview`),
  video: (id: string) => request<VideoDetail>('GET', `/api/videos/${id}`),
  deleteVideo: (id: string) => request<{ ok: boolean }>('DELETE', `/api/videos/${id}`),
  deleteReference: (batchId: string) => request<{ ok: boolean }>('DELETE', `/api/batches/${batchId}/reference`),
  editDecisions: (id: string, payload: EditDecisionsIn) =>
    request<VideoDetail>('PUT', `/api/videos/${id}/decisions`, payload),
  render: (id: string) => request<VideoView>('POST', `/api/videos/${id}/render`),
  exportUrls: (batchId: string, vid = '') =>
    request<{ batch_name: string; items: ExportUrlItem[] }>(
      'GET',
      `/api/batches/${batchId}/export-urls${vid ? `?vid=${encodeURIComponent(vid)}` : ''}`,
    ),
}

type CosInitResp =
  | { mode: 'local' }
  | { mode: 'cos_put'; vid: string; key: string; put_url: string }
  | { mode: 'cos_multipart'; vid: string; key: string; upload_id: string; part_size: number; part_urls: string[] }

export function uploadLocal<T>(url: string, file: File, onProgress: (p: number) => void, raw = false): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', url)
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total)
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve(JSON.parse(xhr.responseText))
      if (xhr.status === 401) {
        window.dispatchEvent(new CustomEvent('koubo:unauthorized'))
      }
      let detail = `上传失败（${xhr.status}）`
      try {
        detail = JSON.parse(xhr.responseText).detail ?? detail
      } catch {
        /* 保持默认说明 */
      }
      reject(new Error(detail))
    }
    xhr.onerror = () => reject(new Error('网络中断，上传失败'))
    if (raw) {
      xhr.setRequestHeader('Content-Type', 'application/octet-stream')
      xhr.send(file)
      return
    }
    const form = new FormData()
    form.append('file', file)
    xhr.send(form)
  })
}

function isPageSuspended(): boolean {
  const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden'
  const offline = typeof navigator !== 'undefined' && navigator.onLine === false
  return hidden || offline
}

/** 若用户临时切屏或网络离线，则挂起等待回到页面且联网后再续传，保留已传分片不重头再来 */
function waitUntilVisibleAndOnline(): Promise<void> {
  if (!isPageSuspended()) return Promise.resolve()
  return new Promise((resolve) => {
    const check = () => {
      if (!isPageSuspended()) {
        if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', check)
        if (typeof window !== 'undefined') {
          window.removeEventListener('online', check)
          window.removeEventListener('pageshow', check)
        }
        setTimeout(resolve, 350)
      }
    }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', check)
    if (typeof window !== 'undefined') {
      window.addEventListener('online', check)
      window.addEventListener('pageshow', check)
    }
  })
}

async function putBlobWithRetry(
  url: string,
  blob: Blob,
  onLoaded: (loaded: number) => void,
  retries = 5,
): Promise<string> {
  let lastErr: Error | null = null
  let attempt = 0
  let bgPauses = 0
  while (attempt < retries) {
    await waitUntilVisibleAndOnline()
    let hiddenDuringRequest = false
    const trackHide = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        hiddenDuringRequest = true
      }
    }
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', trackHide)
    }
    try {
      return await new Promise<string>((resolve, reject) => {
        const xhr = new XMLHttpRequest()
        xhr.open('PUT', url)
        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable) onLoaded(Math.min(blob.size, e.loaded))
        }
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) {
            onLoaded(blob.size)
            resolve(xhr.getResponseHeader('ETag') || '')
          } else {
            reject(new Error(`COS 上传失败（${xhr.status}）`))
          }
        }
        xhr.onerror = () => reject(new Error('直传 COS 网络中断'))
        xhr.onabort = () => reject(new Error('直传 COS 被系统挂起'))
        xhr.send(blob)
      })
    } catch (e) {
      lastErr = e as Error
      onLoaded(0)
      // 手机锁屏/切微信引起的请求挂起不消耗正常重试额度，待回到前台自动接着传
      if ((hiddenDuringRequest || isPageSuspended()) && bgPauses < 20) {
        bgPauses++
        await waitUntilVisibleAndOnline()
        continue
      }
      attempt++
      if (attempt < retries) {
        await new Promise((r) => setTimeout(r, 800 * attempt))
      }
    } finally {
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', trackHide)
      }
    }
  }
  throw lastErr ?? new Error('直传 COS 失败')
}

interface MultipartJob {
  mp: Extract<CosInitResp, { mode: 'cos_multipart' }>
  file: File
  partLoaded: number[]
  completed: { part_number: number; etag: string }[]
  nextIdx: number
  totalParts: number
  inFlight: number
  aborted: boolean
  onProgress: (p: number) => void
  resolve: (parts: { part_number: number; etag: string }[]) => void
  reject: (err: Error) => void
}

const GLOBAL_UPLOAD_SLOTS = 16
const activeMultipartJobs: MultipartJob[] = []
let activeUploadSlots = 0
let wakeHookRegistered = false

function scheduleResumeOnWake() {
  if (wakeHookRegistered || typeof document === 'undefined') return
  wakeHookRegistered = true
  const onWake = () => {
    if (!isPageSuspended()) {
      wakeHookRegistered = false
      document.removeEventListener('visibilitychange', onWake)
      if (typeof window !== 'undefined') {
        window.removeEventListener('online', onWake)
        window.removeEventListener('pageshow', onWake)
      }
      scheduleMultipartParts()
    }
  }
  document.addEventListener('visibilitychange', onWake)
  if (typeof window !== 'undefined') {
    window.addEventListener('online', onWake)
    window.addEventListener('pageshow', onWake)
  }
}

function scheduleMultipartParts() {
  // 页面处于后台或断网时不发新分片，等切回前台自动接着调度剩余未传分片
  if (isPageSuspended()) {
    scheduleResumeOnWake()
    return
  }
  // 按当前完成比例最低优先（Fair Scheduling），让多文件齐头并进而非前几个占满连接
  while (activeUploadSlots < GLOBAL_UPLOAD_SLOTS) {
    let pick: MultipartJob | null = null
    let lowestRatio = 2
    for (const job of activeMultipartJobs) {
      if (job.aborted || job.nextIdx >= job.totalParts) continue
      const loaded = job.partLoaded.reduce((a, b) => a + b, 0)
      const ratio = job.file.size > 0 ? loaded / job.file.size : 1
      if (ratio < lowestRatio) {
        lowestRatio = ratio
        pick = job
      }
    }
    if (!pick) return

    const job = pick
    const idx = job.nextIdx++
    const start = idx * job.mp.part_size
    const end = Math.min(job.file.size, start + job.mp.part_size)
    const blob = job.file.slice(start, end)
    activeUploadSlots++
    job.inFlight++

    putBlobWithRetry(job.mp.part_urls[idx], blob, (loaded) => {
      if (job.aborted) return
      job.partLoaded[idx] = loaded
      const sum = job.partLoaded.reduce((a, b) => a + b, 0)
      job.onProgress(job.file.size > 0 ? Math.min(0.98, sum / job.file.size) : 0.98)
    })
      .then((etag) => {
        if (job.aborted) return
        if (!etag) {
          throw new Error('COS 未返回分片 ETag，请检查存储桶 CORS ExposeHeaders 配置')
        }
        job.completed.push({ part_number: idx + 1, etag })
        job.inFlight--
        if (job.completed.length === job.totalParts && job.inFlight === 0) {
          removeJob(job)
          job.completed.sort((a, b) => a.part_number - b.part_number)
          job.resolve(job.completed)
        }
      })
      .catch((err) => {
        job.inFlight--
        if (!job.aborted) {
          job.aborted = true
          removeJob(job)
          job.reject(err as Error)
        }
      })
      .finally(() => {
        activeUploadSlots--
        scheduleMultipartParts()
      })
  }
}

function removeJob(job: MultipartJob) {
  const pos = activeMultipartJobs.indexOf(job)
  if (pos >= 0) activeMultipartJobs.splice(pos, 1)
}

function runMultipartViaScheduler(
  mp: Extract<CosInitResp, { mode: 'cos_multipart' }>,
  file: File,
  onProgress: (p: number) => void,
): Promise<{ part_number: number; etag: string }[]> {
  return new Promise((resolve, reject) => {
    activeMultipartJobs.push({
      mp,
      file,
      partLoaded: new Array<number>(mp.part_urls.length).fill(0),
      completed: [],
      nextIdx: 0,
      totalParts: mp.part_urls.length,
      inFlight: 0,
      aborted: false,
      onProgress,
      resolve,
      reject,
    })
    scheduleMultipartParts()
  })
}

/** 通用媒体直传助手（COS 全局并发调度 + 本地上传回退），用于学生视频与标准示范音视频 */
async function uploadMediaViaCos<T>(
  basePath: string,
  file: File,
  onProgress: (p: number) => void,
  extraComplete: (init: Extract<CosInitResp, { mode: 'cos_put' | 'cos_multipart' }>) => Record<string, unknown>,
): Promise<T> {
  const init = await request<CosInitResp>('POST', `${basePath}/cos-init`, {
    filename: file.name,
    size: file.size,
  })
  if (init.mode === 'local') {
    return uploadLocal<T>(basePath, file, onProgress)
  }
  if (init.mode === 'cos_put') {
    await putBlobWithRetry(init.put_url, file, (loaded) => {
      onProgress(file.size > 0 ? Math.min(0.98, loaded / file.size) : 0.98)
    })
    const res = await request<T>('POST', `${basePath}/cos-complete`, {
      ...extraComplete(init),
      filename: file.name,
      key: init.key,
      size: file.size,
    })
    onProgress(1)
    return res
  }

  let completed: { part_number: number; etag: string }[]
  try {
    completed = await runMultipartViaScheduler(init, file, onProgress)
  } catch (e) {
    request('POST', `${basePath}/cos-abort`, {
      ...extraComplete(init),
      key: init.key,
      upload_id: init.upload_id,
    }).catch(() => {})
    throw e
  }

  const res = await request<T>('POST', `${basePath}/cos-complete`, {
    ...extraComplete(init),
    filename: file.name,
    key: init.key,
    size: file.size,
    upload_id: init.upload_id,
    parts: completed,
  })
  onProgress(1)
  return res
}

/** 上传一个学生视频（优先走 COS 全局并发调度 + 多域名分片直传），onProgress 回调 0~1 */
export async function uploadVideo(batchId: string, file: File, onProgress: (p: number) => void): Promise<VideoView> {
  return uploadMediaViaCos<VideoView>(
    `/api/batches/${batchId}/videos`,
    file,
    onProgress,
    (init) => ({ vid: init.vid }),
  )
}

/** 上传批次的标准示范音视频，onProgress 回调 0~1 */
export async function uploadReference(batchId: string, file: File, onProgress: (p: number) => void): Promise<ReferenceInfo> {
  return uploadMediaViaCos<ReferenceInfo>(
    `/api/batches/${batchId}/reference`,
    file,
    onProgress,
    () => ({}),
  )
}

export const fmt = {
  dur(s: number | null | undefined): string {
    if (s == null) return '—'
    const total = Math.round(s)
    if (total < 60) return `${s.toFixed(1)}秒`
    const m = Math.floor(total / 60)
    const r = total % 60
    return `${m}分${String(r).padStart(2, '0')}秒`
  },
  clock(s: number): string {
    const tenths = Math.max(0, Math.round(s * 10))
    const m = Math.floor(tenths / 600)
    const sec = ((tenths % 600) / 10).toFixed(1).padStart(4, '0')
    return `${m}:${sec}`
  },
  size(b: number): string {
    if (b >= 1 << 30) return (b / (1 << 30)).toFixed(1) + ' GB'
    if (b >= 1 << 20) return (b / (1 << 20)).toFixed(0) + ' MB'
    return (b / 1024).toFixed(0) + ' KB'
  },
  time(ts: number): string {
    const d = new Date(ts * 1000)
    const p = (n: number) => String(n).padStart(2, '0')
    return `${d.getMonth() + 1}月${d.getDate()}日 ${p(d.getHours())}:${p(d.getMinutes())}`
  },
}

export const STATUS_TEXT: Record<string, string> = {
  draft: '待开始',
  running: '处理中',
  done: '已完成',
  error: '失败',
  interrupted: '已中断',
}
export const STATUS_TYPE: Record<string, 'default' | 'info' | 'success' | 'error' | 'warning'> = {
  draft: 'default',
  running: 'info',
  done: 'success',
  error: 'error',
  interrupted: 'warning',
}
