<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { write } from '../api'
import { can } from '../session'
import { message, requestKey } from '../utils/request'

export interface ExceptionCategory {
  key: string
  label: string
  count: number
  high_count: number
}

export interface ExceptionItem {
  id: string
  category: string
  category_label: string
  severity: 'high' | 'medium' | 'low'
  project?: number | null
  code: string
  title: string
  summary: string
  path: string
}

export interface ExceptionRadarData {
  generated_at: string
  date: string
  total_count: number
  high_count: number
  categories: ExceptionCategory[]
  items: ExceptionItem[]
}

const props = defineProps<{
  data: ExceptionRadarData | null
  wecomEnabled?: boolean
}>()

const activeCategory = ref<string>('all')
const expanded = ref(false)
const pushingBrief = ref(false)

const canPushBrief = computed(() => can(['admin', 'general_manager', 'manager']) && Boolean(props.wecomEnabled))
const filteredItems = computed(() => {
  const list = props.data?.items || []
  if (activeCategory.value === 'all') return list
  return list.filter(item => item.category === activeCategory.value)
})
const visibleItems = computed(() => (expanded.value ? filteredItems.value : filteredItems.value.slice(0, 6)))

async function pushBrief() {
  if (pushingBrief.value) return
  pushingBrief.value = true
  try {
    const res = await write('/business/workbench/push-daily-brief/', {}, requestKey())
    if (!res?.enabled) {
      ElMessage.warning('企业微信集成未启用，请管理员先在「设置 → 公司资料」完成配置。')
    } else if (Number(res.sent_cards || 0) > 0) {
      ElMessage.success(`每日异常早报已推送（${res.sent_cards} 组卡片，触达 ${res.total_recipients} 人次）。`)
    } else {
      ElMessage.info('当前没有需要推送的异常风险，或相关岗位尚未绑定企业微信账号。')
    }
  } catch (e) {
    ElMessage.error(message(e))
  } finally {
    pushingBrief.value = false
  }
}
</script>

<template>
  <section v-if="data && data.total_count > 0" class="panel radar-panel" aria-labelledby="radar-heading">
    <header class="radar-header">
      <div>
        <h2 id="radar-heading">例外管理雷达</h2>
        <span class="muted">
          自动扫描跨模块风险：共 <strong>{{ data.total_count }}</strong> 项
          <template v-if="data.high_count > 0">（其中高危 <strong class="radar-high">{{ data.high_count }}</strong> 项）</template>
        </span>
      </div>
      <div class="radar-tools">
        <el-button v-if="canPushBrief" size="small" type="primary" plain :loading="pushingBrief" @click="pushBrief">
          推送企微异常早报
        </el-button>
      </div>
    </header>

    <div class="radar-pills" role="tablist" aria-label="异常分类筛选">
      <button
        type="button"
        class="radar-pill"
        :class="{ active: activeCategory === 'all' }"
        @click="activeCategory = 'all'"
      >
        全部 <b>{{ data.total_count }}</b>
      </button>
      <button
        v-for="cat in data.categories"
        :key="cat.key"
        type="button"
        class="radar-pill"
        :class="{ active: activeCategory === cat.key, danger: cat.high_count > 0 }"
        @click="activeCategory = cat.key"
      >
        {{ cat.label }} <b>{{ cat.count }}</b>
      </button>
    </div>

    <ul class="radar-list">
      <li v-for="item in visibleItems" :key="item.id" class="radar-row">
        <span class="radar-badge" :class="`sev-${item.severity}`">{{ item.severity === 'high' ? '高危' : '关注' }}</span>
        <span class="radar-cat">{{ item.category_label }}</span>
        <div class="radar-content">
          <router-link :to="item.path" class="radar-title">{{ item.title }}</router-link>
          <span class="radar-summary">{{ item.summary }}</span>
        </div>
        <router-link :to="item.path" class="radar-go">去处理 →</router-link>
      </li>
    </ul>

    <footer v-if="filteredItems.length > 6" class="radar-footer">
      <el-button text size="small" @click="expanded = !expanded">
        {{ expanded ? '收起列表' : `展开其余 ${filteredItems.length - 6} 项例外` }}
      </el-button>
    </footer>
  </section>
</template>

<style scoped>
.radar-panel { padding: 0; overflow: hidden; margin-bottom: 20px; border-left: 3px solid var(--risk); }
.radar-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 20px; border-bottom: 1px solid var(--line); }
.radar-header h2 { margin: 0 0 2px; font-size: 16px; }
.radar-header span { font-size: 13px; }
.radar-high { color: var(--risk); }
.radar-tools { display: flex; align-items: center; gap: 8px; }
.radar-pills { display: flex; flex-wrap: wrap; gap: 8px; padding: 10px 20px; background: var(--surface-alt, #f8fafc); border-bottom: 1px solid var(--line-3); }
.radar-pill { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border: 1px solid var(--line); border-radius: 999px; background: var(--panel); color: var(--ink-2); font-size: 12px; cursor: pointer; }
.radar-pill b { font-variant-numeric: tabular-nums; }
.radar-pill.danger b { color: var(--risk); }
.radar-pill.active { border-color: var(--brand); background: var(--brand-wash-2); color: var(--brand-ink); font-weight: 600; }
.radar-list { list-style: none; margin: 0; padding: 0; }
.radar-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 10px 20px; border-top: 1px solid var(--line-3); font-size: 13px; }
.radar-row:first-child { border-top: 0; }
.radar-badge { padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 600; white-space: nowrap; }
.sev-high { background: var(--risk-wash); color: var(--risk); }
.sev-medium { background: var(--warn-wash); color: var(--warn); }
.sev-low { background: var(--line-2); color: var(--ink-3); }
.radar-cat { color: var(--ink-4); font-size: 12px; white-space: nowrap; min-width: 96px; }
.radar-content { flex: 1; min-width: 200px; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 10px; }
.radar-title { font-weight: 600; color: var(--brand-ink); }
.radar-summary { color: var(--ink-2); }
.radar-go { color: var(--brand-ink); font-size: 12px; white-space: nowrap; }
.radar-footer { padding: 6px 20px 10px; border-top: 1px solid var(--line-3); text-align: center; }
@media (max-width: 640px) {
  .radar-header, .radar-pills, .radar-row { padding-left: 14px; padding-right: 14px; }
}
</style>
