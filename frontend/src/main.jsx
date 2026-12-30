import { linkToken } from './services/recovery/linkToken' // first: see the note in that file
import React from 'react'
import ReactDOM from 'react-dom/client'
import * as Sentry from '@sentry/react'
import './index.css'
import App from './App.jsx'
import reportWebVitals from './reportWebVitals'
import { BrowserRouter } from 'react-router-dom'
import { ThemeProvider } from 'styled-components'
import { AuthProvider } from './hooks/useAuth.jsx' // JWT Authentication Provider
import { cleanBreadcrumb, cleanErrorEvent, cleanSpan, cleanTransaction, isPrivateUrl } from './services/sentryPrivacy'

if (import.meta.env.VITE_SENTRY_DSN) {
  Sentry.init({
    dsn: import.meta.env.VITE_SENTRY_DSN,
    integrations: [
      Sentry.browserTracingIntegration(),
      // Replay records the page address and the navigation timing entry, whose URL
      // still has the fragment after it leaves the address bar, so a page opened from
      // a link with a token gets none.
      ...(linkToken() || [window.location.href, document.referrer].some(isPrivateUrl) ? [] : [
        Sentry.replayIntegration({
          maskAllText: true,
          maskAttributes: ['title', 'placeholder', 'aria-label'], // labels name vault items
          blockAllMedia: true,
          beforeAddRecordingEvent: () => null, // request URLs, console lines and click labels
        }),
      ]),
    ],
    beforeBreadcrumb: cleanBreadcrumb,
    beforeSend: cleanErrorEvent,
    beforeSendTransaction: cleanTransaction,
    beforeSendSpan: cleanSpan,
    tracesSampleRate: parseFloat(import.meta.env.VITE_SENTRY_TRACES_SAMPLE_RATE || '0.1'),
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: 1.0,
    environment: import.meta.env.MODE,
    release: import.meta.env.VITE_SENTRY_RELEASE || undefined,
  })
}

// Default theme for the application
const theme = {
  primary: '#4A6CF7',
  primaryDark: '#3A5CD7',
  primaryLight: '#E0E7FF',
  accent: '#FF9500',
  accentDark: '#E98600',
  accentLight: '#FFE9CC',
  success: '#00C853',
  error: '#FF3B30',
  warning: '#FFCC00',
  danger: '#FF3B30',
  dangerLight: '#FFEBEB',
  textPrimary: '#333333',
  textSecondary: '#666666',
  borderColor: '#E0E0E0',
  cardBg: '#FFFFFF',
  backgroundPrimary: '#F9F9FB',
  backgroundSecondary: '#F0F0F5',
  backgroundHover: '#F5F5F5',
  inputBg: '#FFFFFF',
  bgHover: '#F5F5F5'
}

// Vite handles environment variables differently
if (typeof window !== 'undefined') {
  window.process = window.process || {}
  window.process.env = window.process.env || {}
  window.process.browser = true
}

const root = ReactDOM.createRoot(document.getElementById('root'))
root.render(
  <React.StrictMode>
    <ThemeProvider theme={theme}>
      <BrowserRouter>
        <AuthProvider>
          <App />
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  </React.StrictMode>
)

// Performance monitoring with Web Vitals
const sendToAnalytics = (metric) => {
  // In production, send to your analytics service
  if (import.meta.env.PROD) {
    console.log('Web Vitals metric:', metric)
  } else {
    console.log('Web Vitals metric:', metric)
  }
}

reportWebVitals(sendToAnalytics)
