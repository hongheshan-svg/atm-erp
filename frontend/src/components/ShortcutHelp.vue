<script setup lang="ts">
import { shortcutGroups } from '../shortcuts'
defineEmits<{ close: [] }>()
</script>
<template>
  <el-dialog model-value title="快捷键" width="min(560px, 94vw)" append-to-body @close="$emit('close')">
    <section v-for="group in shortcutGroups" :key="group.title" class="shortcut-group">
      <h3>{{ group.title }}</h3>
      <dl><template v-for="[keys, text] in group.items" :key="keys"><dt><kbd v-for="part in keys.split(' / ')" :key="part">{{ part }}</kbd></dt><dd>{{ text }}</dd></template></dl>
    </section>
    <p class="muted">在输入框里输入时，单键快捷键不生效。</p>
  </el-dialog>
</template>
<style scoped>
.shortcut-group h3 { margin: 4px 0 8px; font-size: 14px; color: var(--ink-3); }
.shortcut-group dl { display: grid; grid-template-columns: minmax(150px, auto) 1fr; gap: 8px 16px; margin: 0 0 16px; align-items: center; }
.shortcut-group dt { display: flex; flex-wrap: wrap; gap: 4px; }
.shortcut-group dd { margin: 0; color: var(--ink-2); font-size: 13px; }
kbd { display: inline-block; padding: 2px 7px; border: 1px solid var(--field-line); border-bottom-width: 2px; border-radius: 5px; background: var(--subtle); color: var(--ink-2); font: 12px/1.6 ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>
