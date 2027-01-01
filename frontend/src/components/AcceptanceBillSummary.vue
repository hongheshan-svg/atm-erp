<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { read } from '../api'
import { message } from '../utils/request'
import { money } from '../utils/money'

interface BillSummaryData {
  as_of: string
  in_total: string
  out_total: string
  redeemed: string
  on_hand_total: string
  on_hand_bank: string
  on_hand_commercial: string
  on_hand_count: number
  unmatched_in: string
  unmatched_in_count: number
  unmatched_out: string
  unmatched_out_count: number
  expiring_30d: string
  matured_on_hand: string
}

const props = defineProps<{ revision?: number }>()
const data = ref<BillSummaryData | null>(null)
const error = ref('')
let generation = 0

type Card = { key: string; label: string; value: string; note: string; muted?: boolean; alert?: boolean }

const cards = computed((): Card[] => {
  const row = data.value
  if (!row) return []
  const matured = Number(row.matured_on_hand || 0)
  return [
    {
      key: 'on_hand',
      label: '在手未背书票据',
      value: row.on_hand_total,
      note: `银承 ${money(row.on_hand_bank)} · 商承 ${money(row.on_hand_commercial)}（${row.on_hand_count} 包）· 已兑付 ${money(row.redeemed || 0)}`,
      muted: Number(row.on_hand_total || 0) === 0,
    },
    {
      key: 'expiring_30d',
      label: '30 天内到期',
      value: row.expiring_30d,
      note: matured > 0 ? `另有已过到期日未结清 ${money(row.matured_on_hand)}` : '暂无已到期未结清票据',
      alert: matured > 0,
      muted: Number(row.expiring_30d || 0) === 0 && matured === 0,
    },
    {
      key: 'unmatched_in',
      label: '待认领收票',
      value: row.unmatched_in,
      note: row.unmatched_in_count ? `${row.unmatched_in_count} 笔收票待认领到应收` : '收票已全部认领',
      muted: Number(row.unmatched_in || 0) === 0,
    },
    {
      key: 'unmatched_out',
      label: '待核销付票',
      value: row.unmatched_out,
      note: row.unmatched_out_count ? `${row.unmatched_out_count} 笔付票待核销应付` : '付票已全部核销',
      muted: Number(row.unmatched_out || 0) === 0,
    },
  ]
})

async function load() {
  const current = ++generation
  error.value = ''
  try {
    const result = await read('/business/acceptance-bills/summary/')
    if (current === generation) data.value = result as BillSummaryData
  } catch (e) {
    if (current === generation) error.value = message(e)
  }
}

watch(() => props.revision, load, { immediate: true })
</script>
<template>
  <el-alert v-if="error" :title="error" type="error" :closable="false" role="alert" />
  <div v-else-if="cards.length" class="bill-summary" role="group" aria-label="在手承兑汇票与待核销汇总">
    <section
      v-for="card in cards"
      :key="card.key"
      class="panel bill-card"
      :class="{ 'bill-muted': card.muted }"
      :aria-label="card.label"
    >
      <span>{{ card.label }}</span>
      <strong>{{ money(card.value, { currency: true }) }}</strong>
      <small :class="{ 'bill-risk': card.alert }">{{ card.note }}</small>
    </section>
  </div>
</template>
<style scoped>
.bill-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); margin-bottom: 12px; background: white; border: 1px solid var(--surface-border); border-radius: 8px; overflow: hidden; }
.bill-card { display: grid; gap: 2px; margin: 0; padding: 10px 16px; border: 0; border-right: 1px solid var(--line-2); border-radius: 0; box-shadow: none; }
.bill-card:last-child { border-right: 0; }
.bill-card span { color: var(--ink-4); font-size: 12px; }
.bill-card strong { color: var(--brand-ink); font-size: 20px; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.bill-card small { color: var(--ink-5); font-size: 12px; line-height: 1.5; font-variant-numeric: tabular-nums; }
.bill-risk { color: var(--risk); }
.bill-muted { opacity: 0.55; }
@media (max-width: 600px) {
  .bill-summary { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .bill-card { gap: 0; padding: 7px 12px; border-right: 0; border-bottom: 1px solid var(--line-2); }
  .bill-card:nth-child(odd) { border-right: 1px solid var(--line-2); }
  .bill-card:nth-last-child(-n + 2):nth-child(odd), .bill-card:last-child { border-bottom: 0; }
  .bill-card strong { font-size: 15px; white-space: nowrap; overflow-wrap: normal; }
  .bill-card small:not(.bill-risk) { display: none; }
}
</style>
