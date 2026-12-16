// 入库、领料单据填错后的反审 / 红冲：库存和流水由服务端登记反向记录，原单保留；按哪种方式办理由服务端判定。
import { read } from '../api'
import { can } from '../session'
import type { Command, Field, Row } from '../types'
import { quantityText } from '../utils/quantity'
import { reason } from './shared'

// 仓管反审本人经手的当月单据；他人的单据、跨月或已有后续业务的单据由采购审批岗位办理（服务端逐单复核）。
export const documentReverser = () => can(['admin', 'warehouse', 'general_manager', 'manager', 'purchase_manager'])
const modeLabels: Record<string, string> = { reverse: '反审', red: '红冲' }
const modeLabel = (mode: unknown) => modeLabels[String(mode)] || '冲回'
const numbered = (problems: string[]) => problems.map((text, index) => (problems.length > 1 ? `${index + 1}. ${text}` : text)).join('\n')
const whyRed = (reasons: string[]) => (reasons?.length ? `（${reasons.join('、')}）` : '')
const reasonField: Field = { ...reason, label: '原因', type: 'textarea', hint: '写清哪里填错，例如「第 2 行数量应为 5」；会留在单据和审计记录里。' }

export async function reverseSlipCommand(slip: Row): Promise<Command> {
  const path = `/business/issue-slips/${slip.id}/`
  const check = await read(`${path}reverse-check/`)
  const label = modeLabel(check.mode)
  const lines = (check.lines || []) as Row[]
  const listed = lines.slice(0, 5).map(row => `${row.item_name} ${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''} 退回${row.location}`).join('；')
  return {
    title: `${label}领料单`, subject: slip.code, path: `${path}reverse/`, submitLabel: `确认${label}`,
    fields: [reasonField],
    blocked: check.problems?.length ? numbered(check.problems) : undefined,
    notice: {
      type: 'warning',
      text: `${check.mode === 'red' ? `这张单只能红冲${whyRed(check.mode_reasons)}，反向流水记在今天，不改动以前月份的账。` : ''}将整单冲回 ${lines.length} 行：${listed}${lines.length > 5 ? ' 等' : ''}。库存、项目成本和 BOM 已领数量同步恢复，原单保留并标明「已${label}」。`,
    },
    prepare: data => ({ mode: check.mode, reason: data.reason }),
    successNote: () => `已${label}，库存已恢复。需要改正后再领的，在本单点「重新领料」。`,
  }
}

// moveId：从库存流水进入时默认勾选这一次收货；从采购单进入时由用户勾选。
export async function reverseReceiptsCommand(purchaseId: number | string, moveId?: number): Promise<Command> {
  const path = `/business/purchases/${purchaseId}/reverse-receipts/`
  const check = await read(path)
  const receipts = (check.receipts || []) as Row[]
  const ready = receipts.filter(row => !row.problems?.length)
  const stuck = receipts.filter(row => row.problems?.length)
  const describe = (row: Row) => `${row.received_date} · ${row.item_code} ${row.item_name} · ${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''} · ${row.location}`
  const own = moveId == null ? undefined : receipts.find(row => row.id === moveId)
  const command: Command = {
    title: '反审入库', subject: check.code, path, submitLabel: '确认冲回收货', fields: [],
  }
  if (moveId != null && !own) return { ...command, blocked: '这次收货已经冲回，请刷新列表。' }
  if (own?.problems?.length) return { ...command, blocked: numbered(own.problems) }
  if (!ready.length) return { ...command, blocked: receipts.length ? numbered([...new Set(stuck.flatMap(row => row.problems as string[]))]) : '本单没有可冲回的收货。' }
  const red = ready.filter(row => row.mode === 'red')
  return {
    ...command,
    fields: [
      {
        key: 'receipts', label: '要冲回的收货（按次勾选，整次冲回）', type: 'checks',
        options: ready.map(row => ({ value: row.id, label: `${describe(row)}${row.mode === 'red' ? ` · 红冲${whyRed(row.mode_reasons)}` : ''}` })),
        ...(stuck.length ? { hint: `另有 ${stuck.length} 次收货不能冲回：${stuck.slice(0, 3).map(row => `${row.item_name} ${quantityText(row.quantity)}（${row.problems[0]}）`).join('；')}` } : {}),
      },
      reasonField,
    ],
    initial: { receipts: own ? [own.id] : [] },
    notice: {
      type: 'warning',
      text: `冲回后库存减少，数量还给采购单，应付不变；采购单保持已批准，在采购单点「收货」按正确的数量、库位重新收货。采购单号选错的，冲回后到正确的采购单收货。${red.length ? '标「红冲」的反向流水记在今天，不改动以前月份的账。' : ''}单价或采购数量填错请用采购单「反审」。`,
    },
    prepare: data => {
      const chosen = new Set(((data.receipts || []) as unknown[]).map(Number))
      const picked = ready.filter(row => chosen.has(Number(row.id)))
      if (!picked.length) throw new Error('请勾选要冲回的收货。')
      return { receipts: picked.map(row => ({ id: row.id, mode: row.mode })), reason: data.reason }
    },
    successNote: result => `已冲回 ${result.count} 次收货。请到采购单「收货」按实际情况重新登记。`,
  }
}
