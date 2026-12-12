<script setup lang="ts">
import {
  NButton,
  NConfigProvider,
  NDialogProvider,
  NInput,
  NMessageProvider,
  dateZhCN,
  zhCN,
  type GlobalThemeOverrides,
} from 'naive-ui'
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from './api'

const router = useRouter()
const route = useRoute()

const authReady = ref(false)
const authEnabled = ref(false)
const authed = ref(true)
const pwd = ref('')
const loggingIn = ref(false)
const authErr = ref('')

function onUnauthorized() {
  if (authEnabled.value) {
    authed.value = false
    authErr.value = ''
  }
}

async function checkAuth() {
  try {
    const s = await api.authStatus()
    authEnabled.value = s.enabled
    authed.value = !s.enabled || s.authenticated
  } catch {
    authed.value = true
  } finally {
    authReady.value = true
  }
}

async function submitLogin() {
  if (!pwd.value || loggingIn.value) return
  loggingIn.value = true
  authErr.value = ''
  try {
    await api.login(pwd.value)
    pwd.value = ''
    authed.value = true
  } catch (e) {
    authErr.value = (e as Error).message || '访问密码错误'
  } finally {
    loggingIn.value = false
  }
}

async function handleLogout() {
  try {
    await api.logout()
  } finally {
    authed.value = false
    pwd.value = ''
    authErr.value = ''
  }
}

onMounted(() => {
  window.addEventListener('koubo:unauthorized', onUnauthorized)
  checkAuth()
})

onBeforeUnmount(() => {
  window.removeEventListener('koubo:unauthorized', onUnauthorized)
})

const themeOverrides: GlobalThemeOverrides = {
  common: {
    primaryColor: '#18181b',
    primaryColorHover: '#3f3f46',
    primaryColorPressed: '#09090b',
    primaryColorSuppl: '#27272a',
    infoColor: '#3f3f46',
    successColor: '#18181b',
    warningColor: '#d97706',
    errorColor: '#e11d48',
    textColorBase: '#18181b',
    textColor1: '#18181b',
    textColor2: '#3f3f46',
    textColor3: '#71717a',
    borderRadius: '10px',
    borderRadiusSmall: '8px',
    fontFamily: "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Helvetica Neue', sans-serif",
  },
  Button: {
    borderRadiusMedium: '999px',
    borderRadiusSmall: '999px',
    borderRadiusTiny: '999px',
    fontWeight: '500',
  },
  Switch: {
    railColorActive: '#18181b',
  },
  Progress: {
    fillColor: '#18181b',
  },
  Input: {
    color: '#f4f4f5',
    colorFocus: '#ffffff',
    border: '1px solid transparent',
    borderHover: '1px solid rgba(0, 0, 0, 0.12)',
    borderFocus: '1px solid #18181b',
    boxShadowFocus: '0 0 0 2px rgba(24, 24, 27, 0.1)',
    borderRadius: '10px',
  },
  Card: {
    borderRadius: '16px',
    borderColor: 'rgba(0, 0, 0, 0.06)',
  },
}
</script>

<template>
  <NConfigProvider :locale="zhCN" :date-locale="dateZhCN" :theme-overrides="themeOverrides">
    <NMessageProvider>
      <NDialogProvider>
        <div class="shell">
          <header class="topbar">
            <div class="topbar-inner">
              <div class="brand" @click="router.push('/')">
                <span class="brand-mark">
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="6" cy="6" r="3" />
                    <circle cx="6" cy="18" r="3" />
                    <line x1="20" y1="4" x2="8.12" y2="15.88" />
                    <line x1="14.47" y1="14.48" x2="20" y2="20" />
                    <line x1="8.12" y1="8.12" x2="12" y2="12" />
                  </svg>
                </span>
                <span class="brand-name">智能口播剪辑</span>
              </div>

              <div class="topbar-right">
                <nav class="workspace-nav" aria-label="工作台导航">
                  <RouterLink to="/" :class="{ active: route.path !== '/tools' }">口播剪辑</RouterLink>
                  <RouterLink to="/tools" :class="{ active: route.path === '/tools' }">工具集</RouterLink>
                </nav>
                <NButton v-if="authReady && authEnabled && authed" size="tiny" tertiary @click="handleLogout">
                  退出
                </NButton>
              </div>
            </div>
          </header>

          <main class="page">
            <div v-if="!authReady" class="auth-blank" />
            <div v-else-if="authEnabled && !authed" class="auth-wrap">
              <div class="auth-box studio-card">
                <div class="auth-title">访问验证</div>
                <div class="auth-desc">当前工作台已启用密码保护，请输入访问密码继续使用。</div>
                <form class="auth-form" @submit.prevent="submitLogin">
                  <NInput
                    v-model:value="pwd"
                    type="password"
                    show-password-on="click"
                    placeholder="输入访问密码"
                    size="large"
                    autofocus
                  />
                  <div v-if="authErr" class="auth-err">{{ authErr }}</div>
                  <NButton
                    type="primary"
                    size="large"
                    block
                    attr-type="submit"
                    :loading="loggingIn"
                    :disabled="!pwd"
                  >
                    进入工作台
                  </NButton>
                </form>
              </div>
            </div>
            <RouterView v-else />
          </main>
        </div>
      </NDialogProvider>
    </NMessageProvider>
  </NConfigProvider>
</template>

<style>
*,
*::before,
*::after {
  box-sizing: border-box;
}
body {
  margin: 0;
  background: #f5f5f7;
  color: #18181b;
  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Helvetica Neue', sans-serif;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  -webkit-tap-highlight-color: transparent;
  font-variant-numeric: tabular-nums;
}
.shell {
  min-height: 100vh;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 50;
  height: 50px;
  background: rgba(255, 255, 255, 0.82);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-bottom: 1px solid rgba(0, 0, 0, 0.06);
}
.topbar-inner {
  max-width: 1200px;
  height: 100%;
  margin: 0 auto;
  padding: 0 28px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.brand {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  user-select: none;
}
.brand-mark {
  width: 26px;
  height: 26px;
  border-radius: 7px;
  background: #18181b;
  color: #ffffff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.brand-name {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: #18181b;
}
.topbar-meta {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: #71717a;
}
.topbar-right {
  display: inline-flex;
  align-items: center;
  gap: 12px;
}
.workspace-nav {
  display: flex;
  gap: 4px;
}
.workspace-nav a {
  color: #71717a;
  text-decoration: none;
  font-size: 13px;
  padding: 5px 10px;
  border-radius: 999px;
  white-space: nowrap;
}
.workspace-nav a.active {
  background: #f0f0f2;
  color: #18181b;
  font-weight: 600;
}
.live-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #18181b;
}
.page {
  max-width: 1200px;
  margin: 0 auto;
  padding: 28px 28px 72px;
}
.auth-blank {
  min-height: 240px;
}
.auth-wrap {
  display: flex;
  justify-content: center;
  padding: 64px 0 32px;
}
.auth-box {
  width: 100%;
  max-width: 380px;
  padding: 32px 28px;
}
.auth-title {
  font-size: 18px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: #18181b;
}
.auth-desc {
  margin-top: 6px;
  font-size: 13px;
  line-height: 1.5;
  color: #71717a;
}
.auth-form {
  margin-top: 22px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.auth-err {
  font-size: 12px;
  color: #e11d48;
  line-height: 1.4;
}
.muted {
  color: #71717a;
}
.studio-card {
  background: #ffffff;
  border-radius: 16px;
  border: 1px solid rgba(0, 0, 0, 0.055);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.025);
}

@media (max-width: 768px) {
  .topbar-inner {
    padding-left: 14px;
    padding-right: 14px;
  }
  .page {
    padding: 18px 14px calc(40px + env(safe-area-inset-bottom));
  }
  .topbar-meta {
    display: none;
  }
  input,
  textarea,
  .n-input__input-el,
  .n-input__textarea-el {
    font-size: 16px !important;
  }
}
</style>
