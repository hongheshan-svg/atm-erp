import { all, read } from '../api'
import type { Column, Command, Field, Row } from '../types'
import { C, date, finance, optionalReason, projectLink, reason, remote, select, t } from './shared'
import { money } from '../utils/money'
import { today } from '../forms'
import { confirmSuggestionsCommand, enrichSuggestions, suggestionColumn } from './settlement'

const billTypeOptions = [
  { value: 'bank_acceptance', label: '银行承兑' },
  { value: 'commercial_acceptance', label: '商业承兑' },
]
const directionOptions = [
  { value: 'in', label: '收票' },
  { value: 'out', label: '付票' },
]
const billTypeLabels: Record<string, string> = {
  bank_acceptance: '银行承兑',
  commercial_acceptance: '商业承兑',
}
const directionLabels: Record<string, string> = {
  in: '收票',
  out: '付票',
}

export const columns: Record<string, Column[]> = {
  'acceptance-bills': [
    C('trade_date', '交易日期'),
    { key: 'bill_type', label: '票据种类', format: r => String(r.bill_type_label || billTypeLabels[String(r.bill_type)] || r.bill_type || '') },
    { key: 'direction', label: '收付方向', format: r => String(r.direction_label || directionLabels[String(r.direction)] || r.direction || '') },
    C('bill_no', '票据包号码'),
    { key: 'sub_range', label: '子票区间', format: r => String(r.sub_range || '—') },
    C('counterparty', '交易对手'),
    { key: 'project_name', label: '项目', format: r => String(r.project_name || '未指定'), link: projectLink },
    { key: 'amount', label: '交易金额', format: r => money(r.amount) },
    { key: 'remaining_amount', label: '待核销金额', format: r => money(r.remaining_amount) },
    { key: 'maturity_date', label: '到期日', format: r => String(r.maturity_date || '—') },
    { key: 'redemptions', label: '银行兑付', format: r => r.redemptions?.length ? money(r.redemptions.reduce((n: number, m: Row) => n + Number(m.amount), 0)) : '—' },
    { key: 'acceptor', label: '承兑行 / 人', format: r => String(r.acceptor || '—') },
    {
      key: 'void_reason',
      label: '状态',
      format: r => r.void_reason ? '已作废' : Number(r.remaining_amount) === 0 ? '已核销' : r.direction === 'in' ? '待认领' : '待核销',
    },
    suggestionColumn,
  ],
}

// 收票对客户合同、付票对供应商采购单的建议，由财务确认后才入账。
export const enrichRows = (_resource: string, rows: Row[]) => enrichSuggestions('acceptance-bills', rows)

export const createLabel = (resource: string) => (resource === 'acceptance-bills' && finance() ? '登记承兑汇票' : '')

export async function createCommand(_resource: string, projectId?: number): Promise<Command> {
  const accounts = finance() ? ((await all('/business/bank-accounts/', { is_active: true })) as Row[]) : []
  const accountField: Field = {
    ...t('account', '本方账号', true),
    ...(accounts.length ? { suggestions: accounts.map(a => String(a.account)), hint: `已登记：${accounts.map(a => a.label).join('；')}` } : {}),
  }
  return {
    title: '登记承兑汇票',
    path: '/business/acceptance-bills/',
    fields: [
      { key: 'bill_type', label: '票据种类', type: 'select', options: billTypeOptions },
      { key: 'direction', label: '收付方向', type: 'select', options: directionOptions },
      t('bill_no', '票据包号码'),
      t('sub_range', '子票区间', true),
      t('amount', '交易金额（元）'),
      date('trade_date', '交易日期'),
      t('counterparty', '交易对手'),
      date('issue_date', '出票日期', true),
      date('maturity_date', '到期日期', true),
      t('drawer', '出票人全称', true),
      t('acceptor', '承兑行 / 人全称', true),
      t('payee', '收款人全称', true),
      accountField,
      t('business_type', '业务类型', true),
      remote('project', '已知项目（不确定可留空）', '/business/projects/', { optional: true }),
      t('note', '备注', true),
    ],
    initial: {
      bill_type: 'bank_acceptance',
      direction: 'in',
      trade_date: today(),
      ...(projectId ? { project: projectId } : {}),
    },
    notice: {
      type: 'info',
      text: '按实际收票或付票登记，不直接改变项目余额；登记或导入后通过「认领到账」「批量核销多笔应付」或「匹配已有收付款」核销到具体款项。',
    },
  }
}

const untouched = (r: Row) => !r.void_reason && !r.redemptions?.length && Number(r.remaining_amount) === Number(r.amount)

export function actionNames(_resource: string, r: Row): string[] {
  if (!finance()) return []
  return [
    '查看票据明细',
    ...(r.suggestion?.action ? ['确认匹配建议'] : []),
    ...(untouched(r) ? ['调整归属项目'] : []),
    ...(!r.void_reason ? [
      ...(r.direction === 'in' && r.maturity_date && r.maturity_date <= today() ? ['关联到期兑付'] : []),
      ...(r.direction === 'in' ? ['登记背书', '关联已有背书'] : []),
      ...(Number(r.remaining_amount) > 0 ? [
        ...(r.direction === 'in' ? ['认领到账'] : ['批量核销多笔应付']),
        '匹配已有收付款',
      ] : []),
      ...((r.matches || []).some((m: Row) => !m.reversal_of && !m.reversal__id) ? ['撤销票据核销'] : []),
      ...(untouched(r) ? ['作废误录票据'] : []),
    ] : []),
  ]
}

export async function actionCommand(_resource: string, r: Row, name: string): Promise<Command> {
  const path = `/business/acceptance-bills/${r.id}/`
  const billLabel = `${r.bill_type_label || billTypeLabels[String(r.bill_type)] || ''} · ${r.direction_label || directionLabels[String(r.direction)] || ''}`

  if (name === '关联已有背书') {
    const { rows } = await read(path + 'endorse/')
    return {
      title: name, subject: r.reference_code || r.bill_no, path: path + 'endorse/',
      blocked: rows.length ? undefined : '该票号没有尚未关联的历史付票。请先核对付票明细。',
      fields: [select('outgoing', '原付票', rows.map((o: Row) => ({ value: o.id, label: [o.trade_date, o.counterparty, o.sub_range, money(o.amount) + ' 元'].filter(Boolean).join(' · ') }))), reason],
      notice: { type: 'info', text: '按银行回单核实子票区间。仅补原收票与付票之间的关联，已扣除的背书金额不会再次扣减。' },
    }
  }
  if (name === '关联到期兑付' || name === '登记背书') {
    const { available } = await read(`${path}redeem/`)
    const redeem = name === '关联到期兑付'
    const base = { title: name, subject: `${r.reference_code || r.bill_no} · 可用上限 ${money(available)} 元`, path: path + (redeem ? 'redeem/' : 'endorse/') }
    if (!(Number(available) > 0)) return { ...base, fields: [], blocked: '暂无可用额度。请先用「关联已有背书」核实同票号历史付票，再检查银行兑付记录。' }
    const amount: Field = { key: 'amount', label: '本次金额（元）', numeric: { scale: 2, min: 0.01, max: Number(available) } }
    return {
      ...base,
      fields: redeem ? [
        remote('bank', '兑付银行流水', '/business/bank-records/', {
          remoteParams: { state: 'open' },
          remoteFilter: b => Number(b.amount) > 0 && b.date >= r.maturity_date && (!b.project || b.project === r.project),
          remoteLabel: b => `${b.date} · ${b.reference} · ${b.counterparty} · 待核销 ${money(b.remaining_amount)} 元`,
        }), amount, reason,
      ] : [date('trade_date', '实际背书日期'), t('counterparty', '被背书人'), t('sub_range', '转出子票区间', true), amount, remote('project', '付款所属项目', '/business/projects/', { optional: true }), reason],
      initial: redeem ? {} : { trade_date: today() },
      notice: { type: 'warning', text: redeem
        ? '请核实原票号和银行回单。仅扣减在手票额及流水待匹配额，客户应收仍按收票核销。误配可到银行流水撤销匹配。'
        : '按实际凭据登记同票号付票。已导入的背书请直接在付票行核销应付，勿再次登记。' },
    }
  }

  if (name === '查看票据明细') {
    const facts = [
      ['票据种类', r.bill_type_label || billTypeLabels[String(r.bill_type)] || ''],
      ['收付方向', r.direction_label || directionLabels[String(r.direction)] || ''],
      ['票据包号码', r.bill_no],
      ['子票区间', r.sub_range || '—'],
      ...(r.endorsed_from ? [['原收票记录', '#' + r.endorsed_from]] : []),
      ['交易金额', money(r.amount)],
      ['待核销金额', money(r.remaining_amount)],
      ['交易日期', r.trade_date],
      ...(r.redemptions || []).map((m: Row) => ['兑付银行流水', `${m.date} · ${m.reference} · ${money(m.amount)} 元`]),
      ['出票日期', r.issue_date || '—'],
      ['到期日期', r.maturity_date || '—'],
      ['交易对手', r.counterparty],
      ['出票人全称', r.drawer || '—'],
      ['承兑行 / 人全称', r.acceptor || '—'],
      ['收款人全称', r.payee || '—'],
      ['本方账号', r.account || '—'],
      ['业务类型', r.business_type || '—'],
      ['归属项目', r.project_name || '未指定'],
      ['备注', r.note || '—'],
      ...(r.void_reason ? [['作废原因', r.void_reason]] : []),
    ].map(([label, value]) => ({ label, value }))
    const fields: Field[] = [
      { key: 'facts', label: '票据信息', type: 'rows', fields: [t('label', '字段'), t('value', '内容')] },
      {
        key: 'lines',
        label: '核销与撤销历史',
        type: 'rows',
        fields: [
          t('id', '记录ID'),
          t('payment_id', '收付流水ID'),
          t('payment__entry__title', '核销款项'),
          t('amount', '核销金额'),
          t('reason', '原因'),
          t('reversal_of', '撤销原核销'),
        ],
      },
    ]
    const initial: Row = { facts, lines: r.matches || [] }
    if (r.source?.file) {
      fields.splice(1, 0, { key: 'sourceFacts', label: '导入来源信息', type: 'rows', fields: [t('label', '字段'), t('value', '内容')] })
      initial.sourceFacts = Object.entries({
        原文件: r.source.file,
        原文件行号: r.source.row,
        导入方式: r.source.mode === 'bank_raw' ? '银行原始电票表' : '标准模板',
        机构名称: r.source.org_name,
        操作类型: r.source.operation_type,
        业务类型: r.source.business_type,
        处理结果: r.source.process_result,
        签收操作: r.source.operation_action,
        票据历史状态: r.source.history_status,
      })
        .filter(([, value]) => value !== undefined && value !== '')
        .map(([label, value]) => ({ label, value }))
    }
    return { title: name, subject: `${billLabel} · ${r.bill_no}`, path: '', readonly: true, initial, fields }
  }

  if (name === '确认匹配建议') return confirmSuggestionsCommand('acceptance-bills', r)

  if (name === '调整归属项目') {
    return {
      title: name,
      subject: `${r.trade_date} · ${money(r.amount)} · ${r.counterparty}`,
      path: `${path}set-project/`,
      notice: { type: 'info', text: '可为未核销的承兑汇票指定归属项目，或留空放回全局待核销列表。' },
      fields: [remote('project', '归属项目（留空表示清空）', '/business/projects/', { optional: true }), optionalReason(undefined, '选填；不填按「调整归属项目」记录')],
      initial: { project: r.project || '' },
      prepare: (data: Row) => ({ project: data.project || null, ...(data.reason ? { reason: data.reason } : {}) }),
    }
  }

  if (name === '作废误录票据') {
    return { title: name, subject: `${billLabel} · ${r.bill_no}`, path: `${path}void/`, fields: [reason], notice: { type: 'warning', text: '作废后原票据保留在历史记录中，不能再用于认领或核销。' } }
  }

  if (name === '撤销票据核销') {
    return {
      title: name,
      subject: `${billLabel} · ${r.bill_no}`,
      path: `${path}unmatch/`,
      fields: [
        {
          key: 'match',
          label: '原核销记录',
          type: 'select',
          options: ((r.matches || []) as Row[])
            .filter(m => !m.reversal_of && !m.reversal__id)
            .map(m => ({ value: m.id, label: `流水 ${m.payment_id} · ${m.payment__entry__title || ''} · ${money(m.amount)}` })),
        },
        reason,
      ],
      notice: { type: 'info', text: '仅撤销票据核销并恢复票据待核销余额，不自动冲销原收付款流水。' },
    }
  }

  if (name === '批量核销多笔应付') {
    const recs = await all('/business/reconciliations/', {
      status: 'confirmed',
      ...(r.project ? { entry__project: r.project } : {}),
    })
    const eligible = recs.filter(s => s.valid && Number(s.remaining_amount) > 0 && s.kind !== 'refund')
    return {
      title: '付票批量核销多笔应付',
      subject: `${billLabel} · ${r.counterparty || ''} · 待核销 ¥${money(r.remaining_amount)}`,
      path: `${path}batch-match/`,
      submitLabel: '确认批量付款并核销',
      blocked: eligible.length ? undefined : '当前没有可用的已确认应付对账单；请先在「付款与退款对账」或「供应商月度对账」中确认对账单。',
      notice: {
        type: 'info',
        text: `本笔付票剩余可核销 ¥${money(r.remaining_amount)}。仅填写本次需要核销的应付对账单金额（留空或填 0 的行不核销）；提交后在同一事务内自动生成结算方式为「${r.bill_type_label || billTypeLabels[String(r.bill_type)]}」的付款流水并全部核销至本票据。`,
      },
      fields: [
        {
          key: 'items',
          label: '已确认应付对账单（填写本次核销金额，留空不选）',
          type: 'rows',
          readonly: true,
          compact: true,
          fields: [
            { key: 'reconciliation', label: 'ID', hidden: true },
            { key: 'label', label: '对账单 / 项目 / 款项', readonly: true, displayOnly: true },
            { key: 'remaining', label: '可核销额度', readonly: true, displayOnly: true },
            { key: 'amount', label: '本次核销金额（元）', optional: true, placeholder: '留空不核销' },
          ],
        },
        optionalReason(undefined, '选填；不填按「承兑汇票批量核销应付」记录'),
      ],
      initial: {
        items: eligible.map(s => ({
          reconciliation: s.id,
          label: `${s.code} · ${s.project_name || ''} · ${s.entry_title || ''}`,
          remaining: money(s.remaining_amount),
          amount: '',
        })),
      },
      prepare: data => {
        const picked = ((data.items || []) as Row[]).filter(row => Number(row.amount || 0) > 0)
        if (!picked.length) throw new Error('请至少在一行填写大于 0 的本次核销金额。')
        return {
          items: picked.map(row => ({ reconciliation: row.reconciliation, amount: String(row.amount).trim() })),
          ...(data.reason ? { reason: data.reason } : {}),
        }
      },
    }
  }

  if (name === '匹配已有收付款') {
    const payments = await all('/business/payments/', {
      method: r.bill_type,
      ...(r.project ? { entry__project: r.project } : {}),
    })
    const expectedSign = r.direction === 'in' ? 1 : -1
    const candidates = payments.filter(
      p => !p.reversal_of && !p.reversed_by && !p.bank_matched && !p.bill_matched && Number(p.cash_amount) * expectedSign > 0 && Math.abs(Number(p.amount)) <= Number(r.remaining_amount),
    )
    return {
      title: name,
      subject: `${billLabel} · ${r.counterparty || ''} · 待核销 ¥${money(r.remaining_amount)}`,
      path: `${path}match/`,
      fields: [
        {
          key: 'payment',
          label: '已有收付款流水',
          type: 'select',
          options: candidates.map(p => ({ value: p.id, label: `${p.id} · ${p.entry_title} · ${money(p.amount)} · ${p.date}` })),
        },
        optionalReason(undefined, '选填；不填按「匹配承兑汇票」记录'),
      ],
      notice: {
        type: 'info',
        text: `仅列出结算方式为「${r.bill_type_label || billTypeLabels[String(r.bill_type)]}」、方向一致且尚未匹配的收付款流水；匹配不会重复新增收付款。`,
      },
    }
  }

  const entries = await all('/business/entries/', { unsettled: 'true', ...(r.project ? { project: r.project } : {}) })
  const statements = await all('/business/reconciliations/', {
    status: 'confirmed',
    kind: 'refund',
    ...(r.project ? { entry__project: r.project } : {}),
  })
  return {
    title: name,
    subject: `${billLabel} · ${r.counterparty || ''} · 待认领 ¥${money(r.remaining_amount)}`,
    path: `${path}allocate/`,
    fields: [
      {
        key: 'entry',
        label: '认领款项',
        type: 'select',
        options: entries
          .filter(e => (e.kind === 'receivable' ? Number(e.balance) > 0 : Number(e.balance) < 0))
          .map(e => ({ value: e.id, label: `${e.project_name} · ${e.title} · 待结 ${money(e.balance)}` })),
      },
      t('amount', '认领金额（元）'),
      {
        key: 'reconciliation',
        label: '供应商退款对账（客户收票可不选）',
        type: 'select',
        optional: true,
        options: statements
          .filter(s => s.valid && Number(s.remaining_amount) > 0)
          .map(s => ({ value: s.id, label: `${s.code} · ${s.entry_title} · ${money(s.remaining_amount)}` })),
      },
      optionalReason(undefined, '选填；不填按「认领承兑汇票」记录'),
    ],
    initial: { amount: r.remaining_amount },
    notice: {
      type: 'info',
      text: `认领会生成结算方式为「${r.bill_type_label || billTypeLabels[String(r.bill_type)]}」的收款流水并核销到本票据。已经登记过收付款的请使用「匹配已有收付款」，避免重复入账。`,
    },
  }
}
