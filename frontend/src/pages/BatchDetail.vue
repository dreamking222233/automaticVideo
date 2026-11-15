<script setup lang="ts">
import {
  NAlert, NButton, NCard, NEmpty, NInput, NModal, NPopconfirm, NProgress, NSpace, NTag, NTooltip, useMessage,
} from 'naive-ui'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api, fmt, STATUS_TEXT, STATUS_TYPE, uploadVideo, type Overview, type Snapshot, type VideoView } from '../api'

const props = defineProps<{ id: string }>()
const router = useRouter()
const message = useMessage()

const snap = ref<Snapshot | null>(null)
const overview = ref<Overview | null>(null)
const scriptDraft = ref('')
const scriptDirty = ref(false)
const uploads = ref<{ name: string; progress: number; error: string }[]>([])
const playing = ref<VideoView | null>(null)
const dragOver = ref(false)
let source: EventSource | null = null

const busy = computed(() => !!snap.value?.running)
const uploading = computed(() => uploads.value.some((u) => u.progress < 1 && !u.error))
const hasResults = computed(() => !!snap.value?.videos.some((v) => v.has_cutlist))
const hasOutputs = computed(() => !!snap.value?.videos.some((v) => v.has_output))
const analysed = computed(() => !!snap.value?.script.sentences.length)

function apply(s: Snapshot) {
  snap.value = s
  if (!scriptDirty.value) scriptDraft.value = s.batch.script_text
}

function connect() {
  source = new EventSource(`/api/batches/${props.id}/events`)
  source.onmessage = (e) => apply(JSON.parse(e.data))
  source.addEventListener('gone', () => router.replace('/'))
}

// 结果变化（处理结束、某条重新导出完）时刷新总览表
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

async function addFiles(files: FileList | File[] | null) {
  if (!files) return
  for (const file of Array.from(files)) {
    uploads.value.push({ name: file.name, progress: 0, error: '' })
    const row = uploads.value[uploads.value.length - 1]
    try {
      await uploadVideo(props.id, file, (p) => (row.progress = p))
      row.progress = 1
    } catch (e) {
      row.error = (e as Error).message
    }
  }
  uploads.value = uploads.value.filter((u) => u.error)
}

function onDrop(e: DragEvent) {
  dragOver.value = false
  addFiles(e.dataTransfer?.files ?? null)
}

const start = (force = false) =>
  run(async () => {
    if (scriptDirty.value) await saveScript()
    apply(await api.startBatch(props.id, force))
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
  await run(async () => apply(await api.batch(props.id)))
  connect()
})
onBeforeUnmount(() => source?.close())
</script>

<template>
  <template v-if="snap">
    <div class="head">
      <div class="title">
        <NButton quaternary size="small" @click="router.push('/')">← 全部批次</NButton>
        <h1>{{ snap.batch.name }}</h1>
        <NTag :type="STATUS_TYPE[snap.batch.status]" :bordered="false">
          {{ STATUS_TEXT[snap.batch.status] ?? snap.batch.status }}
        </NTag>
        <span class="muted">{{ snap.batch.message }}</span>
      </div>
      <NSpace>
        <NButton v-if="hasOutputs" tag="a" :href="`/api/batches/${id}/download`" :disabled="busy">全部下载</NButton>
        <NPopconfirm @positive-click="clean">
          <template #trigger><NButton :disabled="busy">清理中间文件</NButton></template>
          删掉原片副本、音频和预览小样，只留成片。清理后这一批不能再调整或重新导出。
        </NPopconfirm>
        <NPopconfirm @positive-click="removeBatch">
          <template #trigger><NButton type="error" ghost :disabled="busy">删除批次</NButton></template>
          删除这个批次的全部文件？
        </NPopconfirm>
      </NSpace>
    </div>

    <NAlert v-if="snap.batch.status === 'error'" type="error" class="block" :title="snap.batch.message" />

    <NCard size="small" class="block" title="① 视频和稿子">
      <div
        class="drop"
        :class="{ over: dragOver, disabled: busy }"
        @dragover.prevent="dragOver = true"
        @dragleave="dragOver = false"
        @drop.prevent="onDrop"
      >
        <div>把这一批的视频拖到这里，或</div>
        <label class="pick">
          选择文件
          <input type="file" multiple accept=".mov,.mp4,.m4v,video/*" :disabled="busy"
                 @change="addFiles(($event.target as HTMLInputElement).files); ($event.target as HTMLInputElement).value = ''" />
        </label>
        <div class="muted">支持 mov / mp4，一批只放同一篇稿子</div>
      </div>
      <div v-for="u in uploads" :key="u.name" class="uploading">
        <span>{{ u.name }}</span>
        <span v-if="u.error" class="err">{{ u.error }}</span>
        <NProgress v-else type="line" :percentage="Math.round(u.progress * 100)" :height="6" style="width: 240px" />
      </div>

      <div class="script">
        <div class="label">
          稿子
          <span class="muted">（可不填。不填时系统会综合这批学生的朗读自动还原）</span>
        </div>
        <NInput
          v-model:value="scriptDraft"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 8 }"
          :disabled="busy"
          placeholder="把这一批的稿子贴在这里"
          @update:value="scriptDirty = true"
        />
      </div>

      <NSpace class="actions" align="center">
        <NButton type="primary" :disabled="busy || uploading || !snap.videos.length" :loading="busy" @click="start(false)">
          {{ busy ? '处理中…' : hasResults ? '继续处理（新加的视频 / 改过的稿子）' : '开始分析并剪辑' }}
        </NButton>
        <NPopconfirm v-if="hasResults" @positive-click="start(true)">
          <template #trigger><NButton :disabled="busy">让 AI 全部重新判断</NButton></template>
          会丢掉这一批里你手动调整过的保留/剪掉，重新判断每一条。语音转文字的结果会复用。
        </NPopconfirm>
        <span v-if="scriptDirty" class="muted">稿子有改动，开始时会自动保存</span>
      </NSpace>
    </NCard>

    <NCard size="small" class="block" :title="`② 视频（${snap.videos.length} 条）`">
      <NEmpty v-if="!snap.videos.length" description="还没有上传视频" />
      <table v-else class="videos">
        <thead>
          <tr><th>文件</th><th>进度</th><th>原片</th><th>成片</th><th>刀数</th><th></th></tr>
        </thead>
        <tbody>
          <tr v-for="v in snap.videos" :key="v.id">
            <td class="fname">{{ v.filename }}</td>
            <td class="stage">
              <template v-if="v.status === 'working'">
                <span>{{ v.stage }}</span>
                <NProgress v-if="v.stage === '导出成片'" type="line" :percentage="Math.round(v.progress * 100)" :height="6" />
              </template>
              <NTooltip v-else-if="v.status === 'error'">
                <template #trigger><NTag type="error" size="small" :bordered="false">失败</NTag></template>
                {{ v.message }}
              </NTooltip>
              <template v-else>
                <NTag v-if="v.status === 'done'" type="success" size="small" :bordered="false">完成</NTag>
                <span v-else class="muted">{{ v.stage }}</span>
                <NTag v-if="v.stale" type="warning" size="small" :bordered="false" style="margin-left: 6px">
                  已调整，待重新导出
                </NTag>
              </template>
            </td>
            <td>{{ fmt.dur(v.raw_duration) }}</td>
            <td>{{ fmt.dur(v.out_duration) }}</td>
            <td>{{ v.cuts ?? '—' }}</td>
            <td class="ops">
              <NButton v-if="v.has_cutlist" size="small" type="primary" ghost @click="router.push(`/video/${v.id}`)">
                查看 / 调整
              </NButton>
              <NButton v-if="v.has_output" size="small" @click="playing = v">播放成片</NButton>
              <NButton v-if="v.has_output" size="small" tag="a" :href="`/api/videos/${v.id}/output?download=1`">下载</NButton>
              <NPopconfirm v-if="!busy" @positive-click="removeVideo(v)">
                <template #trigger><NButton size="small" quaternary type="error">移除</NButton></template>
                从这一批里移除 {{ v.filename }}？
              </NPopconfirm>
            </td>
          </tr>
        </tbody>
      </table>
    </NCard>

    <NCard v-if="overview && analysed" size="small" class="block" title="③ 整批总览：每一句，每个学生读得怎么样">
      <div class="muted legend">
        稿子来源：{{ overview.source === 'provided' ? '你提供的' : '系统综合这批学生的朗读还原的' }}。
        <span class="chip ok">一遍过</span>
        <span class="chip redo">重读过（数字 = 剪掉了几遍，“师” = 有老师提示）</span>
        <span class="chip miss">成片里没读到这句</span>
        鼠标停在格子上可以看剪掉的内容。
      </div>
      <div class="scroll">
        <table class="overview">
          <thead>
            <tr>
              <th class="sent">稿子</th>
              <th class="pause">句后停顿<br /><span class="muted">全班正常</span></th>
              <th v-for="c in overview.videos" :key="c.video_id">
                <a @click="router.push(`/video/${c.video_id}`)">{{ c.filename.replace(/\.[^.]+$/, '') }}</a>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(s, i) in overview.sentences" :key="i">
              <td class="sent">{{ i + 1 }}. {{ s }}</td>
              <td class="pause">{{ overview.pause_after[i] == null ? '—' : overview.pause_after[i]!.toFixed(1) + '秒' }}</td>
              <td v-for="c in overview.videos" :key="c.video_id" :class="cellClass(c.rows[i].status)">
                <NTooltip :disabled="!c.rows[i].dropped.length && !c.rows[i].kept" placement="top" style="max-width: 420px">
                  <template #trigger>
                    <span class="cell">
                      <template v-if="c.rows[i].status === '一遍过'">✓</template>
                      <template v-else-if="c.rows[i].status === '漏读'">漏</template>
                      <template v-else>{{ c.rows[i].redo || '' }}{{ c.rows[i].teacher ? '师' : '' }}</template>
                    </span>
                  </template>
                  <div v-if="c.rows[i].kept">保留：{{ c.rows[i].kept }}</div>
                  <div v-if="c.rows[i].dropped.length">剪掉：{{ c.rows[i].dropped.join(' / ') }}</div>
                </NTooltip>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </NCard>

    <NModal :show="!!playing" preset="card" :title="playing?.filename" style="width: 760px" @update:show="playing = null">
      <video v-if="playing" :src="`/api/videos/${playing.id}/output?t=${playing.out_duration}`" controls autoplay class="player" />
    </NModal>
  </template>
</template>

<style scoped>
.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 16px;
  flex-wrap: wrap;
}
.title {
  display: flex;
  align-items: center;
  gap: 10px;
}
h1 {
  font-size: 20px;
  margin: 0;
}
.block {
  margin-bottom: 16px;
}
.drop {
  border: 2px dashed #d0d5dd;
  border-radius: 8px;
  padding: 22px;
  text-align: center;
  line-height: 2;
  transition: 0.15s;
}
.drop.over {
  border-color: #18a058;
  background: #f0faf4;
}
.drop.disabled {
  opacity: 0.5;
  pointer-events: none;
}
.pick {
  display: inline-block;
  padding: 2px 14px;
  border: 1px solid #18a058;
  color: #18a058;
  border-radius: 4px;
  cursor: pointer;
}
.pick input {
  display: none;
}
.uploading {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 8px;
  font-size: 13px;
}
.err {
  color: #d03050;
}
.script {
  margin-top: 16px;
}
.label {
  margin-bottom: 6px;
  font-weight: 600;
}
.label .muted {
  font-weight: 400;
}
.actions {
  margin-top: 14px;
}
table {
  width: 100%;
  border-collapse: collapse;
}
.videos th,
.videos td {
  text-align: left;
  padding: 9px 8px;
  border-bottom: 1px solid #eef0f3;
  font-size: 14px;
}
.videos th {
  color: #8a8f99;
  font-weight: 500;
  font-size: 13px;
}
.fname {
  font-weight: 600;
}
.stage {
  min-width: 190px;
}
.ops {
  text-align: right;
  white-space: nowrap;
}
.ops > * {
  margin-left: 6px;
}
.legend {
  margin-bottom: 10px;
  font-size: 13px;
  line-height: 2;
}
.chip {
  padding: 1px 8px;
  border-radius: 4px;
  margin: 0 4px;
}
.scroll {
  overflow-x: auto;
}
.overview th,
.overview td {
  border: 1px solid #e6e9ee;
  padding: 6px 8px;
  font-size: 13px;
  text-align: center;
}
.overview th a {
  cursor: pointer;
  color: #2080f0;
}
.overview .sent {
  text-align: left;
  min-width: 300px;
}
.overview .pause {
  white-space: nowrap;
  color: #5c6370;
}
.ok {
  background: #f0faf4;
  color: #18a058;
}
.redo {
  background: #fff7e6;
  color: #c27803;
}
.miss {
  background: #fdecee;
  color: #d03050;
}
.cell {
  display: block;
  cursor: default;
  font-weight: 600;
}
.player {
  width: 100%;
  max-height: 70vh;
  background: #000;
}
</style>
