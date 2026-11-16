import { ref } from 'vue'
import presets from '../../src/terminal_agent/assets/themes.json'
import { sourcePalette, tint } from './themePalette'
import type { RequestApi } from './types'

type PresetTheme = keyof typeof presets
export type Theme = PresetTheme | 'system'
export const themes: { value: Theme; label: string }[] = [
  { value: 'termlooper', label: presets.termlooper.label },
  { value: 'system', label: '跟随系统' },
  ...Object.entries(presets)
    .filter(([value]) => value !== 'termlooper')
    .map(([value, preset]) => ({ value: value as PresetTheme, label: preset.label })),
]
const storageKey = 'terminal-agent-theme'
const media = window.matchMedia('(prefers-color-scheme: dark)')
let revision = 0
export const themeSaving = ref(false)
export function themeRevision() {
  return revision
}
function valid(value: unknown): value is Theme {
  return themes.some((item) => item.value === value)
}
function read(): Theme {
  try {
    const stored = localStorage.getItem(storageKey)
    if (valid(stored)) return stored
  } catch {
    // The shared service setting still works when browser storage is unavailable.
  }
  return 'termlooper'
}
export const theme = ref<Theme>(read())
function apply() {
  const resolved = theme.value === 'system' ? (media.matches ? 'dark' : 'light') : theme.value
  const preset = presets[resolved]
  const { dark, hue } = preset
  const root = document.documentElement
  root.dataset.theme = resolved
  root.classList.toggle('dark', dark)
  root.style.colorScheme = dark ? 'dark' : 'light'
  root.style.setProperty('--action-primary', preset.primary)
  root.style.setProperty('--action-hover', `hsl(${hue} 65% 30%)`)
  root.style.setProperty('--action-active', `hsl(${hue} 65% 25%)`)
  root.style.setProperty('--semantic-success', dark ? '#8dce9d' : '#356d37')
  root.style.setProperty('--semantic-success-bg', dark ? '#173322' : '#edf6ef')
  root.style.setProperty('--semantic-online', '#66b083')
  root.style.setProperty('--brand-accent', preset.accent)
  for (const hex of sourcePalette) {
    root.style.setProperty(`--tone-${hex}`, resolved === 'light' ? `#${hex}` : tint(hex, hue, dark))
  }
  if (resolved === 'termlooper') {
    root.style.setProperty('--tone-f5f7f6', '#0c1422')
    root.style.setProperty('--tone-fff', preset.background)
    root.style.setProperty('--tone-ffffff', preset.background)
    root.style.setProperty('--tone-24362e', preset.text)
    root.style.setProperty('--tone-287b57', preset.accent)
  }
  for (const panel of document.querySelectorAll<HTMLElement>('.sidebar, .login-story')) {
    for (const hex of sourcePalette) {
      panel.style.setProperty(
        `--tone-${hex}`,
        resolved === 'light' ? `#${hex}` : tint(hex, hue, false),
      )
    }
    if (resolved === 'termlooper') {
      panel.style.setProperty('--tone-132b24', '#101c2e')
      panel.style.setProperty('--tone-132722', '#101c2e')
    }
  }
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', preset.background)
}
function remember(value: Theme) {
  theme.value = value
  try {
    localStorage.setItem(storageKey, value)
  } catch {
    // Apply in memory when browser storage is unavailable.
  }
  apply()
}
export function syncTheme(appearance?: { theme: string }, started = revision) {
  if (!themeSaving.value && started === revision && valid(appearance?.theme))
    remember(appearance.theme)
}
export async function setTheme(value: Theme, request?: RequestApi) {
  const previous = theme.value
  revision++
  remember(value)
  if (!request) return
  themeSaving.value = true
  try {
    await request('/api/appearance', { method: 'PATCH', body: JSON.stringify({ theme: value }) })
  } catch (error) {
    remember(previous)
    throw error
  } finally {
    themeSaving.value = false
  }
}
media.addEventListener('change', () => {
  if (theme.value === 'system') apply()
})
export async function refreshTheme() {
  apply()
  const started = revision
  try {
    const response = await fetch('/api/appearance', { cache: 'no-store' })
    if (response.ok) syncTheme(await response.json(), started)
  } catch {
    // Cached/default appearance remains available while the service is offline.
  }
}
apply()
