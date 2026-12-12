import { createApp } from 'vue'
import { createRouter, createWebHashHistory } from 'vue-router'
import App from './App.vue'
import BatchDetail from './pages/BatchDetail.vue'
import BatchList from './pages/BatchList.vue'
import VideoReview from './pages/VideoReview.vue'

const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', component: BatchList },
    { path: '/tools', component: () => import('./pages/Tools.vue') },
    { path: '/batch/:id', component: BatchDetail, props: true },
    { path: '/video/:id', component: VideoReview, props: true },
  ],
})

createApp(App).use(router).mount('#app')
