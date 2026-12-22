<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { Row } from '../types'

// 外来格式的列对应关系：系统或 AI 认出来的，由人核对、改正，缺的字段可以给整份文件统一填一个值。
const props = defineProps<{ recognized: Row; busy?: boolean; submitLabel?: string; always?: boolean }>()
const emit = defineEmits<{ submit: [mapping: Row] }>()

const chosen = ref<Record<string, (number | '')[]>>({})
const defaults = ref<Record<string, string>>({})
const headerRow = ref(1)
watch(() => props.recognized, value => {
  chosen.value = Object.fromEntries((value.columns || []).map((column: Row) => [column.key, column.source.length ? [...column.source] : ['']]))
  defaults.value = { ...(value.defaults || {}) }
  headerRow.value = value.header_row
}, { immediate: true })

const headers = computed<Row[]>(() => props.recognized.headers || [])
const columns = computed<Row[]>(() => props.recognized.columns || [])
const used = computed(() => new Set(Object.values(chosen.value).flat().filter(value => value !== '')))
const spare = computed(() => headers.value.filter(header => !used.value.has(header.index)))
const mapping = computed(() => ({
  sheet: props.recognized.sheet,
  header_row: headerRow.value,
  columns: Object.fromEntries(Object.entries(chosen.value).map(([key, list]) => [key, list.filter(value => value !== '')]).filter(([, list]) => list!.length)),
  defaults: Object.fromEntries(Object.entries(defaults.value).filter(([key, value]) => value.trim() && !chosen.value[key]?.some(item => item !== ''))),
}))
const initial = ref('')
watch(() => props.recognized, () => { initial.value = JSON.stringify(mapping.value) }, { immediate: true })
const changed = computed(() => JSON.stringify(mapping.value) !== initial.value)
const sample = (index: number | '') => index === '' ? '' : headers.value.find(header => header.index === index)?.sample || ''
const origin = computed(() => props.recognized.by === 'ai' ? `由${props.recognized.provider || ' AI '}识别` : props.recognized.by === 'memory' ? '按记住的格式读取' : props.recognized.by === 'user' ? '按你选择的对应关系读取' : '按表头名称对应')
</script>

<template>
  <section class="import-columns" aria-label="列对应关系">
    <template v-if="columns.length">
      <p><strong>{{ origin }}</strong>，{{ recognized.confirmed ? '这种格式已有人核对过。' : '第一次遇到这种格式，请核对每个字段对应的列；确认后系统会记住，下次不用再核对。' }}</p>
      <p v-if="recognized.scanned" class="import-columns-warn">这份文件是扫描件或照片，数字由 AI 读出，没有原文可核对，请和原件逐行比对。</p>
      <details :open="!recognized.confirmed">
        <summary>查看列对应关系</summary>
        <div class="import-columns-scroll">
          <table>
            <thead><tr><th scope="col">系统字段</th><th scope="col">文件里的列</th><th scope="col">第一行的内容</th></tr></thead>
            <tbody>
              <tr v-for="column in columns" :key="column.key">
                <th scope="row">{{ column.label }}<small v-if="column.required">必填</small></th>
                <td>
                  <select v-for="(_, position) in chosen[column.key]" :key="position" v-model="chosen[column.key]![position]" :aria-label="`${column.label}对应的列`" :disabled="busy">
                    <option value="">没有这一列</option>
                    <option v-for="header in headers" :key="header.index" :value="header.index" :disabled="used.has(header.index) && chosen[column.key]![position] !== header.index">{{ header.name }}</option>
                  </select>
                </td>
                <td>
                  <input v-if="chosen[column.key]!.every(item => item === '')" v-model="defaults[column.key]" :aria-label="`${column.label}统一填写`" placeholder="整份文件统一填写（选填）" :disabled="busy" />
                  <span v-else>{{ chosen[column.key]!.map(sample).filter(Boolean).join('；') || '（空）' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="spare.length" class="muted">没有用到的列：{{ spare.map(header => header.name).join('、') }}</p>
        <label class="import-columns-row">表头在第 <input v-model.number="headerRow" type="number" min="1" aria-label="表头所在行" :disabled="busy" /> 行（工作表“{{ recognized.sheet }}”）</label>
        <el-button v-if="always || changed" type="primary" :loading="busy" @click="emit('submit', mapping)">{{ submitLabel || '按新的对应关系重新读取' }}</el-button>
      </details>
    </template>
    <p v-else><strong>由{{ recognized.provider || ' AI ' }}从 PDF 或图片中读出</strong>，请核对下面每一行。</p>
    <ul v-if="recognized.notices?.length" class="import-columns-warn"><li v-for="item in recognized.notices" :key="`${item.row}-${item.message}`">{{ item.message }}</li></ul>
  </section>
</template>

<style scoped>
.import-columns { padding: 8px 14px; margin-bottom: 12px; border: 1px solid var(--brand-line); border-radius: 8px; background: var(--brand-wash-2); }
.import-columns-scroll { overflow-x: auto; margin: 8px 0; }
.import-columns table { width: 100%; border-collapse: collapse; font-size: 13px; }
.import-columns th, .import-columns td { padding: 6px 8px; border-bottom: 1px solid var(--brand-line); text-align: left; vertical-align: top; }
.import-columns tbody th { font-weight: 500; }
.import-columns th small { display: block; color: #64748b; font-weight: 400; }
.import-columns select, .import-columns td input { width: 100%; min-width: 130px; }
.import-columns-warn { color: #a85d00; }
.import-columns-row { display: block; margin: 8px 0; }
.import-columns-row input { width: 72px; }
@media (max-width: 600px) { .import-columns .el-button { min-height: 40px; } }
</style>
