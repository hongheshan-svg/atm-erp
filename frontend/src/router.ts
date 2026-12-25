import { createRouter, createWebHistory } from 'vue-router'
import { user, loadUser, can, contractReader } from './session'
import { navigation } from './navigation'
import { localStore } from './utils/storage'
export const router = createRouter({
  history: createWebHistory('/erp/'),
  routes: [
    { path: '/login', component: () => import('./views/LoginPage.vue') },
    { path: '/setup', component: () => import('./views/SetupPage.vue') },
    { path: '/', redirect: '/workbench' },
    { path: '/projects/deliveries/:id/print', component: () => import('./views/DeliveryPrintPage.vue') },
    { path: '/sales/delivery-notes/:id', alias: ['/inventory/delivery-notes/:id', '/projects/delivery-notes/:id'], component: () => import('./views/DeliveryNotePage.vue') },
    { path: '/projects/:id', component: () => import('./views/ProjectPage.vue') },
    { path: '/workbench', component: () => import('./views/WorkbenchPage.vue') },
    { path: '/reports', component: () => import('./views/ReportsPage.vue') },
    { path: '/sales', component: () => import('./views/SalesPage.vue') },
    { path: '/sales/:id(\\d+)', component: () => import('./views/RecordPage.vue') },
    { path: '/sales/statement-print', component: () => import('./views/StatementPrintPage.vue') },
    { path: '/sales/:id/quote-print', component: () => import('./views/QuotePrintPage.vue') },
    { path: '/projects', component: () => import('./views/ProjectsPage.vue') },
    { path: '/bom', component: () => import('./views/BOMPage.vue') },
    { path: '/tracking', component: () => import('./views/MaterialTrackingPage.vue') },
    {
      // 管控规则已移到设置，旧链接和收藏继续能用。
      path: '/purchases', component: () => import('./views/PurchasesPage.vue'),
      beforeEnter: (to) => to.query.section === 'rules' ? { path: '/settings', query: { section: 'rules' } } : true,
    },
    { path: '/purchases/:id(\\d+)', component: () => import('./views/RecordPage.vue') },
    { path: '/purchases/statement-print', component: () => import('./views/StatementPrintPage.vue') },
    // 能看采购单不等于能预览合同（仓管）：路由与「预览采购合同」入口用同一判定，不让人进页面再被服务端拒绝。
    { path: '/purchases/:id/contract', component: () => import('./views/PurchaseContractPage.vue'), meta: { allowed: contractReader } },
    { path: '/purchases/:id/receipt-print', component: () => import('./views/PurchaseReceiptPrintPage.vue') },
    { path: '/inventory', component: () => import('./views/InventoryPage.vue') },
    { path: '/inventory/issue-slips/:id', component: () => import('./views/IssueSlipPage.vue') },
    { path: '/finance/statement-print', component: () => import('./views/StatementPrintPage.vue') },
    {
      path: '/finance',
      component: () => import('./views/FinancePage.vue'),
      beforeEnter: (to) => to.query.section === 'monthly' ? { path: '/purchases', query: { ...to.query, section: 'monthly' } } : true,
    },
    { path: '/inbox', component: () => import('./views/InboxPage.vue') },
    { path: '/hr', component: () => import('./views/HRPage.vue') },
    { path: '/masterdata', component: () => import('./views/MasterdataPage.vue') },
    { path: '/settings', component: () => import('./views/SettingsPage.vue') },
    { path: '/:pathMatch(.*)*', redirect: '/workbench' },
  ],
})
router.beforeEach(async (to) => {
  if (to.path === '/login') return
  if (!localStore.get('access_token')) return '/login'
  if (!user.value) {
    try {
      await loadUser()
    } catch {
      return '/login'
    }
  }
  if (user.value?.setup_required && to.path !== '/setup') return '/setup'
  if (to.path === '/setup') return can(['admin']) ? true : '/workbench'
  if (!navigation().some((n) => n.key === to.path.split('/')[1])) return '/workbench'
  if (typeof to.meta.allowed === 'function' && !to.meta.allowed()) return '/workbench'
})
// 每页一个标签页标题（「库存 · 项目 ERP」），同时开多个页面时能分清；项目详情加载后由项目页换成项目名称。
const pageTitles: Record<string, string> = {
  login: '登录', setup: '初次安装', workbench: '工作台', reports: '经营报表', sales: '销售', projects: '项目', bom: 'BOM', tracking: '物料跟踪',
  purchases: '采购', inventory: '库存', finance: '收付款', hr: '人力行政', masterdata: '基础资料', settings: '设置',
}
export function pageTitle(path: string) {
  const [section, id, child] = path.split('/').filter(Boolean)
  const name = id === 'delivery-notes' ? '送货单' : section === 'projects' && id === 'deliveries' ? '发货与验收单' : section === 'projects' && id ? '项目详情' : section === 'sales' && child === 'quote-print' ? '客户报价单' : section === 'purchases' && child === 'contract' ? '采购合同' : section === 'purchases' && child === 'receipt-print' ? '采购入库单' : ['sales', 'purchases'].includes(section || '') && id && /^\d+$/.test(id) && !child ? `${section === 'sales' ? '销售' : '采购'}单` : id === 'statement-print' ? '正式对账函' : section === 'inventory' && id === 'issue-slips' ? '领料单' : pageTitles[section || ''] || ''
  return name ? `${name} · 项目 ERP` : '项目 ERP'
}
// 只在换页面时改：页签切换只改查询参数，不能把项目页已换上的项目名称冲掉。
router.afterEach((to, from) => { if (to.path !== from.path) document.title = pageTitle(to.path) })
