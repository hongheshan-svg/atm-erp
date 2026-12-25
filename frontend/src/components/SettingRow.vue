<script setup lang="ts">
import { ref } from 'vue'

// 设置页的一行：左边是名称和一句话，右边是开关或输入；细则点“说明”才展开。
defineProps<{ title: string; note?: string; help?: string; warn?: string }>()
const open = ref(false)
</script>

<template>
  <div class="setting-row">
    <div class="setting-text">
      <strong>{{ title }}</strong><button v-if="help" type="button" class="setting-help" :aria-expanded="open" :aria-label="`${title}的说明`" @click="open = !open">{{ open ? '收起' : '说明' }}</button>
      <p v-if="note">{{ note }}</p>
      <p v-if="warn" class="setting-warn" role="status">{{ warn }}</p>
      <p v-if="open" class="setting-more">{{ help }}</p>
    </div>
    <div class="setting-control"><slot /></div>
    <div v-if="$slots.below" class="setting-below"><slot name="below" /></div>
  </div>
</template>

<style>
.settings-page { display: grid; gap: 16px; max-width: 920px; }
.settings-page > .panel { margin: 0; padding: 18px 20px 6px; }
.settings-page h2 { margin: 0 0 8px; font-size: 16px; }
.settings-page h2:has(+ .settings-lead), .settings-page .settings-head h2 { margin: 0; }
.settings-page .settings-lead { margin: 4px 0 8px; color: var(--ink-4); font-size: 13px; line-height: 1.6; }
.settings-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.setting-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 24px; align-items: center; padding: 14px 0; border-top: 1px solid var(--line-2); }
.setting-text strong { color: var(--ink); font-size: 14px; font-weight: 600; }
.settings-page .setting-text p { margin: 3px 0 0; color: var(--ink-4); font-size: 13px; line-height: 1.6; }
.settings-page .setting-text .setting-more { padding: 8px 12px; border-radius: 8px; background: var(--brand-wash-2); color: var(--ink-3); }
.settings-page .setting-text .setting-warn { color: var(--el-color-warning-dark-2, #b45309); }
.setting-help { margin-left: 8px; padding: 0; border: 0; background: none; color: var(--brand-ink); font-size: 12px; cursor: pointer; }
.setting-control { display: flex; align-items: center; justify-content: flex-end; gap: 10px; color: var(--ink-3); font-size: 13px; }
.setting-control input:not([type='checkbox']) { width: 130px; text-align: right; }
.setting-control select { width: auto; max-width: 240px; }
.setting-below { grid-column: 1 / -1; }
/* 开关：仍是原生复选框，键盘和读屏照常可用。 */
.settings-page input.switch { position: relative; flex: none; width: 40px; height: 22px; min-height: 0; margin: 0; padding: 0; border: 0; border-radius: 11px; background: var(--ink-8); appearance: none; cursor: pointer; transition: background .15s; }
.settings-page input.switch::after { content: ''; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform .15s; }
.settings-page input.switch:checked { background: var(--brand); }
.settings-page input.switch:checked::after { transform: translateX(18px); }
.settings-page input.switch:focus-visible { outline: 3px solid var(--brand-ring); outline-offset: 1px; }
.settings-page input.switch:disabled { opacity: .5; cursor: not-allowed; }
.settings-fold > summary { padding: 12px 0; color: var(--ink-2); font-size: 14px; font-weight: 600; cursor: pointer; }
.settings-fold > summary small { margin-left: 8px; color: var(--ink-4); font-size: 13px; font-weight: 400; }
.settings-save { position: sticky; bottom: 12px; z-index: 5; display: flex; align-items: center; gap: 10px; padding: 10px 16px; border: 1px solid var(--brand-line); border-radius: 12px; background: var(--panel); box-shadow: 0 8px 28px rgb(15 31 54 / 16%); font-size: 14px; }
.settings-save > span { margin-right: auto; }
.settings-save .el-button { margin: 0; }
@media (max-width: 600px) {
  .settings-page > .panel { padding: 14px 14px 4px; }
  .setting-row { gap: 6px 12px; }
  .setting-row.stack { grid-template-columns: minmax(0, 1fr); }
  .setting-row.stack .setting-control { justify-content: stretch; }
  .setting-control input:not([type='checkbox']) { width: 96px; }
  .setting-control select { max-width: 150px; }
  .settings-save { margin-right: 76px; padding: 8px 10px; }
}
</style>
