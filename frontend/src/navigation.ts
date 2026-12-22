import { inboxUser, can, reports, operations, purchaseReader, stockReader, masterdataReader } from './session'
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
  Tickets,
  MessageBox,
} from '@element-plus/icons-vue'
export function navigation() {
  return [
    { key: 'workbench', label: '工作台', icon: House },
    ...(reports() ? [{ key: 'reports', label: '经营报表', icon: DataAnalysis }] : []),
    ...(can(['admin', 'general_manager', 'manager', 'finance', 'sales_manager']) ? [{ key: 'sales', label: '销售', icon: Promotion }] : []),
    ...(operations() ? [{ key: 'projects', label: '项目', icon: Folder }, { key: 'bom', label: 'BOM', icon: List }, { key: 'tracking', label: '物料跟踪', icon: Tickets }] : []),
    ...(purchaseReader() ? [{ key: 'purchases', label: '采购', icon: ShoppingCart }] : []),
    ...(stockReader() ? [{ key: 'inventory', label: '库存', icon: Box }] : []),
    ...(can(['admin', 'general_manager', 'manager', 'finance'])
      ? [{ key: 'finance', label: '收付款', icon: Wallet }]
      : []),
    ...(inboxUser() ? [{ key: 'inbox', label: '收件目录', icon: MessageBox }] : []),
    { key: 'hr', label: '人力行政', icon: Calendar },
    ...(masterdataReader() ? [{ key: 'masterdata', label: '基础资料', icon: Collection }] : []),
    { key: 'settings', label: '设置', icon: Setting },
  ]
}
