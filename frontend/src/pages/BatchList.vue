<script setup lang="ts">
import { NButton, NEmpty, NInput, NPopconfirm, NProgress, useMessage } from 'naive-ui'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, fmt, STATUS_TEXT, type BatchRow } from '../api'
import { isIOS, isMobileDevice, stashPendingFiles, stashPendingRefFile } from '../mobile'

const router = useRouter()
const message = useMessage()
const batches = ref<BatchRow[]>([])
const disk = ref<{ disk_free: number; storage_used: number } | null>(null)
const name = ref('')
const script = ref('')
const refFile = ref<File | null>(null)
const creating = ref(false)
const mobileMode = isMobileDevice() || isIOS()

const WORKFLOW_STEPS = [
  { step: '01', title: '语音转写与说话人分离', tag: '并行' },
  { step: '02', title: '全班协同还原标准稿', tag: '整批' },
  { step: '03', title: 'AI 逐段去留决策', tag: '并行' },
  { step: '04', title: '全班停顿基准算刀', tag: '整批' },
  { step: '05', title: '音画同步渲染导出', tag: '导出' },
]

const totalStats = computed(() => {
  const count = batches.value.length
  const cuts = batches.value.reduce((s, b) => s + (b.total_cuts || 0), 0)
  const raw = batches.value.reduce((s, b) => s + (b.total_raw_duration || 0), 0)
  const out = batches.value.reduce((s, b) => s + (b.total_out_duration || 0), 0)
  return { count, cuts, raw, out }
})

function trimPercent(raw: number, out: number): number {
  if (!raw || raw <= 0 || out <= 0) return 0
  return Math.max(0, Math.round(((raw - out) / raw) * 100))
}

function statusDotClass(status: string): string {
  if (status === 'done') return 'dot-done'
  if (status === 'running') return 'dot-run'
  if (status === 'error') return 'dot-err'
  if (status === 'interrupted') return 'dot-warn'
  return 'dot-idle'
}

async function load() {
  try {
    ;[batches.value, disk.value] = await Promise.all([api.batches(), api.system()])
  } catch (e) {
    message.error((e as Error).message)
  }
}

function onPickRef(ev: Event) {
  const el = ev.target as HTMLInputElement
  const f = el.files?.[0] ?? null
  el.value = ''
  if (f) refFile.value = f
}

async function create() {
  creating.value = true
  try {
    const snap = await api.createBatch(name.value, script.value)
    stashPendingRefFile(refFile.value)
    router.push(`/batch/${snap.batch.id}`)
  } catch (e) {
    message.error((e as Error).message)
  } finally {
    creating.value = false
  }
}

async function pickAndCreate(ev: Event) {
  const el = ev.target as HTMLInputElement
  const picked = el.files ? Array.from(el.files) : []
  el.value = ''
  if (!picked.length) return
  creating.value = true
  try {
    const snap = await api.createBatch(name.value, script.value)
    stashPendingFiles(picked)
    stashPendingRefFile(refFile.value)
    router.push(`/batch/${snap.batch.id}`)
  } catch (e) {
    message.error((e as Error).message)
  } finally {
    creating.value = false
  }
}

async function remove(b: BatchRow) {
  try {
    await api.deleteBatch(b.id)
    message.success(`已删除「${b.name}」`)
    load()
  } catch (e) {
    message.error((e as Error).message)
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    load()
  }
}

onMounted(() => {
  load()
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('online', load)
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('online', load)
})
</script>

<template>
  <header class="page-head">
    <div>
      <h1>工作台</h1>
      <p class="subtitle">先整批协同还原文稿与停顿基准，再逐条精准下刀剪辑</p>
    </div>
    <div v-if="disk" class="sys-stats">
      <div class="stat">
        <span class="stat-k">已用空间</span>
        <span class="stat-v">{{ fmt.size(disk.storage_used) }}</span>
      </div>
      <div class="stat-sep" />
      <div class="stat">
        <span class="stat-k">磁盘可用</span>
        <span class="stat-v">{{ fmt.size(disk.disk_free) }}</span>
      </div>
      <div class="stat-sep" />
      <div class="stat">
        <span class="stat-k">累计下刀</span>
        <span class="stat-v">{{ totalStats.cuts }} 刀</span>
      </div>
    </div>
  </header>

  <!-- 单行克制工序链路：轻盈且不占首屏高度 -->
  <nav class="process-line" aria-label="处理流程">
    <div v-for="(w, idx) in WORKFLOW_STEPS" :key="w.step" class="pl-item">
      <span class="pl-no">{{ w.step }}</span>
      <span class="pl-title">{{ w.title }}</span>
      <span class="pl-tag" :class="{ batch: w.tag === '整批' }">{{ w.tag }}</span>
      <span v-if="idx < WORKFLOW_STEPS.length - 1" class="pl-sep">/</span>
    </div>
  </nav>

  <!-- 主工作区：左新建 + 右批次列表 -->
  <div class="workspace-grid">
    <section class="studio-card create-panel">
      <div class="panel-head">
        <h2>新建批次</h2>
        <span class="panel-sub">同批放同一篇稿子</span>
      </div>

      <div class="form-stack">
        <div class="field">
          <label class="field-label">批次名称</label>
          <NInput v-model:value="name" placeholder="例如：11月14日 立冬（可留空）" maxlength="40" />
        </div>

        <div class="field">
          <label class="field-label">标准稿件原文 <span class="opt">可选</span></label>
          <NInput
            v-model:value="script"
            type="textarea"
            :autosize="{ minRows: 4, maxRows: 8 }"
            placeholder="不填时，系统会综合示范音频或全班朗读自动还原标准稿；学生姓名无需处理。"
          />
        </div>

        <div class="field">
          <label class="field-label">标准示范音视频 <span class="opt">可选 · 保护道具声/拟声词</span></label>
          <div v-if="refFile" class="ref-chosen">
            <span class="ref-chosen-name">{{ refFile.name }}</span>
            <span class="ref-chosen-size">{{ fmt.size(refFile.size) }}</span>
            <button type="button" class="ref-clear" @click="refFile = null">移除</button>
          </div>
          <label v-else class="ref-pick">
            <span>+ 上传老师示范录音或视频（.m4a / .mp3 / .mov）</span>
            <input
              type="file"
              accept="audio/*,video/*,.mp3,.m4a,.wav,.aac,.ogg,.flac,.caf,.mov,.mp4,.m4v"
              :disabled="creating"
              @change="onPickRef"
            />
          </label>
        </div>

        <label class="pick-create" :class="{ disabled: creating }">
          {{ creating ? '正在创建…' : mobileMode ? '从相册多选视频并新建' : '选择视频并新建批次' }}
          <input
            type="file"
            multiple
            accept="video/*,.mov,.mp4,.m4v"
            :disabled="creating"
            @change="pickAndCreate"
          />
        </label>
        <NButton size="medium" block quaternary :loading="creating" @click="create">
          仅创建空批次
        </NButton>
        <p class="form-hint">支持从相册多选 .mov / .mp4 / .m4v，建议每批 3 条以上以建立全班节奏基准。</p>
      </div>
    </section>

    <section class="studio-card list-panel">
      <div class="panel-head">
        <div class="panel-title-group">
          <h2>全部批次</h2>
          <span class="count-num">{{ batches.length }}</span>
        </div>
        <span v-if="totalStats.raw > 0" class="panel-sub">
          累计 {{ fmt.dur(totalStats.raw) }} → {{ fmt.dur(totalStats.out) }}
        </span>
      </div>

      <NEmpty v-if="!batches.length" description="还没有批次，在左侧创建一个批次开始" class="empty-box" />

      <div v-else class="batch-list">
        <div v-for="b in batches" :key="b.id" class="batch-row" @click="router.push(`/batch/${b.id}`)">
          <div class="br-main">
            <div class="br-title-line">
              <span class="br-name">{{ b.name }}</span>
              <span class="status-pill">
                <i class="status-dot" :class="statusDotClass(b.status)" />
                {{ STATUS_TEXT[b.status] ?? b.status }}
                <template v-if="b.status === 'running'"> {{ b.progress }}%</template>
              </span>
              <span v-if="b.message" class="br-msg">{{ b.message }}</span>
            </div>
            <div class="br-time">{{ fmt.time(b.created_at) }}</div>
          </div>

          <div class="br-metrics">
            <div class="bm-col">
              <span class="bm-k">视频</span>
              <span class="bm-v">{{ b.done_count }} / {{ b.video_count }} 条</span>
            </div>
            <div class="bm-col">
              <span class="bm-k">下刀数</span>
              <span class="bm-v">{{ b.total_cuts || 0 }} 刀</span>
            </div>
            <div class="bm-col wide" v-if="b.total_raw_duration > 0">
              <span class="bm-k">时长精简</span>
              <span class="bm-v">
                {{ fmt.dur(b.total_raw_duration) }} → {{ fmt.dur(b.total_out_duration) }}
                <em v-if="trimPercent(b.total_raw_duration, b.total_out_duration) > 0" class="save-pct">
                  -{{ trimPercent(b.total_raw_duration, b.total_out_duration) }}%
                </em>
              </span>
            </div>
            <div class="bm-col">
              <span class="bm-k">体积</span>
              <span class="bm-v">{{ fmt.size(b.size) }}</span>
            </div>
          </div>

          <div class="br-actions" @click.stop>
            <NButton size="small" type="primary" @click="router.push(`/batch/${b.id}`)">
              进入
            </NButton>
            <NPopconfirm @positive-click="remove(b)">
              <template #trigger>
                <NButton size="small" quaternary>删除</NButton>
              </template>
              删除这个批次的全部文件（原片副本、成片、记录）？
            </NPopconfirm>
          </div>

          <div v-if="b.video_count > 0 && b.status === 'running'" class="br-progress">
            <NProgress
              type="line"
              :percentage="b.progress"
              :height="3"
              color="#18181b"
              :show-indicator="false"
            />
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 20px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
h1 {
  margin: 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: #18181b;
  line-height: 1.2;
}
.subtitle {
  margin: 4px 0 0;
  font-size: 14px;
  color: #71717a;
}
.sys-stats {
  display: flex;
  align-items: center;
  gap: 20px;
}
.stat {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
}
.stat-k {
  font-size: 11px;
  color: #71717a;
}
.stat-v {
  font-size: 15px;
  font-weight: 600;
  color: #18181b;
}
.stat-sep {
  width: 1px;
  height: 22px;
  background: rgba(0, 0, 0, 0.08);
}

/* 单行极简工序链路 */
.process-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding: 10px 16px;
  margin-bottom: 20px;
  background: #ececef;
  border-radius: 12px;
  font-size: 12px;
}
.pl-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.pl-no {
  font-weight: 600;
  color: #71717a;
}
.pl-title {
  font-weight: 500;
  color: #18181b;
}
.pl-tag {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.06);
  color: #52525b;
}
.pl-tag.batch {
  background: #18181b;
  color: #ffffff;
}
.pl-sep {
  margin-left: 6px;
  color: #c4c4ca;
}

/* 双栏主区 */
.workspace-grid {
  display: grid;
  grid-template-columns: 350px minmax(0, 1fr);
  gap: 20px;
  align-items: start;
}
.create-panel,
.list-panel {
  padding: 22px 24px;
}
.panel-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 18px;
}
.panel-title-group {
  display: flex;
  align-items: center;
  gap: 8px;
}
h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: #18181b;
}
.count-num {
  font-size: 12px;
  font-weight: 600;
  color: #52525b;
  background: #f4f4f5;
  padding: 1px 8px;
  border-radius: 999px;
}
.panel-sub {
  font-size: 12px;
  color: #71717a;
}

.form-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.field-label {
  display: block;
  font-size: 12px;
  font-weight: 500;
  color: #3f3f46;
  margin-bottom: 6px;
}
.opt {
  color: #a1a1aa;
  font-weight: 400;
  margin-left: 4px;
}
.form-hint {
  margin: 0;
  font-size: 12px;
  color: #71717a;
  line-height: 1.5;
}
.pick-create {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 42px;
  border-radius: 999px;
  background: #18181b;
  color: #ffffff;
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.16s ease;
}
.pick-create:hover {
  background: #3f3f46;
}
.pick-create.disabled {
  opacity: 0.55;
  pointer-events: none;
}
.pick-create input {
  display: none;
}
.ref-pick {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 9px 12px;
  border-radius: 10px;
  border: 1px dashed #d4d4d8;
  background: #fafafa;
  color: #3f3f46;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s;
}
.ref-pick:hover {
  border-color: #18181b;
  background: #f4f4f5;
}
.ref-pick input {
  display: none;
}
.ref-chosen {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 10px;
  background: #f4f4f5;
  font-size: 12px;
}
.ref-chosen-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
  color: #18181b;
}
.ref-chosen-size {
  color: #71717a;
  font-size: 11px;
  flex-shrink: 0;
}
.ref-clear {
  border: none;
  background: #ffffff;
  color: #e11d48;
  border-radius: 6px;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
}

.empty-box {
  padding: 48px 0;
}
.batch-list {
  display: flex;
  flex-direction: column;
}
.batch-row {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  padding: 15px 12px;
  border-radius: 10px;
  border-bottom: 1px solid #f2f2f5;
  cursor: pointer;
  transition: background 0.16s ease;
  flex-wrap: wrap;
}
.batch-row:last-child {
  border-bottom: none;
}
.batch-row:hover {
  background: #f8f8fa;
}
.br-main {
  min-width: 170px;
  flex: 1;
}
.br-title-line {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
}
.br-name {
  font-size: 15px;
  font-weight: 600;
  color: #18181b;
}
.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: #3f3f46;
  background: #f4f4f5;
  padding: 2px 9px;
  border-radius: 999px;
}
.status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
}
.dot-done {
  background: #18181b;
}
.dot-run {
  background: #3b82f6;
}
.dot-err {
  background: #e11d48;
}
.dot-warn {
  background: #d97706;
}
.dot-idle {
  background: #a1a1aa;
}
.br-msg {
  font-size: 12px;
  color: #71717a;
}
.br-time {
  margin-top: 4px;
  font-size: 12px;
  color: #a1a1aa;
}

.br-metrics {
  display: flex;
  align-items: center;
  gap: 22px;
  flex-wrap: wrap;
}
.bm-col {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.bm-k {
  font-size: 11px;
  color: #71717a;
}
.bm-v {
  font-size: 13px;
  font-weight: 600;
  color: #18181b;
}
.save-pct {
  font-style: normal;
  font-size: 11px;
  font-weight: 600;
  background: #f4f4f5;
  color: #18181b;
  padding: 1px 6px;
  border-radius: 999px;
  margin-left: 5px;
}
.br-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}
.br-progress {
  position: absolute;
  left: 12px;
  right: 12px;
  bottom: 0;
}

@media (max-width: 1024px) {
  .workspace-grid {
    grid-template-columns: 1fr;
  }
  .pl-sep {
    display: none;
  }
}
@media (max-width: 768px) {
  h1 {
    font-size: 22px;
  }
  .sys-stats {
    width: 100%;
    justify-content: space-between;
    gap: 10px;
  }
  .stat {
    align-items: flex-start;
  }
  .process-line {
    flex-wrap: nowrap;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    scrollbar-width: none;
    padding: 9px 12px;
  }
  .process-line::-webkit-scrollbar {
    display: none;
  }
  .pl-item {
    flex-shrink: 0;
    white-space: nowrap;
  }
  .create-panel,
  .list-panel {
    padding: 18px 16px;
  }
  .batch-row {
    padding: 14px 4px;
    gap: 12px;
  }
  .br-metrics {
    width: 100%;
    gap: 14px;
  }
  .br-actions {
    width: 100%;
    justify-content: flex-end;
  }
}
</style>
