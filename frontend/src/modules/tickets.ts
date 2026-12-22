import type { Row } from '../types'
import { fromScaled, toScaled } from '../utils/decimal'
import { money } from '../utils/money'

// 把识别出的几张票合成一张报销单：报过的和重复的不计入金额，读不清的写进提示由本人核对。
export function claimFromTickets(tickets: Row[]): { initial: Row; warnings: string[] } {
  const seen = new Set<string>()
  const warnings: string[] = []
  const used: Row[] = []
  tickets.forEach((ticket, index) => {
    const label = `第 ${index + 1} 张（${ticket.content || ticket.kind || '票据'}）`
    if (ticket.number && seen.has(ticket.number)) { warnings.push(`${label}：和前面的票是同一张，没有重复计入`); return }
    if (ticket.number) seen.add(ticket.number)
    if (ticket.warnings?.length) warnings.push(`${label}：${ticket.warnings.join('；')}${ticket.duplicate ? '，没有计入金额' : ''}`)
    if (!ticket.duplicate) used.push(ticket)
  })
  const cents = (row: Row) => toScaled(row.amount || '0', 2) ?? 0n
  const largest = used.reduce<Row | null>((best, row) => !best || cents(row) > cents(best) ? row : best, null)
  const total = used.reduce((sum, row) => sum + cents(row), 0n)
  const first = largest?.content || largest?.kind || ''
  return {
    warnings,
    initial: {
      category: largest?.category || 'travel',
      ...(used.some(row => row.date) ? { expense_date: used.map(row => row.date).filter(Boolean).sort()[0] } : {}),
      amount: total > 0n ? fromScaled(total, 2) : '',
      title: (used.length > 1 ? `${first}等 ${used.length} 张票据` : first).slice(0, 150),
      detail: used.map((row, index) => [
        `${index + 1}. ${row.date || '日期不清'}`, row.kind, row.seller, row.content, row.amount ? `¥${money(row.amount)}` : '金额不清', row.number && `发票号码 ${row.number}`,
      ].filter(Boolean).join(' ')).join('\n').slice(0, 2000),
    },
  }
}
