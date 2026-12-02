<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Search } from '@element-plus/icons-vue'
import { read } from '../api'
import { message } from '../utils/request'

interface SearchHit {
  id: number
  code: string
  title: string
  subtitle: string
  route: string
}
interface SearchGroup {
  key: string
  label: string
  items: SearchHit[]
}

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: [] }>()
const router = useRouter()

const query = ref('')
const groups = ref<SearchGroup[]>([])
const loading = ref(false)
const error = ref('')
const activeIdx = ref(0)
const inputEl = ref<HTMLInputElement | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null
let generation = 0

const flatHits = computed(() => groups.value.flatMap(g => g.items.map(item => ({ ...item, group: g.label }))))

async function runSearch(term: string) {
  const current = ++generation
  const cleaned = term.trim()
  if (!cleaned) {
    groups.value = []
    error.value = ''
    loading.value = false
    return
  }
  loading.value = true
  error.value = ''
  try {
    const res = await read('/business/search/', { q: cleaned })
    if (current !== generation) return
    groups.value = Array.isArray(res?.groups) ? res.groups : []
    activeIdx.value = 0
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}

watch(query, value => {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => { void runSearch(value) }, 180)
})

watch(() => props.open, value => {
  if (value) {
    query.value = ''
    groups.value = []
    error.value = ''
    activeIdx.value = 0
    void nextTick(() => inputEl.value?.focus())
  }
})

function go(hit: SearchHit) {
  emit('close')
  void router.push(hit.route)
}

function onKeydown(e: KeyboardEvent) {
  if (!props.open) return
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    if (flatHits.value.length) activeIdx.value = (activeIdx.value + 1) % flatHits.value.length
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    if (flatHits.value.length) activeIdx.value = (activeIdx.value - 1 + flatHits.value.length) % flatHits.value.length
  } else if (e.key === 'Enter' && flatHits.value[activeIdx.value]) {
    e.preventDefault()
    go(flatHits.value[activeIdx.value])
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
  generation++
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <el-dialog
    :model-value="open"
    title="全局快捷检索"
    width="min(620px, 94vw)"
    append-to-body
    class="global-search-dialog"
    @close="emit('close')"
  >
    <div class="gs-box">
      <el-icon aria-hidden="true"><Search /></el-icon>
      <input
        ref="inputEl"
        v-model="query"
        type="search"
        class="gs-input"
        placeholder="输入项目号、采购单号、销售单号、物料编码、图号、客户或供应商…"
        aria-label="全局检索关键词"
      />
      <kbd class="gs-kbd">ESC</kbd>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" style="margin-top: 10px" />
    <p v-if="loading" class="muted gs-state">正在检索…</p>
    <p v-else-if="query.trim() && !flatHits.length && !error" class="muted gs-state">未找到匹配的单据或资料（仅显示当前岗位有权查看的数据）。</p>
    <p v-else-if="!query.trim()" class="muted gs-state">支持按编号、名称、图号、合同号跨模块直达；可用 ↑ / ↓ 方向键选择、回车打开。</p>

    <div v-if="groups.length" class="gs-results" role="listbox" aria-label="检索结果">
      <section v-for="group in groups" :key="group.key" class="gs-group">
        <h4>{{ group.label }}</h4>
        <button
          v-for="item in group.items"
          :key="`${group.key}-${item.id}`"
          type="button"
          class="gs-hit"
          :class="{ active: flatHits[activeIdx]?.route === item.route && flatHits[activeIdx]?.code === item.code }"
          @click="go(item)"
        >
          <span class="gs-code">{{ item.code }}</span>
          <span class="gs-main">
            <strong>{{ item.title }}</strong>
            <small v-if="item.subtitle">{{ item.subtitle }}</small>
          </span>
        </button>
      </section>
    </div>
  </el-dialog>
</template>

<style scoped>
.gs-box { display: flex; align-items: center; gap: 10px; border: 1px solid var(--brand-line); border-radius: 8px; padding: 8px 12px; background: var(--surface); }
.gs-input { flex: 1; border: 0; outline: 0; background: transparent; font-size: 14px; color: var(--ink); min-width: 0; }
.gs-kbd { font-size: 11px; color: var(--ink-4); border: 1px solid var(--line); border-radius: 4px; padding: 2px 6px; }
.gs-state { margin: 14px 4px 4px; font-size: 13px; }
.gs-results { margin-top: 12px; max-height: 56vh; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; }
.gs-group h4 { margin: 0 0 6px; font-size: 12px; color: var(--ink-4); font-weight: 600; }
.gs-hit { width: 100%; display: flex; align-items: center; gap: 10px; text-align: left; padding: 8px 10px; border: 1px solid transparent; border-radius: 6px; background: transparent; cursor: pointer; color: var(--ink); }
.gs-hit:hover, .gs-hit.active { background: var(--brand-wash-2); border-color: var(--brand-line); }
.gs-code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--brand-ink); background: var(--brand-wash); padding: 2px 6px; border-radius: 4px; flex-shrink: 0; }
.gs-main { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 2px; }
.gs-main strong { font-size: 13px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.gs-main small { font-size: 12px; color: var(--ink-4); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
