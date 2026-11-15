<script setup lang="ts">
import { NButton, NCard, NEmpty, NInput, NPopconfirm, NSpace, NTag, useMessage } from 'naive-ui'
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, fmt, STATUS_TEXT, STATUS_TYPE, type BatchRow } from '../api'

const router = useRouter()
const message = useMessage()
const batches = ref<BatchRow[]>([])
const disk = ref<{ disk_free: number; storage_used: number } | null>(null)
const name = ref('')
const script = ref('')
const creating = ref(false)

async function load() {
  try {
    ;[batches.value, disk.value] = await Promise.all([api.batches(), api.system()])
  } catch (e) {
    message.error((e as Error).message)
  }
}

async function create() {
  creating.value = true
  try {
    const snap = await api.createBatch(name.value, script.value)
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

onMounted(load)
</script>

<template>
  <div class="head">
    <h1>智能口播剪辑</h1>
    <span v-if="disk" class="muted">
      已用 {{ fmt.size(disk.storage_used) }}，磁盘剩余 {{ fmt.size(disk.disk_free) }}
    </span>
  </div>

  <NCard title="新建一批" size="small" class="block">
    <NSpace vertical :size="12">
      <NInput v-model:value="name" placeholder="批次名称（可不填，例如：11月14日 立冬）" maxlength="40" />
      <NInput
        v-model:value="script"
        type="textarea"
        :autosize="{ minRows: 3, maxRows: 10 }"
        placeholder="这一批的稿子（可不填）。不填的话，系统会综合这批学生的朗读自动还原稿子；学生名字不用管。"
      />
      <div>
        <NButton type="primary" :loading="creating" @click="create">创建，然后上传视频</NButton>
        <span class="muted hint">一批请只放同一篇稿子的视频</span>
      </div>
    </NSpace>
  </NCard>

  <NCard title="全部批次" size="small" class="block">
    <NEmpty v-if="!batches.length" description="还没有批次" />
    <div v-for="b in batches" :key="b.id" class="row" @click="router.push(`/batch/${b.id}`)">
      <div class="row-main">
        <span class="row-name">{{ b.name }}</span>
        <NTag size="small" :type="STATUS_TYPE[b.status]" :bordered="false">{{ STATUS_TEXT[b.status] ?? b.status }}</NTag>
        <span class="muted">{{ b.message }}</span>
      </div>
      <div class="row-side muted">
        <span>{{ b.done_count }}/{{ b.video_count }} 条完成</span>
        <span>{{ fmt.size(b.size) }}</span>
        <span>{{ fmt.time(b.created_at) }}</span>
        <NPopconfirm @positive-click="remove(b)">
          <template #trigger>
            <NButton size="tiny" quaternary type="error" @click.stop>删除</NButton>
          </template>
          删除这个批次的全部文件（原片副本、成片、记录）？
        </NPopconfirm>
      </div>
    </div>
  </NCard>
</template>

<style scoped>
.head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
}
h1 {
  font-size: 22px;
  margin: 4px 0 16px;
}
.block {
  margin-bottom: 16px;
}
.hint {
  margin-left: 12px;
}
.row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  padding: 12px 8px;
  border-bottom: 1px solid #eef0f3;
  cursor: pointer;
}
.row:hover {
  background: #fafbfc;
}
.row:last-child {
  border-bottom: none;
}
.row-main {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.row-name {
  font-weight: 600;
}
.row-side {
  display: flex;
  align-items: center;
  gap: 16px;
  white-space: nowrap;
  font-size: 13px;
}
</style>
