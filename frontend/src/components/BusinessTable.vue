<script setup lang="ts">
import { ref, useSlots } from 'vue'
import TableScroll from './TableScroll.vue'

defineOptions({ inheritAttrs: false })
// numberWidth：序号列宽，默认 56（三位数序号够用）；列多的明细表（如 BOM 采购视图）可再收窄。
const props = withDefaults(defineProps<{ label?: string; rowOffset?: number; numbered?: boolean; numberWidth?: number }>(), { label: '表格', rowOffset: 0, numbered: true, numberWidth: 56 })
const slots = useSlots()
const numberOf = (index: number) => props.rowOffset + index + 1
// 排序指示由父组件同步（应用保存的视图时），不另起一次排序请求。
const table = ref<{ sort: (prop: string, order: string) => void; clearSort: () => void }>()
defineExpose({ sort: (prop: string, order: string) => table.value?.sort(prop, order), clearSort: () => table.value?.clearSort() })
</script>
<template>
  <TableScroll :label="label">
    <template #default="{ narrow }">
      <el-table ref="table" v-bind="$attrs" scrollbar-always-on>
        <el-table-column v-if="numbered" type="index" label="序号" :width="numberWidth" :index="numberOf" :fixed="narrow ? undefined : 'left'" class-name="business-row-number" />
        <slot />
        <template v-for="name in Object.keys(slots).filter(key => key !== 'default')" :key="name" #[name]="scope"><slot :name="name" v-bind="scope || {}" /></template>
      </el-table>
    </template>
  </TableScroll>
</template>
