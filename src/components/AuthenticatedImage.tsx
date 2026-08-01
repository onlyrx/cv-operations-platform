import { useEffect, useState } from 'react'
import type { AnchorHTMLAttributes, ImgHTMLAttributes, MouseEvent as ReactMouseEvent } from 'react'
import { authenticatedFetch } from '../api/client'

function requiresAuthentication(src: string) {
  if (src.startsWith('/api/') || src.startsWith('/captures/')) return true
  if (typeof window === 'undefined') return false
  try {
    const url = new URL(src, window.location.origin)
    return url.origin === window.location.origin && (url.pathname.startsWith('/api/') || url.pathname.startsWith('/captures/'))
  } catch {
    return false
  }
}

type AssetEntry = {
  promise: Promise<string>
  objectUrl: string
  references: number
}

const assetCache = new Map<string, AssetEntry>()

function acquireAsset(src: string) {
  let entry = assetCache.get(src)
  if (!entry) {
    entry = { objectUrl: '', references: 0, promise: Promise.resolve('') }
    entry.promise = authenticatedFetch(src)
      .then((response) => {
        if (!response.ok) throw new Error(`Asset request failed: ${response.status}`)
        return response.blob()
      })
      .then((blob) => {
        entry!.objectUrl = URL.createObjectURL(blob)
        return entry!.objectUrl
      })
      .catch((reason) => {
        assetCache.delete(src)
        throw reason
      })
    assetCache.set(src, entry)
  }
  entry.references += 1
  return entry.promise
}

function releaseAsset(src: string) {
  const entry = assetCache.get(src)
  if (!entry) return
  entry.references = Math.max(0, entry.references - 1)
  if (entry.references > 0) return
  void entry.promise.finally(() => {
    if (entry.references > 0 || assetCache.get(src) !== entry) return
    if (entry.objectUrl) URL.revokeObjectURL(entry.objectUrl)
    assetCache.delete(src)
  }).catch(() => undefined)
}

export function useAuthenticatedAssetUrl(src = '') {
  const [state, setState] = useState(() => ({
    url: requiresAuthentication(src) ? '' : src,
    loading: Boolean(src && requiresAuthentication(src)),
    error: '',
  }))

  useEffect(() => {
    if (!src || !requiresAuthentication(src)) {
      setState({ url: src, loading: false, error: '' })
      return
    }

    let active = true
    setState({ url: '', loading: true, error: '' })
    void acquireAsset(src)
      .then((url) => {
        if (active) setState({ url, loading: false, error: '' })
      })
      .catch((reason) => {
        if (!active) return
        setState({ url: '', loading: false, error: reason instanceof Error ? reason.message : 'Asset request failed' })
        console.error('Protected asset failed to load', { src, reason })
      })

    return () => {
      active = false
      releaseAsset(src)
    }
  }, [src])

  return state
}

export function AuthenticatedImage({ src = '', alt = '', onError, ...props }: ImgHTMLAttributes<HTMLImageElement>) {
  const asset = useAuthenticatedAssetUrl(src)

  return <img {...props} alt={alt} src={asset.url || undefined} onError={onError} data-asset-state={asset.loading ? 'loading' : asset.error ? 'error' : 'ready'} />
}

export function AuthenticatedLink({ href = '', children, onClick, ...props }: AnchorHTMLAttributes<HTMLAnchorElement>) {
  const asset = useAuthenticatedAssetUrl(href)

  const handleClick = (event: ReactMouseEvent<HTMLAnchorElement>) => {
    if (!asset.url) event.preventDefault()
    onClick?.(event)
  }

  return <a {...props} href={asset.url || undefined} aria-disabled={!asset.url} data-asset-state={asset.loading ? 'loading' : asset.error ? 'error' : 'ready'} onClick={handleClick}>{children}</a>
}

export function ProtectedAssetNavigation() {
  const [error, setError] = useState('')

  useEffect(() => {
    let errorTimer = 0
    const showError = (message: string) => {
      window.clearTimeout(errorTimer)
      setError(message)
      errorTimer = window.setTimeout(() => setError(''), 4200)
    }
    const openAsset = async (href: string, anchor: HTMLAnchorElement, popup: Window | null) => {
      try {
        const response = await authenticatedFetch(href)
        if (!response.ok) throw new Error(`资源请求失败（${response.status}）`)
        const objectUrl = URL.createObjectURL(await response.blob())
        const revokeLater = () => window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)

        if (anchor.hasAttribute('download')) {
          const downloadLink = document.createElement('a')
          downloadLink.href = objectUrl
          downloadLink.download = anchor.download
          downloadLink.click()
          popup?.close()
          revokeLater()
          return
        }
        if (popup) {
          popup.location.replace(objectUrl)
          revokeLater()
          return
        }
        window.location.assign(objectUrl)
      } catch (reason) {
        popup?.close()
        showError(reason instanceof Error ? reason.message : '受保护资源打开失败')
      }
    }
    const handleClick = (event: globalThis.MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0) return
      const target = event.target
      if (!(target instanceof Element)) return
      const anchor = target.closest('a[href]')
      if (!(anchor instanceof HTMLAnchorElement)) return
      const href = anchor.getAttribute('href') ?? ''
      if (!requiresAuthentication(href)) return

      event.preventDefault()
      const openInNewContext = anchor.target === '_blank' || event.ctrlKey || event.metaKey || event.shiftKey
      const popup = openInNewContext ? window.open('about:blank', '_blank') : null
      if (popup) popup.opener = null
      if (openInNewContext && !popup) {
        showError('浏览器阻止了新窗口，请允许本站打开新窗口后重试')
        return
      }
      void openAsset(href, anchor, popup)
    }

    document.addEventListener('click', handleClick)
    return () => {
      document.removeEventListener('click', handleClick)
      window.clearTimeout(errorTimer)
    }
  }, [])

  return error ? <div className="notice error" role="alert">{error}</div> : null
}
