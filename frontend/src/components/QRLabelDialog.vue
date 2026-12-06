<script setup lang="ts">
import { computed } from 'vue'
import { qrMatrix } from '../utils/qr'
import type { Row } from '../types'

const props = defineProps<{ open: boolean; stocks: Row[] }>()
const emit = defineEmits<{ close: [] }>()

interface Sticker {
  id: number
  code: string
  name: string
  spec: string
  location: string
  payload: string
  size: number
  cells: Array<{ x: number; y: number }>
}

const stickers = computed<Sticker[]>(() =>
  props.stocks.map(row => {
    const code = String(row.item_code || '')
    const location = String(row.location || '')
    const payload = `ERP|${code}|${location}`
    const matrix = qrMatrix(payload)
    const cells: Array<{ x: number; y: number }> = []
    matrix.forEach((r, y) => {
      r.forEach((dark, x) => {
        if (dark) cells.push({ x, y })
      })
    })
    return {
      id: Number(row.id),
      code,
      name: String(row.item_name || ''),
      spec: String(row.item_specification || ''),
      location,
      payload,
      size: matrix.length,
      cells,
    }
  }),
)

function printLabels() {
  window.print()
}
</script>

<template>
  <el-dialog
    :model-value="open"
    title="物料与库位二维码标签打印（A4 贴纸）"
    width="min(820px, 95vw)"
    append-to-body
    class="qr-label-dialog"
    @close="emit('close')"
  >
    <p class="muted qr-hint">
      使用浏览器打印（推荐关闭页眉页脚，选 A4 纸张或标签纸）。扫码枪扫入标签后将在「调拨与盘点 → 扫码快速定位」自动识别物料与库位。
    </p>
    <div class="qr-sheet">
      <article v-for="s in stickers" :key="s.id" class="qr-card">
        <svg
          class="qr-svg"
          :viewBox="`-2 -2 ${s.size + 4} ${s.size + 4}`"
          shape-rendering="crispEdges"
          role="img"
          :aria-label="`二维码 ${s.payload}`"
        >
          <rect :x="-2" :y="-2" :width="s.size + 4" :height="s.size + 4" fill="#ffffff" />
          <rect v-for="(c, idx) in s.cells" :key="idx" :x="c.x" :y="c.y" width="1" height="1" fill="#111827" />
        </svg>
        <div class="qr-meta">
          <strong class="qr-code">{{ s.code }}</strong>
          <div class="qr-name">{{ s.name }}</div>
          <div v-if="s.spec" class="qr-spec">{{ s.spec }}</div>
          <div class="qr-loc">库位：{{ s.location || '未分库位' }}</div>
        </div>
      </article>
    </div>
    <template #footer>
      <el-button @click="emit('close')">关闭</el-button>
      <el-button type="primary" :disabled="!stickers.length" @click="printLabels">打印标签（{{ stickers.length }} 张）</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.qr-hint { margin: 0 0 12px; font-size: 13px; }
.qr-sheet { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 12px; max-height: 60vh; overflow-y: auto; }
.qr-card { display: flex; align-items: center; gap: 10px; padding: 10px; border: 1px solid #cbd5e1; border-radius: 6px; background: #fff; break-inside: avoid; }
.qr-svg { width: 88px; height: 88px; flex-shrink: 0; border: 1px solid #e2e8f0; }
.qr-meta { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 3px; font-size: 12px; }
.qr-code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; color: #0f172a; }
.qr-name { font-weight: 600; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.qr-spec { color: var(--mute); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.qr-loc { margin-top: 2px; font-weight: 600; color: #0f766e; }
@media print {
  .qr-hint { display: none; }
  .qr-sheet { max-height: none; overflow: visible; grid-template-columns: repeat(3, 1fr); gap: 8px; }
}
</style>
