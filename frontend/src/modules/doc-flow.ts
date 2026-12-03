import { read } from '../api'
import { money } from '../utils/money'
import type { Command, Row } from '../types'

// 关联单据（上查 / 下查）：后端按业务表里已有的关联一次返回上游、下游分组，这里摊成一张表，能打开的单据在新窗口打开。
const base = import.meta.env.BASE_URL.replace(/\/$/, '')
export function flowRows(data: Row): Row[] {
  const lines: Row[] = []
  const push = (direction: string, groups: Row[]) => groups.forEach(group => (group.nodes as Row[]).forEach(node => lines.push({
    direction,
    group: group.title,
    label: node.label,
    link: node.link,
    status: node.status || '',
    date: node.date ? String(node.date).slice(0, 10) : '',
    amount: node.amount === null || node.amount === undefined ? '' : `¥${money(node.amount)}`,
    note: node.note || '',
  })))
  push('上游', data.upstream || [])
  push('下游', data.downstream || [])
  return lines
}
export async function flowCommand(path: string): Promise<Command> {
  const data = await read(path)
  const current = data.current || {}
  return {
    title: '关联单据', subject: data.title, path: '', readonly: true,
    notice: { type: 'info', text: `当前：${current.label}${current.status ? `（${current.status}）` : ''}。上游是本单的来源，下游是由本单产生的收货、款项、发票等单据；点「打开」在新窗口查看。没有金额权限时不显示金额和财务单据。` },
    initial: { lines: flowRows(data) },
    fields: [{ key: 'lines', label: '关联单据', type: 'rows', fields: [
      { key: 'direction', label: '方向', width: 70 },
      { key: 'group', label: '类别', width: 110 },
      { key: 'label', label: '单据', multiline: true, width: 220, href: row => (row.link ? `${base}${row.link}` : undefined), hrefLabel: () => '打开' },
      { key: 'status', label: '状态', width: 100 },
      { key: 'date', label: '日期', width: 110 },
      { key: 'amount', label: '金额', width: 120 },
      { key: 'note', label: '说明' },
    ] }],
  }
}
