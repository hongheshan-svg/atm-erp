<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import BusinessTable from './BusinessTable.vue'
import { download, read, write } from '../api'
import { can } from '../session'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 凭证草稿：把收付款、收货 / 领料 / 退货、销项发票、公司费用按规则生成借贷平衡的凭证，导出后在金蝶、用友等财务软件里导入。
// 本系统不记账、不过账；科目对照可按本公司科目表修改（财务、管理员）。
const props = defineProps<{ revision?: number }>()
const today = new Date()
const pad = (value: number) => String(value).padStart(2, '0')
const iso = (value: Date) => `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}`
const start = ref(iso(new Date(today.getFullYear(), today.getMonth(), 1)))
const end = ref(iso(today))
const data = ref<Row | null>(null)
const loading = ref(false)
const error = ref('')
const accounts = ref<Row[]>([])
const editing = ref(false)
const saving = ref(false)
const editable = computed(() => can(['admin', 'finance']))
const vouchers = computed(() => (data.value?.vouchers || []) as Row[])
// 摊平成「一行一条分录」，凭证首行显示日期、凭证号、摘要。
const lines = computed(() => vouchers.value.flatMap(voucher => (voucher.lines as Row[]).map((line, index) => ({
  ...line,
  key: `${voucher.number}-${index}`,
  first: index === 0,
  number: voucher.number,
  date: voucher.date,
  summary: voucher.summary,
  source: voucher.source,
  balanced: voucher.balanced,
}))))

async function load() {
  loading.value = true
  error.value = ''
  try { data.value = await read('/business/vouchers/', { start: start.value, end: end.value }) }
  catch (e) { error.value = message(e) }
  finally { loading.value = false }
}
async function exportFile() {
  try { await download('/business/vouchers/', `凭证-${start.value}至${end.value}.xlsx`, { start: start.value, end: end.value, file_format: 'xlsx' }) }
  catch (e) { error.value = message(e) }
}
async function openAccounts() {
  try { accounts.value = ((await read('/business/vouchers/accounts/')) as Row[]).map(row => ({ ...row })); editing.value = true }
  catch (e) { error.value = message(e) }
}
async function saveAccounts() {
  saving.value = true
  try {
    await write('/business/vouchers/accounts/', { accounts: accounts.value.map(({ key, code, name }) => ({ key, code, name })) }, requestKey())
    ElMessage.success('科目对照已保存。')
    editing.value = false
    await load()
  } catch (e) { ElMessage.error(message(e)) }
  finally { saving.value = false }
}
watch(() => props.revision, load)
onMounted(load)
</script>

<template>
  <section class="panel" aria-label="凭证导出">
    <header class="panel-heading">
      <div>
        <h2>凭证导出</h2>
        <p class="muted">按期间把收付款、采购收货与退货、项目领料与退料、委外、盘点、销项发票和公司费用生成凭证草稿，导出 Excel 后在金蝶、用友等财务软件中导入或对照录入。本系统不记账；导出前请先核对科目对照。</p>
      </div>
      <div class="toolbar">
        <label>开始 <input v-model="start" type="date" aria-label="凭证开始日期" /></label>
        <label>结束 <input v-model="end" type="date" aria-label="凭证结束日期" /></label>
        <el-button type="primary" :loading="loading" @click="load">生成预览</el-button>
        <el-button :disabled="!vouchers.length" @click="exportFile">导出 Excel</el-button>
        <el-button @click="openAccounts">科目对照</el-button>
      </div>
    </header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <template v-if="data">
      <p class="summary-line">共 {{ data.count }} 张凭证，借方合计 ¥{{ money(data.debit_total) }}。<strong v-if="data.unbalanced" class="bad">{{ data.unbalanced }} 张借贷不平衡，请核对科目对照或原始单据。</strong><span v-else class="ok">全部借贷平衡。</span></p>
      <BusinessTable label="凭证分录预览" :data="lines" row-key="key" max-height="560" stripe>
        <el-table-column label="日期" width="112" class-name="nowrap-cell"><template #default="{ row }">{{ row.first ? row.date : '' }}</template></el-table-column>
        <el-table-column label="凭证号" width="72"><template #default="{ row }"><span v-if="row.first" :class="{ bad: !row.balanced }">记-{{ row.number }}</span></template></el-table-column>
        <el-table-column label="摘要" min-width="180" show-overflow-tooltip><template #default="{ row }">{{ row.first ? row.summary : '' }}</template></el-table-column>
        <el-table-column label="科目" min-width="190"><template #default="{ row }">{{ row.account_code }} {{ row.account_name }}</template></el-table-column>
        <el-table-column label="借方" width="120" align="right"><template #default="{ row }">{{ row.debit ? money(row.debit) : '' }}</template></el-table-column>
        <el-table-column label="贷方" width="120" align="right"><template #default="{ row }">{{ row.credit ? money(row.credit) : '' }}</template></el-table-column>
        <el-table-column label="辅助核算" min-width="160" show-overflow-tooltip><template #default="{ row }">{{ [row.customer, row.supplier, row.project].filter(Boolean).join(' / ') }}</template></el-table-column>
        <el-table-column label="来源单据" min-width="150" show-overflow-tooltip><template #default="{ row }">{{ row.first ? row.source : '' }}</template></el-table-column>
      </BusinessTable>
      <p v-if="!loading && !vouchers.length" class="muted">所选期间没有可生成凭证的业务。</p>
    </template>
    <el-dialog v-model="editing" title="科目对照" width="min(720px, 94vw)">
      <p class="muted">默认按《小企业会计准则》科目。可改成本公司科目表的明细科目编码和名称；留空恢复默认。{{ editable ? '' : '仅财务和管理员可修改。' }}</p>
      <BusinessTable label="科目对照" :data="accounts" stripe>
        <el-table-column prop="label" label="用途" min-width="150" />
        <el-table-column label="科目编码" width="150"><template #default="{ row }"><input v-model="row.code" :disabled="!editable" :aria-label="`${row.label}科目编码`" :placeholder="row.default_code" /></template></el-table-column>
        <el-table-column label="科目名称" min-width="200"><template #default="{ row }"><input v-model="row.name" :disabled="!editable" :aria-label="`${row.label}科目名称`" :placeholder="row.default_name" /></template></el-table-column>
      </BusinessTable>
      <template #footer>
        <el-button @click="editing = false">关闭</el-button>
        <el-button v-if="editable" type="primary" :loading="saving" @click="saveAccounts">保存科目对照</el-button>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.toolbar label { display: inline-flex; align-items: center; gap: 4px; font-size: 13px; white-space: nowrap; }
.summary-line { margin: 8px 0 10px; font-size: 14px; }
.ok { color: var(--el-color-success); }
.bad { color: var(--el-color-danger); }
input:not([type]) { width: 100%; box-sizing: border-box; }
:deep(.nowrap-cell .cell) { white-space: nowrap; }
</style>
