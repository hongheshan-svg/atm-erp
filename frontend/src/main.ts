import { createApp } from 'vue'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css'
import './style.css'
import App from './App.vue'
import { router } from './router'
import { installElementPlus } from './plugins/elementPlus'
import { applyCachedTheme } from './preferences'
applyCachedTheme()
const app = createApp(App)
installElementPlus(app)
app.use(router).mount('#app')
