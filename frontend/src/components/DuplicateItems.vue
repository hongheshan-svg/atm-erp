<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read, write } from '../api'
import { actionCommand } from '../business'
import { materialEditor } from '../session'
import { message, requestKey } from '../utils/request'
import { quantityText } from '../utils/quantity'
import { pageSize } from '../pagination'
import type { Command, Row } from '../types'
import ActionDialog from './ActionDialog.vue'
import ListPagination from './ListPagination.vue'

// 疑似重复物料清单：只列出来，停用和替换仍走原有功能；不合并，不改历史单据。
const emit = defineEmits<{ changed: [] }>()
const opened = ref(false)
const groups = ref<Row[]>([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const error = ref('')
const ai = ref<Row>({})
const answers = ref<Record<number, Row>>({})
const asking = ref(false)
const command = ref<Command | null>(null)
const size = computed(() => Math.max(pageSize.value, 10))
let generation = 0
async function load(next = 1) {
  const current = ++generation
  page.value = next
  loading.value = true
  error.value = ''
  answers.value = {}
  try {
    const data = await read('/business/items/duplicates/', { page: next, page_size: size.value })
    if (current !== generation) return
    groups.value = data.results
    total.value = data.count
  } catch (e) { if (current === generation) { groups.value = []; total.value = 0; error.value = message(e) } }
  finally { if (current === generation) loading.value = false }
}
async function open() {
  opened.value = true
  void load()
  if (materialEditor()) try { ai.value = await read('/business/items/judge-similar/') || {} } catch { ai.value = {} }
}
async function ask(group: Row) {
  const [first, ...others] = group.items as Row[]
  asking.value = true
  error.value = ''
  try {
    const result = await write('/business/items/judge-similar/', {
      target: Object.fromEntries(['name', 'specification', 'brand', 'unit', 'drawing_number', 'drawing_revision'].map(key => [key, String(first![key] || '')])),
      candidates: others.slice(0, 5).map(item => item.id),
    }, requestKey())
    for (const row of result.results) answers.value[row.id] = row
  } catch (e) { error.value = message(e) }
  finally { asking.value = false }
}
async function edit(id: number) {
  error.value = ''
  try {
    const next = await actionCommand('items', await read(`/business/items/${id}/`), '编辑')
    command.value = { ...next, notice: { type: 'info', text: `要停用这条，关掉“启用”后保存。停用不改历史单据和库存。${next.notice?.text || ''}` } }
  } catch (e) { error.value = message(e) }
}
watch(size, () => { if (opened.value) void load() })
function saved() { emit('changed'); void load(page.value) }
const labels: Record<string, string> = { same: '可能相同', different: '可能不同', unsure: '不确定' }
const usage = (item: Row) => [
  item.stock != null && `库存 ${quantityText(item.stock)}`,
  item.bom_lines != null && `BOM ${item.bom_lines} 行`,
  item.purchase_lines != null && `采购 ${item.purchase_lines} 行`,
].filter(Boolean).join(' · ')
</script>
<template>
  <div class="duplicate-items">
    <el-button @click="open">查疑似重复物料</el-button>
    <el-dialog v-model="opened" title="疑似重复物料" class="transfer-dialog" width="min(900px, 94vw)" append-to-body>
      <p class="muted">按型号、品牌、图号找出写法不同的物料。请对照实物或厂家型号核对：多余的停用；项目 BOM 里用了的，进项目用“替换物料”。系统不会自动合并。</p>
      <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
      <p v-if="loading" role="status">正在查找…</p>
      <p v-else-if="!groups.length && !error" role="status">没有发现疑似重复的物料。</p>
      <p v-else-if="total" role="status">共 {{ total }} 组。</p>
      <section v-for="(group, index) in groups" :key="group.items[0].id" class="duplicate-group" :aria-label="`第 ${(page - 1) * size + index + 1} 组`">
        <p><strong>{{ group.verdict === 'same' ? '很可能是同一物料' : '型号一致，需要核对' }}</strong><template v-if="group.total > group.items.length">（共 {{ group.total }} 条，先列 {{ group.items.length }} 条）</template></p>
        <ul>
          <li v-for="item in group.items" :key="item.id">
            <div>
              <router-link target="_blank" :to="{ path: '/masterdata', query: { section: 'items', resource: 'items', focus: item.id } }">{{ item.code }}</router-link>
              {{ [item.name, item.specification, item.brand, item.unit, item.drawing_number].filter(Boolean).join(' · ') }}
              <small>{{ usage(item) }}</small>
              <small v-if="item.bom_projects?.length">用在项目：<router-link v-for="project in item.bom_projects" :key="project.id" class="duplicate-project" :to="`/projects/${project.id}?tab=bom`">{{ project.code }}</router-link></small>
              <small v-if="answers[item.id]">AI（和第一条比）：{{ labels[answers[item.id]!.verdict] }}。{{ answers[item.id]!.reason }}</small>
            </div>
            <el-button v-if="materialEditor()" size="small" @click="edit(item.id)">停用或修改</el-button>
          </li>
        </ul>
        <el-button v-if="ai.ready && group.verdict === 'unsure'" size="small" :disabled="asking" @click="ask(group)">让 AI 帮看</el-button>
      </section>
      <p v-if="ai.ready" class="muted">“让 AI 帮看”只把名称、规格、品牌发给 AI（{{ ai.name }}）。</p>
      <ListPagination :page="page" :total="total" :min-size="size" @change="load($event)" />
    </el-dialog>
    <ActionDialog :command="command" @close="command = null" @saved="saved" />
  </div>
</template>
<style scoped>
.duplicate-items { margin-bottom: 10px; }
.duplicate-group { border: 1px solid var(--surface-border); border-radius: 8px; padding: 8px 12px; margin-bottom: 10px; overflow-wrap: anywhere; }
.duplicate-group ul { list-style: none; margin: 0 0 6px; padding: 0; }
.duplicate-group li { display: flex; justify-content: space-between; gap: 12px; align-items: center; padding: 6px 0; border-top: 1px solid var(--surface-border); }
.duplicate-group small { display: block; color: var(--ink-4); }
.duplicate-project { margin-right: 8px; }
@media (max-width: 600px) { .duplicate-group li { flex-direction: column; align-items: stretch; } .duplicate-items .el-button, .duplicate-group .el-button { min-height: 40px; } }
</style>
