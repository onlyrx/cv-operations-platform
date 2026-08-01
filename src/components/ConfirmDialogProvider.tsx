import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { AlertTriangle } from 'lucide-react'
import { Button, Modal } from './Primitives'

export type ConfirmDialogOptions = {
  title: string
  message: string
  confirmLabel?: string
  cancelLabel?: string
  tone?: 'warning' | 'danger'
}

type ConfirmDialogHandler = (options: ConfirmDialogOptions) => Promise<boolean>

const ConfirmDialogContext = createContext<ConfirmDialogHandler | null>(null)

export function ConfirmDialogProvider({ children }: { children: React.ReactNode }) {
  const [request, setRequest] = useState<ConfirmDialogOptions | null>(null)
  const resolver = useRef<((accepted: boolean) => void) | null>(null)

  const settle = useCallback((accepted: boolean) => {
    resolver.current?.(accepted)
    resolver.current = null
    setRequest(null)
  }, [])

  const confirm = useCallback<ConfirmDialogHandler>((options) => new Promise((resolve) => {
    resolver.current?.(false)
    resolver.current = resolve
    setRequest(options)
  }), [])

  useEffect(() => () => resolver.current?.(false), [])

  return <ConfirmDialogContext.Provider value={confirm}>
    {children}
    {request ? <Modal
      title={request.title}
      description="请确认操作影响后再继续"
      onClose={() => settle(false)}
      footer={<><Button onClick={() => settle(false)}>{request.cancelLabel ?? '取消'}</Button><Button variant={request.tone === 'danger' ? 'danger' : 'primary'} onClick={() => settle(true)}>{request.confirmLabel ?? '确认继续'}</Button></>}
    ><div className={`global-confirm-dialog ${request.tone === 'danger' ? 'danger' : 'warning'}`}><AlertTriangle size={22}/><p><strong>{request.title}</strong><span>{request.message}</span></p></div></Modal> : null}
  </ConfirmDialogContext.Provider>
}

export function useConfirmDialog() {
  const confirm = useContext(ConfirmDialogContext)
  if (!confirm) throw new Error('useConfirmDialog must be used inside ConfirmDialogProvider')
  return confirm
}
