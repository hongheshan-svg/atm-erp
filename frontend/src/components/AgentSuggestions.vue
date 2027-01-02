<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { read, write } from '../api'
import { dateTimeText } from '../utils/datetime'
import { message, requestKey } from '../utils/request'
import type { Row } from '../types'

// 岗位助手给本人的建议：查什么、为什么、依据哪些数据；和钱无关的、以及银行已经收付的，助手已直接办完，列在“最近办的”；没办成的写明原因。
const data = ref<Row | null>(null)
const busy = ref('')
const checking = ref(false)
const error = ref('')
let generation = 0
// 同一条建议重试时沿用同一个操作标识，网络断开后再点不会办两次。
const keys = new Map<string, string>()

const items = computed<Row[]>(() => data.value?.items || [])
const assistants = computed<Row[]>(() => data.value?.assistants || [])
const recent = computed<Row[]>(() => data.value?.recent || [])
const alerts = computed<string[]>(() => data.value?.alerts || [])
const failures = computed(() => assistants.value.filter(row => row.error))

async function load() {
  const current = ++generation
  try {
    const result = await read('/business/agents/suggestions/')
    if (current === generation) data.value = result
    return result
  } catch (e) {
    if (current === generation && data.value) error.value = message(e)
  }
}

const scan = ref<Row>()
const reviewing = ref(false)
async function review() {
  if (reviewing.value) return
  reviewing.value = true
  error.value = ''
  scan.value = undefined
  try {
    scan.value = await read('/business/agents/suggestions/?review=1')
  } catch (e) {
    error.value = message(e)
  } finally {
    reviewing.value = false
  }
}

async function check(auto: boolean) {
  if (checking.value) return
  checking.value = true
  error.value = ''
  try {
    await write('/business/agents/check/', auto ? { auto: true } : {}, requestKey())
    await load()
  } catch (e) {
    error.value = message(e)
  } finally {
    checking.value = false
  }
}

async function handle(item: Row, name: 'confirm' | 'done' | 'dismiss', body: Row = {}) {
  if (busy.value) return
  busy.value = `${item.id}:${name}`
  error.value = ''
  const attempt = `${item.id}:${name}:${item.digest}`
  if (!keys.has(attempt)) keys.set(attempt, requestKey())
  try {
    const result = await write(`/business/agents/suggestions/${item.id}/${name}/`, body, keys.get(attempt)!)
    keys.delete(attempt)
    if (result.done) ElMessage.success(result.detail)
    else ElMessage.warning(result.detail)
    dismissing.value = null
    await load()
  } catch (e) {
    error.value = message(e)
    await load()
  } finally {
    busy.value = ''
  }
}

const dismissing = ref<number | null>(null)
const reason = ref('')
function startDismiss(item: Row) {
  dismissing.value = item.id
  reason.value = ''
}

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制，请核对后自己发送。')
  } catch {
    ElMessage.info('浏览器不允许自动复制，请在文字框里长按或选中后复制。')
  }
}

onMounted(async () => {
  const result = await load()
  // 今天还没查过：在页面显示之后再查，不让工作台等着。
  if (result?.due) await check(true)
})
onBeforeUnmount(() => { generation++ })
</script>

<template>
  <section v-if="data?.can_review || data?.enabled || alerts.length" class="panel agent-box" aria-labelledby="agent-heading">
    <header>
      <h2 id="agent-heading">{{ data?.enabled || alerts.length ? '岗位助手' : '业务巡检' }}<template v-if="items.length">（{{ items.length }} 件要你处理）</template></h2>
      <div class="toolbar">
        <el-button size="small" :loading="reviewing" @click="review">存量巡检（只读）</el-button>
        <el-button v-if="data?.enabled" size="small" :loading="checking" title="只执行本人名下已启用的自动办理，其他负责人的事项由后台定时检查" @click="check(false)">现在查一遍</el-button>
      </div>
    </header>
    <div v-if="data?.focus?.rows?.length" class="agent-note">
      <strong>{{ data.focus.ai ? 'AI 建议先处理' : '优先跟进' }}</strong>
      <p v-for="(row, index) in data.focus.rows" :key="row.label">
        {{ Number(index) + 1 }}. {{ row.label }} · {{ row.groups }} 组（{{ row.documents }} 条） · {{ row.reason }}
        <router-link v-if="row.link" :to="row.link">去核对</router-link>
      </p>
    </div>
    <div v-if="scan" class="agent-note" role="status">
      <strong>存量业务巡检</strong>
      <p v-for="row in scan.checks" :key="row.label">{{ row.label }} · {{ row.summary }}</p>
      <details>
        <summary>查看本人可查的 {{ scan.sources.length }} 类数据</summary>
        <div class="source-counts">
          <span v-for="source in scan.sources" :key="source.label">{{ source.label }} · {{ source.count == null ? '按需分析' : source.count + ' 条' }}</span>
        </div>
      </details>
      <p class="muted">巡检包含历史记录，可能与待办重叠。流水与承兑候选较多时，每类每轮最多核对 500 条，按工作日轮换。未执行入账、审批或发信。</p>
    </div>
    <el-alert v-for="text in alerts" :key="text" :title="text" type="warning" :closable="false" show-icon />
    <el-alert v-for="row in failures" :key="row.name" :title="`${row.label}：${row.error}`" type="error" :closable="false" />
    <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
    <p v-if="data?.enabled && !items.length" class="muted agent-empty" role="status">
      {{ checking ? '正在查…' : '没有要你处理的事。' }}
    </p>
    <ul>
      <li v-for="item in items" :key="item.id">
        <div class="agent-title">
          <span v-if="item.urgent" class="agent-urgent">紧急</span>
          <span class="agent-kind">{{ item.kind_label || item.agent_label }}</span>
          <strong>{{ item.title }}</strong>
          <span v-if="item.documents > 1" class="agent-kind">本组 {{ item.documents }} 条</span>
          <span v-if="item.shared" class="agent-kind">同岗位共用，谁先处理算谁的</span>
        </div>
        <p>{{ item.reason }}</p>
        <p v-if="item.blocked" class="agent-blocked">{{ item.blocked }}</p>
        <details v-if="item.facts.length" :open="item.kind === 'invoice_link'">
          <summary>依据的数据（{{ item.facts.length }} 条）</summary>
          <dl><template v-for="(fact, index) in item.facts" :key="index"><dt>{{ fact[0] }}</dt><dd>{{ fact[1] }}</dd></template></dl>
        </details>
        <details v-if="item.message">
          <summary>拟好的消息</summary>
          <textarea readonly :value="item.message" rows="5" :aria-label="`${item.title}的消息`" />
        </details>
        <div class="agent-actions">
          <el-button v-if="item.actionable" size="small" type="primary" :loading="busy === `${item.id}:confirm`" :disabled="Boolean(busy)" @click="handle(item, 'confirm', { digest: item.digest })">确认</el-button>
          <el-button v-if="item.message" size="small" @click="copy(item.message)">复制消息</el-button>
          <router-link v-if="item.link" :to="item.link">去处理</router-link>
          <el-button size="small" text :disabled="Boolean(busy)" @click="handle(item, 'done')">已处理</el-button>
          <el-button size="small" text :disabled="Boolean(busy)" @click="startDismiss(item)">不用处理</el-button>
        </div>
        <form v-if="dismissing === item.id" class="agent-dismiss" @submit.prevent="handle(item, 'dismiss', { reason: reason.trim() })">
          <input v-model="reason" maxlength="500" aria-label="不用处理的原因" placeholder="原因（选填）" />
          <el-button size="small" native-type="submit" :loading="busy === `${item.id}:dismiss`">确定</el-button>
          <el-button size="small" text @click="dismissing = null">取消</el-button>
        </form>
      </li>
    </ul>
    <details v-if="recent.length" class="agent-recent" open>
      <summary>助手最近 7 天办的（{{ recent.length }}）</summary>
      <ul>
        <li v-for="row in recent" :key="row.id"><strong><template v-if="row.outcome">{{ row.outcome }} · </template>{{ row.title }}</strong><p>{{ row.detail }} <small class="muted">{{ dateTimeText(row.handled_at) }}</small></p><router-link v-if="row.link" :to="row.link">查看</router-link></li>
      </ul>
    </details>
    <p v-if="data?.enabled" class="muted agent-note">
      <template v-for="row in assistants" :key="row.name">{{ row.label }}{{ row.checked_at ? `上次查于 ${dateTimeText(row.checked_at)}` : '还没查过' }}。</template>
      助手不会发起新的付款、催款、审批、改收款账号、发工资或签合同。
    </p>
  </section>
</template>

<style scoped>
.agent-box { padding: 0; overflow: hidden; }
.agent-box > header { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 20px; border-bottom: 1px solid var(--line); }
.agent-box h2 { margin: 0; font-size: 18px; }
.agent-box ul { list-style: none; margin: 0; padding: 0; max-height: 640px; overflow-y: auto; }
.agent-box li { padding: 12px 20px; border-top: 1px solid var(--line-3); overflow-wrap: anywhere; }
.agent-box li:first-child { border-top: 0; }
.agent-title { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.agent-urgent { padding: 1px 6px; border-radius: 5px; font-size: 12px; background: var(--risk-wash); color: var(--risk); }
.agent-kind { font-size: 12px; color: var(--ink-4); }
.agent-box li p { margin: 4px 0; font-size: 13px; color: var(--ink-2); }
.agent-box summary { cursor: pointer; font-size: 13px; color: var(--brand-ink); padding: 4px 0; }
.agent-box dl { margin: 4px 0; font-size: 13px; }
.agent-box dt { color: var(--ink-4); }
.agent-box dd { margin: 0 0 6px; }
.agent-box textarea { width: 100%; box-sizing: border-box; font-size: 13px; }
.agent-blocked { color: var(--risk) !important; }
.agent-recent { padding: 10px 20px; border-top: 1px solid var(--line-3); }
.agent-recent ul { max-height: 320px; }
.agent-recent li { padding: 8px 0; font-size: 13px; }
.agent-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin-top: 6px; }
.agent-actions .el-button { margin: 0; }
.agent-dismiss { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.agent-dismiss input { flex: 1 1 180px; min-width: 0; }
.agent-empty, .agent-note { margin: 0; padding: 12px 20px; font-size: 13px; }
.source-counts { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 6px; margin: 10px 0; }
.agent-note { border-top: 1px solid var(--line-3); font-size: 12px; }
@media (max-width: 600px) { .agent-box > header, .agent-box li, .agent-empty, .agent-note { padding-left: 14px; padding-right: 14px; } }
</style>
