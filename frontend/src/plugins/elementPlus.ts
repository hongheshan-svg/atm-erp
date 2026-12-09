import type { App } from 'vue'
import {
  ElAlert,
  ElButton,
  ElCheckbox,
  ElDialog,
  ElDropdown,
  ElDropdownItem,
  ElDropdownMenu,
  ElIcon,
  ElInput,
  ElInputNumber,
  ElLoading,
  ElOption,
  ElPagination,
  ElPopover,
  ElRadio,
  ElSelect,
  ElSkeleton,
  ElStep,
  ElSteps,
  ElSwitch,
  ElTable,
  ElTableColumn,
  ElTabPane,
  ElTabs,
  ElTag,
  ElTooltip,
} from 'element-plus'

// 只全局注册用到的组件。模板里新用的 <el-*> 必须加到这里或在组件内引入，否则页面上会显示成纯文字；
// 子组件（ElOption、ElTableColumn、ElTabPane、ElRadioGroup 等）随父组件注册，单独写进来不起作用。
// element-plus-registration.spec.ts 按真实安装结果检查（组件单测挂的是完整 ElementPlus，发现不了）。
export function installElementPlus(app: App) {
  app.use(ElLoading)
  for (const component of [
    ElAlert,
    ElButton,
    ElCheckbox,
    ElDialog,
    ElDropdown,
    ElDropdownItem,
    ElDropdownMenu,
    ElIcon,
    ElInput,
    ElInputNumber,
    ElOption,
    ElPagination,
    ElPopover,
    // ElRadio 同时注册 ElRadioGroup、ElRadioButton（这两个自己的 install 是空操作）。
    ElRadio,
    ElSelect,
    ElSkeleton,
    ElStep,
    ElSteps,
    ElSwitch,
    ElTable,
    ElTableColumn,
    ElTabPane,
    ElTabs,
    ElTag,
    ElTooltip,
  ]) {
    app.use(component)
  }
}
