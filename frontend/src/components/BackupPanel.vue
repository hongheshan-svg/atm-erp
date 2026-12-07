<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'

// 网页数据备份与恢复：备份为热备份（业务照常），恢复会暂停系统并整体替换数据库与附件。
type Archive = { name: string; trigger: string; trigger_label: string; created_at: string; size_bytes: number; version: string; uploads: number | null; valid: boolean; restorable: boolean }
type Job = { id: number; kind: string; kind_label: string; trigger: string; trigger_label: string; status: string; archive: string; detail: string; created_at: string; finished_at: string | null; created_by: string }
type State = { available: boolean; reason: string; version: string; settings: { daily: boolean; hour: number; keep: number }; confirm_text: string; archives: Archive[]; jobs: Job[]; active: Job | null }

const state = ref<State | null>(null)
const error = ref('')
const busy = ref(false)
const settings = ref({ daily: true, hour: 2, keep: 7 })
const settingsDirty = ref(false)
// 恢复进行中应用会停止，接口暂时连不上：此时显示等待提示并继续轮询，直到服务恢复。
const restoring = ref(false)
const restoreTarget = ref<Archive | null>(null)
const restoreForm = ref({ password: '', confirm: '' })
const restoreError = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let generation = 0

const hours = Array.from({ length: 24 }, (_, hour) => ({ value: hour, label: `${String(hour).padStart(2, '0')}:00` }))
const statusLabel: Record<string, string> = { queued: '排队中', running: '进行中', succeeded: '已完成', failed: '失败' }
const statusType: Record<string, string> = { queued: 'info', running: 'warning', succeeded: 'success', failed: 'danger' }

function formatBytes(bytes: number | null) {
  if (!bytes) return '—'
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  if (bytes < 1024 ** 3) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`
}

function schedule(delay: number) {
  clearTimeout(timer)
  timer = setTimeout(() => void load(), delay)
}

async function load() {
  const current = ++generation
  try {
    const data = (await read('/core/backups/')) as State
    if (current !== generation) return
    const wasRestoring = restoring.value
    state.value = data
    error.value = ''
    if (!settingsDirty.value) settings.value = { ...data.settings }
    restoring.value = data.active?.kind === 'restore'
    if (wasRestoring && !restoring.value) {
      const last = data.jobs.find(job => job.kind === 'restore')
      if (last?.status === 'succeeded') ElMessage.success('数据已恢复，请刷新页面后继续使用。')
      else if (last) ElMessage.error(last.detail || '恢复未完成。')
    }
    if (data.active) schedule(3000)
  } catch (e) {
    if (current !== generation) return
    if (restoring.value) schedule(5000)
    else error.value = message(e)
  }
}

async function backupNow() {
  busy.value = true
  try {
    await write('/core/backups/', {}, requestKey())
    ElMessage.success('已开始备份，业务可照常使用。')
    await load()
  } catch (e) { ElMessage.error(message(e)) }
  finally { busy.value = false }
}

async function saveSettings() {
  busy.value = true
  try {
    settings.value = await write('/core/backups/settings/', { ...settings.value }, requestKey())
    settingsDirty.value = false
    ElMessage.success('自动备份设置已保存。')
  } catch (e) { ElMessage.error(message(e)) }
  finally { busy.value = false }
}

async function download(archive: Archive) {
  try {
    const link = await write(`/core/backups/${archive.name}/`, {}, requestKey())
    // 短时签名链接由浏览器直接下载，大文件不经页面内存。
    window.location.assign(String(link.url))
  } catch (e) { ElMessage.error(message(e)) }
}

async function remove(archive: Archive) {
  if (!window.confirm(`删除备份 ${archive.name}？删除后不能用它恢复。`)) return
  try {
    await write(`/core/backups/${archive.name}/`, {}, requestKey(), 'delete')
    ElMessage.success('备份已删除。')
    await load()
  } catch (e) { ElMessage.error(message(e)) }
}

function openRestore(archive: Archive) {
  restoreTarget.value = archive
  restoreForm.value = { password: '', confirm: '' }
  restoreError.value = ''
}

const confirmText = computed(() => state.value?.confirm_text || '恢复')
const canSubmitRestore = computed(() => restoreForm.value.password !== '' && restoreForm.value.confirm === confirmText.value)

async function submitRestore() {
  if (!restoreTarget.value || !canSubmitRestore.value) return
  busy.value = true
  restoreError.value = ''
  try {
    await write('/core/backups/restore/', { archive: restoreTarget.value.name, ...restoreForm.value }, requestKey())
    restoreTarget.value = null
    restoring.value = true
    await load()
  } catch (e) { restoreError.value = message(e) }
  finally { busy.value = false }
}

onBeforeUnmount(() => { generation++; clearTimeout(timer) })
void load()
</script>

<template>
  <section class="panel bk-panel" aria-label="数据备份与恢复">
    <div class="bk-head">
      <div>
        <h2>数据备份与恢复</h2>
        <p class="muted">备份包含数据库和全部附件，备份时业务照常使用。请定期下载备份到其他电脑或网盘异地保存；备份不含服务器 .env 配置和密钥。</p>
      </div>
      <el-button type="primary" :loading="busy" :disabled="!state?.available || !!state?.active" @click="backupNow">立即备份</el-button>
    </div>

    <el-alert v-if="restoring" type="warning" :closable="false" show-icon title="正在恢复数据，系统暂停使用"
      description="恢复会先自动备份当前数据，再替换数据库与附件；完成后服务自动启动，本页会提示结果。请勿关闭服务器或重启容器。" />
    <el-alert v-else-if="error" :title="error" type="error" :closable="false" />
    <p v-else-if="!state" class="muted" role="status">正在读取备份状态…</p>
    <template v-if="state && !restoring">
      <el-alert v-if="!state.available" :title="state.reason" type="info" :closable="false" show-icon />
      <el-alert v-else-if="state.active" :title="`${state.active.trigger_label || state.active.kind_label}${statusLabel[state.active.status]}：${state.active.detail}`" type="info" :closable="false" show-icon />

      <form class="bk-settings" aria-label="自动备份设置" @submit.prevent="saveSettings">
        <label><el-switch v-model="settings.daily" aria-label="每日自动备份" @change="settingsDirty = true" /> 每日自动备份</label>
        <label>时间
          <el-select v-model="settings.hour" :disabled="!settings.daily" aria-label="自动备份时间" style="width: 100px" @change="settingsDirty = true">
            <el-option v-for="hour in hours" :key="hour.value" :value="hour.value" :label="hour.label" />
          </el-select>
        </label>
        <label>保留最近
          <el-input-number v-model="settings.keep" :min="1" :max="60" aria-label="自动备份保留份数" @change="settingsDirty = true" /> 份
        </label>
        <el-button native-type="submit" :loading="busy" :disabled="!settingsDirty">保存设置</el-button>
        <small class="muted">自动备份按服务器时间执行，超出份数的旧自动备份会被清理；手动备份和恢复前备份不会自动删除。</small>
      </form>

      <el-table :data="state.archives" empty-text="暂无备份" aria-label="备份文件">
        <el-table-column label="备份时间" min-width="160"><template #default="{ row }">{{ dateTimeText(row.created_at) }}</template></el-table-column>
        <el-table-column label="类型" width="130"><template #default="{ row }"><el-tag :type="row.trigger === 'manual' ? 'primary' : 'info'">{{ row.trigger_label }}</el-tag></template></el-table-column>
        <el-table-column label="程序版本" width="100"><template #default="{ row }">{{ row.version || '—' }}</template></el-table-column>
        <el-table-column label="大小" width="100"><template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template></el-table-column>
        <el-table-column label="附件" width="80"><template #default="{ row }">{{ row.uploads ?? '—' }}</template></el-table-column>
        <el-table-column label="操作" min-width="200">
          <template #default="{ row }">
            <el-button link type="primary" @click="download(row)">下载</el-button>
            <el-tooltip v-if="!row.restorable" :content="row.valid ? '备份来自较新的程序版本，请先升级系统' : '文件不完整或不是本系统的备份'" placement="top">
              <span><el-button link type="danger" disabled>恢复</el-button></span>
            </el-tooltip>
            <el-button v-else link type="danger" :disabled="!state.available || !!state.active" @click="openRestore(row)">恢复</el-button>
            <el-button link :disabled="!!state.active" @click="remove(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <details v-if="state.jobs.length" class="bk-jobs">
        <summary>最近的备份与恢复记录</summary>
        <ul>
          <li v-for="job in state.jobs" :key="job.id">
            <el-tag size="small" :type="statusType[job.status]">{{ statusLabel[job.status] }}</el-tag>
            <span>{{ job.trigger_label || job.kind_label }} · {{ dateTimeText(job.created_at) }} · {{ job.created_by }}</span>
            <small class="muted">{{ job.detail }}</small>
          </li>
        </ul>
      </details>
    </template>

    <el-dialog :model-value="!!restoreTarget" title="用备份恢复数据" width="520px" @close="restoreTarget = null">
      <template v-if="restoreTarget">
        <el-alert type="error" :closable="false" show-icon title="恢复会用这份备份覆盖当前全部数据"
          description="备份之后新增或修改的单据、附件、用户和密码都会回到备份时的状态。恢复期间系统暂停使用，请先通知所有人保存工作。系统会在恢复前自动备份当前数据，失败时自动换回。" />
        <dl class="bk-target">
          <dt>备份时间</dt><dd>{{ dateTimeText(restoreTarget.created_at) }}（{{ restoreTarget.trigger_label }}）</dd>
          <dt>程序版本</dt><dd>{{ restoreTarget.version }}{{ restoreTarget.version !== state?.version ? `，恢复后自动升级数据到当前版本 ${state?.version}` : '' }}</dd>
        </dl>
        <form @submit.prevent="submitRestore">
          <label class="bk-field"><span>当前登录密码</span><el-input v-model="restoreForm.password" type="password" show-password autocomplete="current-password" aria-label="当前登录密码" /></label>
          <label class="bk-field"><span>输入「{{ confirmText }}」确认</span><el-input v-model="restoreForm.confirm" :aria-label="`输入${confirmText}确认`" /></label>
          <el-alert v-if="restoreError" :title="restoreError" type="error" :closable="false" />
        </form>
      </template>
      <template #footer>
        <el-button @click="restoreTarget = null">取消</el-button>
        <el-button type="danger" :loading="busy" :disabled="!canSubmitRestore" @click="submitRestore">开始恢复</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.bk-head { display: flex; justify-content: space-between; gap: 16px; align-items: flex-start; }
.bk-panel > .el-alert { margin: 8px 0; }
.bk-settings { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; margin: 12px 0; }
.bk-settings label { display: inline-flex; align-items: center; gap: 8px; }
.bk-settings small { flex-basis: 100%; }
.bk-jobs { margin-top: 12px; }
.bk-jobs ul { list-style: none; padding: 0; margin: 8px 0 0; display: grid; gap: 6px; }
.bk-jobs li { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.bk-target { display: grid; grid-template-columns: 90px 1fr; gap: 6px 12px; margin: 12px 0; }
.bk-target dt { color: var(--el-text-color-secondary); }
.bk-target dd { margin: 0; }
.bk-field { display: grid; gap: 6px; margin-bottom: 12px; }
</style>
