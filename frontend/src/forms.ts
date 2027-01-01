import type { Field, Row } from './types'
import { fromScaled, QUANTITY_SCALE, toScaled } from './utils/decimal'
export function applicableFields(fields: Field[], data: Row): Field[] {
  return fields.filter(field => !field.visibleWhen || field.visibleWhen(data))
    .map(field => field.requiredWhen ? { ...field, optional: !field.requiredWhen(data) } : field)
}
export function defaults(fields: Field[], initial: Row = {}): Row {
  return Object.fromEntries(
    fields.map((f) => [
      f.key,
      initial[f.key] ??
        f.initial ??
        (f.type === 'rows'
          ? [defaults(f.fields!)]
          : f.type === 'multi' || f.type === 'checks'
            ? []
            : f.type === 'boolean'
              ? true
              : ''),
    ]),
  )
}
export function payload(fields: Field[], data: Row): Row {
  return Object.fromEntries(
    applicableFields(fields, data)
      .filter((f) => !f.displayOnly && !(f.optional && (data[f.key] === '' || data[f.key] == null)))
      .map((f) => [
        f.key,
        f.type === 'rows' ? data[f.key].map((r: Row) => payload(f.fields!, r)) : data[f.key],
      ]),
  )
}
export type FieldIssue = { path: string; label: string; message: string }
export function fieldIssues(fields: Field[], data: Row, prefix = '', path = ''): FieldIssue[] {
  const issues: FieldIssue[] = []
  for (const field of applicableFields(fields, data)) {
    if (field.hidden || field.displayOnly || (field.readonly && field.type !== 'rows')) continue
    const value = data[field.key]
    const label = `${prefix}${field.label}`
    const key = path ? `${path}.${field.key}` : field.key
    const add = (message: string) => issues.push({ path: key, label, message })
    if (field.type === 'rows') {
      if (!Array.isArray(value)) add(`${label}明细格式无效。`)
      else value.forEach((row, i) => issues.push(...fieldIssues(field.fields || [], row, `${label}第 ${i + 1} 行 · `, `${key}.${i}`)))
      continue
    }
    if (value === '' || value == null || (typeof value === 'string' && !value.trim()) || (Array.isArray(value) && !value.length)) {
      if (!field.optional) add(`请填写${label}。`)
      continue
    }
    if (field.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(String(value))) { add(`${label}请按年-月-日填写，例如2026-10-21。`); continue }
    if (!field.numeric) continue
    const { scale, signed, min, max } = field.numeric
    const text = String(value).trim()
    const pattern = new RegExp(`^${signed ? '-?' : ''}\\d+${scale ? `(\\.\\d{1,${scale}})?` : ''}$`)
    if (!pattern.test(text)) { add(`${label}请填写${signed ? '' : '非负'}${scale ? `数字，最多 ${scale} 位小数` : '整数'}，不要带单位、千分位或科学计数法。`); continue }
    // 已按格式校验，换算不会失败；上下限是代码里的常量，位数不超过 scale。
    const number = toScaled(text, scale) ?? 0n
    const bound = (limit: number) => toScaled(limit, scale, { excess: 'truncate' }) ?? 0n
    if (min != null && number < bound(min)) add(`${label}不能小于 ${min}。`)
    if (max != null && number > bound(max)) add(`${label}不能大于 ${max}。`)
  }
  return issues
}
export function validateFields(fields: Field[], data: Row, prefix = ''): void {
  const first = fieldIssues(fields, data, prefix)[0]
  if (first) throw new Error(first.message)
}
// Business dates follow the backend TIME_ZONE, regardless of the browser's timezone.
const businessDateFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
})
export const today = (now = new Date()) => {
  const parts = Object.fromEntries(businessDateFormatter.formatToParts(now).map(({ type, value }) => [type, value]))
  return `${parts.year}-${parts.month}-${parts.day}`
}
// 数量差额（三位小数，多余位数截断）：第一个值依次减去其余各值，空串按 0。
export function decimalDifference(...values: string[]): string {
  const scaled = (v: string) => {
    const n = toScaled(v.trim() || '0', QUANTITY_SCALE, { excess: 'truncate' })
    if (n == null) throw new Error(`无法识别的数量：${v}`)
    return n
  }
  return fromScaled(values.slice(1).reduce((n, v) => n - scaled(v), scaled(values[0] || '0')), QUANTITY_SCALE)
}
