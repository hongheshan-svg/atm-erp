import { expect, it } from 'vitest'
import { columns, endpoint } from '../business'
import fields from './fields.json'

// fields.json 由 scripts/ci/api_fields.py 从后端序列化器生成（checks 阶段核对最新）。
// 列表列名必须是接口真实返回的字段；带 format 的列可以按其他字段计算显示，不要求同名字段。
it('列表列名与后端序列化器字段一致', () => {
  const table = fields as Record<string, string[]>
  const problems: string[] = []
  let checked = 0
  for (const [resource, list] of Object.entries(columns)) {
    const known = table[endpoint(resource)]
    if (!known) continue
    checked++
    for (const column of list) {
      if (!column.format && !known.includes(column.key)) problems.push(`${resource}.${column.key}`)
    }
  }
  expect(checked).toBeGreaterThan(10)
  expect(problems).toEqual([])
})
