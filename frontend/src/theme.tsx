/**
 * Theme: one ConfigProvider for the whole app.
 *
 * Dark mode is a manual switch (persisted in localStorage, defaulting to the
 * OS preference) rather than `prefers-color-scheme` alone, because the legacy
 * CSS variables and the antd tokens must agree — the switch sets
 * `html[data-theme]` for the one and the ConfigProvider algorithm for the
 * other in the same breath.
 */

import { App as AntdApp, ConfigProvider, theme as antdTheme } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { createContext, useContext, useEffect, useState } from 'react'

type Mode = 'light' | 'dark'

const STORAGE_KEY = 'iwiki-theme'

const ThemeContext = createContext<{ mode: Mode; setMode: (mode: Mode) => void }>({
  mode: 'light',
  setMode: () => undefined,
})

function initialMode(): Mode {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored === 'light' || stored === 'dark') return stored
  } catch {
    // Private browsing & friends: fall through to the OS preference.
  }
  return typeof matchMedia !== 'undefined' &&
    matchMedia('(prefers-color-scheme: dark)').matches
    ? 'dark'
    : 'light'
}

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const [mode, setMode] = useState<Mode>(initialMode)

  useEffect(() => {
    document.documentElement.dataset.theme = mode
    try {
      localStorage.setItem(STORAGE_KEY, mode)
    } catch {
      // A theme that fails to persist is still a working theme.
    }
  }, [mode])

  return (
    <ThemeContext.Provider value={{ mode, setMode }}>
      <ConfigProvider
        locale={zhCN}
        theme={{
          algorithm: mode === 'dark' ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
          // The brand green the original design shipped with — a wiki should
          // not look like a generic admin console just because it wears one.
          token: { colorPrimary: '#2f6f5e', borderRadius: 8, fontSize: 14 },
        }}
      >
        <AntdApp>{children}</AntdApp>
      </ConfigProvider>
    </ThemeContext.Provider>
  )
}

export const useThemeMode = () => useContext(ThemeContext)
