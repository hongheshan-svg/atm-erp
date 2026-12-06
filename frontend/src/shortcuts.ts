import type { Router } from 'vue-router'
import { navigation } from './navigation'

// 键盘优先：全局快捷键集中登记，「?」打开的帮助表与这里同一份清单。
export const goKeys: Record<string, string> = { w: 'workbench', s: 'sales', x: 'projects', b: 'bom', p: 'purchases', i: 'inventory', f: 'finance', h: 'hr', m: 'masterdata' }
export const shortcutGroups = [
  { title: '全局', items: [['⌘K / Ctrl+K', '全局检索'], ['?', '显示快捷键'], ['/', '聚焦当前列表的搜索框'], ['G 然后 W/S/X/B/P/I/F/H/M', '跳到 工作台/销售/项目/BOM/采购/库存/收付款/人力/基础资料']] },
  { title: '列表', items: [['↑ ↓ 或 J K', '上下移动当前行'], ['Enter', '打开当前行'], ['Shift+Enter', '在单据页打开（采购、销售）']] },
  { title: '表单与对话框', items: [['⌘Enter / Ctrl+Enter', '提交'], ['Esc', '关闭（有未保存内容会先确认）']] },
]

export function typing(event: KeyboardEvent) {
  const target = event.target as HTMLElement | null
  if (!target) return false
  return target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName) || Boolean(target.closest('.el-select, .el-input, [role="combobox"]'))
}
// 有弹窗、抽屉、下拉打开时，列表级快捷键让给它们。
export function overlayOpen() {
  return Array.from(document.querySelectorAll<HTMLElement>('.el-overlay, .el-popper[aria-hidden="false"]')).some(node => node.offsetParent !== null || getComputedStyle(node).display !== 'none' && node.getClientRects().length > 0)
}

let pendingGo = 0
export function handleGlobalKey(event: KeyboardEvent, router: Router, open: { search: () => void; help: () => void }) {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); open.search(); return }
  if (event.metaKey || event.ctrlKey || event.altKey || typing(event) || overlayOpen()) return
  if (event.key === '?') { event.preventDefault(); open.help(); return }
  if (event.key === '/') {
    const input = document.querySelector<HTMLInputElement>('.resource-list:not([hidden]) .resource-search input[type="search"]')
    if (input && input.offsetParent !== null) { event.preventDefault(); input.focus(); input.select() }
    return
  }
  const key = event.key.toLowerCase()
  if (pendingGo && Date.now() - pendingGo < 1200 && goKeys[key]) {
    pendingGo = 0
    const target = goKeys[key]
    if (navigation().some(item => item.key === target)) { event.preventDefault(); void router.push(`/${target}`) }
    return
  }
  pendingGo = key === 'g' ? Date.now() : 0
}
