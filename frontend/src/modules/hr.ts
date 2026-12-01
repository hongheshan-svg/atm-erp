import type { Column, Command, Row } from '../types'

export const hrCategories: Record<string, string> = {
  leave: '请假',
  business_trip: '出差',
  outing: '外出',
  overtime: '加班',
}

export const hrLeaveTypes: Record<string, string> = {
  annual: '年假',
  personal: '事假',
  sick: '病假',
  comp: '调休',
  marriage: '婚假',
  maternity: '产假/陪产假',
  bereavement: '丧假',
  other: '其他假期',
}

export const hrStatuses: Record<string, string> = {
  draft: '草稿',
  pending: '待审批',
  approved: '已批准',
  rejected: '已驳回',
  cancelled: '已取消',
}

export const hrHalves: Record<string, string> = {
  am: '上午',
  pm: '下午',
}

export const hrTransports: Record<string, string> = {
  train: '高铁/火车',
  flight: '飞机',
  car: '自驾/公车',
  other: '其他',
}

export function previewDays(startDate: string, startHalf: string, endDate: string, endHalf: string): string {
  if (!startDate || !endDate) return ''
  const s = Date.parse(`${startDate}T00:00:00Z`)
  const e = Date.parse(`${endDate}T00:00:00Z`)
  if (Number.isNaN(s) || Number.isNaN(e)) return ''
  const diffDays = Math.round((e - s) / 86400000)
  const slots = (diffDays + 1) * 2 - (startHalf === 'pm' ? 1 : 0) - (endHalf === 'am' ? 1 : 0)
  if (slots <= 0) return ''
  return (slots / 2).toFixed(1)
}

export function timeRangeText(row: Row): string {
  const endDate = row.effective_end_date || row.end_date
  const endHalf = row.effective_end_half || row.end_half
  if (row.category === 'overtime') {
    return row.start_date === endDate ? String(row.start_date) : `${row.start_date} 至 ${endDate}`
  }
  const sHalf = hrHalves[String(row.start_half)] || ''
  const eHalf = hrHalves[String(endHalf)] || ''
  return `${row.start_date} ${sHalf} ～ ${endDate} ${eHalf}`
}

export function durationText(row: Row): string {
  if (row.status === 'cancelled') return '0.0（已取消）'
  if (row.category === 'overtime') {
    const eff = `${row.effective_hours ?? row.duration_hours} 小时`
    return row.returned_early ? `${eff}（原 ${row.duration_hours} 小时）` : eff
  }
  const eff = `${row.effective_days ?? row.duration_days} 天`
  return row.returned_early ? `${eff}（原 ${row.duration_days} 天）` : eff
}

export function statusTone(status: string): string {
  if (status === 'approved') return 'tone-ok'
  if (status === 'pending') return 'tone-warning'
  if (status === 'rejected') return 'tone-danger'
  return 'tone-muted'
}

export const columns: Record<string, Column[]> = {
  'hr-requests': [
    { key: 'code', label: '申请编号' },
    { key: 'applicant_name', label: '申请人' },
    { key: 'category_label', label: '类型' },
    { key: 'leave_type_label', label: '假期细类' },
    { key: 'status_label', label: '状态' },
    { key: 'start_date', label: '起止时间', format: timeRangeText },
    { key: 'effective_days', label: '时长', format: durationText },
    { key: 'destination', label: '目的地' },
    { key: 'project_name', label: '关联项目', format: r => (r.project_code ? `${r.project_code} · ${r.project_name}` : '—') },
    { key: 'approver_name', label: '审批人' },
    { key: 'reason', label: '事由' },
  ],
}

export function createLabel(_resource: string) {
  return ''
}

export async function createCommand(_resource: string): Promise<Command> {
  throw new Error('请使用人力行政页面新建申请。')
}

export function actionNames(_resource: string, _row: Row): string[] {
  return []
}

export async function actionCommand(_resource: string, _row: Row, _name: string): Promise<Command> {
  throw new Error('请使用人力行政页面处理申请。')
}
