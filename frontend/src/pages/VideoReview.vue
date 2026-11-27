<script setup lang="ts">
import { NButton, NProgress, NSpace, NSwitch, NTag, NTooltip, useMessage } from 'naive-ui'
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, fmt, type BladeInfo, type Snapshot, type VideoDetail } from '../api'
import AlbumSaveModal from '../components/AlbumSaveModal.vue'
import { canShareVideoFiles, isIOS } from '../mobile'

const props = defineProps<{ id: string }>()
const route = useRoute()
const router = useRouter()
const message = useMessage()
const showAlbumModal = ref(false)
const allowAlbumSave = canShareVideoFiles() || isIOS()

const detail = ref<VideoDetail | null>(null)
const player = ref<HTMLVideoElement | null>(null)
const skipCuts = ref(true)
const now = ref(0)
const saving = ref(false)
const filterMode = ref<'all' | 'dropped' | 'kept' | 'edited'>('all')
const activeBlade = ref<number | null>(null)

let raf = 0
let source: EventSource | null = null

const video = computed(() => detail.value?.video)
const keepOf = computed(() => new Map(detail.value?.decisions.map((d) => [d.id, d]) ?? []))
const currentUnit = computed(
  () => detail.value?.units.find((u) => now.value >= u.start - 0.05 && now.value < u.end + 0.05)?.id ?? -1,
)
const outDuration = computed(() => detail.value?.spans.reduce((s, x) => s + x.end - x.start, 0) ?? 0)
const trimPct = computed(() => {
  const raw = detail.value?.info.duration ?? 0
  if (!raw || !outDuration.value) return 0
  return Math.max(0, Math.round(((raw - outDuration.value) / raw) * 100))
})
const editedCount = computed(() => detail.value?.decisions.filter((d) => d.edited).length ?? 0)
const keptCount = computed(() => detail.value?.decisions.filter((d) => d.keep).length ?? 0)
const droppedCount = computed(() => detail.value?.decisions.filter((d) => !d.keep).length ?? 0)

const bladeByBefore = computed(() => new Map((detail.value?.blades ?? []).map((b) => [b.unit_before, b])))
const bladeByAfter = computed(() => new Map((detail.value?.blades ?? []).map((b) => [b.unit_after, b])))
const unitBladeIndex = computed(() => {
  const map = new Map<number, number>()
  for (const b of detail.value?.blades ?? []) {
    for (const du of b.dropped_units) {
      map.set(du.id, b.index)
    }
  }
  return map
})

const filteredUnits = computed(() => {
  const units = detail.value?.units ?? []
  if (filterMode.value === 'all') return units
  return units.filter((u) => {
    const dec = keepOf.value.get(u.id)
    if (filterMode.value === 'dropped') return !dec?.keep
    if (filterMode.value === 'kept') return !!dec?.keep
    if (filterMode.value === 'edited') return !!dec?.edited
    return true
  })
})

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

function seek(t: number, autoPlay = true) {
  const el = player.value
  if (!el) return
  el.currentTime = Math.max(0, t)
  if (autoPlay) el.play()
}

function playFromStart() {
  const d = detail.value
  if (d?.spans.length) seek(skipCuts.value ? d.spans[0].start : 0)
}

function previewBlade(b: BladeInfo, forceOriginal = false) {
  activeBlade.value = b.index
  skipCuts.value = !forceOriginal
  seek(Math.max(0, b.cut_start - 1.8), true)
  nextTick(() => {
    document.getElementById(`unit-${b.unit_before}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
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

  const bladeQuery = Number(route.query.blade)
  if (bladeQuery && detail.value.blades.length) {
    const found = detail.value.blades.find((b) => b.index === bladeQuery)
    if (found) {
      activeBlade.value = found.index
      await nextTick()
      if (player.value) {
        player.value.currentTime = Math.max(0, found.cut_start - 1.5)
      }
      document.getElementById(`blade-card-${found.index}`)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      document.getElementById(`unit-${found.unit_before}`)?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
  }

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
    <!-- 极简整合页头 -->
    <header class="page-head">
      <div class="head-left">
        <button type="button" class="back-btn" @click="router.push(`/batch/${video.batch_id}`)">← 返回批次</button>
        <div class="title-row">
          <h1>{{ video.filename }}</h1>
          <span class="meta-line">
            <template v-if="detail.info.width">{{ detail.info.width }}×{{ detail.info.height }} · {{ detail.info.fps }}fps · </template>
            {{ fmt.dur(detail.info.duration) }} → <strong>{{ fmt.dur(outDuration) }}</strong>
            <template v-if="trimPct > 0"> (-{{ trimPct }}%)</template>
            · {{ detail.blades.length }} 处刀口 · {{ keptCount }} 留 / {{ droppedCount }} 剪
          </span>
          <NTag v-if="editedCount" size="small" :bordered="false" round>已微调 {{ editedCount }} 处</NTag>
        </div>
      </div>

      <NSpace align="center">
        <template v-if="video.status === 'working'">
          <span class="muted">{{ video.stage }}</span>
          <NProgress type="line" :percentage="Math.round(video.progress * 100)" :height="4" style="width: 140px" />
        </template>
        <span v-else-if="video.stale" class="stale-tip">已调整，待重新导出</span>
        <NButton type="primary" :disabled="video.status === 'working' || !video.has_source" @click="rerender">
          {{ video.has_output ? '重新导出成片' : '导出成片' }}
        </NButton>
        <NButton v-if="video.has_output && !video.stale && allowAlbumSave" @click="showAlbumModal = true">
          存入相册
        </NButton>
        <NButton v-if="video.has_output && !video.stale" tag="a" :href="`/api/videos/${id}/output?download=1`">下载成片</NButton>
      </NSpace>
    </header>

    <!-- 左右双栏精修区 -->
    <div class="cols">
      <!-- 左侧：播放器 + 双轨时间轴 + 刀口拆解 -->
      <div class="left-col">
        <section class="studio-card player-card">
          <video v-if="video.has_preview" ref="player" :src="`/api/videos/${id}/preview`" controls playsinline webkit-playsinline preload="metadata" class="player" />
          <div v-else class="noprev muted">预览小样正在生成，请稍候刷新</div>

          <div class="ctl-bar">
            <div class="ctl-left">
              <NButton size="small" @click="playFromStart">从头播放</NButton>
              <NSwitch v-model:value="skipCuts" size="small" />
              <span class="skip-label">{{ skipCuts ? '预览成片（跳过切口）' : '看原片（不跳过）' }}</span>
            </div>
            <span class="clock-text">{{ fmt.clock(now) }} / {{ fmt.clock(detail.info.duration) }}</span>
          </div>

          <!-- 无绿双轨时间轴 -->
          <div class="nle-box">
            <div class="nle-header">
              <span class="nle-title">时间轴与刀口</span>
              <div class="nle-legend">
                <span><i class="lg keep" />保留</span>
                <span><i class="lg cut" />剪除</span>
                <span><i class="lg pause" />收紧停顿</span>
                <span><i class="lg other" />老师/旁人</span>
              </div>
            </div>

            <div class="track-flags" v-if="detail.blades.length">
              <button
                v-for="b in detail.blades"
                :key="'f' + b.index"
                type="button"
                class="flag-btn"
                :class="{ pause: b.kind === '收紧停顿', active: activeBlade === b.index }"
                :style="{ left: (((b.cut_start + b.cut_end) / 2) / detail.info.duration) * 100 + '%' }"
                @click="previewBlade(b)"
              >
                {{ b.index }}
              </button>
            </div>

            <div class="track-row-label">语音片段</div>
            <div
              class="nle-track units-track"
              @click="seek((($event as MouseEvent).offsetX / ($event.currentTarget as HTMLElement).clientWidth) * detail.info.duration)"
            >
              <NTooltip v-for="u in detail.units" :key="'ut' + u.id" placement="top">
                <template #trigger>
                  <div
                    class="u-block"
                    :class="{
                      keep: keepOf.get(u.id)?.keep,
                      cut: !keepOf.get(u.id)?.keep && u.is_main,
                      other: !u.is_main,
                      active: currentUnit === u.id,
                    }"
                    :style="{
                      left: (u.start / detail.info.duration) * 100 + '%',
                      width: Math.max(0.35, ((u.end - u.start) / detail.info.duration) * 100) + '%',
                    }"
                    @click.stop="seek(Math.max(0, u.start - 0.15))"
                  />
                </template>
                #{{ u.id }} [{{ fmt.clock(u.start) }}] {{ u.text }}（{{ keepOf.get(u.id)?.keep ? '保留' : keepOf.get(u.id)?.reason }}）
              </NTooltip>
              <div class="playhead" :style="{ left: (now / detail.info.duration) * 100 + '%' }" />
            </div>

            <div class="track-row-label">成片切口</div>
            <div
              class="nle-track spans-track"
              @click="seek((($event as MouseEvent).offsetX / ($event.currentTarget as HTMLElement).clientWidth) * detail.info.duration)"
            >
              <div
                v-if="detail.head_trim > 0"
                class="s-trim"
                :style="{ left: '0%', width: (detail.spans[0]?.start / detail.info.duration) * 100 + '%' }"
              />
              <div
                v-for="(s, i) in detail.spans"
                :key="'sp' + i"
                class="s-keep"
                :style="{ left: (s.start / detail.info.duration) * 100 + '%', width: ((s.end - s.start) / detail.info.duration) * 100 + '%' }"
              />
              <div
                v-for="b in detail.blades"
                :key="'sb' + b.index"
                class="s-cut"
                :class="{ pause: b.kind === '收紧停顿', active: activeBlade === b.index }"
                :style="{
                  left: (b.cut_start / detail.info.duration) * 100 + '%',
                  width: Math.max(0.5, ((b.cut_end - b.cut_start) / detail.info.duration) * 100) + '%',
                }"
                @click.stop="previewBlade(b)"
              />
              <div
                v-if="detail.tail_trim > 0 && detail.spans.length"
                class="s-trim"
                :style="{
                  left: (detail.spans[detail.spans.length - 1].end / detail.info.duration) * 100 + '%',
                  width: (detail.tail_trim / detail.info.duration) * 100 + '%',
                }"
              />
              <div class="playhead" :style="{ left: (now / detail.info.duration) * 100 + '%' }" />
            </div>
          </div>
        </section>

        <!-- 刀口拆解 -->
        <section class="studio-card blades-panel">
          <div class="bp-head">
            <h2>刀口拆解</h2>
            <span class="muted">共 {{ detail.blades.length }} 处 · 片头 -{{ detail.head_trim }}s / 片尾 -{{ detail.tail_trim }}s</span>
          </div>

          <div v-if="!detail.blades.length" class="no-blades">
            全程一遍顺畅读完，仅修剪片头与片尾留白。
          </div>

          <div v-else class="blades-list">
            <div
              v-for="b in detail.blades"
              :id="`blade-card-${b.index}`"
              :key="b.index"
              class="blade-card"
              :class="{ active: activeBlade === b.index }"
            >
              <div class="bc-head">
                <div class="bc-title">
                  <i class="bc-dot" :class="{ pause: b.kind === '收紧停顿' }" />
                  <span class="bc-idx">第 {{ b.index }} 刀</span>
                  <span class="bc-kind">{{ b.kind === '收紧停顿' ? '停顿收紧' : '内容剪除' }}</span>
                  <span class="bc-time">{{ fmt.clock(b.cut_start) }} → {{ fmt.clock(b.cut_end) }} (-{{ b.cut_duration }}s)</span>
                </div>
                <div class="bc-actions">
                  <NButton size="tiny" type="primary" @click="previewBlade(b, false)">▶ 试听衔接</NButton>
                  <NButton v-if="b.dropped_units.length" size="tiny" quaternary @click="previewBlade(b, true)">
                    原片
                  </NButton>
                </div>
              </div>

              <div class="bc-meta">
                <span>成片 {{ fmt.clock(b.out_time) }}</span>
                <span v-if="b.kind === '收紧停顿' && b.pause_before != null">
                  停顿 {{ b.pause_before }}s → {{ b.pause_after }}s
                </span>
                <span v-else-if="b.pause_after != null">
                  接缝留白 {{ b.pause_after }}s
                </span>
                <span v-if="b.norm != null">全班正常 {{ b.norm }}s</span>
              </div>

              <div v-if="b.dropped_units.length" class="bc-dropped">
                <div v-for="du in b.dropped_units" :key="du.id" class="bd-item">
                  <div class="bd-line">
                    <span class="bd-id">#{{ du.id }}</span>
                    <span class="bd-reason">{{ du.is_main ? du.reason : '老师/旁人' }}</span>
                    <span class="bd-text">{{ du.text }}</span>
                  </div>
                  <div v-if="du.note" class="bd-note">{{ du.note }}</div>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>

      <!-- 右侧：分段控制 + 干净分割线片段流 -->
      <section class="studio-card right-col">
        <div class="right-head">
          <h2>逐段决策明细</h2>
          <div class="segmented">
            <button type="button" :class="{ active: filterMode === 'all' }" @click="filterMode = 'all'">
              全部 {{ detail.units.length }}
            </button>
            <button type="button" :class="{ active: filterMode === 'dropped' }" @click="filterMode = 'dropped'">
              已剪 {{ droppedCount }}
            </button>
            <button type="button" :class="{ active: filterMode === 'kept' }" @click="filterMode = 'kept'">
              保留 {{ keptCount }}
            </button>
            <button v-if="editedCount" type="button" :class="{ active: filterMode === 'edited' }" @click="filterMode = 'edited'">
              已改 {{ editedCount }}
            </button>
          </div>
        </div>

        <div class="units-scroll">
          <template v-for="u in filteredUnits" :key="u.id">
            <div
              v-if="filterMode === 'all' && bladeByAfter.get(u.id) && bladeByAfter.get(u.id)!.kind !== '收紧停顿'"
              class="cut-rejoin"
            >
              ↳ 第 {{ bladeByAfter.get(u.id)!.index }} 刀接回 · 原片 {{ fmt.clock(bladeByAfter.get(u.id)!.cut_end) }} · 接缝 {{ bladeByAfter.get(u.id)!.pause_after }}s
            </div>

            <div
              :id="`unit-${u.id}`"
              class="unit-row"
              :class="{
                cut: !keepOf.get(u.id)?.keep,
                other: !u.is_main,
                active: currentUnit === u.id,
                'in-cut-zone': !keepOf.get(u.id)?.keep && unitBladeIndex.has(u.id),
                'highlight-blade': activeBlade != null && unitBladeIndex.get(u.id) === activeBlade,
              }"
            >
              <NSwitch
                size="small"
                :value="keepOf.get(u.id)?.keep"
                :disabled="saving"
                @update:value="(val: boolean) => toggle(u.id, val)"
              />
              <span class="uc-id">#{{ u.id }}</span>
              <span class="uc-time" @click="seek(Math.max(0, u.start - 0.15))">{{ fmt.clock(u.start) }}</span>

              <div class="uc-body" @click="seek(Math.max(0, u.start - 0.15))">
                <div class="uc-text">
                  <span v-if="!u.is_main" class="speaker-tag">老师/旁人</span>
                  <span>{{ u.text }}</span>
                </div>
                <div v-if="keepOf.get(u.id)?.note" class="uc-note">
                  {{ keepOf.get(u.id)?.note }}
                </div>
              </div>

              <div class="uc-right">
                <span class="reason-pill" :class="{ drop: !keepOf.get(u.id)?.keep }">
                  {{ keepOf.get(u.id)?.keep ? '保留' : keepOf.get(u.id)?.reason }}
                </span>
                <span v-if="keepOf.get(u.id)?.edited" class="edited-dot" title="已手动修改" />
              </div>
            </div>

            <div
              v-if="filterMode === 'all' && bladeByBefore.get(u.id)"
              class="cut-divider"
              :class="{
                pause: bladeByBefore.get(u.id)!.kind === '收紧停顿',
                active: activeBlade === bladeByBefore.get(u.id)!.index,
              }"
              @click="previewBlade(bladeByBefore.get(u.id)!)"
            >
              <template v-if="bladeByBefore.get(u.id)!.kind === '收紧停顿'">
                <span>
                  第 {{ bladeByBefore.get(u.id)!.index }} 刀 · 停顿收紧 {{ bladeByBefore.get(u.id)!.pause_before }}s → {{ bladeByBefore.get(u.id)!.pause_after }}s
                  <template v-if="bladeByBefore.get(u.id)!.norm != null">（全班正常 {{ bladeByBefore.get(u.id)!.norm }}s）</template>
                </span>
                <span class="cd-play">▶ 试听</span>
              </template>
              <template v-else>
                <span>
                  第 {{ bladeByBefore.get(u.id)!.index }} 刀切出（{{ fmt.clock(bladeByBefore.get(u.id)!.cut_start) }}）· 下方 {{ bladeByBefore.get(u.id)!.dropped_units.length }} 段减 {{ bladeByBefore.get(u.id)!.cut_duration }}s
                </span>
                <span class="cd-play">▶ 试听衔接</span>
              </template>
            </div>
          </template>
        </div>
      </section>
    </div>

    <AlbumSaveModal v-model:show="showAlbumModal" :batch-id="video.batch_id" :video-id="id" />
  </template>
</template>

<style scoped>
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 18px;
}
.back-btn {
  border: none;
  background: transparent;
  padding: 0;
  font-size: 13px;
  color: #52525b;
  cursor: pointer;
  margin-bottom: 5px;
  font-weight: 500;
}
.back-btn:hover {
  color: #18181b;
}
.title-row {
  display: flex;
  align-items: baseline;
  gap: 12px;
  flex-wrap: wrap;
}
h1 {
  margin: 0;
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: #18181b;
}
.meta-line {
  font-size: 13px;
  color: #71717a;
}
.meta-line strong {
  color: #18181b;
}
.stale-tip {
  font-size: 12px;
  color: #b45309;
  background: rgba(217, 119, 6, 0.12);
  padding: 4px 10px;
  border-radius: 999px;
  font-weight: 500;
}

.cols {
  display: grid;
  grid-template-columns: minmax(420px, 5fr) 6fr;
  gap: 18px;
  align-items: start;
}
.left-col {
  position: sticky;
  top: 68px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.player-card,
.blades-panel,
.right-col {
  padding: 18px 20px;
}
.player {
  width: 100%;
  max-height: 38vh;
  background: #000;
  border-radius: 12px;
}
.noprev {
  padding: 64px 0;
  text-align: center;
  font-size: 13px;
}
.ctl-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
  flex-wrap: wrap;
}
.ctl-left {
  display: flex;
  align-items: center;
  gap: 10px;
}
.skip-label {
  font-size: 13px;
  color: #3f3f46;
}
.clock-text {
  font-size: 12px;
  color: #71717a;
  font-weight: 500;
}

/* 无绿双轨时间轴 */
.nle-box {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid #f0f0f3;
}
.nle-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 6px;
}
.nle-title {
  font-size: 12px;
  font-weight: 600;
  color: #18181b;
}
.nle-legend {
  display: flex;
  gap: 10px;
  font-size: 11px;
  color: #71717a;
}
.nle-legend span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.lg {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  display: inline-block;
}
.lg.keep {
  background: #27272a;
}
.lg.cut {
  background: #e11d48;
}
.lg.pause {
  background: #d97706;
}
.lg.other {
  background: #6366f1;
}

.track-flags {
  position: relative;
  height: 20px;
  margin-top: 4px;
}
.flag-btn {
  position: absolute;
  top: 0;
  transform: translateX(-50%);
  border: none;
  min-width: 18px;
  height: 16px;
  padding: 0 5px;
  border-radius: 999px;
  background: #e11d48;
  color: #fff;
  font-size: 10px;
  font-weight: 600;
  cursor: pointer;
}
.flag-btn.pause {
  background: #d97706;
}
.flag-btn.active {
  transform: translateX(-50%) scale(1.15);
  box-shadow: 0 0 0 2px #18181b;
  z-index: 5;
}

.track-row-label {
  font-size: 10px;
  color: #71717a;
  margin: 4px 0 2px;
}
.nle-track {
  position: relative;
  height: 14px;
  background: #f0f0f3;
  border-radius: 4px;
  overflow: hidden;
  cursor: pointer;
}
.units-track {
  height: 10px;
  margin-bottom: 4px;
}
.u-block {
  position: absolute;
  top: 0;
  bottom: 0;
  border-radius: 2px;
}
.u-block.keep {
  background: #3f3f46;
}
.u-block.cut {
  background: rgba(225, 29, 72, 0.65);
}
.u-block.other {
  background: #6366f1;
}
.u-block.active {
  outline: 1.5px solid #18181b;
  z-index: 3;
}

.s-trim {
  position: absolute;
  top: 0;
  bottom: 0;
  background: rgba(161, 161, 170, 0.24);
}
.s-keep {
  position: absolute;
  top: 0;
  bottom: 0;
  background: #27272a;
  border-radius: 2px;
}
.s-cut {
  position: absolute;
  top: 0;
  bottom: 0;
  background: rgba(225, 29, 72, 0.14);
  border-left: 1.5px solid #e11d48;
  border-right: 1.5px solid #e11d48;
  cursor: pointer;
}
.s-cut.pause {
  background: rgba(217, 119, 6, 0.16);
  border-left-color: #d97706;
  border-right-color: #d97706;
}
.s-cut.active {
  box-shadow: inset 0 0 0 1.5px #18181b;
}
.playhead {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 2px;
  background: #3b82f6;
  z-index: 10;
  pointer-events: none;
}

/* 刀口拆解面板 */
.bp-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin-bottom: 12px;
}
.bp-head h2,
.right-head h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: #18181b;
}
.bp-head span {
  font-size: 12px;
}
.no-blades {
  font-size: 13px;
  color: #71717a;
  background: #f4f4f5;
  border-radius: 10px;
  padding: 12px 14px;
}
.blades-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 30vh;
  overflow-y: auto;
}
.blade-card {
  background: #f4f4f5;
  border-radius: 12px;
  padding: 10px 13px;
  transition: all 0.15s;
}
.blade-card.active {
  background: #ffffff;
  box-shadow: inset 0 0 0 1.5px #18181b;
}
.bc-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.bc-title {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}
.bc-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #e11d48;
}
.bc-dot.pause {
  background: #d97706;
}
.bc-idx {
  font-size: 13px;
  font-weight: 600;
  color: #18181b;
}
.bc-kind {
  font-size: 12px;
  color: #71717a;
}
.bc-time {
  font-size: 12px;
  color: #3f3f46;
  font-weight: 500;
}
.bc-actions {
  display: flex;
  gap: 4px;
}
.bc-meta {
  margin-top: 5px;
  font-size: 12px;
  color: #71717a;
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
}
.bc-dropped {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid rgba(0, 0, 0, 0.06);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.bd-item {
  font-size: 12px;
}
.bd-line {
  display: flex;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
}
.bd-id {
  font-size: 11px;
  color: #71717a;
  font-weight: 600;
}
.bd-reason {
  font-size: 11px;
  color: #be123c;
  font-weight: 500;
}
.bd-text {
  color: #18181b;
}
.bd-note {
  margin-top: 2px;
  padding-left: 22px;
  font-size: 11px;
  color: #71717a;
  line-height: 1.45;
}

/* 右侧片段流：分段控制器 + 分割线列表 */
.right-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.segmented {
  display: inline-flex;
  background: #f4f4f5;
  padding: 2px;
  border-radius: 9px;
  gap: 2px;
}
.segmented button {
  border: none;
  background: transparent;
  padding: 4px 11px;
  border-radius: 7px;
  font-size: 12px;
  color: #71717a;
  cursor: pointer;
  font-weight: 500;
  transition: all 0.15s;
}
.segmented button.active {
  background: #ffffff;
  color: #18181b;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}

.units-scroll {
  max-height: calc(100vh - 180px);
  overflow-y: auto;
}
.unit-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 8px;
  border-bottom: 1px solid #f2f2f5;
  transition: background 0.14s;
}
.unit-row:hover {
  background: #fafafa;
}
.unit-row.active {
  background: rgba(24, 24, 27, 0.05);
  border-radius: 8px;
}
.unit-row.in-cut-zone {
  border-left: 2px solid #e11d48;
  padding-left: 10px;
  background: rgba(225, 29, 72, 0.025);
}
.unit-row.highlight-blade {
  background: rgba(225, 29, 72, 0.06);
}
.uc-id {
  font-size: 11px;
  color: #a1a1aa;
  font-weight: 600;
  padding-top: 3px;
  width: 26px;
  flex: none;
}
.uc-time {
  font-size: 12px;
  color: #71717a;
  padding-top: 2px;
  width: 44px;
  flex: none;
  cursor: pointer;
}
.uc-time:hover {
  color: #18181b;
}
.uc-body {
  flex: 1;
  min-width: 0;
  cursor: pointer;
}
.uc-text {
  font-size: 14px;
  line-height: 1.5;
  color: #18181b;
}
.unit-row.cut .uc-text span:not(.speaker-tag) {
  color: #71717a;
  text-decoration: line-through;
}
.unit-row.other .uc-text {
  font-style: italic;
}
.speaker-tag {
  display: inline-block;
  font-size: 11px;
  color: #4f46e5;
  background: rgba(99, 102, 241, 0.1);
  padding: 0 6px;
  border-radius: 4px;
  margin-right: 6px;
  font-style: normal;
}
.uc-note {
  margin-top: 3px;
  font-size: 12px;
  color: #71717a;
  line-height: 1.45;
}
.uc-right {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
  padding-top: 2px;
}
.reason-pill {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #f4f4f5;
  color: #52525b;
  font-weight: 500;
}
.reason-pill.drop {
  background: rgba(225, 29, 72, 0.08);
  color: #be123c;
}
.edited-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #18181b;
}

.cut-divider {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin: 6px 0;
  padding: 6px 12px;
  border-radius: 8px;
  background: rgba(225, 29, 72, 0.08);
  color: #be123c;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.cut-divider.pause {
  background: rgba(217, 119, 6, 0.1);
  color: #b45309;
}
.cut-divider.active {
  box-shadow: inset 0 0 0 1px currentColor;
}
.cd-play {
  font-weight: 600;
  white-space: nowrap;
}
.cut-rejoin {
  margin: 4px 0 6px;
  padding: 4px 12px;
  border-radius: 8px;
  background: #f4f4f5;
  color: #3f3f46;
  font-size: 12px;
  font-weight: 500;
}

@media (max-width: 1024px) {
  .cols {
    grid-template-columns: 1fr;
  }
  .left-col {
    position: static;
  }
}
@media (max-width: 768px) {
  h1 {
    font-size: 20px;
  }
  .player-card,
  .blades-panel,
  .units-panel {
    padding: 14px 14px;
  }
  .flag-btn {
    width: 24px;
    height: 22px;
    font-size: 11px;
  }
  .nle-track {
    height: 28px;
  }
  .segmented {
    width: 100%;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
  }
}
</style>
