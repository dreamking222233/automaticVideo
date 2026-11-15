// 后端接口的薄封装。出错时抛出带中文说明的 Error。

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
}

export interface Snapshot {
  batch: { id: string; name: string; script_text: string; status: string; message: string; created_at: number }
  running: boolean
  script: { sentences: string[]; source: string }
  videos: VideoView[]
}

export interface BatchRow {
  id: string
  name: string
  status: string
  message: string
  created_at: number
  video_count: number
  done_count: number
  size: number
}

export interface Unit { id: number; start: number; end: number; text: string; is_main: boolean }
export interface Decision { id: number; keep: boolean; reason: string; note: string; edited?: boolean }
export interface Span { start: number; end: number; unit_from: number; unit_to: number }
export interface Pause { kind: string; unit_before: number; unit_after: number; before: number | null; after: number; norm: number | null }
export interface VideoDetail {
  video: VideoView
  info: { duration: number; fps: number }
  units: Unit[]
  decisions: Decision[]
  spans: Span[]
  pauses: Pause[]
}
export interface OverviewRow { status: string; redo: number; teacher: boolean; kept: string; dropped: string[] }
export interface Overview {
  sentences: string[]
  source: string
  videos: { video_id: string; filename: string; rows: OverviewRow[] }[]
  pause_after: (number | null)[]
}

async function request<T>(method: string, url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!res.ok) {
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
  editDecisions: (id: string, keep: Record<number, boolean>) =>
    request<VideoDetail>('PUT', `/api/videos/${id}/decisions`, { keep }),
  render: (id: string) => request<VideoView>('POST', `/api/videos/${id}/render`),
}

/** 上传一个文件，onProgress 回调 0~1 */
export function uploadVideo(batchId: string, file: File, onProgress: (p: number) => void): Promise<VideoView> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `/api/batches/${batchId}/videos`)
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total)
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve(JSON.parse(xhr.responseText))
      let detail = `上传失败（${xhr.status}）`
      try {
        detail = JSON.parse(xhr.responseText).detail ?? detail
      } catch {
        /* 保持默认说明 */
      }
      reject(new Error(detail))
    }
    xhr.onerror = () => reject(new Error('网络中断，上传失败'))
    const form = new FormData()
    form.append('file', file)
    xhr.send(form)
  })
}

export const fmt = {
  dur(s: number | null | undefined): string {
    if (s == null) return '—'
    const m = Math.floor(s / 60)
    const r = s - m * 60
    return m ? `${m}分${r.toFixed(0).padStart(2, '0')}秒` : `${r.toFixed(1)}秒`
  },
  clock(s: number): string {
    const m = Math.floor(s / 60)
    return `${m}:${(s - m * 60).toFixed(1).padStart(4, '0')}`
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
