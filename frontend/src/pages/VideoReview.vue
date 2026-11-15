<script setup lang="ts">
import { NButton, NCard, NProgress, NSpace, NSwitch, NTag, useMessage } from 'naive-ui'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, fmt, type Snapshot, type VideoDetail } from '../api'

const props = defineProps<{ id: string }>()
const router = useRouter()
const message = useMessage()

const detail = ref<VideoDetail | null>(null)
const player = ref<HTMLVideoElement | null>(null)
const skipCuts = ref(true) // true = 预览成片（跳过剪掉的部分）；false = 看原片
const now = ref(0)
const saving = ref(false)
let raf = 0
let source: EventSource | null = null

const video = computed(() => detail.value?.video)
const keepOf = computed(() => new Map(detail.value?.decisions.map((d) => [d.id, d]) ?? []))
const pauseAfter = computed(() => new Map(detail.value?.pauses.filter((p) => p.kind === '收紧停顿').map((p) => [p.unit_before, p]) ?? []))
const currentUnit = computed(() => detail.value?.units.find((u) => now.value >= u.start - 0.05 && now.value < u.end + 0.05)?.id ?? -1)
const outDuration = computed(() => detail.value?.spans.reduce((s, x) => s + x.end - x.start, 0) ?? 0)
const editedCount = computed(() => detail.value?.decisions.filter((d) => d.edited).length ?? 0)

// 播放时每一帧检查：进了被剪掉的区间就跳到下一个保留区间
function tick() {
  const el = player.value
  const d = detail.value
  if (el && d) {
    now.value = el.currentTime
    if (skipCuts.value && !el.paused && d.spans.length) {
      const t = el.currentTime
      const inside = d.spans.find((s) => t >= s.start - 0.01 && t < s.end)
      if (!inside) {
        const next = d.spans.find((s) => s.start > t)
        if (next) el.currentTime = next.start
        else el.pause()
      }
    }
  }
  raf = requestAnimationFrame(tick)
}

function seek(t: number) {
  const el = player.value
  if (!el) return
  el.currentTime = Math.max(0, t)
  el.play()
}

function playFromStart() {
  const d = detail.value
  if (d?.spans.length) seek(skipCuts.value ? d.spans[0].start : 0)
}

async function toggle(unitId: number, keep: boolean) {
  saving.value = true
  try {
    detail.value = await api.editDecisions(props.id, { [unitId]: keep })
  } catch (e) {
    message.error((e as Error).message)
  } finally {
    saving.value = false
  }
}

async function rerender() {
  try {
    await api.render(props.id)
    message.info('开始重新导出')
  } catch (e) {
    message.error((e as Error).message)
  }
}

onMounted(async () => {
  try {
    detail.value = await api.video(props.id)
  } catch (e) {
    message.error((e as Error).message)
    return
  }
  // 订阅所在批次的进度，用来显示重新导出的进度
  source = new EventSource(`/api/batches/${detail.value.video.batch_id}/events`)
  source.onmessage = (e) => {
    const v = (JSON.parse(e.data) as Snapshot).videos.find((x) => x.id === props.id)
    if (v && detail.value) detail.value.video = v
  }
  raf = requestAnimationFrame(tick)
})
onBeforeUnmount(() => {
  cancelAnimationFrame(raf)
  source?.close()
})
</script>

<template>
  <template v-if="detail && video">
    <div class="head">
      <div class="title">
        <NButton quaternary size="small" @click="router.push(`/batch/${video.batch_id}`)">← 返回这一批</NButton>
        <h1>{{ video.filename }}</h1>
        <span class="muted">
          原片 {{ fmt.dur(detail.info.duration) }} → 成片 {{ fmt.dur(outDuration) }}，{{ Math.max(0, detail.spans.length - 1) }} 刀
        </span>
        <NTag v-if="editedCount" size="small" type="info" :bordered="false">你改了 {{ editedCount }} 处</NTag>
      </div>
      <NSpace align="center">
        <template v-if="video.status === 'working'">
          <span class="muted">{{ video.stage }}</span>
          <NProgress type="line" :percentage="Math.round(video.progress * 100)" :height="6" style="width: 160px" />
        </template>
        <NTag v-else-if="video.stale" type="warning" :bordered="false">剪辑已调整，成片还没重新导出</NTag>
        <NButton type="primary" :disabled="video.status === 'working' || !video.has_source" @click="rerender">
          {{ video.has_output ? '重新导出成片' : '导出成片' }}
        </NButton>
        <NButton v-if="video.has_output && !video.stale" tag="a" :href="`/api/videos/${id}/output?download=1`">下载成片</NButton>
      </NSpace>
    </div>

    <div class="cols">
      <NCard size="small" class="left">
        <video v-if="video.has_preview" ref="player" :src="`/api/videos/${id}/preview`" controls class="player" />
        <div v-else class="noprev muted">预览小样还在生成，稍后刷新页面</div>
        <NSpace align="center" class="ctl">
          <NButton size="small" @click="playFromStart">从头播放</NButton>
          <NSwitch v-model:value="skipCuts" />
          <span>{{ skipCuts ? '预览成片（自动跳过剪掉的部分）' : '看原片（不跳过）' }}</span>
          <span class="muted">{{ fmt.clock(now) }}</span>
        </NSpace>
        <!-- 时间轴：绿色 = 保留，灰色 = 剪掉 -->
        <div class="timeline" @click="seek((($event as MouseEvent).offsetX / ($event.currentTarget as HTMLElement).clientWidth) * detail.info.duration)">
          <div
            v-for="(s, i) in detail.spans"
            :key="i"
            class="span"
            :style="{ left: (s.start / detail.info.duration) * 100 + '%', width: ((s.end - s.start) / detail.info.duration) * 100 + '%' }"
          />
          <div class="cursor" :style="{ left: (now / detail.info.duration) * 100 + '%' }" />
        </div>
        <div class="muted tip">
          这里播放的是低清预览，调整后立刻生效；满意后点右上角「重新导出成片」生成高清 mp4。
        </div>
      </NCard>

      <NCard size="small" class="right" :title="`片段（${detail.units.length}）`">
        <template #header-extra><span class="muted">点文字跳到该处播放；开关 = 是否保留</span></template>
        <div class="units">
          <template v-for="u in detail.units" :key="u.id">
            <div
              class="unit"
              :class="{ cut: !keepOf.get(u.id)?.keep, other: !u.is_main, active: currentUnit === u.id }"
            >
              <NSwitch
                size="small"
                :value="keepOf.get(u.id)?.keep"
                :disabled="saving"
                @update:value="(v: boolean) => toggle(u.id, v)"
              />
              <span class="time muted">{{ fmt.clock(u.start) }}</span>
              <span class="text" @click="seek(u.start - 0.15)">
                <NTag v-if="!u.is_main" size="tiny" :bordered="false">其他人</NTag>
                {{ u.text }}
              </span>
              <span v-if="!keepOf.get(u.id)?.keep" class="why">
                {{ keepOf.get(u.id)?.reason }}
              </span>
              <NTag v-if="keepOf.get(u.id)?.edited" size="tiny" type="info" :bordered="false">已手动修改</NTag>
            </div>
            <div v-if="pauseAfter.get(u.id)" class="pause">
              ⏱ 这里的停顿从 {{ pauseAfter.get(u.id)!.before }} 秒收紧到 {{ pauseAfter.get(u.id)!.after }} 秒
              <template v-if="pauseAfter.get(u.id)!.norm != null">（全班在这里正常停 {{ pauseAfter.get(u.id)!.norm!.toFixed(1) }} 秒）</template>
            </div>
          </template>
        </div>
      </NCard>
    </div>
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
.cols {
  display: grid;
  grid-template-columns: minmax(360px, 5fr) 6fr;
  gap: 16px;
  align-items: start;
}
.left {
  position: sticky;
  top: 12px;
}
.player {
  width: 100%;
  max-height: 60vh;
  background: #000;
  border-radius: 6px;
}
.noprev {
  padding: 80px 0;
  text-align: center;
}
.ctl {
  margin-top: 10px;
}
.timeline {
  position: relative;
  height: 18px;
  margin-top: 12px;
  background: #e3e6eb;
  border-radius: 4px;
  cursor: pointer;
  overflow: hidden;
}
.span {
  position: absolute;
  top: 0;
  bottom: 0;
  background: #36ad6a;
}
.cursor {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 2px;
  background: #d03050;
}
.tip {
  margin-top: 10px;
  font-size: 13px;
}
.units {
  max-height: calc(100vh - 190px);
  overflow-y: auto;
}
.unit {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border-radius: 6px;
  font-size: 15px;
}
.unit.active {
  background: #eaf4ff;
}
.unit .time {
  font-size: 12px;
  width: 46px;
  flex: none;
}
.unit .text {
  cursor: pointer;
  flex: 1;
}
.unit.cut .text {
  color: #a0a5ae;
  text-decoration: line-through;
}
.unit.other .text {
  font-style: italic;
}
.why {
  font-size: 12px;
  color: #c27803;
  white-space: nowrap;
}
.pause {
  margin: 2px 0 2px 64px;
  font-size: 12px;
  color: #5c6370;
}
</style>
