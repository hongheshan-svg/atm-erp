// 入库、领料单据填错后的反审 / 红冲：库存和流水由服务端登记反向记录，原单保留；按哪种方式办理由服务端判定。
import { read } from '../api'
import { can } from '../session'
import type { Command, Field, Row } from '../types'
import { quantityText } from '../utils/quantity'
import { reason, warehouse } from './shared'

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

const receiptLabel = (row: Row) => `${row.received_date} · ${row.item_code} ${row.item_name} · ${quantityText(row.quantity)}${row.unit ? ` ${row.unit}` : ''} · ${row.location}`
const receiptMode = (row: Row) => row.mode === 'red' ? ` · 红冲${whyRed(row.mode_reasons)}` : ''

export async function requestReversalCommand(id: number | string, whole = false, moveId?: number): Promise<Command> {
  const path = `/business/purchases/${id}/`
  const check = await read(whole ? path : `${path}reverse-receipts/`)
  const receipts = (check.receipts || []) as Row[]
  const fields: Field[] = whole ? [] : [{
    key: 'receipts', label: '选择需要冲回的入库明细', type: 'checks',
    options: receipts.map(row => ({ value: row.id, label: receiptLabel(row) + receiptMode(row) })),
  }]
  return {
    title: whole ? '申请整单反审' : '申请反审入库', subject: check.code, path: `${path}request-reversal/`,
    submitLabel: '提交反审申请', fields: [...fields, { ...reasonField, label: '申请原因' }],
    initial: { receipts: moveId == null ? [] : [moveId] },
    blocked: !whole && !receipts.length ? '本单没有可冲回的收货。' : undefined,
    notice: { type: 'warning', text: whole
      ? '尚未提交。填写原因并提交后，经理才能看到待反审。批准后将冲回全部收货、作废应付，采购单退回草稿。只改收货请选「申请反审入库」。'
      : '尚未提交。勾选入库明细并填写原因，提交后经理才能看到待反审。仅冲回选中入库，保留采购单和应付。跨月按红冲办理。' },
    prepare: data => {
      if (!whole && !data.receipts?.length) throw new Error('请勾选需要冲回的入库明细。')
      return { kind: whole ? 'order' : 'receipt', receipts: whole ? [] : data.receipts, reason: data.reason }
    },
    successNote: () => `${check.code} 已提交，采购经理可在工作台或采购「待反审」中处理。库存尚未变动。`,
  }
}

export function reviewCommand(id: number | string, pending: Row, command: Command): Command {
  const summary = `${pending.requested_by}申请${pending.kind === 'order' ? '整单反审' : '冲回入库'}：${pending.reason}。`
  return {
    ...command, title: '处理反审申请',
    notice: { type: 'warning', text: summary + (command.notice?.text || '') },
    prepare: data => ({ ...(command.prepare?.(data) || data), request_id: pending.id }),
    alternatives: [{
      label: '驳回申请', open: async () => ({
        title: '驳回反审申请', subject: command.subject, path: `/business/purchases/${id}/reject-reversal/`,
        notice: { type: 'info', text: summary + '驳回后原单和库存保持不变。' },
        fields: [{ ...reasonField, label: '驳回原因' }], submitLabel: '确认驳回',
        prepare: data => ({ request_id: pending.id, reason: data.reason }),
      }),
    }],
  }
}

// moveId：从库存流水进入时默认勾选这一次收货；从采购单进入时由用户勾选。
export async function reverseReceiptsCommand(purchaseId: number | string, moveId?: number, pending?: Row): Promise<Command> {
  const path = `/business/purchases/${purchaseId}/reverse-receipts/`
  const check = await read(path)
  const receipts = (check.receipts || []) as Row[]
  const selected = pending ? receipts.filter(row => pending.receipts.includes(row.id)) : receipts
  const ready = selected.filter(row => !row.problems?.length)
  const stuck = selected.filter(row => row.problems?.length)
  const describe = receiptLabel
  const own = moveId == null ? undefined : receipts.find(row => row.id === moveId)
  const command: Command = {
    title: '反审入库', subject: check.code, path, submitLabel: '确认冲回收货', fields: [],
  }
  if (moveId != null && !own) return { ...command, blocked: '这次收货已经冲回，请刷新列表。' }
  if (pending && (selected.length !== pending.receipts.length || stuck.length)) {
    return { ...command, blocked: stuck.length ? numbered([...new Set(stuck.flatMap(row => row.problems as string[]))]) : '申请中的收货已变化，请驳回后重新申请。' }
  }
  if (!pending && warehouse() && receipts.length) command.alternatives = [{
    label: '申请反审入库', open: () => requestReversalCommand(purchaseId, false, moveId),
  }]
  if (own?.problems?.length) return { ...command, blocked: numbered([...(own.mode_reasons || []), ...own.problems]) }
  if (!ready.length) {
    const reasons = stuck.flatMap(row => [...(row.mode_reasons || []), ...row.problems])
    const guidance = command.alternatives ? '\n尚未发出申请。请点「申请反审入库」，勾选明细并提交。' : ''
    return { ...command, blocked: receipts.length ? numbered([...new Set<string>(reasons)]) + guidance : '本单没有可冲回的收货。' }
  }
  const red = ready.filter(row => row.mode === 'red')
  return {
    ...command,
    submitLabel: red.length && red.length === ready.length ? '确认红冲入库' : command.submitLabel,
    fields: [
      {
        key: 'receipts', label: pending ? '申请冲回的入库明细' : '要冲回的收货（按次勾选，整次冲回）', type: 'checks', readonly: !!pending,
        options: ready.map(row => ({ value: row.id, label: describe(row) + receiptMode(row) })),
        ...(stuck.length ? { hint: `另有 ${stuck.length} 次收货不能冲回：${stuck.slice(0, 3).map(row => `${row.item_name} ${quantityText(row.quantity)}（${row.problems[0]}）`).join('；')}` } : {}),
      },
      reasonField,
    ],
    initial: { receipts: pending?.receipts ?? (own ? [own.id] : []) },
    notice: {
      type: 'warning',
      text: `冲回后库存减少，数量还给采购单，应付不变；采购单保持已批准，在采购单点「收货」按正确的数量、库位重新收货。采购单号选错的，冲回后到正确的采购单收货。${red.length ? '标「红冲」的反向流水记在今天，不改动以前月份的账。' : ''}单价或采购数量填错请用采购单「反审」。`,
    },
    prepare: data => {
      const chosen = new Set(((pending?.receipts || data.receipts || []) as unknown[]).map(Number))
      const picked = ready.filter(row => chosen.has(Number(row.id)))
      if (!picked.length) throw new Error('请勾选要冲回的收货。')
      return { receipts: picked.map(row => ({ id: row.id, mode: row.mode })), reason: data.reason }
    },
    successNote: result => `已冲回 ${result.count} 次收货。请到采购单「收货」按实际情况重新登记。`,
  }
}
