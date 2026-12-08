import * as projects from './modules/projects'
import * as bom from './modules/bom'
import * as purchases from './modules/purchases'
import * as inventory from './modules/inventory'
import * as finance from './modules/finance'
import * as masterdata from './modules/masterdata'
import * as settings from './modules/settings'
import * as documents from './modules/documents'
import * as settlement from './modules/settlement'
import * as bills from './modules/bills'
import * as hr from './modules/hr'
import { salesColumns, salesActions, salesCommand } from './modules/sales'
import { manager, can } from './session'
import type { Command, Row, Column } from './types'
export { endpoint, display } from './modules/shared'
export { bomCommand } from './modules/bom'
import { buyer } from './modules/shared'
export const permission = { buyer }
const modules = { projects, bom, purchases, inventory, finance, masterdata, settings, documents, settlement, bills, hr }
const owners: Record<string, keyof typeof modules> = {
  projects: 'projects',
  tasks: 'projects',
  deliveries: 'projects',
  time: 'projects',
  bom: 'bom',
  purchases: 'purchases',
  stocks: 'inventory',
  moves: 'inventory',
  'issue-slips': 'inventory',
  entries: 'finance',
  payments: 'finance',
  reconciliations: 'settlement',
  'bank-accounts': 'settlement',
  'bank-records': 'settlement',
  'acceptance-bills': 'bills',
  'hr-requests': 'hr',
  items: 'masterdata',
  partners: 'masterdata',
  users: 'settings',
  company: 'settings',
  codes: 'settings',
  audit: 'settings',
  documents: 'documents',
}
function definition(resource: string) {
  const module = modules[owners[resource]]
  if (!module) throw new Error('未知资源：' + resource)
  return module
}
export const columns: Record<string, Column[]> = {
  sales: salesColumns,
  ...projects.columns,
  ...bom.columns,
  ...purchases.columns,
  ...inventory.columns,
  ...finance.columns,
  ...masterdata.columns,
  ...settings.columns,
  ...documents.columns,
  ...settlement.columns,
  ...bills.columns,
  ...hr.columns,
}
export function createLabel(resource: string) {
  return resource === 'sales'
    ? (manager() || can(['sales_manager']))
      ? '新建销售'
      : ''
    : definition(resource).createLabel(resource)
}
export function createCommand(resource: string, projectId?: number): Promise<Command> {
  return resource === 'sales'
    ? salesCommand()
    : definition(resource).createCommand(resource, projectId)
}
export function actionNames(resource: string, row: Row) {
  return resource === 'sales' ? salesActions(row) : definition(resource).actionNames(resource, row)
}
// 列表加载后按资源补充附加信息（如银行流水的匹配建议），不影响列表接口本身的查询次数；失败时原样返回。
export async function enrichRows(resource: string, rows: Row[]): Promise<Row[]> {
  const module = owners[resource] ? (modules[owners[resource]] as { enrichRows?: (resource: string, rows: Row[]) => Promise<Row[]> }) : undefined
  if (!module?.enrichRows) return rows
  try { return await module.enrichRows(resource, rows) } catch { return rows }
}
export function actionCommand(resource: string, row: Row, name: string): Promise<Command> {
  return resource === 'sales'
    ? salesCommand(row, name)
    : definition(resource).actionCommand(resource, row, name)
}
