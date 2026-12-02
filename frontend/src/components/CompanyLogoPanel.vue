<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import { useCompanyLogo } from '../utils/logo'

const { logoSrc, loadLogo } = useCompanyLogo()
const hasLogo = ref(false)
const busy = ref(false)
const error = ref('')
const inputRef = ref<HTMLInputElement | null>(null)

async function refresh() {
  error.value = ''
  try {
    const res = await read('/core/company/')
    const row = Array.isArray(res?.results) ? res.results[0] : Array.isArray(res) ? res[0] : res
    hasLogo.value = Boolean(row?.has_logo)
    await loadLogo(hasLogo.value)
  } catch (e) {
    error.value = message(e)
  }
}

async function onSelectFile(event: Event) {
  const target = event.target as HTMLInputElement
  const file = target.files?.[0]
  target.value = ''
  if (!file || busy.value) return
  if (file.size > 2 * 1024 * 1024) {
    error.value = 'Logo 图片不能超过 2 MB。'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const form = new FormData()
    form.append('file', file)
    await write('/core/company/logo/', form, requestKey(), 'post')
    hasLogo.value = true
    await loadLogo(true)
    ElMessage.success('公司 Logo 已更新，将在报价单、发货验收单、领料单、入库单与对账函中自动显示。')
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

async function removeLogo() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await write('/core/company/logo/', {}, requestKey(), 'delete')
    hasLogo.value = false
    await loadLogo(false)
    ElMessage.success('公司 Logo 已清除。')
  } catch (e) {
    error.value = message(e)
  } finally {
    busy.value = false
  }
}

onMounted(() => { void refresh() })
</script>
<template>
  <section class="panel company-logo-panel" aria-label="公司 Logo">
    <div class="logo-header">
      <div>
        <h2>公司 Logo</h2>
        <p class="muted">支持 PNG、JPG、WEBP（≤ 2 MB）。上传后将自动用于对外报价单、发货验收单、入库单、领料单和正式对账函的 A4 打印抬头。</p>
      </div>
      <div class="toolbar">
        <input ref="inputRef" type="file" accept="image/png,image/jpeg,image/webp" class="visually-hidden" aria-label="上传公司 Logo" @change="onSelectFile" />
        <el-button type="primary" :loading="busy" @click="inputRef?.click()">{{ hasLogo ? '更换 Logo' : '上传 Logo' }}</el-button>
        <el-button v-if="hasLogo" type="danger" plain :loading="busy" @click="removeLogo">清除 Logo</el-button>
      </div>
    </div>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-if="hasLogo && logoSrc" class="logo-preview">
      <img :src="logoSrc" alt="公司 Logo 预览" />
    </div>
    <p v-else class="muted">尚未上传公司 Logo；打印单据将仅显示公司名称文字抬头。</p>
  </section>
</template>
<style scoped>
.company-logo-panel { margin-top: 16px; }
.logo-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }
.logo-preview { margin-top: 12px; padding: 12px 16px; border: 1px dashed var(--line); border-radius: 8px; display: inline-flex; align-items: center; background: #fff; }
.logo-preview img { max-height: 64px; max-width: 240px; object-fit: contain; display: block; }
.visually-hidden { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); border: 0; }
</style>
