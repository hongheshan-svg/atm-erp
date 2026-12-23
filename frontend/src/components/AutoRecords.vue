<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { read } from '../api'
import { dateTimeText } from '../utils/datetime'
import type { Row } from '../types'

// 以本人名义自动办的事，和不满足条件、留给人的事；没有就不显示。
const rows = ref<Row[]>([])
const left = computed(() => rows.value.filter(row => !row.done))
const done = computed(() => rows.value.filter(row => row.done))
let alive = true

onMounted(async () => {
  // 附加信息，读不到时不打扰工作台。
  try {
    const result = await read('/business/auto-records/')
    if (alive) rows.value = result?.results || []
  } catch { /* 忽略 */ }
})
onBeforeUnmount(() => { alive = false })
</script>

<template>
  <section v-if="rows.length" class="panel auto-records" aria-labelledby="auto-records-heading">
    <h2 id="auto-records-heading">自动办理<template v-if="left.length">（{{ left.length }} 件留给人）</template></h2>
    <ul v-if="left.length">
      <li v-for="row in left" :key="row.id"><strong>{{ row.title }}</strong><p>{{ row.detail }}</p><router-link v-if="row.link" :to="row.link">去处理</router-link></li>
    </ul>
    <details v-if="done.length">
      <summary>最近 7 天自动办好的（{{ done.length }}）</summary>
      <ul>
        <li v-for="row in done" :key="row.id"><strong>{{ row.title }}</strong><p>{{ row.rule_label }}：{{ row.detail }} <small class="muted">{{ dateTimeText(row.at) }}</small></p><router-link v-if="row.link" :to="row.link">查看</router-link></li>
      </ul>
    </details>
  </section>
</template>

<style scoped>
.auto-records h2 { margin: 0; font-size: 18px; }
.auto-records ul { list-style: none; margin: 0; padding: 0; max-height: 360px; overflow-y: auto; }
.auto-records li { padding: 10px 0; border-top: 1px solid var(--line-3); overflow-wrap: anywhere; font-size: 13px; }
.auto-records li:first-child { border-top: 0; }
.auto-records p { margin: 4px 0; color: var(--ink-2); }
.auto-records summary { cursor: pointer; padding: 8px 0; font-size: 13px; color: var(--brand-ink); }
</style>
