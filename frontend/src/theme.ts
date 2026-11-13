import { ref } from 'vue'
import { sourcePalette, tint } from './themePalette'

export const themes = [
  { value: 'system', label: '跟随系统' },
  { value: 'light', label: '浅色绿' },
  { value: 'dark', label: '深色' },
  { value: 'blue', label: '海蓝' },
  { value: 'purple', label: '暮紫' },
  { value: 'sand', label: '暖砂' },
] as const
export type Theme = (typeof themes)[number]['value']
const storageKey = 'terminal-agent-theme'
const media = window.matchMedia('(prefers-color-scheme: dark)')
function read(): Theme {
  try {
    const value = localStorage.getItem(storageKey)
    if (themes.some((theme) => theme.value === value)) return value as Theme
  } catch {
    /* Storage can be disabled by the browser. */
  }
  return 'system'
}
export const theme = ref<Theme>(read())
function apply() {
  const resolved = theme.value === 'system' ? (media.matches ? 'dark' : 'light') : theme.value
  const dark = resolved === 'dark'
  const hue = { light: 142, dark: 150, blue: 212, purple: 270, sand: 35 }[resolved]
  const root = document.documentElement
  root.dataset.theme = resolved
  root.classList.toggle('dark', dark)
  root.style.colorScheme = dark ? 'dark' : 'light'
  root.style.setProperty(
    '--action-primary',
    resolved === 'light' ? '#287b57' : tint('287b57', hue, false),
  )
  root.style.setProperty('--action-hover', `hsl(${hue} 48% 30%)`)
  root.style.setProperty('--action-active', `hsl(${hue} 48% 25%)`)
  root.style.setProperty('--semantic-success', dark ? '#8dce9d' : '#356d37')
  root.style.setProperty('--semantic-success-bg', dark ? '#173322' : '#edf6ef')
  root.style.setProperty('--semantic-online', '#66b083')
  for (const hex of sourcePalette) {
    // Preserve the original light palette exactly; recolor all other presets.
    root.style.setProperty(`--tone-${hex}`, resolved === 'light' ? `#${hex}` : tint(hex, hue, dark))
  }
  for (const panel of document.querySelectorAll<HTMLElement>('.sidebar, .login-story')) {
    for (const hex of sourcePalette) {
      panel.style.setProperty(
        `--tone-${hex}`,
        resolved === 'light' ? `#${hex}` : tint(hex, hue, false),
      )
    }
  }
}
export function setTheme(value: Theme) {
  theme.value = value
  try {
    localStorage.setItem(storageKey, value)
  } catch {
    /* Still apply in memory. */
  }
  apply()
}
media.addEventListener('change', () => {
  if (theme.value === 'system') apply()
})
export function refreshTheme() {
  apply()
}
apply()
