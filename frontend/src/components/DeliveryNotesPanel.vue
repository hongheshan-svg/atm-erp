<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { read } from '../api'
import { pageSize } from '../pagination'
import { message } from '../utils/request'
import type { Row } from '../types'
import BusinessTable from './BusinessTable.vue'
import ListPagination from './ListPagination.vue'

// module 决定打开送货单后的地址归在哪个模块下：销售经理进不了库存，仓库进不了销售。
const props = defineProps<{ module: 'sales' | 'inventory'; revision?: number }>()
const route = useRoute()
const search = ref(String(route.query.delivery || ''))
const page = ref(1)
const count = ref(0)
const rows = ref<Row[]>([])
const loading = ref(false)
const error = ref('')
let generation = 0
onBeforeUnmount(() => { generation++ })

async function load() {
  const current = ++generation
  loading.value = true; error.value = ''
  try {
    const result = await read('/business/delivery-notes/', { page: page.value, page_size: pageSize.value, ...(search.value.trim() ? { search: search.value.trim() } : {}) })
    if (current !== generation) return
    rows.value = Array.isArray(result?.results) ? result.results : []
    count.value = Number(result?.count) || 0
  } catch (e) {
    if (current === generation) error.value = message(e)
  } finally {
    if (current === generation) loading.value = false
  }
}
function submit() { page.value = 1; void load() }
watch(() => route.query.delivery, value => { if (value != null) { search.value = String(value); submit() } })
watch(pageSize, submit)
watch(() => props.revision, load)
void load()
</script>
<template>
  <section class="panel" aria-label="客户送货单">
    <h2>客户送货单</h2>
    <p class="muted">项目经理登记发货后，每批自动生成一张。点单号核对收货信息，再打印或另存为 PDF。</p>
    <form class="toolbar note-search" @submit.prevent="submit">
      <input v-model="search" type="search" aria-label="搜索送货单" placeholder="单号、客户、合同号、项目或收货人" />
      <el-button native-type="submit" :loading="loading">查询</el-button>
    </form>
    <el-alert v-if="error" type="error" :title="error" :closable="false" show-icon role="alert" />
    <p v-else-if="!loading && !rows.length" class="muted" role="status">{{ search.trim() ? '没有找到送货单。这个订单可能还没登记发货，请联系项目经理。' : '还没有送货单。项目经理在项目里登记发货后，会出现在这里。' }}</p>
    <BusinessTable v-if="rows.length" label="客户送货单" :data="rows" :row-offset="(page - 1) * pageSize" :aria-busy="loading" stripe>
      <el-table-column label="送货单号" width="130"><template #default="{ row }"><router-link :to="`/${module}/delivery-notes/${row.id}`">{{ row.code }}</router-link></template></el-table-column>
      <el-table-column prop="customer_name" label="客户" min-width="150" />
      <el-table-column label="合同 / 销售单" min-width="150"><template #default="{ row }">{{ row.contract_number || row.sale_code || '—' }}<small v-if="row.contract_number" class="record-secondary">{{ row.sale_code }}</small></template></el-table-column>
      <el-table-column label="项目" min-width="170"><template #default="{ row }">{{ row.project_code }}<small class="record-secondary">{{ row.project_name }}</small></template></el-table-column>
      <el-table-column label="台数" width="70"><template #default="{ row }">{{ row.quantity || '—' }}</template></el-table-column>
      <el-table-column prop="shipped_date" label="发货日期" width="115" />
      <el-table-column label="收货信息" min-width="190"><template #default="{ row }"><template v-if="row.confirmed">{{ row.receiver_name }}<small class="record-secondary">{{ row.receiver_address }}</small></template><span v-else class="muted">待核对</span></template></el-table-column>
    </BusinessTable>
    <ListPagination :page="page" :total="count" @change="page = $event; load()" />
  </section>
</template>
<style scoped>
.note-search { margin-bottom: 12px; }
.note-search input { flex: 0 1 340px; min-width: 0; }
</style>
