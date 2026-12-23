import { fromScaled, MONEY_SCALE, toScaled } from './decimal'
import type { Row } from '../types'

export const cents = (value: unknown): bigint => toScaled(value === '' || value == null ? '0' : String(value).trim(), MONEY_SCALE) ?? 0n
export const yuan = (value: bigint) => fromScaled(value, MONEY_SCALE)
export const sum = (values: unknown[]) => values.reduce<bigint>((total, value) => total + cents(value), 0n)

/** 按到期先后把本次付款合计分到各采购单；没有到期日的排最后。返回「对账单 → 金额」。 */
export function allocate(orders: Row[], total: bigint): Record<string, string> {
  const slots = orders.flatMap((order, index) => (order.due as Row[]).map(slot => ({ id: String(order.reconciliation), index, date: String(slot.due_date || '9999-12-31'), amount: cents(slot.amount) })))
    .sort((a, b) => a.date.localeCompare(b.date) || a.index - b.index)
  const result: Record<string, bigint> = {}
  let left = total
  for (const slot of slots) {
    const part = left < slot.amount ? left : slot.amount
    if (part <= 0n) continue
    result[slot.id] = (result[slot.id] || 0n) + part
    left -= part
  }
  return Object.fromEntries(orders.map(order => [String(order.reconciliation), yuan(result[String(order.reconciliation)] || 0n)]))
}

/** 提交时采购单按最早到期日排序，服务端依次填入各付款方式。 */
export const firstDue = (order: Row) => String((order.due as Row[])[0]?.due_date || '')
export const byDue = (orders: Row[]) => [...orders].sort((a, b) => (firstDue(a) || '9999').localeCompare(firstDue(b) || '9999'))
