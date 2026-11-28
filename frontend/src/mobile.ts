/** 移动端 / iPhone 能力检测、防息屏锁与跨页待传队列 */

let wakeLockCount = 0
let wakeSentinel: { release: () => Promise<void> } | null = null
let pendingUploadFiles: File[] = []
let pendingRefFile: File | null = null

export function isIOS(): boolean {
  if (typeof navigator === 'undefined') return false
  return /iPad|iPhone|iPod/i.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
}

export function isWeChat(): boolean {
  if (typeof navigator === 'undefined') return false
  return /MicroMessenger/i.test(navigator.userAgent)
}

export function isMobileDevice(): boolean {
  if (typeof window === 'undefined') return false
  return window.innerWidth <= 768 || isIOS()
}

export function canShareVideoFiles(): boolean {
  try {
    if (typeof navigator === 'undefined' || typeof navigator.share !== 'function' || typeof navigator.canShare !== 'function') {
      return false
    }
    const probe = new File([new Uint8Array([0])], 'probe.mp4', { type: 'video/mp4' })
    return navigator.canShare({ files: [probe] })
  } catch {
    return false
  }
}

async function requestLockOnce() {
  try {
    const wl = (navigator as Navigator & { wakeLock?: { request: (t: 'screen') => Promise<{ release: () => Promise<void> }> } }).wakeLock
    if (!wl || wakeSentinel) return
    wakeSentinel = await wl.request('screen')
  } catch {
    /* 浏览器不支持或电量模式拦截时静默忽略 */
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && wakeLockCount > 0) {
      wakeSentinel = null
      requestLockOnce()
    }
  })
}

export async function acquireWakeLock(): Promise<void> {
  wakeLockCount++
  if (wakeLockCount === 1) {
    await requestLockOnce()
  }
}

export async function releaseWakeLock(): Promise<void> {
  if (wakeLockCount > 0) wakeLockCount--
  if (wakeLockCount === 0 && wakeSentinel) {
    try {
      await wakeSentinel.release()
    } catch {
      /* 忽略已自动释放的异常 */
    } finally {
      wakeSentinel = null
    }
  }
}

export function stashPendingFiles(files: File[]): void {
  pendingUploadFiles = files.slice()
}

export function consumePendingFiles(): File[] {
  const list = pendingUploadFiles
  pendingUploadFiles = []
  return list
}

export function stashPendingRefFile(file: File | null): void {
  pendingRefFile = file
}

export function consumePendingRefFile(): File | null {
  const file = pendingRefFile
  pendingRefFile = null
  return file
}
