import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import { AuthProvider } from './auth/AuthContext'
import { ConfirmDialogProvider } from './components/ConfirmDialogProvider'
import './styles.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <AuthProvider><ConfirmDialogProvider><App /></ConfirmDialogProvider></AuthProvider>
  </React.StrictMode>,
)
