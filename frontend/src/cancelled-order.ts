import { ElMessageBox } from 'element-plus'
import type { Row } from './types'

// 取消采购后缺料会放回来，看上去和没下过单一样：各下单入口统一显示取消原因，再次勾选时先确认。
export const cancelledText = (row: Row): string => String(row.cancelled_order?.text || '')

export async function confirmReorder(row: Row): Promise<boolean> {
  if (!cancelledText(row)) return true
  try {
    await ElMessageBox.confirm(`${row.item_name}（${row.item_code}）${cancelledText(row)}。如果这个料已经不需要，请联系工程师在 BOM 里移除，不要重新下单。`, '该物料取消过采购', {
      confirmButtonText: '仍需采购，继续选择', cancelButtonText: '不采购', type: 'warning',
    })
    return true
  } catch { return false }
}
