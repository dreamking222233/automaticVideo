import { request, uploadLocal } from './api'

export type ToolKind = 'audio' | 'video' | 'image' | 'link'
export type ToolStatus = 'uploading' | 'queued' | 'running' | 'done' | 'error' | 'interrupted'
export interface ToolTask {
  id: string
  kind: string
  action: 'transcribe' | 'extract'
  filename: string
  status: ToolStatus
  stage: string
  message: string
  text?: string
  duration: number | null
  created_at: number
  files: Partial<Record<'source' | 'audio' | 'text', string>>
}
export interface Capability { available: boolean; reason: string }
export interface ToolCapabilities {
  audio: Capability
  video: Capability
  image: Capability
  transcribe: Capability
  douyin: Capability
  redbook: Capability
  limits: { media_bytes: number; image_bytes: number; duration_seconds: number; queue: number }
}
export const toolsApi = {
  capabilities: () => request<ToolCapabilities>('GET', '/api/tools/capabilities'),
  tasks: () => request<ToolTask[]>('GET', '/api/tools/tasks'),
  detail: (id: string) => request<ToolTask>('GET', `/api/tools/tasks/${id}`),
  link: (text: string) => request<ToolTask>('POST', '/api/tools/links', { text }),
  retry: (id: string) => request<ToolTask>('POST', `/api/tools/tasks/${id}/retry`),
  delete: (id: string) => request<{ ok: boolean }>('DELETE', `/api/tools/tasks/${id}`),
  upload: (kind: ToolKind, action: string, file: File, progress: (p: number) => void) => {
    const query = new URLSearchParams({ kind, action, filename: file.name })
    return uploadLocal<ToolTask>(`/api/tools/uploads?${query}`, file, progress, true)
  },
}
