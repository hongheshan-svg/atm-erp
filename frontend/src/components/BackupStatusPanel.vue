<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { read } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message } from '../utils/request'
import type { Row } from '../types'

const loading = ref(false)
const error = ref('')
const data = ref<{
  backup_dirs: string[]
  file_count: number
  total_bytes: number
  latest_at: string | null
  files: Row[]
  upgrade_backups: Row[]
} | null>(null)
let generation = 0

function formatBytes(bytes: number) {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

async function load() {
  const current = ++generation
  loading.value = true
  error.value = ''
  try {
    const res = await read('/core/backup-status/')
    if (current === generation && res && typeof res === 'object') {
      data.value = {
        backup_dirs: Array.isArray(res.backup_dirs) ? res.backup_dirs : [],
        file_count: Number(res.file_count || 0),
        total_bytes: Number(res.total_bytes || 0),
        latest_at: res.latest_at || null,
        files: Array.isArray(res.files) ? res.files : [],
        upgrade_backups: Array.isArray(res.upgrade_backups) ? res.upgrade_backups : [],
      }
    }
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

onBeforeUnmount(() => { generation++ })
void load()
</script>

<template>
  <section class="panel bs-panel" aria-label="升级前备份与清空前快照">
    <div class="bs-head">
      <div>
        <h2>升级前备份与清空前快照</h2>
        <p class="muted">网页升级前自动生成的备份，以及强制清空业务模块前自动生成的 JSON 安全快照；日常备份见上方「数据备份与恢复」。</p>
      </div>
      <el-button :loading="loading" @click="load">刷新状态</el-button>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <template v-else-if="data">
      <div class="bs-summary">
        <div class="bs-kpi"><span>备份 / 快照文件数</span><strong>{{ data.file_count }} 个</strong></div>
        <div class="bs-kpi"><span>占用空间</span><strong>{{ formatBytes(data.total_bytes) }}</strong></div>
        <div class="bs-kpi"><span>最近一次备份时间</span><strong>{{ data.latest_at ? dateTimeText(data.latest_at) : '暂无备份文件' }}</strong></div>
      </div>

      <p v-if="!data.files.length && !data.upgrade_backups.length" class="muted">
        当前备份目录（{{ data.backup_dirs.join('、') }}）暂无本地备份或快照文件；执行强制清空前系统将自动写入 JSON 快照。
      </p>

      <ul v-if="data.files.length" class="bs-list">
        <li v-for="file in data.files.slice(0, 12)" :key="`${file.directory}/${file.name}`">
          <div>
            <strong>{{ file.name }}</strong>
            <small class="record-secondary">{{ file.kind_label }} · {{ formatBytes(Number(file.size_bytes)) }} · {{ dateTimeText(file.modified_at) }}</small>
          </div>
        </li>
      </ul>

      <div v-if="data.upgrade_backups.length" class="bs-upgrades">
        <h4>最近 OTA 升级前备份</h4>
        <ul class="bs-list">
          <li v-for="job in data.upgrade_backups" :key="job.id">
            <strong>v{{ job.target_version }}</strong>
            <small class="record-secondary">{{ job.backup_path }} · {{ dateTimeText(job.created_at) }}</small>
          </li>
        </ul>
      </div>
    </template>
  </section>
</template>

<style scoped>
.bs-panel { display: flex; flex-direction: column; gap: 12px; }
.bs-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; }
.bs-head h2 { margin: 0 0 4px; font-size: 17px; }
.bs-head p { margin: 0; font-size: 13px; }
.bs-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
.bs-kpi { padding: 10px 12px; border: 1px solid var(--surface-border); border-radius: 6px; display: flex; flex-direction: column; gap: 4px; }
.bs-kpi span { font-size: 12px; color: var(--ink-4); }
.bs-kpi strong { font-size: 15px; color: var(--brand-ink); }
.bs-list { list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--line-3); }
.bs-list li { padding: 8px 0; border-bottom: 1px solid var(--line-3); display: flex; flex-direction: column; gap: 2px; }
.bs-upgrades h4 { margin: 4px 0 6px; font-size: 14px; }
</style>
