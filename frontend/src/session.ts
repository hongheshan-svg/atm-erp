import { ref } from 'vue'
import { clearFormDrafts } from './form-experience'
import { read, write } from './api'
import { request, resetSession, requestKey } from './utils/request'
import { localStore } from './utils/storage'
import type { Row } from './types'
export const REMEMBERED_USERNAME = 'remembered_username'
export const REMEMBER_LOGIN = 'remember_login'
export const user = ref<Row | null>(null)
export const roleLabels: Record<string, string> = {
  admin: '管理员', general_manager: '总经理', manager: '项目经理', sales_manager: '销售经理',
  purchase_manager: '采购经理', standard_purchaser: '标准采购员', custom_purchaser: '非标采购员', purchaser: '采购员（未分类）',
  mechanical_engineer: '机械工程师', electrical_engineer: '电气工程师',
  production_manager: '生产经理',
  warehouse: '仓管', finance: '财务', hr_admin: '人事行政', member: '普通成员',
}
// 采购分工：标准件、非标件各由一种采购员办理。老的“采购员”两类都能看，只保留给已有账号，不能新选。
export const BUYER_ROLES = ['purchaser', 'standard_purchaser', 'custom_purchaser']
export const roleChoices = (current: string[] = []) => Object.fromEntries(Object.entries(roleLabels).filter(([role]) => role !== 'purchaser' || current.includes(role)))
export const hasRoles = (profile: Row | null | undefined, roles: string[]) => roles.some(role => (profile?.roles ?? [profile?.role]).includes(role))
export const can = (roles: string[]) => hasRoles(user.value, roles)
export const manager = () => can(['admin', 'general_manager', 'manager'])
// 总经理拥有项目经理的全部权限且不限项目；销售单写入与合同层面操作只归管理员和总经理（后端 SALES_ADMINS）。
export const generalManager = () => can(['admin', 'general_manager'])
export const salesAdmin = generalManager
export const engineer = () => can(['mechanical_engineer', 'electrical_engineer'])
export const production = () => can(['production_manager'])
export const productionProject = (record?: Row) => manager() ? record?.can_manage_production !== false : production() && record?.can_manage_production === true
// 生产经理管理的任务类型（装配、调试、安装、售后），与后端 PRODUCTION_TASK_KINDS 同一份。
export const productionTaskKinds = ['assembly', 'test', 'install', 'service']
export const taskManager = (record: Row) => manager() ? record.can_manage !== false : production() && productionTaskKinds.includes(record.kind) && record.can_manage === true
export const timeAmender = (record: Row) => record.can_amend === true
export const taskConfirmer = (record: Row) => record.can_confirm === true
export const serviceRegistrar = (record: Row) => manager() ? (record.can_register_service ?? record.can_manage !== false) : production() && record.can_register_service === true
export const purchasing = () => can(['admin', 'general_manager', 'manager', 'purchase_manager', ...BUYER_ROLES])
/** 只能办一类采购的，返回 standard 或 custom；两类都能办的返回空。与后端 buy_kinds.limited 一致。 */
export const buyKind = () => {
  const kinds = (['standard', 'custom'] as const).filter(kind => can([`${kind}_purchaser`]))
  return kinds.length === 1 && !can(['admin', 'general_manager', 'finance', 'purchase_manager', 'purchaser']) ? kinds[0]! : ''
}
export const purchaseReader = () => purchasing() || can(['warehouse', 'finance'])
export const stockReader = () => purchaseReader() || engineer() || production()
export const materialEditor = () => purchasing() || engineer()
export const supplierWriter = () => purchasing() || can(['finance', 'hr_admin'])
export const partnerEditor = () => supplierWriter() || can(['sales_manager'])
export const bomEditor = (record?: Row) => manager() ? record?.can_edit_bom !== false : engineer() && record?.can_edit_bom === true
export const purchaseApprover = (record: Row) => can(['general_manager', 'manager', 'purchase_manager']) && (record.can_approve ?? (can(['general_manager', 'manager']) && record.can_manage !== false))
export const money = () => can(['admin', 'general_manager', 'manager', 'finance'])
// 采购合同预览：与后端 purchase_contract.preview 的 MONEY_READERS | PURCHASERS 一致；仓管可读采购单但不能预览合同。
export const contractReader = () => purchasing() || money()
export const reports = () => generalManager() || (can(['manager']) && user.value?.management_reports === true)
export const salesOnly = () => can(['sales_manager']) && !salesAdmin()
// 与后端 CUSTOMER_READERS / CUSTOMER_WRITERS 一致：采购、仓库、工程和生产岗位看不到纯客户资料。
export const customerReader = () => can(['admin', 'general_manager', 'manager', 'sales_manager', 'finance'])
export const customerWriter = () => can(['admin', 'general_manager', 'manager', 'sales_manager'])
export const operations = () => purchaseReader() || can(['member']) || engineer() || production()
// 与后端 delivery_notes.NOTE_ROLES 一致：客户送货单可看可改收货信息的岗位。
export const deliveryNoteUser = () => manager() || production() || can(['admin', 'warehouse', 'sales_manager'])
export const hrAdmin = () => can(['admin', 'hr_admin'])
export const hrApprover = () => can(['hr_admin', 'general_manager', 'manager', 'production_manager', 'sales_manager', 'purchase_manager'])
export const hrSummaryReader = () => can(['admin', 'hr_admin', 'finance']) || reports()
export const masterdataReader = () => operations() || partnerEditor()
export function canImportResource(resource: string) {
  if (resource === 'items') return materialEditor()
  if (resource === 'partners') return partnerEditor()
  if (['purchases', 'auxiliary-purchases'].includes(resource)) return purchasing()
  if (resource === 'time') return operations()
  const roles: Record<string, string[]> = {
    'bank-records': ['admin', 'finance'], 'acceptance-bills': ['admin', 'finance'], sales: ['admin', 'general_manager', 'sales_manager'],
    projects: ['admin', 'general_manager', 'manager'], tasks: ['admin', 'general_manager', 'manager', 'production_manager'], stocks: ['admin'],
    reconciliations: ['admin', 'finance'], entries: ['admin', 'finance'], payments: ['admin', 'finance'], invoices: ['admin', 'finance'],
    moves: ['admin', 'warehouse'], deliveries: ['admin', 'general_manager', 'manager'],
  }
  return !!roles[resource] && can(roles[resource]!)
}
window.addEventListener('erp-session', () => {
  clearFormDrafts()
  user.value = null
})
// 其他标签页换成另一账号登录（见 utils/request.ts 的 syncSession）：原账号的资料与暂存已随 erp-session 清掉，
// 整页载入新账号的工作台，菜单、权限和各模块缓存全部按新账号重建；原页面地址可能是新账号无权查看的单据。
window.addEventListener('erp-session-replaced', () => window.location.replace(import.meta.env.BASE_URL))
function persistRememberedUsername(username: unknown) {
  const name = String(username || '').trim()
  if (name && localStore.get(REMEMBER_LOGIN) !== '0') localStore.set(REMEMBERED_USERNAME, name)
}
export async function loadUser() {
  user.value = await read('/auth/me/')
  persistRememberedUsername(user.value?.username)
}
export async function login(username: string, password: string, remember = false) {
  resetSession()
  const payload = remember ? { username, password, remember: true } : { username, password }
  const tokens = await write('/auth/login/', payload, requestKey())
  localStore.set(REMEMBER_LOGIN, remember ? '1' : '0')
  if (remember) localStore.set(REMEMBERED_USERNAME, username.trim())
  else localStore.remove(REMEMBERED_USERNAME)
  resetSession(tokens.access, tokens.refresh)
  await loadUser()
}
export async function wecomLogin(code: string) {
  resetSession()
  const tokens = await write('/auth/wecom/callback/', { code }, requestKey())
  resetSession(tokens.access, tokens.refresh)
  await loadUser()
}
export function logout() {
  persistRememberedUsername(user.value?.username)
  const access = localStore.get('access_token')
  const refresh = localStore.get('refresh_token')
  resetSession()
  if (access || refresh) {
    void request.post(
      '/auth/logout/',
      refresh ? { refresh } : {},
      { headers: access ? { Authorization: `Bearer ${access}` } : {} },
    ).catch(() => {})
  }
}

// 收件目录：各流程本来就有录入权限的岗位，与后端 services/inbox.py 的 ROLES 一致；报销票据人人能放。
export const inboxUser = () => can(['admin', 'finance', 'general_manager', 'manager', 'sales_manager', 'purchase_manager', ...BUYER_ROLES, 'production_manager', 'mechanical_engineer', 'electrical_engineer', 'hr_admin', 'warehouse', 'member'])
