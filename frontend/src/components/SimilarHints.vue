<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read, write } from '../api'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// “可能已有”的提示：程序认出的直接显示；拿不准的可以让 AI 看。只提示，用哪个由人决定。
const props = defineProps<{ hints: { row?: number; target: Row; candidates: Row[] }[]; note?: string }>()
const ai = ref<Row>({})
const answers = ref<Record<string, Row>>({})
const busy = ref<number | null>(null)
const error = ref('')
const unsure = computed(() => props.hints.some(hint => hint.candidates.some(item => item.verdict === 'unsure')))
watch(unsure, async value => {
  if (!value || ai.value.ready !== undefined) return
  try { ai.value = await read('/business/items/judge-similar/') || {} } catch { /* 读不到就不显示 AI 按钮。 */ }
}, { immediate: true })
let generation = 0
watch(() => props.hints, () => { generation++; answers.value = {}; error.value = ''; busy.value = null })
const labels: Record<string, string> = { same: '可能相同', different: '可能不同', unsure: '不确定' }
async function ask(index: number) {
  const hint = props.hints[index]!
  const current = ++generation
  busy.value = index
  error.value = ''
  try {
    const result = await write('/business/items/judge-similar/', {
      target: Object.fromEntries(['name', 'specification', 'brand', 'unit', 'drawing_number', 'drawing_revision'].map(key => [key, String(hint.target[key] || '')])),
      candidates: hint.candidates.filter(item => item.verdict === 'unsure').map(item => item.id).slice(0, 5),
    }, requestKey())
    if (current === generation) for (const row of result.results) answers.value[`${index}-${row.id}`] = row
  } catch (e) { if (current === generation) error.value = message(e) }
  finally { if (current === generation) busy.value = null }
}
</script>
<template>
  <section v-if="hints.length" class="similar-hints" aria-label="可能已有的物料">
    <p><strong>可能已有</strong>，请核对后再决定。{{ note }}</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <div v-for="(hint, index) in hints" :key="hint.row ?? index">
      <p v-if="hint.row">第 {{ hint.row }} 行：{{ [hint.target.name, hint.target.specification, hint.target.brand].filter(Boolean).join(' · ') }}</p>
      <ul>
        <li v-for="item in hint.candidates" :key="item.id">
          <router-link target="_blank" :to="{ path: '/masterdata', query: { section: 'items', resource: 'items', focus: item.id } }">{{ [item.code, item.name, item.specification, item.brand, item.unit].filter(Boolean).join(' · ') }}</router-link>
          <small>{{ item.is_active === false ? '已停用。' : '' }}{{ item.reason }}</small>
          <small v-if="answers[`${index}-${item.id}`]" class="similar-ai">AI：{{ labels[answers[`${index}-${item.id}`]!.verdict] }}。{{ answers[`${index}-${item.id}`]!.reason }}</small>
        </li>
      </ul>
      <el-button v-if="ai.ready && hint.candidates.some(item => item.verdict === 'unsure')" size="small" :loading="busy === index" :disabled="busy !== null" @click="ask(index)">让 AI 帮看</el-button>
    </div>
    <p v-if="ai.ready" class="muted">点“让 AI 帮看”会把这几条物料的名称、规格、品牌发给 AI（{{ ai.name }}）。不发价格、供应商和项目。</p>
  </section>
</template>
<style scoped>
.similar-hints { padding: 10px 12px; margin: 10px 0; border: 1px solid #e6a23c; border-radius: 8px; background: #fdf6ec; max-height: 260px; overflow: auto; overflow-wrap: anywhere; }
.similar-hints p { margin: 4px 0; }
.similar-hints ul { margin: 4px 0; padding-left: 18px; }
.similar-hints small { display: block; }
.similar-ai { color: var(--brand-ink); }
@media (max-width: 600px) { .similar-hints .el-button { min-height: 40px; } }
</style>
