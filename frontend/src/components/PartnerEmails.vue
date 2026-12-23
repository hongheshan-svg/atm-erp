<script setup lang="ts">
import { ref } from 'vue'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'

// 从表格里复制“名称或编码、邮箱”两列，一次填好；有一行不对就都不保存。
const emit = defineEmits<{ changed: [] }>()
const command = ref<Command | null>(null)
function open() {
  command.value = {
    title: '批量填写邮箱',
    submitLabel: '保存邮箱',
    path: '/business/partners/emails/',
    notice: { type: 'info', text: '在 Excel 里选中“名称或编码”和“邮箱”两列，复制后粘贴到下面，一行一家。原来有邮箱的会换成新的；有一行不对就都不保存。' },
    fields: [{ key: 'rows', label: '名称或编码、邮箱', type: 'textarea', placeholder: '示例供应商\tsales@example.com' }],
    successNote: result => `改了 ${result.changed} 家${result.same ? `，${result.same} 家本来就是这个邮箱` : ''}。`,
  }
}
</script>

<template>
  <div class="partner-emails">
    <el-button @click="open">批量填写邮箱</el-button>
    <ActionDialog :command="command" @close="command = null" @saved="emit('changed')" />
  </div>
</template>

<style scoped>
.partner-emails { margin-bottom: 10px; }
</style>
