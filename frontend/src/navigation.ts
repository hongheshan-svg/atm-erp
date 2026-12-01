import { can, reports, operations, purchaseReader, stockReader, masterdataReader } from './session'
import {
  House,
  Folder,
  DataAnalysis,
  List,
  Promotion,
  ShoppingCart,
  Box,
  Wallet,
  Calendar,
  Collection,
  Setting,
  ChatDotRound,
  Tickets,
} from '@element-plus/icons-vue'
export function navigation() {
  return [
    { key: 'workbench', label: '工作台', icon: House },
    ...(reports() ? [{ key: 'reports', label: '经营报表', icon: DataAnalysis }] : []),
    ...(can(['admin', 'manager', 'finance', 'sales_manager']) ? [{ key: 'sales', label: '销售', icon: Promotion }] : []),
    ...(operations() ? [{ key: 'projects', label: '项目', icon: Folder }, { key: 'bom', label: 'BOM', icon: List }, { key: 'tracking', label: '物料跟踪', icon: Tickets }] : []),
    ...(purchaseReader() ? [{ key: 'purchases', label: '采购', icon: ShoppingCart }] : []),
    ...(stockReader() ? [{ key: 'inventory', label: '库存', icon: Box }] : []),
    ...(can(['admin', 'manager', 'finance'])
      ? [{ key: 'finance', label: '收付款', icon: Wallet }]
      : []),
    { key: 'hr', label: '人力行政', icon: Calendar },
    ...(masterdataReader() ? [{ key: 'masterdata', label: '基础资料', icon: Collection }] : []),
    { key: 'feedback', label: '问题反馈', icon: ChatDotRound },
    { key: 'settings', label: '设置', icon: Setting },
  ]
}
