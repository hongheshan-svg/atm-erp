<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import ApprovalFlowCard from './ApprovalFlowCard.vue'
import type { Row } from '../types'
import { dateTimeText } from '../utils/datetime'
import { money } from '../utils/money'
import { message, requestKey } from '../utils/request'

// 总经理审批：付款、签约和有逾期款时的发货。对账、报销、报价等办完后系统自动提交；只有借款、押金要财务自己申请。
const props = defineProps<{ revision: number }>()
const emit = defineEmits<{ changed: [] }>()
const filters = [['pending', '待审批'], ['approved', '已批准'], ['rejected', '未批准'], ['all', '全部']] as const
const status = ref('pending')
const data = ref<Row | null>(null)
const notes = ref<Record<number, string>>({})
const busy = ref(false)
const error = ref('')
const rows = computed<Row[]>(() => data.value?.results || [])
let sequence = 0
async function load() {
  const current = ++sequence
  try {
    const result = await read('/business/boss-approvals/', { status: status.value })
    if (current === sequence) data.value = result
  } catch (e) { if (current === sequence) error.value = message(e) }
}
watch([() => props.revision, status], () => { error.value = ''; void load() }, { immediate: true })
async function send(path: string, body: Row, done: (result: Row) => string) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    ElMessage.success(done(await write(path, body, requestKey())))
    emit('changed')
  } catch (e) { error.value = message(e) }
  finally { busy.value = false; await load() }
}
function decide(row: Row, name: 'approve' | 'reject' | 'resubmit' | 'revoke', done: string) {
  const reason = (notes.value[row.id] || '').trim()
  if (!reason && (name !== 'approve' || row.reason_required)) {
    error.value = name === 'reject' ? '请写明不批准的原因。' : name === 'revoke' ? '请写明撤回批准的原因。' : name === 'approve' ? '请写明审批原因。' : '请写明处理情况，再重新提交。'
    return
  }
  void send(`/business/boss-approvals/${row.id}/${name}/`, reason ? { reason } : {}, () => done)
}
const asking = ref(false)
const blank = () => ({ title: '', payee: '', amount: '', reason: '' })
const request = ref(blank())
async function ask() {
  const { title, payee, amount, reason } = request.value
  if (![title, payee, amount].every(value => value.trim())) { error.value = '请填写用途、收款方和金额。'; return }
  await send('/business/boss-approvals/', { kind: 'other', title: title.trim(), payee: payee.trim(), amount: amount.trim(), ...(reason.trim() ? { reason: reason.trim() } : {}) }, () => '已提交总经理审批。')
  if (!error.value) { asking.value = false; request.value = blank() }
}
const sweep = () => send('/business/boss-approvals/', {}, result => result.created ? `已补提 ${result.created} 笔。` : '没有需要补提的。')
</script>

<template>
  <section class="panel approvals" aria-label="总经理审批">
    <header class="panel-heading">
      <div>
        <h2>总经理审批</h2>
        <p v-if="data?.line" class="muted">超过 {{ money(data.line) }} 元的付款要总经理批准。对账、报销和费用确认后自动提交到这里。请先等批准，再到网银转账：系统只记账，拦不住网银。<template v-if="data.can_sweep">员工借款、押金和备用金没有单据，请点“申请其他支出”。</template></p>
        <p v-else-if="data && !data.enabled" class="muted">还没有启用。请管理员或总经理到「设置 → 审批与管控」填写金额或勾选。</p>
      </div>
      <div v-if="data?.can_sweep" class="toolbar"><el-button :disabled="busy" @click="asking = !asking">申请其他支出</el-button><el-button :disabled="busy" @click="sweep">补提审批</el-button></div>
    </header>
    <form v-if="asking" class="approvals-ask" aria-label="申请其他支出" @submit.prevent="ask">
      <label>用途<input v-model="request.title" maxlength="200" placeholder="如：员工借款、投标押金" /></label>
      <label>收款方<input v-model="request.payee" maxlength="150" placeholder="和银行流水上的户名一致，付款后自动对上" /></label>
      <label>金额（元）<input v-model="request.amount" inputmode="decimal" /></label>
      <label>说明（选填）<input v-model="request.reason" maxlength="500" /></label>
      <el-button type="primary" native-type="submit" :loading="busy">提交总经理审批</el-button>
    </form>
    <label class="approvals-filter">状态<select v-model="status"><option v-for="[value, label] in filters" :key="value" :value="value">{{ label }}</option></select></label>
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="data && !rows.length" class="muted" role="status">没有{{ filters.find(([value]) => value === status)?.[1].replace('全部', '') }}的审批。</p>
    <article v-for="row in rows" :key="row.id">
      <h3>{{ row.amount ? `${money(row.amount)} 元 · ` : '' }}{{ row.title }}</h3>
      <p class="muted">{{ row.kind_label }} · {{ row.kind === 'change' ? '' : `${row.payee || '收款方未填'} · ` }}{{ row.requested_by }} {{ dateTimeText(row.requested_at) }} 提交 · <strong>{{ row.status_label }}</strong><template v-if="row.paid"> · 已付款</template></p>
      <p v-if="row.paid && row.status === 'pending'" class="approvals-warn">这笔钱已经付出去了，现在是补批。</p>
      <ul v-if="row.lines.length"><li v-for="line in row.lines" :key="line.entry">{{ line.purchase_code || line.title }} · {{ line.project }} · {{ money(line.amount) }} 元</li></ul>
      <p v-if="row.detail">{{ row.detail }}</p>
      <p v-if="row.decided_by">{{ row.decided_by }} {{ dateTimeText(row.decided_at) }}{{ row.note ? `：${row.note}` : '' }}</p>
      <p v-else-if="row.note">{{ row.note }}</p>
      <ApprovalFlowCard v-if="row.approval_flow" :progress="row.approval_flow" compact />
      <template v-if="row.can_decide || row.can_resubmit || row.can_revoke">
        <label>{{ row.can_revoke ? '批错了？写明原因可以撤回' : row.can_resubmit ? '处理情况' : row.reason_required ? '审批或不批准的原因' : '说明（不批准时必填）' }}<input v-model="notes[row.id]" maxlength="500" :disabled="busy" /></label>
        <div v-if="row.can_decide" class="toolbar"><el-button type="primary" :loading="busy" @click="decide(row, 'approve', row.kind === 'change' ? '已批准，已通知申请人。' : '已批准，已通知经办人。')">批准</el-button><el-button :disabled="busy" @click="decide(row, 'reject', '已回复不批准，已通知经办人。')">不批准</el-button></div>
        <el-button v-else-if="row.can_revoke" :disabled="busy" @click="decide(row, 'revoke', '已撤回批准，回到待审批，已通知经办人。')">撤回批准</el-button>
        <el-button v-else :disabled="busy" @click="decide(row, 'resubmit', '已重新提交总经理审批。')">重新提交</el-button>
      </template>
    </article>
  </section>
</template>

<style scoped>
.approvals article { padding: 12px 0; border-top: 1px solid var(--brand-line); }
.approvals h3 { margin: 0 0 4px; font-size: 15px; overflow-wrap: anywhere; }
.approvals p { margin: 4px 0; overflow-wrap: anywhere; }
.approvals ul { margin: 6px 0; padding-left: 18px; }
.approvals label { display: grid; gap: 4px; margin: 8px 0; font-size: 13px; }
.approvals article label input { max-width: 560px; }
.approvals .approvals-filter { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }
.approvals .approvals-filter select { width: auto; min-width: 112px; }
.approvals-ask { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0 16px; align-items: end; padding-bottom: 12px; }
.approvals-warn { color: #a85d00; }
@media (max-width: 600px) { .approvals .el-button { min-height: 40px; } }
</style>
