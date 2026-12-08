import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';

export type Theme = 'dark' | 'light';

interface ThemeValue {
  theme: Theme;
  toggle: () => void;
}

/** Shown to visitors who have never picked a theme. Change to 'light' to make light the default. */
const DEFAULT_THEME: Theme = 'dark';
const STORAGE_KEY = 'alyusr.theme';
/** Browser chrome colour (address bar on phones) per theme. */
const CHROME: Record<Theme, string> = { dark: '#030B10', light: '#F1F9FC' };

const ThemeContext = createContext<ThemeValue | null>(null);

function readInitialTheme(): Theme {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === 'dark' || stored === 'light') return stored;
  } catch {
    /* storage unavailable — fall through */
  }
  return DEFAULT_THEME;
}

/**
 * Light / dark theme. The colours themselves live in index.css: the light palette is a set of
 * overrides under `:root[data-theme='light']`, so components never branch on the theme.
 * (index.html sets the same attribute before first paint to avoid a flash.)
 */
export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setTheme] = useState<Theme>(readInitialTheme);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', CHROME[theme]);
    try {
      localStorage.setItem(STORAGE_KEY, theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  const toggle = useCallback(() => setTheme((current) => (current === 'dark' ? 'light' : 'dark')), []);
  const value = useMemo(() => ({ theme, toggle }), [theme, toggle]);

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme(): ThemeValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error('useTheme must be used inside <ThemeProvider>');
  return ctx;
}
