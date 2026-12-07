import { createApp } from 'vue'
import App from './App.vue'
import { absorbTokenFromUrl } from './api/client'
import './styles.css'

// 先收 token 再渲染：避免首屏请求带着旧 token 打出去
absorbTokenFromUrl()

createApp(App).mount('#app')
