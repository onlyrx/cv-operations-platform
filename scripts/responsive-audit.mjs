import { spawn } from 'node:child_process'
import { mkdir, rm, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'

const chromePath = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'
const debugPort = 19223
const option = (name) => {
  const index = process.argv.indexOf(name)
  return index >= 0 ? process.argv[index + 1] : ''
}
const baseUrl = option('--url') || process.env.CVOPS_AUDIT_URL || 'http://127.0.0.1:14181/'
const outputDir = path.resolve(option('--output') || process.env.CVOPS_AUDIT_OUTPUT_DIR || path.join('artifacts', 'responsive-audit'))
const profileDir = path.join(os.tmpdir(), 'cvops-responsive-audit-chrome')
const useTestIdentity = process.env.CVOPS_AUDIT_TEST_IDENTITY === '1' || new URL(baseUrl).port === '14181'
const auditEmail = process.env.CVOPS_AUDIT_EMAIL || ''
const auditPassword = process.env.CVOPS_AUDIT_PASSWORD || ''
if (!useTestIdentity && (!auditEmail || !auditPassword)) {
  throw new Error('CVOPS_AUDIT_EMAIL and CVOPS_AUDIT_PASSWORD are required outside the isolated QA environment')
}
const requireTaskAcceptance = process.argv.includes('--require-task-acceptance') || process.env.CVOPS_AUDIT_REQUIRE_ACCEPTANCE === '1'
const provisionAcceptanceFixture = process.argv.includes('--provision-acceptance-fixture') || process.env.CVOPS_AUDIT_PROVISION_ACCEPTANCE_FIXTURE === '1'
const runTaskAcceptance = process.argv.includes('--run-task-acceptance') || process.env.CVOPS_AUDIT_RUN_TASK_ACCEPTANCE === '1'
const requireVideoPlayback = process.argv.includes('--require-video-playback') || process.env.CVOPS_AUDIT_REQUIRE_VIDEO_PLAYBACK === '1'
const requireVideoRestart = process.argv.includes('--require-video-restart') || process.env.CVOPS_AUDIT_REQUIRE_VIDEO_RESTART === '1'
const requestedVideoSoakSeconds = Number(option('--video-soak-seconds') || process.env.CVOPS_AUDIT_VIDEO_SOAK_SECONDS || 0)
const videoSoakSeconds = Number.isFinite(requestedVideoSoakSeconds) ? Math.max(0, Math.min(3600, Math.round(requestedVideoSoakSeconds))) : 0
const defaultRoutes = ['overview', 'video', 'capture', 'data', 'models', 'training', 'workflow', 'tasks', 'deployment', 'alarms', 'events', 'evaluation', 'resources', 'system']
const routeOption = option('--routes') || process.env.CVOPS_AUDIT_ROUTES || ''
const routes = routeOption.split(',').map((route) => route.trim()).filter(Boolean)
if (!routes.length) routes.push(...defaultRoutes)

const delay = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds))

async function waitForJson(url, attempts = 50) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      const response = await fetch(url)
      if (response.ok) return response.json()
    } catch {}
    await delay(100)
  }
  throw new Error(`Chrome DevTools endpoint did not start: ${url}`)
}

class CdpClient {
  constructor(url) {
    this.socket = new WebSocket(url)
    this.sequence = 0
    this.pending = new Map()
    this.events = []
    this.ready = new Promise((resolve, reject) => {
      this.socket.addEventListener('open', resolve, { once: true })
      this.socket.addEventListener('error', reject, { once: true })
    })
    this.socket.addEventListener('message', (event) => {
      const message = JSON.parse(event.data)
      if (!message.id) {
        this.events.push(message)
        return
      }
      const callback = this.pending.get(message.id)
      if (!callback) return
      this.pending.delete(message.id)
      if (message.error) callback.reject(new Error(message.error.message))
      else callback.resolve(message.result)
    })
  }

  async send(method, params = {}) {
    await this.ready
    const id = ++this.sequence
    const response = new Promise((resolve, reject) => this.pending.set(id, { resolve, reject }))
    this.socket.send(JSON.stringify({ id, method, params }))
    return response
  }

  close() {
    this.socket.close()
  }
}

async function evaluate(client, expression) {
  const result = await client.send('Runtime.evaluate', {
    expression,
    awaitPromise: true,
    returnByValue: true,
  })
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text)
  return result.result.value
}

async function setViewport(client, width, height) {
  await client.send('Emulation.setDeviceMetricsOverride', {
    width,
    height,
    deviceScaleFactor: 1,
    mobile: width <= 480,
  })
}

async function openRoute(client, route) {
  await evaluate(client, `location.hash = ${JSON.stringify(`/${route}`)}`)
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const text = document.body.innerText.trim()
      return {
        textLength: text.length,
        loading: /正在加载页面/.test(text),
        blockedByAuth: /完成多因素认证后进入平台|登录 CV运营管理平台/.test(text),
      }
    })()`)
    if (state.blockedByAuth || (!state.loading && state.textLength >= 40)) return
    await delay(200)
  }
}

async function createAcceptanceFixture(client) {
  if (!useTestIdentity) throw new Error('Acceptance fixtures are restricted to the isolated QA environment')
  return evaluate(client, `(async () => {
    const request = async (url, options = {}) => {
      const response = await fetch(url, {
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
        ...options,
      })
      const payload = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(url + ' failed: ' + response.status + ' ' + JSON.stringify(payload))
      return payload
    }
    const cameras = (await request('/api/cameras')).items || []
    const models = (await request('/api/models')).items || []
    const camera = cameras.find((item) => item.status === '在线' && /火焰截帧测试/.test(item.name) && /^virtual:.*[.]mp4$/i.test(item.location || ''))
      || cameras.find((item) => item.status === '在线' && /^virtual:.*[.]mp4$/i.test(item.location || ''))
    const model = models.find((item) => item.id === 'MODEL-7FDD1990' && item.runtime?.executor === 'onnx')
      || models.find((item) => item.runtime?.executor === 'onnx' && item.health?.configured_callable)
    if (!camera) throw new Error('No online MP4-backed fire channel is available for acceptance')
    if (!model) throw new Error('No callable ONNX fire model is available for acceptance')
    const stamp = Date.now()
    const nodes = [
      { id: 'source', type: 'platform', position: { x: 40, y: 120 }, data: { title: 'GB28181录像通道', kind: 'source', iconKey: 'camera', inputType: '', outputType: 'VideoStream', meta: camera.name, config: { camera_id: camera.id } } },
      { id: 'sample', type: 'platform', position: { x: 360, y: 120 }, data: { title: '抽帧采样', kind: 'process', iconKey: 'frame', inputType: 'VideoStream', outputType: 'Frame', meta: '每 1 秒截 1 张', config: { operation: 'sample', capture_interval_seconds: 1, images_per_interval: 1 } } },
      { id: 'detect', type: 'platform', position: { x: 680, y: 120 }, data: { title: '火焰烟雾检测', kind: 'model', iconKey: 'box', inputType: 'Frame', outputType: 'Detection[]', meta: model.name + ' ' + model.version, config: { model_id: model.id, max_inference_frames: 4 } } },
      { id: 'threshold', type: 'platform', position: { x: 1000, y: 120 }, data: { title: '阈值判断', kind: 'logic', iconKey: 'fork', inputType: 'Detection[]', outputType: 'Detection[]', meta: '置信度 >= 0.25', config: { operation: 'threshold', operator: '>=', confidence: 0.25 } } },
      { id: 'event', type: 'platform', position: { x: 1320, y: 40 }, data: { title: '火情事件输出', kind: 'output', iconKey: 'database', inputType: 'Detection[]', outputType: 'Event', meta: '生成告警与事件', config: { operation: 'event', event_type: 'fire_smoke_candidate' } } },
      { id: 'trace', type: 'platform', position: { x: 1320, y: 280 }, data: { title: '低置信度留样', kind: 'output', iconKey: 'database', inputType: 'Detection[]', outputType: 'JSON', meta: '不告警，只留样复核', config: { operation: 'trace', trace_action: 'review_sample', trace_label: '置信度低于 0.25' } } },
    ]
    const edges = [
      { id: 'source-sample', source: 'source', target: 'sample', data: { dataType: 'VideoStream' } },
      { id: 'sample-detect', source: 'sample', target: 'detect', data: { dataType: 'Frame' } },
      { id: 'detect-threshold', source: 'detect', target: 'threshold', data: { dataType: 'Detection[]' } },
      { id: 'threshold-event', source: 'threshold', target: 'event', sourceHandle: 'true', data: { dataType: 'Detection[]' } },
      { id: 'threshold-trace', source: 'threshold', target: 'trace', sourceHandle: 'false', data: { dataType: 'Detection[]' } },
    ]
    const workflow = await request('/api/workflows', {
      method: 'POST',
      body: JSON.stringify({ name: 'QA真实火情闭环-' + stamp, definition: { nodes, edges } }),
    })
    const published = await request('/api/workflows/' + workflow.id + '/publish', { method: 'POST', body: '{}' })
    const task = await request('/api/alarm-tasks', {
      method: 'POST',
      body: JSON.stringify({
        name: 'QA真实火情闭环-' + stamp,
        camera_id: camera.id,
        workflow_id: workflow.id,
        workflow_version: published.published_version,
        severity: '高',
        status: '已停用',
        schedule_mode: 'manual',
        min_interval_seconds: 60,
        config: {
          observation_seconds: 6,
          capture_interval_seconds: 1,
          images_per_interval: 1,
          max_inference_frames: 4,
          max_retries: 0,
        },
      }),
    })
    const preflight = await request('/api/alarm-tasks/' + task.id + '/acceptance/preflight?mode=functional')
    if (!preflight.can_execute) throw new Error('Provisioned acceptance task is blocked: ' + JSON.stringify(preflight))
    return {
      camera: { id: camera.id, name: camera.name, device_code: camera.device_code, channel_code: camera.channel_code },
      model: { id: model.id, name: model.name, version: model.version, executor: model.runtime?.executor || '' },
      workflow: { id: workflow.id, published_version: published.published_version, node_count: nodes.length, edge_count: edges.length },
      task: { id: task.id, name: task.name },
      preflight: { passed_count: preflight.passed_count, warning_count: preflight.warning_count, failed_count: preflight.failed_count },
    }
  })()`)
}

async function waitForAlarmCenter(client) {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      loading: Boolean(document.querySelector('.alarm-page .inline-state')),
      alarmRows: document.querySelectorAll('.alarm-table-panel tbody tr').length,
      alarmEmpty: Boolean(document.querySelector('.alarm-table-panel .production-empty')),
      ruleRows: document.querySelectorAll('.alarm-rule-list > article').length,
      ruleEmpty: Boolean(document.querySelector('.alarm-rule-empty')),
    }))()`)
    if (!state.loading && (state.alarmRows > 0 || state.alarmEmpty) && (state.ruleRows > 0 || state.ruleEmpty)) return state
    await delay(200)
  }
  throw new Error('Alarm center did not finish rendering live data')
}

async function inspectPage(client) {
  return evaluate(client, `(() => {
    const viewport = document.documentElement.clientWidth
    const mainContent = document.querySelector('.main-content')
    const containedByOverflowParent = (element) => {
      for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        const overflow = getComputedStyle(parent).overflowX
        if (['auto', 'scroll', 'hidden', 'clip'].includes(overflow)) return true
      }
      return false
    }
    const offenders = [...document.querySelectorAll('body *')].map((element) => {
      const rect = element.getBoundingClientRect()
      return { element, rect }
    }).filter(({ element, rect }) => {
      const style = getComputedStyle(element)
      if (style.display === 'none' || style.visibility === 'hidden') return false
      if (rect.width === 0 || rect.height === 0) return false
      if (containedByOverflowParent(element)) return false
      return rect.right > viewport + 1 || rect.left < -1
    }).slice(0, 8).map(({ element, rect }) => ({
      tag: element.tagName.toLowerCase(),
      className: typeof element.className === 'string' ? element.className.slice(0, 100) : '',
      left: Math.round(rect.left),
      right: Math.round(rect.right),
    }))
    const visibleText = [...document.querySelectorAll('body *')].filter((element) => {
      const style = getComputedStyle(element)
      const rect = element.getBoundingClientRect()
      const hasOwnText = [...element.childNodes].some((node) => node.nodeType === 3 && (node.textContent || '').trim())
      return hasOwnText && style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0
    })
    const fontSizeOf = (element) => +(getComputedStyle(element).fontSize || '').replace('px', '')
    const unreadableText = visibleText.filter((element) => fontSizeOf(element) < 10).slice(0, 8).map((element) => ({
      tag: element.tagName.toLowerCase(),
      className: typeof element.className === 'string' ? element.className.slice(0, 100) : '',
      fontSize: getComputedStyle(element).fontSize,
      text: (element.textContent || '').trim().slice(0, 80),
    }))
    return {
      path: location.hash,
      title: document.title,
      blockedByAuth: /完成多因素认证后进入平台|登录 CV运营管理平台/.test(document.body.innerText),
      loading: /正在加载页面/.test(document.body.innerText),
      textLength: document.body.innerText.trim().length,
      meaningful: document.body.innerText.trim().length >= 40 && !/正在加载页面|当前模块加载失败/.test(document.body.innerText),
      viewport,
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
      mainContentWidth: mainContent?.clientWidth || 0,
      mainContentScrollWidth: mainContent?.scrollWidth || 0,
      mainContentOverflow: Boolean(mainContent && mainContent.scrollWidth > mainContent.clientWidth + 1),
      offenders,
      unreadableText,
      compactTextCount: visibleText.filter((element) => fontSizeOf(element) < 11).length,
    }
  })()`)
}

async function capture(client, filename) {
  const result = await client.send('Page.captureScreenshot', { format: 'png', fromSurface: true })
  await writeFile(path.join(outputDir, filename), Buffer.from(result.data, 'base64'))
}

async function openMobileNavigation(client) {
  const toggleState = await evaluate(client, `(() => {
    const toggle = document.querySelector('.mobile-nav-toggle')
    if (!toggle) return { toggled: false, reason: 'missing', url: location.href, width: document.documentElement.clientWidth, title: document.title, body: document.body.innerText.trim().slice(0, 160) }
    const display = getComputedStyle(toggle).display
    if (display === 'none') return { toggled: false, reason: 'hidden', display, url: location.href, width: document.documentElement.clientWidth, title: document.title, body: document.body.innerText.trim().slice(0, 160) }
    toggle.click()
    return { toggled: true, display, url: location.href, width: document.documentElement.clientWidth, title: document.title }
  })()`)
  if (!toggleState.toggled) throw new Error(`Mobile navigation toggle is unavailable: ${JSON.stringify(toggleState)}`)
  await delay(120)
  const opened = await evaluate(client, `(() => {
    const toggle = document.querySelector('.mobile-nav-toggle')
    const drawer = document.querySelector('.mobile-nav-drawer')
    if (!drawer) return { opened: false, reason: 'drawer-missing' }
    const rect = drawer.getBoundingClientRect()
    const labels = [...drawer.querySelectorAll('.nav-item span')].filter((item) => {
      const itemRect = item.getBoundingClientRect()
      const style = getComputedStyle(item)
      return style.display !== 'none' && style.visibility !== 'hidden' && itemRect.width > 0 && itemRect.height > 0
    }).map((item) => item.textContent?.trim() || '')
    return {
      opened: true,
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      viewport: document.documentElement.clientWidth,
      labels,
      backdrop: Boolean(document.querySelector('.mobile-nav-backdrop')),
      expanded: toggle.getAttribute('aria-expanded'),
    }
  })()`)
  if (!opened.opened || !opened.backdrop || opened.expanded !== 'true' || opened.left < 0 || opened.right > opened.viewport || opened.labels.length < 10 || !opened.labels.includes('资源中心')) {
    throw new Error(`Mobile navigation drawer is incomplete: ${JSON.stringify(opened)}`)
  }
  return opened
}

async function navigateFromMobileDrawer(client, label) {
  const result = await evaluate(client, `(() => {
    const drawer = document.querySelector('.mobile-nav-drawer')
    const target = drawer && [...drawer.querySelectorAll('.nav-item')].find((button) => button.textContent?.trim().includes(${JSON.stringify(label)}))
    if (!target || target.disabled) return { navigated: false }
    target.click()
    return {
      navigated: true,
      path: location.hash,
      drawerOpen: Boolean(document.querySelector('.mobile-nav-drawer')),
    }
  })()`)
  await delay(250)
  const settled = await evaluate(client, `(() => ({ path: location.hash, drawerOpen: Boolean(document.querySelector('.mobile-nav-drawer')) }))()`)
  const combined = { ...result, ...settled }
  if (!combined.navigated || combined.path !== '/resources' && combined.path !== '#/resources' || combined.drawerOpen) {
    throw new Error(`Mobile navigation did not close on route change: ${JSON.stringify(combined)}`)
  }
  return combined
}

async function verifyOverviewPendingCount(client) {
  const result = await evaluate(client, `(() => {
    const panel = document.querySelector('.alerts-panel')
    const badge = panel?.querySelector('.count-circle')
    const items = panel ? [...panel.querySelectorAll('.alert-item')] : []
    return {
      badge: Number.parseInt(badge?.textContent || '-1', 10),
      ariaLabel: badge?.getAttribute('aria-label') || '',
      visibleItems: items.length,
      titles: items.map((item) => item.querySelector('strong')?.textContent?.trim() || ''),
    }
  })()`)
  if (!Number.isFinite(result.badge) || result.badge !== result.visibleItems || result.ariaLabel !== `${result.badge} 项待处理`) {
    throw new Error(`Overview pending count contradicts visible items: ${JSON.stringify(result)}`)
  }
  return result
}

async function openWallboardFromOverview(client) {
  const entered = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('button')].find((button) => button.textContent?.includes('进入运营大屏'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!entered) throw new Error('Overview did not expose an operations wallboard action')
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const panel = document.querySelector('.wallboard-events')
      const badge = panel?.querySelector('header b')
      const buttons = panel ? [...panel.querySelectorAll('.wallboard-event-item')] : []
      const footerText = document.querySelector('.wallboard-footer')?.textContent || ''
      return {
        path: location.hash,
        ready: Boolean(document.querySelector('.operations-wallboard') && panel),
        dataReady: Boolean(footerText && !footerText.includes('等待首批数据')),
        badge: Number.parseInt(badge?.textContent || '-1', 10),
        buttonCount: buttons.length,
        empty: Boolean(panel?.querySelector('.wallboard-empty')),
        actions: buttons.map((button) => ({
          title: button.querySelector('strong')?.textContent?.trim() || '',
          action: button.querySelector('em')?.textContent?.trim() || '',
          module: button.dataset.module || '',
          ariaLabel: button.getAttribute('aria-label') || '',
        })),
      }
    })()`)
    if (state.ready && state.dataReady && state.path === '#/wallboard') {
      if (!Number.isFinite(state.badge) || state.badge !== state.buttonCount || Boolean(state.badge === 0) !== state.empty) {
        throw new Error(`Wallboard pending count contradicts actionable items: ${JSON.stringify(state)}`)
      }
      if (state.actions.some((item) => !item.title || !item.action || !item.module || !item.ariaLabel.includes(item.title))) {
        throw new Error(`Wallboard pending actions are incomplete: ${JSON.stringify(state)}`)
      }
      return state
    }
    await delay(200)
  }
  throw new Error('Operations wallboard did not finish rendering from overview')
}

async function drillDownWallboardPending(client) {
  const selected = await evaluate(client, `(() => {
    const buttons = [...document.querySelectorAll('.wallboard-event-item')]
    const target = buttons.find((button) => button.textContent?.includes('查看容量')) || buttons[0]
    if (!target || target.disabled) return null
    const result = {
      title: target.querySelector('strong')?.textContent?.trim() || '',
      action: target.querySelector('em')?.textContent?.trim() || '',
      module: target.dataset.module || '',
    }
    target.click()
    return result
  })()`)
  if (!selected?.module) return { skipped: true, reason: '当前没有待处理事项', path: await evaluate(client, 'location.hash') }
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      path: location.hash,
      shellRestored: Boolean(document.querySelector('.app-shell .main-content')),
      wallboardClosed: !document.querySelector('.operations-wallboard'),
    }))()`)
    if (state.path === `#/${selected.module}` && state.shellRestored && state.wallboardClosed) return { ...selected, ...state }
    await delay(200)
  }
  throw new Error(`Wallboard pending item did not open its management module: ${JSON.stringify(selected)}`)
}

async function clickButtonByText(client, label) {
  return evaluate(client, `(() => {
    const target = [...document.querySelectorAll('button')].find((button) => button.textContent?.trim().includes(${JSON.stringify(label)}))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
}

async function exerciseGbCredentialWizard(client) {
  const opened = await evaluate(client, `(() => {
    const tab = [...document.querySelectorAll('button')].find((button) => button.textContent?.trim() === '国标平台')
    if (!tab || tab.disabled) return { opened: false, stage: 'tab' }
    tab.click()
    return { opened: true }
  })()`)
  if (!opened.opened) throw new Error(`GB28181 platform tab is unavailable: ${JSON.stringify(opened)}`)
  await delay(180)
  const dialogOpened = await clickButtonByText(client, '添加国标平台')
  if (!dialogOpened) throw new Error('GB28181 credential wizard is unavailable')
  await delay(120)
  for (let step = 1; step < 4; step += 1) {
    const advanced = await evaluate(client, `(() => {
      const target = [...document.querySelectorAll('.modal footer button')].find((button) => button.textContent?.trim() === '下一步')
      if (!target || target.disabled) return false
      target.click()
      return true
    })()`)
    if (!advanced) throw new Error(`GB28181 credential wizard could not advance from step ${step}`)
    await delay(80)
  }
  const state = await evaluate(client, `(() => {
    const dialog = document.querySelector('.modal:has(.gb-wizard)')
    const authLabel = [...(dialog?.querySelectorAll('label') || [])].find((label) => label.textContent?.includes('网关接口鉴权'))
    const select = authLabel?.querySelector('select')
    const defaultState = {
      value: select?.value || '',
      options: [...(select?.options || [])].map((option) => ({ value: option.value, label: option.textContent?.trim() || '' })),
      noTokenNote: Boolean(dialog && dialog.textContent?.includes('当前不需要令牌')),
      passwordFields: dialog?.querySelectorAll('input[type="password"]').length || 0,
    }
    if (select) {
      select.value = 'basic'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }
    return defaultState
  })()`)
  await delay(100)
  const basic = await evaluate(client, `(() => {
    const dialog = document.querySelector('.modal:has(.gb-wizard)')
    const rect = dialog?.getBoundingClientRect()
    const body = dialog?.querySelector('.modal-body')
    return {
      username: Boolean([...dialog.querySelectorAll('label')].find((label) => label.textContent?.includes('网关用户名'))?.querySelector('input')),
      password: Boolean([...dialog.querySelectorAll('label')].find((label) => label.textContent?.includes('网关密码'))?.querySelector('input[type="password"]')),
      secretReferenceVisible: dialog.textContent?.includes('网关密钥引用') || false,
      autoEncryptionNote: dialog.textContent?.includes('平台自动加密') || false,
      dialogLeft: Math.round(rect?.left || 0),
      dialogRight: Math.round(rect?.right || 0),
      viewport: document.documentElement.clientWidth,
      modalOverflow: Boolean(body && body.scrollWidth > body.clientWidth + 1),
    }
  })()`)
  const requiredOptions = ['none', 'bearer', 'basic', 'query']
  if (
    state.value !== 'none'
    || !requiredOptions.every((value) => state.options.some((option) => option.value === value))
    || !state.noTokenNote
    || state.passwordFields !== 0
    || !basic.username
    || !basic.password
    || basic.secretReferenceVisible
    || !basic.autoEncryptionNote
    || basic.dialogLeft < 0
    || basic.dialogRight > basic.viewport
    || basic.modalOverflow
  ) throw new Error(`GB28181 credential wizard is incomplete: ${JSON.stringify({ state, basic })}`)
  return { defaultState: state, basic }
}

async function openEvaluationReport(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const result = await evaluate(client, `(async () => {
      const rows = [...document.querySelectorAll('.eval-table tbody tr')]
      const realRows = rows.filter((row) => !row.textContent?.includes('演示样例'))
      const candidates = []
      for (const row of realRows) {
        const evaluationId = row.textContent?.match(/EVAL-[A-F0-9]{8}/)?.[0] || ''
        let failureTotal = 0
        if (evaluationId) {
          const response = await fetch('/api/evaluations/' + evaluationId + '/samples?failure_only=true&page_size=1')
          if (response.ok) failureTotal = Number((await response.json()).failure_total || 0)
        }
        candidates.push({ row, evaluationId, failureTotal })
      }
      candidates.sort((left, right) => right.failureTotal - left.failureTotal)
      const chosen = candidates[0]
      const row = chosen?.row || rows[0]
      const target = [...(row?.querySelectorAll('button') || [])].find((button) => button.textContent?.trim().includes('查看'))
      if (!target || target.disabled) return null
      const isReal = Boolean(chosen)
      const rowText = row.textContent?.trim().slice(0, 240) || ''
      target.click()
      return { isReal, rowText, evaluationId: chosen?.evaluationId || '', failureTotal: chosen?.failureTotal || 0 }
    })()`)
    if (result) return result
    await delay(200)
  }
  return null
}

async function waitForEvaluationReport(client, expectFeedbackPanel, expectedFailureTotal = 0) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const report = document.querySelector('.evaluation-report')
      const panel = document.querySelector('.evaluation-feedback-panel')
      const readonly = document.querySelector('.evaluation-feedback-readonly')
      const body = document.querySelector('.modal-body')
      return {
        visible: Boolean(report),
        feedbackPanel: Boolean(panel),
        feedbackReadonly: Boolean(readonly),
        failureRows: document.querySelectorAll('.evaluation-feedback-samples > label').length,
        sampleRows: document.querySelectorAll('.evaluation-preview-strip > button').length,
        datasetOptions: document.querySelectorAll('.evaluation-feedback-controls select option').length,
        filterButton: [...document.querySelectorAll('.evaluation-report button')].some((button) => /只看失败|显示全部样本/.test(button.textContent || '')),
        modalOverflow: Boolean(body && body.scrollWidth > body.clientWidth + 1),
      }
    })()`)
    const evidenceReady = !expectFeedbackPanel || state.feedbackPanel || state.feedbackReadonly
    const failuresReady = !expectedFailureTotal || state.failureRows > 0 || (state.feedbackReadonly && state.sampleRows > 0 && state.filterButton)
    if (state.visible && evidenceReady && failuresReady) return state
    await delay(200)
  }
  throw new Error('Evaluation report did not finish rendering')
}

async function clickEventActionByText(client, label) {
  return evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.review-actions button')]
      .find((button) => button.textContent?.trim().includes(${JSON.stringify(label)}))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
}

async function clickControlByTitle(client, title) {
  return evaluate(client, `(() => {
    const target = [...document.querySelectorAll('button,[role="button"]')].find((element) => element.getAttribute('title') === ${JSON.stringify(title)})
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
}

async function clickTaskRunByText(client, label) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const clicked = await evaluate(client, `(() => {
      const target = [...document.querySelectorAll('.task-run-history button')]
        .find((button) => button.textContent?.includes(${JSON.stringify(label)}))
      if (!target || target.disabled) return false
      target.click()
      return true
    })()`)
    if (clicked) return true
    await delay(200)
  }
  return false
}

async function verifyTaskActionIcons(client) {
  const state = await evaluate(client, `(() => {
    const buttons = [...document.querySelectorAll('.task-table tbody tr:first-child .task-actions > .button')]
    const iconWidths = buttons.map((button) => button.querySelector('svg')?.getBoundingClientRect().width || 0)
    return {
      buttonCount: buttons.length,
      iconCount: iconWidths.filter((width) => width > 0).length,
      minIconWidth: iconWidths.length ? Math.min(...iconWidths) : 0,
    }
  })()`)
  if (state.buttonCount && (state.iconCount !== state.buttonCount || state.minIconWidth < 12)) {
    throw new Error(`Task action icons are not visibly rendered: ${JSON.stringify(state)}`)
  }
  return state
}

async function clickRetriedTaskRun(client) {
  return evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.task-run-history button')]
      .find((button) => /(?:[2-9]|[1-9]\\d+) 次尝试/.test(button.textContent || ''))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
}

async function waitForAcceptancePreflight(client, modeLabel) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      visible: Boolean(document.querySelector('.task-acceptance-setup')),
      mode: document.querySelector('.task-acceptance-segments button.active')?.textContent?.trim() || '',
      checks: document.querySelectorAll('.task-acceptance-preflight article').length,
      text: document.querySelector('.task-acceptance-preflight')?.textContent?.trim().slice(0, 500) || '',
    }))()`)
    if (state.visible && state.mode.includes(modeLabel) && state.checks >= 4) return state
    await delay(200)
  }
  throw new Error('Task acceptance preflight did not finish rendering')
}

async function waitForTaskAcceptanceResult(client) {
  for (let attempt = 0; attempt < 360; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const result = document.querySelector('.task-acceptance-result')
      const summary = [...document.querySelectorAll('.task-run-summary strong')].map((item) => item.textContent?.trim() || '')
      return {
        visible: Boolean(result),
        verdict: result?.querySelector('header .status')?.textContent?.trim() || '',
        report: result?.querySelector('header strong')?.textContent?.trim() || '',
        checks: document.querySelectorAll('.task-acceptance-checks article').length,
        failed: document.querySelectorAll('.task-acceptance-checks article.failed').length,
        timeline: document.querySelectorAll('.task-acceptance-timeline > span').length,
        nodes: document.querySelectorAll('.task-run-layout > aside button').length,
        images: document.querySelectorAll('.task-run-images img').length,
        summary,
        error: document.querySelector('.task-run-conclusion.error')?.textContent?.trim() || '',
        notice: document.querySelector('.notice.error')?.textContent?.trim() || '',
      }
    })()`)
    if (state.visible) return state
    if (state.notice) throw new Error(`Task acceptance failed before the result opened: ${state.notice}`)
    await delay(500)
  }
  throw new Error('Task acceptance did not finish within 180 seconds')
}

async function waitForTaskCapacityPlan(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      visible: Boolean(document.querySelector('.task-capacity-plan')),
      loading: Boolean(document.querySelector('.task-capacity-plan .inline-state')),
      metrics: document.querySelectorAll('.task-capacity-metrics > div').length,
      models: document.querySelectorAll('.task-capacity-models > div').length,
      reasons: document.querySelectorAll('.task-capacity-reasons > p').length,
      state: [...(document.querySelector('.task-capacity-plan')?.classList || [])].find((name) => ['safe', 'warning', 'blocked'].includes(name)) || '',
      text: document.querySelector('.task-capacity-plan')?.textContent?.trim().slice(0, 500) || '',
    }))()`)
    if (state.visible && !state.loading && state.metrics === 4 && state.state) return state
    await delay(200)
  }
  throw new Error('Task capacity plan did not finish rendering')
}

async function closeModal(client) {
  return evaluate(client, `(() => {
    const target = document.querySelector('.modal > header button[aria-label="关闭"]')
    if (!target) return false
    target.click()
    return true
  })()`)
}

async function openDisasterRecoveryPanel(client) {
  const opened = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.settings-nav button')]
      .find((button) => button.textContent?.includes('灾备演练'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!opened) throw new Error('System center did not expose the disaster recovery module')
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const panel = document.querySelector('.disaster-recovery-content')
      const summary = document.querySelector('.disaster-summary-grid')
      const coverage = document.querySelector('.disaster-coverage-note')
      const tableScroll = document.querySelector('.disaster-run-table')
      const table = tableScroll?.querySelector('table')
      const error = panel?.querySelector('.inline-state.error')?.textContent?.trim() || ''
      const summaryCards = [...(summary?.querySelectorAll(':scope > article') || [])]
      const panelRect = panel?.getBoundingClientRect()
      const tableRect = tableScroll?.getBoundingClientRect()
      return {
        visible: Boolean(panel && summary && coverage && table),
        loading: Boolean(panel?.querySelector('.inline-state.loading')),
        error,
        summaryCards: summaryCards.length,
        summaryContained: Boolean(panelRect && summaryCards.every((card) => {
          const rect = card.getBoundingClientRect()
          return rect.left >= panelRect.left - 1 && rect.right <= panelRect.right + 1
        })),
        coverageText: coverage?.textContent?.trim() || '',
        tableRows: table?.querySelectorAll('tbody tr').length || 0,
        tableScrollable: Boolean(tableScroll && getComputedStyle(tableScroll).overflowX === 'auto'),
        tableContained: Boolean(tableRect && tableRect.left >= -1 && tableRect.right <= document.documentElement.clientWidth + 1),
        createAction: [...(panel?.querySelectorAll('.admin-head button') || [])]
          .some((button) => button.textContent?.includes('创建数据库备份')),
      }
    })()`)
    if (state.error) throw new Error(`Disaster recovery panel failed: ${state.error}`)
    if (state.visible && !state.loading) {
      if (
        state.summaryCards !== 4
        || !state.summaryContained
        || !state.coverageText.includes('仅平台数据库')
        || !state.tableRows
        || !state.tableScrollable
        || !state.tableContained
        || !state.createAction
      ) throw new Error(`Disaster recovery panel is incomplete: ${JSON.stringify(state)}`)
      return state
    }
    await delay(200)
  }
  throw new Error('Disaster recovery panel did not finish rendering')
}

async function openAuditPanel(client) {
  const opened = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.settings-nav button')]
      .find((button) => button.textContent?.includes('审计日志'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!opened) throw new Error('System center did not expose the audit module')
  let lastState = null
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const panel = document.querySelector('.audit-log-content')
      const integrity = panel?.querySelector('.audit-integrity-strip')
      const tableScroll = panel?.querySelector('.audit-table-scroll')
      const table = tableScroll?.querySelector('table')
      const tableRect = tableScroll?.getBoundingClientRect()
      const error = panel?.querySelector('.inline-state.error')?.textContent?.trim() || ''
      return {
        visible: Boolean(panel && integrity && table),
        loading: Boolean(panel?.querySelector('.inline-state.loading')),
        error,
        integrityClass: integrity?.className || '',
        integrityText: integrity?.textContent?.trim() || '',
        tableRows: table?.querySelectorAll('tbody tr').length || 0,
        sourceCells: table?.querySelectorAll('tbody tr td:nth-child(4) code').length || 0,
        resultCells: table?.querySelectorAll('tbody tr td:nth-child(5) .status').length || 0,
        tableScrollable: Boolean(tableScroll && getComputedStyle(tableScroll).overflowX === 'auto'),
        tableContained: Boolean(tableRect && tableRect.left >= -1 && tableRect.right <= document.documentElement.clientWidth + 1),
        verifyAction: [...(panel?.querySelectorAll('.admin-head button') || [])]
          .some((button) => button.textContent?.includes('验证完整性')),
      }
    })()`)
    lastState = state
    if (state.error) throw new Error(`Audit panel failed: ${state.error}`)
    if (state.visible && !state.loading) {
      const complete = state.integrityClass.includes('verified')
        && state.integrityText.includes('审计链完整')
        && state.tableRows > 0
        && state.sourceCells === state.tableRows
        && state.resultCells === state.tableRows
        && state.tableScrollable
        && state.tableContained
        && state.verifyAction
      if (complete) return state
    }
    await delay(200)
  }
  throw new Error(`Audit panel did not finish rendering: ${JSON.stringify(lastState)}`)
}

async function openAuditDetail(client) {
  const opened = await evaluate(client, `(() => {
    const target = document.querySelector('.audit-table-scroll tbody tr:first-child button')
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!opened) throw new Error('Audit table did not expose a detail action')
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const modal = document.querySelector('.modal:has(.audit-detail-grid)')
      const body = modal?.querySelector('.modal-body')
      const detail = modal?.querySelector('.audit-detail-grid')
      const rect = modal?.getBoundingClientRect()
      return {
        visible: Boolean(modal && detail),
        facts: detail?.querySelectorAll('dl > div').length || 0,
        hashRows: detail?.querySelectorAll('.audit-hash-chain label').length || 0,
        jsonBlocks: detail?.querySelectorAll('pre').length || 0,
        verified: Boolean(detail?.querySelector('.audit-detail-integrity.verified')),
        contained: Boolean(rect && rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1),
        bodyOverflow: Boolean(body && body.scrollWidth > body.clientWidth + 1),
      }
    })()`)
    if (state.visible) {
      if (state.facts < 10 || state.hashRows !== 2 || state.jsonBlocks !== 3 || !state.verified || !state.contained || state.bodyOverflow) {
        throw new Error(`Audit detail is incomplete: ${JSON.stringify(state)}`)
      }
      return state
    }
    await delay(150)
  }
  throw new Error('Audit detail did not finish rendering')
}

async function openExportApprovalPanel(client) {
  const opened = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.settings-nav button')]
      .find((button) => button.textContent?.includes('导出审批'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!opened) throw new Error('System center did not expose the export approval module')
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const panel = document.querySelector('.export-approval-content')
      const rect = panel?.getBoundingClientRect()
      const tableScroll = panel?.querySelector('.export-approval-table')
      const tableRect = tableScroll?.getBoundingClientRect()
      const empty = panel?.querySelector('.audit-empty')?.textContent?.trim() || ''
      return {
        visible: Boolean(panel),
        loading: Boolean(panel?.querySelector('.inline-state:not(.error)')),
        error: panel?.querySelector('.inline-state.error')?.textContent?.trim() || '',
        policy: panel?.querySelector('.export-policy-strip')?.textContent?.trim() || '',
        stats: panel?.querySelectorAll('.export-approval-stats article').length || 0,
        filter: Boolean(panel?.querySelector('select[aria-label="导出申请状态"]')),
        tableRows: panel?.querySelectorAll('.export-approval-table tbody tr').length || 0,
        empty,
        contained: Boolean(rect && rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1),
        tableContained: !tableRect || (tableRect.left >= -1 && tableRect.right <= document.documentElement.clientWidth + 1),
      }
    })()`)
    if (state.error) throw new Error(`Export approval panel failed: ${state.error}`)
    if (state.visible && !state.loading) {
      if (!state.policy.includes('导出审批已') || state.stats !== 4 || !state.filter || (!state.tableRows && !state.empty) || !state.contained || !state.tableContained) {
        throw new Error(`Export approval panel is incomplete: ${JSON.stringify(state)}`)
      }
      return state
    }
    await delay(200)
  }
  throw new Error('Export approval panel did not finish rendering')
}

async function openWorkOrderPanelAndEditor(client) {
  const opened = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.settings-nav button')]
      .find((button) => button.textContent?.includes('工单系统'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!opened) throw new Error('System center did not expose the work-order module')

  let panelState = null
  for (let attempt = 0; attempt < 40; attempt += 1) {
    panelState = await evaluate(client, `(() => {
      const panel = document.querySelector('.work-order-center-content')
      const rect = panel?.getBoundingClientRect()
      const empty = panel?.querySelector('.notification-channel-empty')?.textContent?.trim() || ''
      const connectorRows = panel?.querySelectorAll('.work-order-connector-table tbody tr').length || 0
      const syncEmpty = panel?.querySelector('.notification-delivery-empty')?.textContent?.trim() || ''
      return {
        visible: Boolean(panel),
        loading: Boolean(panel?.querySelector('.inline-state.loading')),
        error: panel?.querySelector('.inline-state.error')?.textContent?.trim() || '',
        stats: panel?.querySelectorAll('.notification-summary-band > article').length || 0,
        connectorRows,
        empty,
        syncFilter: Boolean(panel?.querySelector('select[aria-label="工单同步状态"]')),
        syncEmpty,
        createAction: [...(panel?.querySelectorAll('.admin-head button') || [])]
          .some((button) => button.textContent?.includes('新增连接器')),
        contained: Boolean(rect && rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1),
      }
    })()`)
    if (panelState.error) throw new Error(`Work-order panel failed: ${panelState.error}`)
    if (panelState.visible && !panelState.loading) break
    await delay(200)
  }
  if (
    !panelState?.visible
    || panelState.stats !== 4
    || (!panelState.connectorRows && !panelState.empty.includes('尚未连接第三方工单系统'))
    || !panelState.syncFilter
    || (!panelState.connectorRows && !panelState.syncEmpty.includes('尚无外部工单同步记录'))
    || !panelState.createAction
    || !panelState.contained
  ) throw new Error(`Work-order panel is incomplete: ${JSON.stringify(panelState)}`)

  const editorOpened = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.work-order-center-content .admin-head button')]
      .find((button) => button.textContent?.includes('新增连接器'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!editorOpened) throw new Error('Work-order panel did not open the connector editor')

  let editorState = null
  for (let attempt = 0; attempt < 40; attempt += 1) {
    editorState = await evaluate(client, `(() => {
      const modal = document.querySelector('.modal:has(.work-order-connector-form)')
      const body = modal?.querySelector('.modal-body')
      const form = modal?.querySelector('.work-order-connector-form')
      const rect = modal?.getBoundingClientRect()
      const controls = [...(form?.querySelectorAll('input,select') || [])]
      const clippedControls = controls.filter((control) => {
        const controlRect = control.getBoundingClientRect()
        return controlRect.left < (rect?.left || 0) - 1 || controlRect.right > (rect?.right || 0) + 1
      }).length
      return {
        visible: Boolean(modal && body && form),
        title: modal?.querySelector('h2')?.textContent?.trim() || '',
        labels: form?.querySelectorAll('label').length || 0,
        controls: controls.length,
        footerLabels: [...(modal?.querySelectorAll('footer button') || [])].map((button) => button.textContent?.trim() || ''),
        contained: Boolean(rect && rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1),
        bodyHorizontalOverflow: Boolean(body && body.scrollWidth > body.clientWidth + 1),
        formHorizontalOverflow: Boolean(form && form.scrollWidth > form.clientWidth + 1),
        verticallyScrollable: Boolean(body && body.scrollHeight > body.clientHeight + 1 && ['auto', 'scroll'].includes(getComputedStyle(body).overflowY)),
        clippedControls,
      }
    })()`)
    if (editorState.visible) break
    await delay(150)
  }
  if (
    !editorState?.visible
    || editorState.title !== '新增工单连接器'
    || editorState.labels < 10
    || editorState.controls < 10
    || !editorState.footerLabels.includes('取消')
    || !editorState.footerLabels.includes('创建连接器')
    || !editorState.contained
    || editorState.bodyHorizontalOverflow
    || editorState.formHorizontalOverflow
    || editorState.clippedControls
  ) throw new Error(`Work-order connector editor is incomplete: ${JSON.stringify(editorState)}`)
  return { panel: panelState, editor: editorState }
}

async function openToolbarExportDialog(client) {
  let opened = false
  for (let attempt = 0; attempt < 40 && !opened; attempt += 1) {
    opened = await evaluate(client, `(() => {
      const button = [...document.querySelectorAll('.toolbar .toolbar-right button')]
        .find((item) => item.textContent?.trim() === '导出' && item.closest('section')?.querySelector('tbody tr'))
      if (!button || button.disabled) return false
      button.click()
      return true
    })()`)
    if (!opened) await delay(200)
  }
  if (!opened) throw new Error('Current data table did not expose the governed export action')
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const modal = document.querySelector('.modal:has(.export-request-dialog)')
      const body = modal?.querySelector('.modal-body')
      const rect = modal?.getBoundingClientRect()
      const preview = modal?.querySelector('.export-preview-summary')
      const summaryValues = [...(preview?.querySelectorAll(':scope > div strong') || [])].map((item) => item.textContent?.trim() || '')
      return {
        visible: Boolean(modal),
        summaryValues,
        fields: preview?.querySelector('p strong')?.textContent?.trim() || '',
        reason: Boolean(modal?.querySelector('.export-reason textarea')),
        history: Boolean(modal?.querySelector('.export-history')),
        submit: [...(modal?.querySelectorAll('footer button') || [])].some((button) => /提交审批|生成并下载/.test(button.textContent || '')),
        contained: Boolean(rect && rect.left >= -1 && rect.right <= document.documentElement.clientWidth + 1 && rect.top >= -1 && rect.bottom <= document.documentElement.clientHeight + 1),
        bodyOverflow: Boolean(body && body.scrollWidth > body.clientWidth + 1),
      }
    })()`)
    if (state.visible) {
      if (state.summaryValues.length !== 3 || !state.fields || !state.reason || !state.history || !state.submit || !state.contained || state.bodyOverflow) {
        throw new Error(`Governed export dialog is incomplete: ${JSON.stringify(state)}`)
      }
      return state
    }
    await delay(150)
  }
  throw new Error('Governed export dialog did not finish rendering')
}

async function openDataDeleteConfirm(client) {
  let clicked = false
  for (let attempt = 0; attempt < 30; attempt += 1) {
    clicked = await evaluate(client, `(() => {
      const target = document.querySelector('.dataset-table tbody tr:first-child button[title="删除数据集"]')
      if (!target || target.disabled) return false
      target.click()
      return true
    })()`)
    if (clicked) break
    await delay(100)
  }
  if (!clicked) return null
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const dialog = document.querySelector('.global-confirm-dialog')
      const modal = dialog?.closest('.modal')
      const footerLabels = [...(modal?.querySelectorAll('footer button') || [])].map((button) => button.textContent?.trim() || '')
      return {
        visible: Boolean(dialog && modal),
        title: modal?.querySelector('header h2')?.textContent?.trim() || '',
        message: dialog?.querySelector('span')?.textContent?.trim() || '',
        footerLabels,
        overflow: Boolean(modal && modal.scrollWidth > modal.clientWidth + 1),
      }
    })()`)
    if (state.visible) return state
    await delay(100)
  }
  throw new Error('Global confirmation dialog did not render')
}

async function cancelGlobalConfirm(client) {
  const cancelled = await evaluate(client, `(() => {
    const modal = document.querySelector('.global-confirm-dialog')?.closest('.modal')
    const target = [...(modal?.querySelectorAll('footer button') || [])].find((button) => button.textContent?.trim() === '取消')
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!cancelled) return false
  await delay(100)
  return evaluate(client, `!document.querySelector('.global-confirm-dialog')`)
}

async function waitForEventRoster(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const state = await evaluate(client, `(async () => {
      const response = await fetch('/api/on-call-shifts')
      const payload = await response.json()
      return {
        visible: Boolean(document.querySelector('.on-call-manager')),
        loading: Boolean(document.querySelector('.on-call-list .inline-state')),
        availableUsers: document.querySelectorAll('.on-call-form label:nth-of-type(2) select option').length - 1,
        expectedUsers: payload.available_users?.length || 0,
        rows: document.querySelectorAll('.on-call-list article').length,
        expectedRows: payload.items?.length || 0,
        activeRows: document.querySelectorAll('.on-call-list article.active').length,
        expectedActiveRows: payload.active?.length || 0,
        modalOverflow: (() => {
          const body = document.querySelector('.modal-body')
          return Boolean(body && body.scrollWidth > body.clientWidth + 1)
        })(),
      }
    })()`)
    if (state.visible && !state.loading && state.availableUsers >= state.expectedUsers && state.rows >= state.expectedRows) return state
    await delay(200)
  }
  throw new Error('Event on-call roster did not finish rendering')
}

async function openEventRoster(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    if (await clickButtonByText(client, '值班配置')) return true
    await delay(200)
  }
  return false
}

async function openEventHandover(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    if (await clickButtonByText(client, '交接班')) return true
    await delay(200)
  }
  return false
}

async function waitForEventHandover(client, hours = 24) {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(async () => {
      const response = await fetch('/api/on-call-shifts/handover?hours=${hours}')
      const payload = await response.json()
      const root = document.querySelector('.on-call-handover')
      const modal = root?.closest('.modal')
      const eventTable = root?.querySelector('.handover-event-table')
      return {
        visible: Boolean(root && modal),
        loading: Boolean(root?.querySelector('.inline-state')),
        summaryCells: root?.querySelectorAll('.handover-summary > div').length || 0,
        shiftRows: root?.querySelectorAll('.handover-shift-list article').length || 0,
        expectedShiftRows: payload.shifts?.length || 0,
        eventRows: root?.querySelectorAll('.handover-event-table tbody tr').length || 0,
        expectedEventRows: Math.min(payload.handover_items?.length || 0, 100),
        activeWindow: root?.querySelector('.handover-toolbar .segmented button.active')?.textContent?.trim() || '',
        modalOverflow: Boolean(modal && modal.scrollWidth > modal.clientWidth + 1),
        internalTableScroll: Boolean(eventTable && eventTable.scrollWidth > eventTable.clientWidth + 1),
      }
    })()`)
    if (state.visible && !state.loading && state.summaryCells === 6 && state.shiftRows >= state.expectedShiftRows && state.eventRows >= state.expectedEventRows) return state
    await delay(200)
  }
  throw new Error(`Event handover report did not finish rendering for ${hours} hours`)
}

async function createEventOnCallShift(client) {
  const filled = await evaluate(client, `(() => {
    const form = document.querySelector('.on-call-form')
    if (!form) return false
    const team = form.querySelector('input[placeholder="例如：消防应急组"]')
    const selects = form.querySelectorAll('select')
    if (!team || selects.length < 2) return false
    const setValue = (control, value) => {
      const setter = Object.getOwnPropertyDescriptor(control.constructor.prototype, 'value')?.set
      setter?.call(control, value)
      control.dispatchEvent(new Event('input', { bubbles: true }))
      control.dispatchEvent(new Event('change', { bubbles: true }))
    }
    setValue(team, '响应式验收值班组')
    const primary = [...selects[0].options].find((option) => option.value === 'USR-003') || selects[0].options[1]
    setValue(selects[0], primary?.value || '')
    return Boolean(primary?.value)
  })()`)
  if (!filled || !await clickButtonByText(client, '创建班次')) throw new Error('Event on-call shift form could not be submitted')
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      activeRows: document.querySelectorAll('.on-call-list article.active').length,
      activeText: document.querySelector('.on-call-list article.active')?.textContent?.trim() || '',
    }))()`)
    if (state.activeRows > 0) return state
    await delay(200)
  }
  throw new Error('Created event on-call shift did not become active')
}

async function exerciseEventDispatch(client) {
  const readState = () => evaluate(client, `(() => ({
    state: document.querySelector('.event-flow-track > div.active span')?.textContent?.trim() || '',
    eventId: document.querySelector('.event-detail-head p')?.textContent?.split('·')[0]?.trim() || '',
    assignee: document.querySelector('.review-success strong')?.textContent?.trim() || '',
    workOrder: document.querySelector('.review-success small')?.textContent?.trim() || '',
    hasSla: Boolean(document.querySelector('.event-operation-sla')),
    slaText: document.querySelector('.event-operation-sla')?.textContent?.trim() || '',
    notice: document.querySelector('.notice.error')?.textContent?.trim() || '',
  }))()`)
  let current = await readState()
  if (!['待研判', '待派单', '待接单', '处置中'].includes(current.state)) {
    const selectedState = await evaluate(client, `(() => {
      const preferred = ['待接单', '待派单', '待研判', '处置中']
      const rows = [...document.querySelectorAll('.event-table tbody tr')]
      for (const state of preferred) {
        const row = rows.find((item) => item.querySelector('td:last-child')?.textContent?.trim().includes(state))
        if (row) { row.click(); return state }
      }
      return ''
    })()`)
    if (!selectedState) {
      const available = await evaluate(client, `[...document.querySelectorAll('.event-table tbody tr td:last-child')].map((item) => item.textContent?.trim() || '')`)
      throw new Error(`No event can exercise dispatch; available states: ${JSON.stringify(available)}`)
    }
    for (let attempt = 0; attempt < 30; attempt += 1) {
      current = await readState()
      if (current.state === selectedState) break
      await delay(200)
    }
  }
  if (current.state === '处置中' && current.assignee && current.hasSla) {
    await evaluate(client, `document.querySelector('.event-detail')?.scrollIntoView({ block: 'start' })`)
    await delay(150)
    return { ...current, reused: true }
  }
  if (current.state === '待研判' && await clickEventActionByText(client, '确认有效')) {
    for (let attempt = 0; attempt < 30; attempt += 1) {
      current = await readState()
      if (current.notice) throw new Error(`Event confirmation failed: ${current.notice}`)
      if (current.state === '待派单') break
      await delay(200)
    }
  }
  current = await readState()
  if (current.state === '待派单') {
    if (!await clickEventActionByText(client, '选择人员并派单')) throw new Error('Confirmed event did not expose the dispatch action')
    for (let attempt = 0; attempt < 30; attempt += 1) {
      const ready = await evaluate(client, `Boolean(document.querySelector('.modal-form select option'))`)
      if (ready) break
      await delay(200)
    }
    if (!await clickButtonByText(client, '创建工单并派发')) throw new Error('Event dispatch dialog did not expose its submit action')
    for (let attempt = 0; attempt < 40; attempt += 1) {
      current = await readState()
      if (current.notice) throw new Error(`Event dispatch failed: ${current.notice}`)
      if (current.state === '待接单' && current.assignee && current.hasSla && current.slaText.includes('等待接单')) break
      await delay(200)
    }
  }
  if (current.state !== '待接单' || !current.eventId || !current.assignee || !current.hasSla || !current.slaText.includes('等待接单')) {
    throw new Error(`Dispatched event did not render assignee, acceptance state, and acceptance SLA: ${JSON.stringify(current)}`)
  }
  const pendingAcceptance = { ...current }
  const acceptance = await evaluate(client, `(async () => {
    const eventId = ${JSON.stringify(current.eventId)}
    const detailResponse = await fetch('/api/events/' + encodeURIComponent(eventId))
    const detail = await detailResponse.json()
    if (!detailResponse.ok || !detail.assignee_user_id) return { ok: false, status: detailResponse.status, detail }
    const response = await fetch('/api/events/' + encodeURIComponent(eventId) + '/transition', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-User-Id': detail.assignee_user_id },
      body: JSON.stringify({ action: 'accept', note: '响应式隔离验收确认接单' }),
    })
    const payload = await response.json()
    return { ok: response.ok, status: response.status, payload }
  })()`)
  if (!acceptance.ok) throw new Error(`Assigned operator could not accept dispatched event: ${JSON.stringify(acceptance)}`)
  await client.send('Page.reload', { ignoreCache: true })
  await delay(900)
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const selected = await evaluate(client, `(() => {
      const eventId = ${JSON.stringify(current.eventId)}
      const row = [...document.querySelectorAll('.event-table tbody tr')]
        .find((item) => item.textContent?.includes(eventId))
      if (!row) return false
      row.click()
      return true
    })()`)
    if (selected) break
    await delay(200)
  }
  for (let attempt = 0; attempt < 40; attempt += 1) {
    current = await readState()
    if (current.state === '处置中' && current.assignee && current.hasSla && current.slaText.includes('现场处置')) {
      await evaluate(client, `(() => {
        const detail = document.querySelector('.event-detail')
        if (!detail) return false
        detail.scrollIntoView({ block: 'start' })
        return true
      })()`)
      await delay(150)
      return { ...current, pendingAcceptance, accepted: true }
    }
    await delay(200)
  }
  throw new Error(`Accepted event did not render processing state and resolution SLA: ${JSON.stringify(current)}`)
}

async function scrollModalBodyToBottom(client) {
  return evaluate(client, `(() => {
    const body = document.querySelector('.modal-body')
    if (!body) return false
    body.scrollTop = body.scrollHeight
    return body.scrollTop > 0 || body.scrollHeight <= body.clientHeight
  })()`)
}

async function scrollTaskCapacityIntoView(client) {
  return evaluate(client, `(() => {
    const target = document.querySelector('.task-capacity-plan')
    if (!target) return false
    target.scrollIntoView({ block: 'center' })
    return true
  })()`)
}

async function clickTrainingNext(client) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    const clicked = await evaluate(client, `(() => {
      const target = document.querySelector('.modal > footer button:last-of-type')
      if (!target || target.disabled || !target.textContent?.includes('下一步')) return false
      target.click()
      return true
    })()`)
    if (clicked) return true
    await delay(200)
  }
  return false
}

async function waitForTrainingCatalogs(client) {
  return evaluate(client, `(async () => {
    const [modelsResponse, datasetsResponse] = await Promise.all([
      fetch('/api/models'),
      fetch('/api/datasets'),
    ])
    const [models, datasets] = await Promise.all([
      modelsResponse.json(),
      datasetsResponse.json(),
    ])
    return {
      models: Array.isArray(models.items) ? models.items.length : 0,
      datasets: Array.isArray(datasets.items) ? datasets.items.length : 0,
    }
  })()`)
}

async function waitForTrainingEnvironments(client) {
  for (let attempt = 0; attempt < 150; attempt += 1) {
    const state = await evaluate(client, `(() => ({
      cards: document.querySelectorAll('.training-environment-summary > article:not(.loading):not(.error)').length,
      error: document.querySelector('.training-environment-summary > article.error')?.textContent?.trim() || '',
    }))()`)
    if (state.error) throw new Error(`Training environment probe failed: ${state.error}`)
    if (state.cards >= 2) return state
    await delay(200)
  }
  throw new Error('Training environments did not finish rendering')
}

async function selectFirstTrainingInputs(client) {
  return evaluate(client, `(() => {
    const selects = [...document.querySelectorAll('.training-create-form select')].slice(0, 2)
    const changed = []
    for (const select of selects) {
      if (select.value || select.options.length < 2) continue
      select.value = select.options[1].value
      select.dispatchEvent(new Event('change', { bubbles: true }))
      changed.push(select.value)
    }
    return changed
  })()`)
}

async function waitForTrainingAudit(client) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const audit = document.querySelector('.training-data-audit')
      const text = audit?.textContent || ''
      return {
        visible: Boolean(audit),
        scanning: /正在体检|正在扫描|扫描中/.test(text),
        checks: document.querySelectorAll('.training-data-checks > div').length,
        previews: document.querySelectorAll('.training-sample-preview figure').length,
      }
    })()`)
    if (state.visible && !state.scanning && state.checks >= 6) return state
    await delay(200)
  }
  throw new Error('Training dataset preflight did not finish rendering')
}

async function exerciseWorkflowTemplate(client) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const opened = await evaluate(client, `(() => {
      const target = document.querySelector('.workflow-card-main')
        || [...document.querySelectorAll('button')].find((button) => button.textContent?.includes('查看/编辑'))
      if (!target || target.disabled) return false
      target.click()
      return true
    })()`)
    if (opened) break
    if (attempt === 29) throw new Error('Workflow list has no editable workflow for template QA')
    await delay(200)
  }
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const ready = await evaluate(client, `(() => ({
      editor: Boolean(document.querySelector('.workflow-editor')),
      title: document.querySelector('.workflow-title strong')?.textContent?.trim() || '',
      hydrated: !document.querySelector('.workflow-save-state')?.textContent?.includes('尚未保存'),
    }))()`)
    if (ready.editor && ready.title && ready.hydrated) {
      await delay(150)
      break
    }
    if (attempt === 29) throw new Error('Workflow editor did not finish rendering')
    await delay(200)
  }
  if (!await clickButtonByText(client, '火情识别流程')) throw new Error('Fire workflow template action is unavailable')
  await delay(150)
  const needsTemplateConfirmation = await evaluate(client, `Boolean(document.querySelector('.global-confirm-dialog'))`)
  if (needsTemplateConfirmation && !await clickButtonByText(client, '确认替换')) {
    throw new Error('Fire workflow template confirmation is unavailable')
  }
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const ready = await evaluate(client, `(() => ({
      nodes: document.querySelectorAll('.workflow-node-card').length,
      edges: document.querySelectorAll('.react-flow__edge').length,
      trueHandles: document.querySelectorAll('.workflow-node-card .branch-true').length,
      falseHandles: document.querySelectorAll('.workflow-node-card .branch-false').length,
    }))()`)
    if (ready.nodes === 7 && ready.edges === 6 && ready.trueHandles === 1 && ready.falseHandles === 1) break
    if (attempt === 29) throw new Error(`Fire workflow template did not render a complete graph: ${JSON.stringify(ready)}`)
    await delay(200)
  }
  const selected = await evaluate(client, `(() => {
    const card = [...document.querySelectorAll('.workflow-node-card')]
      .find((item) => item.textContent?.includes('阈值判断'))
    const target = card?.closest('.react-flow__node') || card
    if (!target) return false
    target.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: 1, clientY: 1 }))
    return true
  })()`)
  if (!selected) throw new Error('Threshold node is missing from the generated fire workflow')
  await delay(200)
  const state = await evaluate(client, `(() => {
    const condition = document.querySelector('.condition-input')
    const controls = condition ? [...condition.children].map((element) => {
      const rect = element.getBoundingClientRect()
      return { tag: element.tagName.toLowerCase(), left: rect.left, right: rect.right, width: rect.width }
    }) : []
    const conditionRect = condition?.getBoundingClientRect()
    const inspector = document.querySelector('.node-inspector')
    const editorBody = document.querySelector('.editor-body')
    return {
      nodes: document.querySelectorAll('.workflow-node-card').length,
      edges: document.querySelectorAll('.react-flow__edge').length,
      trueHandles: document.querySelectorAll('.workflow-node-card .branch-true').length,
      falseHandles: document.querySelectorAll('.workflow-node-card .branch-false').length,
      conditionVisible: Boolean(condition && conditionRect && conditionRect.width > 0 && conditionRect.height > 0),
      operator: condition?.querySelector('select')?.value || '',
      threshold: condition?.querySelector('input')?.value || '',
      controls,
      controlsContained: Boolean(conditionRect && controls.every((item) => item.left >= conditionRect.left - 1 && item.right <= conditionRect.right + 1)),
      controlsSeparated: controls.every((item, index) => index === 0 || item.left >= controls[index - 1].right - 1),
      inspectorOverflow: Boolean(inspector && inspector.scrollWidth > inspector.clientWidth + 1),
      editorOverflow: Boolean(editorBody && editorBody.scrollWidth > editorBody.clientWidth + 1),
    }
  })()`)
  if (
    state.nodes !== 7
    || state.edges !== 6
    || state.trueHandles !== 1
    || state.falseHandles !== 1
    || !state.conditionVisible
    || state.operator !== '>'
    || state.threshold !== '0.4'
    || state.controls.length !== 3
    || !state.controlsContained
    || !state.controlsSeparated
    || state.inspectorOverflow
    || state.editorOverflow
  ) throw new Error(`Fire workflow template interaction failed: ${JSON.stringify(state)}`)
  return state
}

async function exerciseVideoPlayback(client) {
  const camera = await evaluate(client, `(async () => {
    const response = await fetch('/api/cameras')
    const payload = await response.json()
    return (payload.items || []).find((item) => /[.]mp4$/i.test(item.stream_uri || '') || /^virtual:.*[.]mp4$/i.test(item.location || '')) || null
  })()`)
  if (!camera) throw new Error('No configured MP4-backed channel is available for playback QA')
  const selected = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.camera-point-list > button')]
      .find((button) => button.textContent?.includes(${JSON.stringify(camera.name)}))
    if (!target) return false
    target.click()
    return true
  })()`)
  if (!selected) throw new Error(`Configured MP4 channel is not visible: ${camera.name}`)
  await delay(350)
  let startedByAudit = false
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const action = await evaluate(client, `document.querySelector('.video-controls button')?.getAttribute('aria-label') || ''`)
    if (action === '请求播放') {
      startedByAudit = await evaluate(client, `(() => {
        const target = document.querySelector('.video-controls button[aria-label="请求播放"]')
        if (!target || target.disabled) return false
        target.click()
        return true
      })()`)
      if (startedByAudit) break
    }
    if (action === '停止播放') break
    await delay(200)
  }
  for (let attempt = 0; attempt < 90; attempt += 1) {
    const state = await evaluate(client, `(() => {
      const video = document.querySelector('.video-stage video')
      const image = document.querySelector('.video-stage img')
      let imageDigest = 0
      if (image?.naturalWidth) {
        const canvas = document.createElement('canvas')
        canvas.width = 32
        canvas.height = 18
        const context = canvas.getContext('2d', { willReadFrequently: true })
        context.drawImage(image, 0, 0, canvas.width, canvas.height)
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data
        for (let index = 0; index < pixels.length; index += 16) imageDigest = (imageDigest * 33 + pixels[index]) >>> 0
      }
      return {
        nativeVideo: Boolean(video),
        mjpegImage: Boolean(image),
        imageWidth: image?.naturalWidth || 0,
        imageDigest,
        readyState: video?.readyState || 0,
        currentTime: Number((video?.currentTime || 0).toFixed(3)),
        paused: video?.paused ?? true,
        errorCode: video?.error?.code || 0,
      }
    })()`)
    if (state.nativeVideo && state.readyState >= 2 && state.currentTime > 0.05 && !state.paused) {
      return { cameraId: camera.id, cameraName: camera.name, startedByAudit, ...state }
    }
    if (state.mjpegImage && state.imageWidth > 0 && state.imageDigest) {
      await delay(500)
      const nextDigest = await evaluate(client, `(() => {
        const image = document.querySelector('.video-stage img')
        if (!image?.naturalWidth) return 0
        const canvas = document.createElement('canvas')
        canvas.width = 32
        canvas.height = 18
        const context = canvas.getContext('2d', { willReadFrequently: true })
        context.drawImage(image, 0, 0, canvas.width, canvas.height)
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data
        let digest = 0
        for (let index = 0; index < pixels.length; index += 16) digest = (digest * 33 + pixels[index]) >>> 0
        return digest
      })()`)
      if (nextDigest && nextDigest !== state.imageDigest) {
        return { cameraId: camera.id, cameraName: camera.name, startedByAudit, ...state, nextImageDigest: nextDigest }
      }
    }
    if (state.errorCode) throw new Error(`Video playback failed: ${JSON.stringify(state)}`)
    const visibleError = await evaluate(client, `document.querySelector('.notice.error')?.textContent?.trim() || ''`)
    if (visibleError) throw new Error(`Video playback request failed: ${visibleError}`)
    await delay(200)
  }
  throw new Error(`Video playback did not produce changing frames: ${camera.name}`)
}

async function exerciseVideoSoak(client, playback, durationSeconds) {
  const startedAt = Date.now()
  const deadline = startedAt + durationSeconds * 1000
  const samples = []
  let previousFrames = null
  let previousRenderMarker = ''
  let frameAdvanceSamples = 0
  let renderAdvanceSamples = 0
  while (Date.now() < deadline) {
    const sample = await evaluate(client, `(async () => {
      const response = await fetch('/api/cameras/${playback.cameraId}/stream')
      const runtime = await response.json()
      const video = document.querySelector('.video-stage video')
      const image = document.querySelector('.video-stage img')
      let imageDigest = 0
      if (image?.naturalWidth) {
        const canvas = document.createElement('canvas')
        canvas.width = 32
        canvas.height = 18
        const context = canvas.getContext('2d', { willReadFrequently: true })
        context.drawImage(image, 0, 0, canvas.width, canvas.height)
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data
        for (let index = 0; index < pixels.length; index += 16) imageDigest = (imageDigest * 33 + pixels[index]) >>> 0
      }
      const lastFrameAt = Date.parse(runtime.last_frame_at || '')
      return {
        sampled_at: new Date().toISOString(),
        state: runtime.state || '',
        desired_state: runtime.desired_state || '',
        frames_read: Number(runtime.frames_read || 0),
        effective_fps: Number(runtime.effective_fps || 0),
        reconnect_count: Number(runtime.reconnect_count || 0),
        stall_count: Number(runtime.stall_count || 0),
        last_frame_gap_ms: Number(runtime.last_frame_gap_ms || 0),
        last_frame_age_ms: Number.isFinite(lastFrameAt) ? Date.now() - lastFrameAt : null,
        last_error: runtime.last_error || '',
        video_time: Number((video?.currentTime || 0).toFixed(3)),
        video_ready_state: Number(video?.readyState || 0),
        video_paused: video?.paused ?? true,
        image_digest: imageDigest,
      }
    })()`)
    const renderMarker = sample.video_ready_state >= 2
      ? `video:${sample.video_time}`
      : sample.image_digest
        ? `image:${sample.image_digest}`
        : ''
    if (previousFrames !== null && sample.frames_read > previousFrames) frameAdvanceSamples += 1
    if (previousRenderMarker && renderMarker && renderMarker !== previousRenderMarker) renderAdvanceSamples += 1
    previousFrames = sample.frames_read
    previousRenderMarker = renderMarker
    samples.push(sample)
    if (sample.state !== 'streaming' || sample.desired_state !== 'running' || sample.last_error) {
      throw new Error(`Video soak entered an unhealthy state: ${JSON.stringify(sample)}`)
    }
    await delay(Math.min(1000, Math.max(0, deadline - Date.now())))
  }
  const minimumSampleCount = Math.max(3, Math.floor(durationSeconds * 0.8))
  if (samples.length < minimumSampleCount) throw new Error(`Video soak collected too few samples: ${samples.length}/${minimumSampleCount}`)
  const first = samples[0]
  const last = samples[samples.length - 1]
  const frameDelta = last.frames_read - first.frames_read
  const reconnectDelta = last.reconnect_count - first.reconnect_count
  const stallDelta = last.stall_count - first.stall_count
  const minimumFrameDelta = Math.max(1, Math.floor(durationSeconds * Math.max(1, first.effective_fps || last.effective_fps || 1) * 0.6))
  const minimumAdvanceSamples = Math.max(1, Math.floor((samples.length - 1) * 0.75))
  const summary = {
    duration_seconds: Math.round((Date.now() - startedAt) / 1000),
    sample_count: samples.length,
    minimum_sample_count: minimumSampleCount,
    frame_delta: frameDelta,
    minimum_frame_delta: minimumFrameDelta,
    frame_advance_samples: frameAdvanceSamples,
    render_advance_samples: renderAdvanceSamples,
    reconnect_delta: reconnectDelta,
    stall_delta: stallDelta,
    effective_fps_min: Math.min(...samples.map((item) => item.effective_fps)),
    effective_fps_max: Math.max(...samples.map((item) => item.effective_fps)),
    last_frame_age_ms_max: Math.max(...samples.map((item) => item.last_frame_age_ms ?? 0)),
    first,
    last,
    samples,
  }
  if (
    frameDelta < minimumFrameDelta
    || frameAdvanceSamples < minimumAdvanceSamples
    || renderAdvanceSamples < minimumAdvanceSamples
    || reconnectDelta !== 0
    || stallDelta !== 0
    || summary.effective_fps_min <= 0
    || summary.last_frame_age_ms_max > 2500
  ) throw new Error(`Video soak stability gate failed: ${JSON.stringify(summary)}`)
  return summary
}

async function restoreVideoPlayback(client, playback) {
  if (!playback?.startedByAudit) return
  await evaluate(client, `(() => {
    const target = document.querySelector('.video-controls button[aria-label="停止播放"]')
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  await delay(250)
}

async function exerciseVideoRestart(client, playback) {
  const before = await evaluate(client, `(async () => {
    const response = await fetch('/api/cameras/${playback.cameraId}/stream')
    return response.json()
  })()`)
  const startedAt = Date.now()
  const clicked = await evaluate(client, `(() => {
    const target = [...document.querySelectorAll('.stream-actions button')]
      .find((button) => button.textContent?.includes('重新拉流'))
    if (!target || target.disabled) return false
    target.click()
    return true
  })()`)
  if (!clicked) throw new Error('Video restart control is unavailable while playback is active')
  let after = null
  for (let attempt = 0; attempt < 80; attempt += 1) {
    after = await evaluate(client, `(async () => {
      const response = await fetch('/api/cameras/${playback.cameraId}/stream')
      return response.json()
    })()`)
    if (after.session_id && after.session_id !== before.session_id && after.state === 'streaming' && after.frames_read > 0) break
    const visibleError = await evaluate(client, `document.querySelector('.notice.error')?.textContent?.trim() || ''`)
    if (visibleError) throw new Error(`Video restart failed: ${visibleError}`)
    await delay(250)
  }
  if (!after?.session_id || after.session_id === before.session_id || after.state !== 'streaming' || after.frames_read <= 0) {
    throw new Error(`Video restart did not establish a new streaming session: ${JSON.stringify({ before, after })}`)
  }
  const rendered = await exerciseVideoPlayback(client)
  return {
    previousSessionId: before.session_id,
    sessionId: after.session_id,
    state: after.state,
    framesRead: after.frames_read,
    reconnectLatencyMs: Date.now() - startedAt,
    rendered,
  }
}

await mkdir(outputDir, { recursive: true })
await rm(profileDir, { recursive: true, force: true })
await mkdir(profileDir, { recursive: true })

const chrome = spawn(chromePath, [
  '--headless=new',
  '--disable-gpu',
  '--no-first-run',
  '--no-default-browser-check',
  `--remote-debugging-port=${debugPort}`,
  `--user-data-dir=${profileDir}`,
  'about:blank',
], { stdio: 'ignore', windowsHide: true })

let client
try {
  const targets = await waitForJson(`http://127.0.0.1:${debugPort}/json/list`)
  const target = targets.find((item) => item.type === 'page')
  if (!target) throw new Error('Chrome did not expose a page target')
  client = new CdpClient(target.webSocketDebuggerUrl)
  await client.send('Page.enable')
  await client.send('Runtime.enable')
  await client.send('Log.enable')
  await client.send('Page.navigate', { url: baseUrl })
  await delay(900)

  if (!useTestIdentity) {
    const login = await evaluate(client, `(async () => {
      const response = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: ${JSON.stringify(auditEmail)},
          password: ${JSON.stringify(auditPassword)},
        }),
      })
      return { status: response.status, body: await response.json().catch(() => ({})) }
    })()`)
    if (login.status !== 200 || login.body.status !== 'authenticated' || login.body.mfa_enrollment_required) {
      throw new Error(`QA login did not reach an authenticated business session: ${JSON.stringify(login)}`)
    }
    // The login request runs outside React, so reload once to let AuthContext read the new session cookie.
    await client.send('Page.reload', { ignoreCache: true })
    await delay(900)
  }
  const acceptanceFixture = provisionAcceptanceFixture ? await createAcceptanceFixture(client) : null
  await client.send('Page.navigate', { url: `${baseUrl}#/overview` })
  await delay(1200)

  let authenticatedPage = await evaluate(client, `(() => ({
    loginVisible: /登录运营平台/.test(document.body.innerText),
    url: location.href,
    body: document.body.innerText.trim().slice(0, 240),
  }))()`)
  if (authenticatedPage.loginVisible && !useTestIdentity) {
    await client.send('Page.reload', { ignoreCache: true })
    await delay(900)
    authenticatedPage = await evaluate(client, `(() => ({
      loginVisible: /登录运营平台/.test(document.body.innerText),
      url: location.href,
      body: document.body.innerText.trim().slice(0, 240),
    }))()`)
  }
  if (authenticatedPage.loginVisible) {
    throw new Error(`QA session was not restored after login: ${JSON.stringify(authenticatedPage)}`)
  }
  await client.send('Log.clear')
  client.events.length = 0

  const report = { baseUrl, generatedAt: new Date().toISOString(), acceptanceFixture, viewports: {} }
  for (const [width, height] of [[390, 844], [768, 900]]) {
    await setViewport(client, width, height)
    await openRoute(client, 'overview')
    const checks = []
    const mobileNavigation = await openMobileNavigation(client)
    checks.push({ ...await inspectPage(client), scenario: 'mobile-navigation-open', mobileNavigation })
    await capture(client, `${width}-mobile-navigation.png`)
    const mobileNavigationRoute = await navigateFromMobileDrawer(client, '资源中心')
    await openRoute(client, 'resources')
    checks.push({ ...await inspectPage(client), scenario: 'mobile-navigation-route', mobileNavigationRoute })
    await openRoute(client, 'overview')
    const wallboardPending = await openWallboardFromOverview(client)
    checks.push({ ...await inspectPage(client), scenario: 'wallboard-pending-actions', wallboardPending })
    await capture(client, `${width}-wallboard-pending.png`)
    const wallboardDrilldown = await drillDownWallboardPending(client)
    checks.push({ ...await inspectPage(client), scenario: 'wallboard-pending-drilldown', wallboardDrilldown })
    await openRoute(client, 'overview')
    for (const route of routes) {
      await openRoute(client, route)
      if (route === 'alarms') await waitForAlarmCenter(client)
      const pageCheck = { ...await inspectPage(client), scenario: 'page' }
      if (route === 'overview') pageCheck.overviewPending = await verifyOverviewPendingCount(client)
      checks.push(pageCheck)
      if ((width === 390 && ['data', 'alarms', 'events', 'training'].includes(route)) || (width === 768 && ['data', 'alarms', 'training'].includes(route))) {
        await capture(client, `${width}-${route}.png`)
      }
      if (route === 'data') {
        const governedExport = await openToolbarExportDialog(client)
        checks.push({ ...await inspectPage(client), scenario: 'data-governed-export', governedExport })
        await capture(client, `${width}-data-governed-export.png`)
        await closeModal(client)
        await delay(150)
        const globalConfirm = await openDataDeleteConfirm(client)
        if (!globalConfirm || globalConfirm.title !== '删除数据集' || !globalConfirm.message || !globalConfirm.footerLabels.includes('确认删除') || globalConfirm.overflow) {
          throw new Error(`Global confirmation dialog is incomplete: ${JSON.stringify(globalConfirm)}`)
        }
        checks.push({ ...await inspectPage(client), scenario: 'data-delete-confirm', globalConfirm })
        await capture(client, `${width}-data-delete-confirm.png`)
        if (!await cancelGlobalConfirm(client)) throw new Error('Global confirmation dialog did not cancel cleanly')
      }
      if (route === 'system') {
        const auditTrail = await openAuditPanel(client)
        checks.push({ ...await inspectPage(client), scenario: 'system-audit-integrity', auditTrail })
        await capture(client, `${width}-system-audit.png`)
        const auditDetail = await openAuditDetail(client)
        checks.push({ ...await inspectPage(client), scenario: 'system-audit-detail', auditDetail })
        await capture(client, `${width}-system-audit-detail.png`)
        await closeModal(client)
        await delay(150)
        const exportApproval = await openExportApprovalPanel(client)
        checks.push({ ...await inspectPage(client), scenario: 'system-export-approval', exportApproval })
        await capture(client, `${width}-system-export-approval.png`)
        const disasterRecovery = await openDisasterRecoveryPanel(client)
        checks.push({ ...await inspectPage(client), scenario: 'system-disaster-recovery', disasterRecovery })
        await capture(client, `${width}-system-disaster-recovery.png`)
        const workOrder = await openWorkOrderPanelAndEditor(client)
        checks.push({ ...await inspectPage(client), scenario: 'system-work-order-connector', workOrder })
        await capture(client, `${width}-system-work-order-connector.png`)
        if (!await closeModal(client)) throw new Error('Work-order connector editor did not close cleanly')
        await delay(150)
      }
      if (route === 'workflow') {
        const workflowTemplate = await exerciseWorkflowTemplate(client)
        checks.push({ ...await inspectPage(client), scenario: 'workflow-fire-template', workflowTemplate })
        await capture(client, `${width}-workflow-fire-template.png`)
      }
      if (route === 'video') {
        const gbCredentials = await exerciseGbCredentialWizard(client)
        checks.push({ ...await inspectPage(client), scenario: 'video-gb-credentials', gbCredentials })
        await capture(client, `${width}-video-gb-credentials.png`)
        await closeModal(client)
        await delay(150)
      }
      if (route === 'video' && requireVideoPlayback) {
        const playback = await exerciseVideoPlayback(client)
        checks.push({ ...await inspectPage(client), scenario: 'video-playback', playback })
        await capture(client, `${width}-video-playback.png`)
        if (videoSoakSeconds > 0 && width === 390) {
          const soak = await exerciseVideoSoak(client, playback, videoSoakSeconds)
          checks.push({ ...await inspectPage(client), scenario: 'video-soak', soak })
          await capture(client, `${width}-video-soak.png`)
        }
        if (requireVideoRestart) {
          const restart = await exerciseVideoRestart(client, playback)
          checks.push({ ...await inspectPage(client), scenario: 'video-restart', restart })
          await capture(client, `${width}-video-restart.png`)
        }
        await restoreVideoPlayback(client, playback)
      }
      if (route === 'tasks') {
        await delay(500)
        checks.push({ ...await inspectPage(client), scenario: 'task-action-icons', taskActionIcons: await verifyTaskActionIcons(client) })
        await capture(client, `${width}-tasks.png`)

        if (await clickControlByTitle(client, '端到端验收')) {
          const functionalPreflight = await waitForAcceptancePreflight(client, '录像功能验收')
          checks.push({ ...await inspectPage(client), scenario: 'task-acceptance-functional-preflight', acceptancePreflight: functionalPreflight })
          await capture(client, `${width}-tasks-acceptance-functional.png`)
          if (!await clickButtonByText(client, '真实国标验收')) {
            throw new Error('Production GB28181 acceptance mode is not selectable')
          }
          const productionPreflight = await waitForAcceptancePreflight(client, '真实国标验收')
          checks.push({ ...await inspectPage(client), scenario: 'task-acceptance-production-preflight', acceptancePreflight: productionPreflight })
          await scrollModalBodyToBottom(client)
          await delay(150)
          checks.push({ ...await inspectPage(client), scenario: 'task-acceptance-production-blockers', acceptancePreflight: productionPreflight })
          await capture(client, `${width}-tasks-acceptance-production.png`)
          if (runTaskAcceptance && width === 390) {
            if (!await clickButtonByText(client, '录像功能验收')) throw new Error('Functional acceptance mode could not be restored')
            await waitForAcceptancePreflight(client, '录像功能验收')
            if (!await clickButtonByText(client, '开始录像功能验收')) throw new Error('Functional acceptance is blocked after provisioning')
            const acceptanceResult = await waitForTaskAcceptanceResult(client)
            const candidateEvents = Number.parseInt(acceptanceResult.summary[3] || '0', 10) || 0
            if (
              !acceptanceResult.verdict.includes('通过')
              || acceptanceResult.failed !== 0
              || acceptanceResult.checks < 6
              || acceptanceResult.nodes < 5
              || acceptanceResult.images < 1
              || candidateEvents < 1
              || acceptanceResult.error
            ) throw new Error(`Fresh functional acceptance did not close the fire workflow: ${JSON.stringify(acceptanceResult)}`)
            checks.push({ ...await inspectPage(client), scenario: 'task-acceptance-fresh-result', acceptanceResult })
            await capture(client, `${width}-tasks-acceptance-fresh-result.png`)
            await closeModal(client)
            await delay(200)
          } else {
            await closeModal(client)
            await delay(150)
          }
        } else if (requireTaskAcceptance) {
          throw new Error('Task list rendered without an end-to-end acceptance action')
        }

        if (await clickControlByTitle(client, '查看任务与运行历史')) {
          await delay(350)
          checks.push({ ...await inspectPage(client), scenario: 'task-detail-history' })
          await capture(client, `${width}-tasks-detail.png`)
          await scrollModalBodyToBottom(client)
          await delay(150)
          checks.push({ ...await inspectPage(client), scenario: 'task-detail-history-bottom' })
          await capture(client, `${width}-tasks-detail-bottom.png`)
          if (await clickTaskRunByText(client, '端到端验收')) {
            await delay(650)
            const acceptanceEvidence = await evaluate(client, `(() => ({
              visible: Boolean(document.querySelector('.task-acceptance-result')),
              checks: document.querySelectorAll('.task-acceptance-checks article').length,
              failed: document.querySelectorAll('.task-acceptance-checks article.failed').length,
              timeline: document.querySelectorAll('.task-acceptance-timeline > span').length,
              text: document.querySelector('.task-acceptance-result')?.textContent?.trim().slice(0, 500) || '',
            }))()`)
            if (!acceptanceEvidence.visible || acceptanceEvidence.checks < 6) {
              throw new Error(`Task acceptance result did not render: ${JSON.stringify(acceptanceEvidence)}`)
            }
            checks.push({ ...await inspectPage(client), scenario: 'task-run-acceptance-result', acceptanceEvidence })
            await capture(client, `${width}-tasks-run-acceptance.png`)
            await closeModal(client)
          } else {
            await closeModal(client)
            if (requireTaskAcceptance) throw new Error('Task run history rendered without an end-to-end acceptance result')
          }
          await delay(150)

          if (await clickControlByTitle(client, '查看任务与运行历史')) {
            await delay(350)
            if (await clickRetriedTaskRun(client)) {
              await delay(650)
              const retryEvidence = await evaluate(client, `(() => ({
                visible: Boolean(document.querySelector('.task-run-retries')),
                attempts: document.querySelectorAll('.task-run-retries article').length,
                text: document.querySelector('.task-run-retries')?.textContent?.trim().slice(0, 300) || '',
              }))()`)
              if (!retryEvidence.visible || retryEvidence.attempts < 2) {
                throw new Error(`Task retry timeline did not render: ${JSON.stringify(retryEvidence)}`)
              }
              checks.push({ ...await inspectPage(client), scenario: 'task-run-retry-result', retryEvidence })
              await capture(client, `${width}-tasks-run-retry.png`)
              await closeModal(client)
            } else {
              await closeModal(client)
            }
          }
        }
        if (await clickButtonByText(client, '新建告警任务')) {
          const capacityPlan = await waitForTaskCapacityPlan(client)
          checks.push({ ...await inspectPage(client), scenario: 'task-create-dialog', capacityPlan })
          await capture(client, `${width}-tasks-create.png`)
          await scrollTaskCapacityIntoView(client)
          await delay(150)
          checks.push({ ...await inspectPage(client), scenario: 'task-create-capacity', capacityPlan })
          await capture(client, `${width}-tasks-create-capacity.png`)
          await scrollModalBodyToBottom(client)
          await delay(150)
          checks.push({ ...await inspectPage(client), scenario: 'task-create-protection', capacityPlan })
          await capture(client, `${width}-tasks-create-protection.png`)
          await closeModal(client)
          await delay(150)
        }
      }
      if (route === 'events' && await openEventRoster(client)) {
        const roster = await waitForEventRoster(client)
        checks.push({ ...await inspectPage(client), scenario: 'event-on-call-roster', roster })
        await capture(client, `${width}-events-on-call.png`)
        if (width === 390 && roster.activeRows === 0 && (useTestIdentity || provisionAcceptanceFixture)) {
          const createdShift = await createEventOnCallShift(client)
          checks.push({ ...await inspectPage(client), scenario: 'event-on-call-created', createdShift })
          await capture(client, `${width}-events-on-call-created.png`)
        }
        await closeModal(client)
        await delay(150)
        if (width === 390 && (useTestIdentity || provisionAcceptanceFixture)) {
          const dispatch = await exerciseEventDispatch(client)
          checks.push({ ...await inspectPage(client), scenario: 'event-dispatched', dispatch })
          await capture(client, `${width}-events-dispatched.png`)
        }
      }
      if (route === 'events' && await openEventHandover(client)) {
        const handover = await waitForEventHandover(client)
        checks.push({ ...await inspectPage(client), scenario: 'event-handover-24h', handover })
        await capture(client, `${width}-events-handover-24h.png`)
        if (width === 390) {
          for (const [label, hours] of [['8 小时', 8], ['72 小时', 72]]) {
            if (!await clickButtonByText(client, label)) throw new Error(`Event handover window ${label} is not selectable`)
            const windowState = await waitForEventHandover(client, hours)
            checks.push({ ...await inspectPage(client), scenario: `event-handover-${hours}h`, handover: windowState })
          }
          await capture(client, `${width}-events-handover-72h.png`)
        }
        await closeModal(client)
        await delay(150)
      }
      if (route === 'evaluation') {
        const openedEvaluation = await openEvaluationReport(client)
        if (openedEvaluation) {
          const evaluationReport = await waitForEvaluationReport(client, openedEvaluation.isReal, openedEvaluation.failureTotal)
          checks.push({ ...await inspectPage(client), scenario: 'evaluation-report', evaluationReport, openedEvaluation })
          await capture(client, `${width}-evaluation-report.png`)
          if ((evaluationReport.feedbackPanel || evaluationReport.feedbackReadonly) && await clickButtonByText(client, '只看失败')) {
            await delay(300)
            const filteredFeedback = await waitForEvaluationReport(client, true, openedEvaluation.failureTotal)
            checks.push({ ...await inspectPage(client), scenario: 'evaluation-failure-filter', evaluationReport: filteredFeedback, openedEvaluation })
            await capture(client, `${width}-evaluation-failure-filter.png`)
          }
          await closeModal(client)
          await delay(150)
        }
      }
      if (route === 'training') {
        const catalogs = await waitForTrainingCatalogs(client)
        if (!catalogs.models || !catalogs.datasets) throw new Error(`Training catalogs are empty: ${JSON.stringify(catalogs)}`)
        const environments = await waitForTrainingEnvironments(client)
        checks.push({ ...await inspectPage(client), scenario: 'training-environments', environments })
        await delay(150)
        await capture(client, `${width}-training-environments.png`)
      }
      if (route === 'training' && await clickButtonByText(client, '创建训练任务')) {
        await delay(250)
        checks.push({ ...await inspectPage(client), scenario: 'training-wizard-goal' })
        await capture(client, `${width}-training-wizard-goal.png`)
        if (await clickTrainingNext(client)) {
          await delay(250)
          await selectFirstTrainingInputs(client)
          const trainingAudit = await waitForTrainingAudit(client)
          checks.push({ ...await inspectPage(client), scenario: 'training-wizard-data', trainingAudit })
          await capture(client, `${width}-training-wizard-data.png`)
        }
      }
    }
    report.viewports[width] = checks
  }
  const consoleIssues = client.events.filter((event) => (
    event.method === 'Runtime.exceptionThrown'
    || (event.method === 'Runtime.consoleAPICalled' && ['error', 'warning'].includes(event.params?.type))
    || (event.method === 'Log.entryAdded' && ['error', 'warning'].includes(event.params?.entry?.level))
  )).map((event) => ({
    method: event.method,
    url: event.params?.entry?.url || undefined,
    text: event.params?.exceptionDetails?.exception?.description
      || event.params?.exceptionDetails?.text
      || event.params?.entry?.text
      || event.params?.args?.map((item) => item.value || item.description || '').join(' ')
      || 'unknown browser error',
  }))
  report.consoleIssues = consoleIssues
  const nativeDialogs = client.events.filter((event) => event.method === 'Page.javascriptDialogOpening').map((event) => ({
    type: event.params?.type || 'unknown',
    message: event.params?.message || '',
    url: event.params?.url || '',
  }))
  report.nativeDialogs = nativeDialogs
  await writeFile(path.join(outputDir, 'report.json'), `${JSON.stringify(report, null, 2)}\n`)

  const failures = Object.values(report.viewports).flat().filter((item) => item.blockedByAuth || !item.meaningful || item.documentWidth > item.viewport + 1 || item.bodyWidth > item.viewport + 1 || item.mainContentOverflow || item.unreadableText.length)
  const visualWarnings = Object.values(report.viewports).flat().filter((item) => item.offenders.length || item.unreadableText.length)
  const checked = Object.values(report.viewports).reduce((total, items) => total + items.length, 0)
  console.log(JSON.stringify({ checked, failures, visualWarnings, consoleIssues, nativeDialogs, outputDir }, null, 2))
  if (failures.length || consoleIssues.length || nativeDialogs.length) process.exitCode = 1
} finally {
  client?.close()
  chrome.kill()
  await Promise.race([
    new Promise((resolve) => chrome.once('exit', resolve)),
    delay(2000),
  ])
  for (let attempt = 0; attempt < 20; attempt += 1) {
    try {
      await rm(profileDir, { recursive: true, force: true })
      break
    } catch (error) {
      if (attempt === 19) {
        console.warn(`Chrome QA profile cleanup deferred: ${error.message}`)
        break
      }
      await delay(250)
    }
  }
}
