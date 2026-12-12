import { useLayoutEffect, useEffect, useState, useCallback, useRef } from 'react'
import { useBackedUpFiles } from './useBackedUpFiles'
import { api } from './api'
import { useLanguage } from './language'

function fmtSize(bytes) {
  if (bytes == null) return '-'
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function fmtPct(bytes, total) {
  if (!bytes || !total) return 0
  return Math.min(100, Math.round(((total - bytes) / total) * 100))
}

function fmtTime(iso) {
  if (!iso) return '—'
  return iso.replace('T', ' ')
}

const BATTERY_META = {
  high: { label: 'batteryHigh', color: '#16a34a' },
  middle: { label: 'batteryMiddle', color: '#ca8a04' },
  low: { label: 'batteryLow', color: '#ea580c' },
  empty: { label: 'batteryEmpty', color: '#dc2626' },
  ac: { label: 'externalPower', color: '#16a34a' },
}

const TEMP_META = {
  normal: { label: 'temperatureNormal', color: '#16a34a' },
  high: { label: 'temperatureHigh', color: '#ea580c' },
  error: { label: 'overheating', color: '#dc2626' },
}

const phaseLabels = {
  scanning: 'readingCard', checking: 'checkingFiles', reviewing: 'reviewingFiles', matching: 'matchingRecords',
  transferring: 'transferringFiles', saving: 'savingRecords', complete: 'syncComplete',
  stopped: 'syncStopped', incomplete: 'syncIncomplete',
}
const scanningCard = phase => ['scanning', 'checking', 'reviewing', 'matching'].includes(phase)

function StatusBadge({ status }) {
  const { t } = useLanguage()
  const { camera_online, sync_mode, event_listening, syncing } = status
  let text = t('cameraOffline')
  let cls = 'offline'
  if (camera_online) {
    if (syncing) {
      text = t(phaseLabels[status.phase] || 'syncing')
      cls = 'syncing'
    } else if (sync_mode === 'event') {
      text = event_listening ? t('connectedListening') : t('connected')
      cls = 'online'
    } else {
      text = t('connectedPolling')
      cls = 'online'
    }
  }
  return (
    <span className={`badge ${cls}`}>
      <span className="dot" />
      {text}
    </span>
  )
}

function Icon({ paths, size = 16 }) {
  return (
    <svg
      width={size} height={size} viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
      aria-hidden="true"
    >
      {paths}
    </svg>
  )
}

const NAV_ITEMS = [
  {
    id: 'camera',
    icon: (
      <>
        <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z" />
        <circle cx="12" cy="13" r="4" />
      </>
    ),
  },
  {
    id: 'files',
    icon: (
      <>
        <path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z" />
        <polyline points="13 2 13 9 20 9" />
      </>
    ),
  },
  {
    id: 'settings',
    icon: (
      <>
        <line x1="4" y1="21" x2="4" y2="14" />
        <line x1="4" y1="10" x2="4" y2="3" />
        <line x1="12" y1="21" x2="12" y2="12" />
        <line x1="12" y1="8" x2="12" y2="3" />
        <line x1="20" y1="21" x2="20" y2="16" />
        <line x1="20" y1="12" x2="20" y2="3" />
        <line x1="1" y1="14" x2="7" y2="14" />
        <line x1="9" y1="8" x2="15" y2="8" />
        <line x1="17" y1="16" x2="23" y2="16" />
      </>
    ),
  },
]

const PAGE_SUBTITLES = {
  camera: 'cameraSubtitle',
  files: 'filesSubtitle',
  settings: 'settingsSubtitle',
}

function Sidebar({ page, onNavigate, status }) {
  const { t } = useLanguage()
  return (
    <aside className="sidebar">
      <div className="brand">
        <span className="brand-canon">Canon</span>
        <span className="brand-sub">Autosync</span>
      </div>
      <nav className="nav">
        {NAV_ITEMS.map((item) => (
          <button
            key={item.id}
            className={`nav-item ${page === item.id ? 'active' : ''}`}
            onClick={() => onNavigate(item.id)}
          >
            <Icon paths={item.icon} />
            {t(item.id)}
          </button>
        ))}
      </nav>
      <div className="sidebar-footer">
        <div className="conn-card">
          <div className="foot-item conn-status">
            <span className={`foot-dot ${status.camera_online ? 'on' : ''}`} />
            <b>{status.camera_online ? t('connected') : t('disconnected')}</b>
            <span className="muted" style={{ marginLeft: 'auto' }}>
              {t('pollingInterval', { seconds: status.poll_interval })}
            </span>
          </div>
          {status.camera?.device?.productname && (
            <div className="conn-name">{status.camera.device.productname}</div>
          )}
          <div className="conn-addr">
            {status.camera_ip} · CCAPI
          </div>
        </div>
        <div className="foot-item muted" style={{ marginTop: 8 }}>
          {t(status.auto_sync ? 'autoSyncOn' : 'autoSyncOff')} · {status.sync_mode === 'event' ? t('eventSync') : t('scheduledScans')}
        </div>
        {status.version && <div className="app-version">v{status.version}</div>}
      </div>
    </aside>
  )
}

const ICON_BATTERY = (
  <>
    <rect x="1" y="6" width="18" height="12" rx="2" ry="2" />
    <line x1="23" y1="13" x2="23" y2="11" />
  </>
)
const ICON_THERMOMETER = (
  <path d="M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4.5 4.5 0 1 0 5 0z" />
)
const ICON_FINGERPRINT = (
  <>
    <path d="M12 11a3 3 0 0 0-3 3c0 2 1 4 1 6" />
    <path d="M15 11.5c.2.5.3 1 .3 1.5 0 2.5-1 5-2 8" />
    <path d="M12 2a9 9 0 0 0-9 9c0 1.5.2 3 .5 4.5" />
    <path d="M12 2a9 9 0 0 1 9 9c0 1-.1 2-.3 3" />
    <path d="M12 7a4 4 0 0 1 4 4c0 .6-.05 1.2-.16 1.8" />
    <path d="M8.5 9A4 4 0 0 0 8 11c0 3 1 6 2 9" />
  </>
)
const ICON_WIFI = (
  <>
    <path d="M5 12.55a11 11 0 0 1 14.08 0" />
    <path d="M1.42 9a16 16 0 0 1 21.16 0" />
    <path d="M8.53 16.11a6 6 0 0 1 6.95 0" />
    <line x1="12" y1="20" x2="12.01" y2="20" />
  </>
)
const ICON_SD = (
  <>
    <rect x="2" y="7" width="20" height="14" rx="2" ry="2" />
    <path d="M16 7V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v2" />
  </>
)

function CameraPanel({ status }) {
  const { t } = useLanguage()
  const cam = status.camera || {}
  const device = cam.device || {}
  const storages = (cam.storage || {}).storagelist || []

  return (
    <div className="card camera-hero">
      <div className="hero-main">
        <div className="hero-icon">
          <Icon paths={NAV_ITEMS[0].icon} size={26} />
        </div>
        <div className="hero-info">
          <div className="hero-name-row">
            <span className="hero-name">{device.productname || t('unknownCamera')}</span>
            {device.firmwareversion && <span className="chip">FW {device.firmwareversion}</span>}
          </div>
          <div className="muted">
            {status.camera_online
              ? t('ccapiConnected', { mode: t(status.sync_mode === 'event' ? 'eventDriven' : 'wirelessTransfer') })
              : t('cameraDisconnected')}
          </div>
        </div>
        {status.camera_online && (
          <span className="badge online hero-badge"><span className="dot" />{t('online')}</span>
        )}
      </div>
      {storages.map((s) => (
        <div className="hero-storage" key={s.name}>
          <div className="row" style={{ marginBottom: 8 }}>
            <span className="label" style={{ margin: 0, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <Icon paths={ICON_SD} size={14} />
              {t('memoryCard', { name: s.name })}
              {s.accesscapability === 'readonly' && <span className="tag readonly">{t('readOnly')}</span>}
            </span>
            <span className="muted">
              {t('memoryCardSpace', { free: fmtSize(s.spacesize), total: fmtSize(s.maxsize), count: s.contentsnumber })}
            </span>
          </div>
          <div className="capacity-bar red">
            <div style={{ width: `${fmtPct(s.spacesize, s.maxsize)}%` }} />
          </div>
        </div>
      ))}
    </div>
  )
}

function InfoCards({ status }) {
  const { t } = useLanguage()
  const cam = status.camera || {}
  const device = cam.device || {}
  const batt = cam.battery || {}
  const temp = cam.temperature || {}
  const battMeta = BATTERY_META[batt.level] || { color: '#9ca3af' }
  const tempMeta = TEMP_META[temp.status] || { color: '#9ca3af' }
  const battPct = typeof batt.percentage === 'number' ? batt.percentage : null

  const cards = [
    {
      icon: ICON_BATTERY,
      label: t('battery'),
      body: (
        <>
          <div className="info-value">
            {battPct != null ? `${battPct}%` : (battMeta.label ? t(battMeta.label) : '—')}
            {batt.name && <span className="info-sub">{batt.name}</span>}
          </div>
          <div className="capacity-bar" style={{ background: '#eef0f3' }}>
            <div style={{ width: battPct != null ? `${battPct}%` : '0%', background: battMeta.color }} />
          </div>
        </>
      ),
    },
    {
      icon: ICON_THERMOMETER,
      label: t('cameraTemperature'),
      body: (
        <>
          <div className="info-value" style={{ color: tempMeta.color }}>
            <span className="cam-dot" style={{ background: tempMeta.color, boxShadow: `0 0 6px ${tempMeta.color}` }} />
            {tempMeta.label ? t(tempMeta.label) : '—'}
          </div>
          <div className="muted">{t('temperatureHint')}</div>
        </>
      ),
    },
    {
      icon: ICON_FINGERPRINT,
      label: t('serialNumber'),
      body: (
        <>
          <div className="info-value mono">{device.serialnumber || '—'}</div>
          <div className="muted">{t('serialHint')}</div>
        </>
      ),
    },
    {
      icon: ICON_WIFI,
      label: t('macAddress'),
      body: (
        <>
          <div className="info-value mono">{device.macaddress || '—'}</div>
          <div className="muted">{status.camera_ip || ''}</div>
        </>
      ),
    },
  ]

  return (
    <div className="info-grid">
      {cards.map((c) => (
        <div className="info-card" key={c.label}>
          <div className="label info-label">
            <Icon paths={c.icon} size={13} />
            {c.label}
          </div>
          {c.body}
        </div>
      ))}
    </div>
  )
}

const ICON_FILE_CHECK = (
  <>
    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
    <polyline points="14 2 14 8 20 8" />
    <polyline points="9 15 11 17 15 13" />
  </>
)
const ICON_HOURGLASS = (
  <>
    <path d="M5 22h14" />
    <path d="M5 2h14" />
    <path d="M17 22v-4.172a2 2 0 0 0-.586-1.414L12 12l-4.414 4.414A2 2 0 0 0 7 17.828V22" />
    <path d="M7 2v4.172a2 2 0 0 0 .586 1.414L12 12l4.414-4.414A2 2 0 0 0 17 6.172V2" />
  </>
)
const ICON_FILES = (
  <>
    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
    <polyline points="14 2 14 8 20 8" />
    <path d="M16 13H8" />
    <path d="M16 17H8" />
  </>
)
const ICON_CLOCK = (
  <>
    <circle cx="12" cy="12" r="10" />
    <polyline points="12 6 12 12 16 14" />
  </>
)

function Stats({ status }) {
  const { t } = useLanguage()
  const items = [
    { icon: ICON_FILE_CHECK, label: t('backedUp'), value: status.synced_count, cls: 'green' },
    { icon: ICON_HOURGLASS, label: t('pendingBackup'), value: scanningCard(status.phase) ? '—' : status.pending_count, cls: 'amber' },
    { icon: ICON_FILES, label: t('cameraFileCount'), value: status.camera_file_count ?? '—', cls: 'blue' },
    { icon: ICON_CLOCK, label: t('lastSync'), value: fmtTime(status.last_sync), cls: 'gray', small: true },
  ]
  return (
    <div className="stat-grid">
      {items.map((it) => (
        <div className="stat" key={it.label}>
          <div className={`stat-icon ${it.cls}`}>
            <Icon paths={it.icon} size={16} />
          </div>
          <div className="label">{it.label}</div>
          <div className={`value ${it.cls === 'green' ? 'val-green' : it.cls === 'amber' ? 'val-amber' : ''}`}
            style={it.small ? { fontSize: 14, paddingTop: 2 } : undefined}>
            {it.value}
          </div>
        </div>
      ))}
    </div>
  )
}

const ICON_BOLT = <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />

function ProgressLine({ label, done, total, hint }) {
  return (
    <div className="sync-step">
      <div className="row">
        <span>{label}</span>
        {total > 0 ? <span className="progress-count">{done} / {total}</span>
          : <span className="muted">{hint}</span>}
      </div>
      {total > 0 && (
        <div className="progress-bar big" role="progressbar" aria-label={label}
          aria-valuenow={done} aria-valuemin={0} aria-valuemax={total}>
          <div style={{ width: (100 * done / total) + '%' }} />
        </div>
      )}
    </div>
  )
}

function SyncProgress({ status, onSync, onStop, onResume }) {
  const { t } = useLanguage()
  const { progress, syncing, phase, scan = {} } = status
  const current = scan.current || progress.current
  const waiting = scanningCard(phase)
  const title = phase === 'complete' && scan.cached ? 'pollComplete'
    : phaseLabels[phase] || (syncing ? 'syncingTitle' : 'sync')
  const modeText = status.sync_mode === 'event'
    ? t(status.event_listening ? 'eventListening' : 'eventReconnecting', { seconds: status.poll_interval })
    : t('pollingSync', { seconds: status.poll_interval })
  const [stalled, setStalled] = useState(false)
  useEffect(() => {
    setStalled(false)
    if (!syncing) return
    const t = setTimeout(() => setStalled(true), 60000)
    return () => clearTimeout(t)
  }, [syncing, phase, scan.files, scan.done, scan.total, progress.done, progress.total, current])
  return (
    <div className="card sync-card">
      <div className="row" style={{ marginBottom: 10 }}>
        <h2 style={{ margin: 0, display: 'inline-flex', alignItems: 'center', gap: 6 }}>
          <span className="sync-icon"><Icon paths={ICON_BOLT} size={14} /></span>
          {t(title)}
        </h2>
        {syncing ? (
          <button className="ghost" onClick={onStop} disabled={phase === 'saving'}>{t('stopSync')}</button>
        ) : (
          <div className="row">
            {status.sync_paused && <button onClick={onResume} disabled={!status.camera_online}>{t('resumeSync')}</button>}
            <button onClick={onSync} disabled={!status.camera_online}>{t('syncNow')}</button>
          </div>
        )}
      </div>
      {syncing && stalled && (
        <div className="warning" style={{ margin: '8px 0' }}>{t('stalledSync')}</div>
      )}
      {scan.files != null && (
        <div className="muted">{phase === 'scanning' ? t('filesFound', { files: scan.files })
          : t('scanSummary', { files: scan.files, cached: scan.cached })}
          {(scan.added > 0 || scan.removed > 0) && <> · {t('pathDelta', scan)}</>}
          {scan.restored && scan.cached > 0 && <> · {t('cacheRestored')}</>}
          {scan.recovery_pending > 0 && <> · {t('recoveryPending', { count: scan.recovery_pending })}</>}
          {scan.review_pending > 0 && <> · {t('reviewPending', { count: scan.review_pending })}</>}
          {scan.reason && <> · {t(scan.reason)}</>}
          {scan.linked > 0 && <> · {t('autoLinked', { count: scan.linked })}</>}</div>
      )}
      {(syncing || scan.files != null || progress.total > 0) && (
        <>
          <ProgressLine label={t('checkFiles')} done={scan.done} total={scan.total}
            hint={phase === 'scanning' ? t('readingCard') : '—'} />
          <ProgressLine label={t(syncing && scan.done < scan.total ? 'discoveredTransfers' : 'transferFiles')} done={progress.done} total={progress.total}
            hint={waiting ? t('waitingForScan') : phase === 'complete' ? t('noTransfers') : '—'} />
        </>
      )}
      {current && <div className="current-path">{current}</div>}
      {phase === 'transferring' && progress.current && progress.reason &&
        <div className="muted">{t(`reason_${progress.reason}`)}</div>}
      <div className="muted sync-footer">
        {t('backupFolder')} <span className="mono">{status.nas_path}</span>
        {status.auto_sync && !status.sync_paused && <><span className="foot-dot on" style={{ marginLeft: 10 }} />{modeText}</>}
        {!status.auto_sync && <> · {t('autoSyncOff')}</>}
        {status.delete_after_sync && <> · {t('deleteAfterSyncOn')}</>}
      </div>
    </div>
  )
}

const ICON_CHECK_CIRCLE = (
  <>
    <circle cx="12" cy="12" r="10" />
    <polyline points="9 12 11 14 15 10" />
  </>
)

function RecentTransfers() {
  const { t } = useLanguage()
  const [items, setItems] = useState([])
  useEffect(() => {
    // 过滤掉文件已从备份目录删除的记录，只展示仍可查看的最近传输
    const load = () => api.files(0, 6, { transfersOnly: true }).then((f) => setItems(f.items.filter((x) => x.exists !== false))).catch(() => {})
    load()
    const t = setInterval(load, 5000)
    return () => clearInterval(t)
  }, [])
  return (
    <div className="card recent-card">
      <h2>{t('recentTransfers')}</h2>
      <div className="recent-list">
        {items.map((f) => (
          <div className="recent-item" key={f.path}>
            <span className="recent-check">
              <Icon paths={ICON_CHECK_CIRCLE} size={15} />
            </span>
            <span className="recent-name">{f.path.split('/').pop()}</span>
            <span className="recent-meta">{fmtSize(f.size)}</span>
            <span className="recent-meta">{(f.synced_at || '').replace('T', ' ').slice(11)}</span>
          </div>
        ))}
        {items.length === 0 && <div className="muted" style={{ padding: '14px 0' }}>{t('noRecentTransfers')}</div>}
      </div>
    </div>
  )
}

const ICON_REFRESH = (
  <>
    <polyline points="23 4 23 10 17 10" />
    <polyline points="1 20 1 14 7 14" />
    <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
  </>
)
const ICON_SHIELD = (
  <>
    <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
    <polyline points="9 12 11 14 15 10" />
  </>
)
const ICON_INFO = (
  <>
    <circle cx="12" cy="12" r="10" />
    <line x1="12" y1="16" x2="12" y2="12" />
    <line x1="12" y1="8" x2="12.01" y2="8" />
  </>
)
const ICON_GITHUB = (
  <path d="M9 19c-5 1.5-5-2.5-7-3m14 6v-3.87a3.37 3.37 0 0 0-.94-2.61c3.14-.35 6.44-1.54 6.44-7A5.44 5.44 0 0 0 20 4.77 5.07 5.07 0 0 0 19.91 1S18.73.65 16 2.48a13.38 13.38 0 0 0-7 0C6.27.65 5.09 1 5.09 1A5.07 5.07 0 0 0 5 4.77a5.44 5.44 0 0 0-1.5 3.78c0 5.42 3.3 6.61 6.44 7A3.37 3.37 0 0 0 9 18.13V22" />
)

const DEFAULT_CFG = {
  camera_ip: '192.168.5.53',
  camera_port: 8080,
  camera_protocol: 'http',
  camera_fingerprint: null,
  nas_path: '/Volumes/photos/canon-backup',
  auto_sync: true,
  sync_on_event: true,
  delete_after_sync: false,
  poll_interval: 60,
}

function SectionCard({ icon, title, subtitle, children }) {
  return (
    <div className="card settings-card">
      <div className="settings-head">
        <span className="settings-icon"><Icon paths={icon} size={17} /></span>
        <div>
          <div className="settings-title">{title}</div>
          <div className="muted">{subtitle}</div>
        </div>
      </div>
      {children}
    </div>
  )
}

function Toggle({ checked, onChange, label, desc }) {
  return (
    <div className="toggle-row">
      <div className="toggle-text">
        <div className="toggle-label">{label}</div>
        <div className="muted">{desc}</div>
      </div>
      <button
        type="button"
        className={`switch${checked ? ' on' : ''}`}
        onClick={() => onChange(!checked)}
        aria-label={label}
        aria-pressed={checked}
      >
        <span className="knob" />
      </button>
    </div>
  )
}

function displayFingerprint(value) {
  return value.toUpperCase().match(/.{2}/g).join(':')
}

function LinkBackups() {
  const { t } = useLanguage()
  const [address, setAddress] = useState('')
  const [port, setPort] = useState('8080')
  const [preview, setPreview] = useState(null)
  const [selected, setSelected] = useState([])
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)

  async function link() {
    setBusy(true)
    setMessage('')
    try {
      const result = await api.linkBackups({
        camera_ip: address.trim(), camera_port: Number(port), preview_token: preview?.token, confirm_ignored: preview ? selected : [],
      })
      if (preview) {
        setMessage(t('linkedRecords', result))
        setPreview(null)
      } else {
        setSelected([])
        setPreview(result)
      }
    } catch (err) {
      setMessage(err.message)
      setPreview(null)
    } finally {
      setBusy(false)
    }
  }
  return (
    <SectionCard icon={ICON_REFRESH} title={t('linkBackups')} subtitle={t('linkBackupsHint')}>
      <div className="form-grid">
        <label className="field">{t('oldCameraIp')}
          <input value={address} disabled={busy} onChange={e => { setAddress(e.target.value); setPreview(null); setMessage('') }} />
        </label>
        <label className="field">{t('port')}
          <input type="number" value={port} disabled={busy} onChange={e => { setPort(e.target.value); setPreview(null); setMessage('') }} />
        </label>
      </div>
      {preview && <p role="status">{t('linkPreview', preview)}</p>}
      {preview?.unverified.length > 0 && <details>
        <summary>{t('unverifiedPhotos', { count: preview.unverified.length })}</summary>
        <ul>{preview.unverified.map(path => <li key={path}>{path}</li>)}</ul>
      </details>}
      {preview?.review_ignored.length > 0 && <fieldset disabled={busy}>
        <legend>{t('reviewOldIgnores')}</legend>
        {preview.review_ignored.map(path => <label key={path} style={{ display: 'block' }}>
          <input type="checkbox" checked={selected.includes(path)} onChange={e =>
            setSelected(e.target.checked ? [...selected, path] : selected.filter(item => item !== path))} />
          {path}
        </label>)}
      </fieldset>}
      <button type="button" disabled={busy || !address.trim() || +port < 1 || +port > 65535 || (preview && !preview.count && !preview.ignored && !selected.length)} onClick={link}>
        {t(busy ? 'loading' : preview ? 'confirmLink' : 'previewLink')}
      </button>
      {message && <p role="status">{message}</p>}
    </SectionCard>
  )
}

function ConfigForm({ version }) {
  const { language, setLanguage, t } = useLanguage()
  const [cfg, setCfg] = useState(null)
  const [saved, setSaved] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState(null)

  useEffect(() => {
    api.config().then(setCfg).catch(() => {})
  }, [])

  if (!cfg) return null
  const set = (k, v) => setCfg({ ...cfg, [k]: v })

  const submit = async (e) => {
    e.preventDefault()
    if (cfg.delete_after_sync && !window.confirm(t('confirmDeleteAfterSync'))) {
      return
    }
    setSaveError(null)
    setSaved(false)
    setSaving(true)
    try {
      const settings = { ...cfg, camera_port: Number(cfg.camera_port), poll_interval: Number(cfg.poll_interval) }
      if (settings.camera_protocol === 'https' && !settings.camera_fingerprint) {
        const { fingerprint } = await api.cameraFingerprint(settings)
        const address = settings.camera_ip + ':' + settings.camera_port
        if (!window.confirm(t('confirmCameraCertificate') + '\n' + address + '\nSHA-256: ' + displayFingerprint(fingerprint))) return
        settings.camera_fingerprint = fingerprint
      }
      setCfg(await api.saveConfig(settings))
      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
    } catch (err) {
      setSaveError(err.status === 409 ? 'settingsSyncInProgress' : err.status === 502 ? 'certificateReadFailed' : 'settingsSaveFailed')
    } finally {
      setSaving(false)
    }
  }

  const resetDefaults = () => {
    if (!window.confirm(t('confirmReset'))) return
    setCfg({ ...cfg, ...DEFAULT_CFG })
  }

  return (
    <form className="settings-form" inert={saving ? '' : undefined} onSubmit={submit}>
      {saveError && <div className="error" role="alert">{t(saveError)}</div>}
      <div className="settings-grid">
        <div className="settings-col">
          <SectionCard icon={ICON_WIFI} title={t('cameraConnection')} subtitle={t('cameraConnectionHint')}>
            <div className="form-grid">
              <div className="field" style={{ gridColumn: 'span 1', flex: 3 }}>
                <label>{t('cameraIp')}</label>
                <input className="mono" value={cfg.camera_ip} onChange={(e) => setCfg({ ...cfg, camera_ip: e.target.value, camera_fingerprint: null })} />
              </div>
              <div className="field" style={{ maxWidth: 120 }}>
                <label>{t('port')}</label>
                <input className="mono" type="number" value={cfg.camera_port} onChange={(e) => setCfg({ ...cfg, camera_port: e.target.value, camera_fingerprint: null })} />
              </div>
            </div>
            <div className="field">
              <label htmlFor="camera-protocol">{t('cameraProtocol')}</label>
              <select id="camera-protocol" value={cfg.camera_protocol} onChange={(e) => {
                const https = e.target.value === 'https'
                const port = Number(cfg.camera_port)
                setCfg({ ...cfg, camera_protocol: e.target.value, camera_fingerprint: null,
                  camera_port: !port || port === (https ? 8080 : 443) ? (https ? 443 : 8080) : port })
              }}>
                <option value="http">HTTP</option>
                <option value="https">HTTPS</option>
              </select>
              {cfg.camera_protocol === 'https' && cfg.camera_fingerprint && <>
                <code style={{ overflowWrap: 'anywhere' }}>SHA-256: {displayFingerprint(cfg.camera_fingerprint)}</code>
                <button type="button" className="ghost" onClick={() => set('camera_fingerprint', null)}>{t('replaceCertificate')}</button>
              </>}
            </div>
          </SectionCard>
          <SectionCard icon={ICON_REFRESH} title={t('syncPreferences')} subtitle={t('syncPreferencesHint')}>
            <div className="field">
              <label>{t('nasFolder')}</label>
              <input className="mono" value={cfg.nas_path} onChange={(e) => set('nas_path', e.target.value)} placeholder="/Volumes/photos/canon-backup" />
              <div className="field-hint">{t('nasFolderHint')}</div>
            </div>
            <div className="field" style={{ marginTop: 12 }}>
              <label>{t('scanInterval')}</label>
              <input className="mono" type="number" min="10" value={cfg.poll_interval} onChange={(e) => set('poll_interval', e.target.value)} />
              <div className="field-hint">{t('scanIntervalHint')}</div>
            </div>
            <div className="toggle-group">
              <Toggle
                checked={cfg.auto_sync}
                onChange={(v) => set('auto_sync', v)}
                label={t('autoSync')}
                desc={t('autoSyncHint')}
              />
              <Toggle
                checked={cfg.sync_on_event}
                onChange={(v) => set('sync_on_event', v)}
                label={t('eventSyncSetting')}
                desc={t('eventSyncHint')}
              />
            </div>
          </SectionCard>
        </div>

        <div className="settings-col">
          <SectionCard icon={ICON_SHIELD} title={t('advanced')} subtitle={t('advancedHint')}>
            <div className="toggle-group" style={{ marginTop: 0 }}>
              <Toggle
                checked={cfg.delete_after_sync}
                onChange={(v) => set('delete_after_sync', v)}
                label={t('deleteAfterSync')}
                desc={t('deleteAfterSyncHint')}
              />
            </div>
          </SectionCard>

          <LinkBackups />
          <SectionCard icon={ICON_INFO} title={t('about')} subtitle={t('aboutHint')}>
            <div className="field">
              <label htmlFor="interface-language">{t('language')}</label>
              <select
                id="interface-language"
                value={language}
                onChange={(e) => setLanguage(e.target.value)}
              >
                <option value="en" lang="en">English</option>
                <option value="zh-CN" lang="zh-CN">简体中文</option>
              </select>
            </div>
            <div className="about-row">
              <span className="muted">{t('version')}</span>
              <span className="chip mono">{version ? `v${version}` : '—'}</span>
            </div>
            <div className="about-row">
              <span className="muted">{t('project')}</span>
              <a
                className="about-link"
                href="https://github.com/xiaokaiwangcc/canon-autosync"
                target="_blank"
                rel="noreferrer"
              >
                <Icon paths={ICON_GITHUB} size={13} />
                xiaokaiwangcc/canon-autosync
              </a>
            </div>
          </SectionCard>
        </div>
      </div>
      <div className="settings-actions">
        <button type="button" className="ghost" onClick={resetDefaults}>{t('restoreDefaults')}</button>
        <button type="submit" disabled={saving} className="btn-danger">{t(saving ? 'savingSettings' : 'saveSettings')}</button>
        {saved && <span className="muted" style={{ alignSelf: 'center' }}>{t('saved')}</span>}
      </div>
    </form>
  )
}

const IMAGE_EXTS = ['jpg', 'jpeg', 'heif', 'hif', 'png', 'webp', 'gif', 'bmp']
const VIDEO_EXTS = ['mp4', 'mov']
const RAW_EXTS = ['cr3', 'cr2', 'raw', 'nef', 'arw', 'dng']

function isPreviewPhoto(item) {
  const ext = item.name.split('.').pop().toLowerCase()
  return !item.missing && (IMAGE_EXTS.includes(ext) || RAW_EXTS.includes(ext))
}

function PreviewPhoto({ item, active }) {
  const { t } = useLanguage()
  const [thumb, setThumb] = useState('loading')
  const [full, setFull] = useState('loading')
  const hasFull = item.kind === 'preview'
  const [small] = useState(() => item.origin?.currentSrc || item.thumb)
  const [requestFull, setRequestFull] = useState(false)
  useEffect(() => {
    if (!active || !hasFull || requestFull) return
    // Let the thumbnail paint first and avoid fetching originals skipped during fast navigation.
    // A stalled thumbnail request must not block a healthy full-size response.
    const timer = window.setTimeout(() => setRequestFull(true), thumb === 'loading' ? 600 : 80)
    return () => window.clearTimeout(timer)
  }, [active, hasFull, thumb, requestFull])
  const failed = thumb === 'failed' && (!hasFull || full === 'failed')

  return (
    <>
      {thumb !== 'failed' && (
        <img className={`preview-small${full === 'ready' ? ' replaced' : ''}`} src={small} alt={item.name}
          onLoad={() => setThumb('ready')} onError={() => setThumb('failed')} />
      )}
      {requestFull && (
        <img className={`preview-full${full === 'ready' ? ' ready' : ''}`} src={item.src}
          alt={thumb === 'failed' ? item.name : ''} decoding="async"
          onLoad={() => setFull('ready')} onError={() => setFull('failed')} />
      )}
      {failed ? <span>{t('fileUnavailable')}</span> : (
        <>
          {thumb !== 'ready' && full !== 'ready' && <span>{t('loading')}</span>}
          {full === 'failed' && <span className="preview-note">{t('previewLowRes')}</span>}
        </>
      )}
    </>
  )
}

// Use the image's rendered size inside object-fit:contain, including portrait letterboxing.
function previewTransform(origin, stage) {
  if (!origin?.isConnected || !origin.naturalWidth || !stage) return 'scale(.94)'
  const from = origin.getBoundingClientRect()
  const to = stage.getBoundingClientRect()
  if (!from.width || !from.height || from.bottom <= 0 || from.top >= window.innerHeight) return 'scale(.94)'
  const fit = rect => Math.min(rect.width / origin.naturalWidth, rect.height / origin.naturalHeight)
  const x = from.left + from.width / 2 - to.left - to.width / 2
  const y = from.top + from.height / 2 - to.top - to.height / 2
  return `translate(${x}px, ${y}px) scale(${fit(from) / fit(to)})`
}

function PreviewModal({ items, index: initialIndex, onClose }) {
  const { t } = useLanguage()
  const [{ index, previous, direction }, setSlide] = useState({ index: initialIndex })
  const [closing, setClosing] = useState(false)
  const modal = useRef(null)
  const stage = useRef(null)
  const current = items[index]
  const { src, name, missing } = current
  const ext = name.split('.').pop().toLowerCase()
  const isVideo = VIDEO_EXTS.includes(ext)
  const photo = isPreviewPhoto(current)
  const hasPrev = index > 0
  const hasNext = index < items.length - 1
  const reduced = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches

  useLayoutEffect(() => {
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const frame = stage.current
    const opening = !reduced() && frame?.animate?.([
      { transform: previewTransform(items[initialIndex].origin, frame) },
      { transform: 'none' },
    ], { duration: 240, easing: 'cubic-bezier(.2,.8,.2,1)' })
    return () => {
      document.body.style.overflow = overflow
      if (opening) opening.cancel()
    }
  }, [items, initialIndex])

  const close = () => {
    if (closing) return
    if (reduced() || !modal.current.animate) return onClose()
    setClosing(true)
    const frame = stage.current
    if (frame) {
      const start = getComputedStyle(frame).transform
      frame.getAnimations().forEach(animation => animation.cancel())
      frame.animate([{ transform: start }, { transform: previewTransform(current.origin, frame) }],
        { duration: 200, easing: 'cubic-bezier(.4,0,.7,1)', fill: 'forwards' })
    }
    const fade = modal.current.animate([{ opacity: getComputedStyle(modal.current).opacity }, { opacity: 0 }],
      { duration: 200, easing: 'ease-in', fill: 'forwards' })
    fade.onfinish = onClose
  }

  const closeOnMargin = e => {
    const slide = e.currentTarget.querySelector('.preview-slide[aria-hidden="false"]')
    const img = slide?.querySelector('.ready') || slide?.querySelector('.preview-small')
    if (!img?.naturalWidth) return
    const rect = img.getBoundingClientRect()
    const scale = Math.min(rect.width / img.naturalWidth, rect.height / img.naturalHeight)
    const dx = Math.abs(e.clientX - rect.left - rect.width / 2)
    const dy = Math.abs(e.clientY - rect.top - rect.height / 2)
    if (dx > img.naturalWidth * scale / 2 || dy > img.naturalHeight * scale / 2) close()
  }

  const navigate = dir => {
    if (closing) return
    const animate = !reduced()
    setSlide(({ index, previous, direction }) => {
      const next = index + dir
      if (!items[next]) return { index, previous, direction }
      const slide = animate && isPreviewPhoto(items[index]) && isPreviewPhoto(items[next])
      return { index: next, previous: slide ? index : null, direction: slide ? dir : 0 }
    })
  }

  useEffect(() => {
    const onKey = e => {
      if (e.key === 'Escape') close()
      if (e.key === 'ArrowLeft') navigate(-1)
      if (e.key === 'ArrowRight') navigate(1)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  return (
    <div className="modal" ref={modal} onClick={close} role="dialog" aria-modal="true" aria-label={name}>
      <div className={`modal-box${photo ? ' photo-preview' : ''}`} onClick={e => e.stopPropagation()}>
        <div className={`modal-head${isVideo ? ' video' : ''}`}>
          <span className="modal-title">{name} · {index + 1}/{items.length}</span>
          <button className="modal-close" onClick={close} aria-label={t('closePreview')}>×</button>
        </div>
        <div className="modal-body">
          {photo && (
            <div ref={stage} className="preview-stage" onClick={closeOnMargin} style={{ '--direction': direction }}>
              {[previous, index].filter(i => i != null).map(i => (
                <div key={i} aria-hidden={i !== index}
                  className={`preview-slide ${previous == null ? '' : i === index ? 'enter' : 'leave'}`}
                  onAnimationEnd={e => {
                    if (e.target === e.currentTarget && i === index) setSlide({ index })
                  }}>
                  <PreviewPhoto item={items[i]} active={i === index && !closing} />
                </div>
              ))}
            </div>
          )}
          {isVideo && !missing && <video key={src} src={src} controls autoPlay />}
          {missing && <div className="muted">{t('missingFile')}</div>}
          {!photo && !isVideo && !missing && (
            <div className="muted">{t('unsupportedPreview', { extension: ext || t('unknownFormat') })}</div>
          )}
          {hasPrev && <button className="modal-nav prev" onClick={() => navigate(-1)} aria-label={t('previousFile')}>‹</button>}
          {hasNext && <button className="modal-nav next" onClick={() => navigate(1)} aria-label={t('nextFile')}>›</button>}
        </div>
      </div>
    </div>
  )
}

const IconList = () => (
  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="8" y1="6" x2="21" y2="6" /><line x1="8" y1="12" x2="21" y2="12" /><line x1="8" y1="18" x2="21" y2="18" /><line x1="3" y1="6" x2="3.01" y2="6" /><line x1="3" y1="12" x2="3.01" y2="12" /><line x1="3" y1="18" x2="3.01" y2="18" /></svg>
)
const IconGrid = () => (
  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="3" width="7" height="7" rx="1" /><rect x="14" y="3" width="7" height="7" rx="1" /><rect x="3" y="14" width="7" height="7" rx="1" /><rect x="14" y="14" width="7" height="7" rx="1" /></svg>
)
const IconTrash = () => (
  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polyline points="3 6 5 6 21 6" /><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" /><line x1="10" y1="11" x2="10" y2="17" /><line x1="14" y1="11" x2="14" y2="17" /></svg>
)

function Thumb({ src, name, gridWidth }) {
  const { t } = useLanguage()
  const [attempt, setAttempt] = useState(0)
  const [failed, setFailed] = useState(false)
  // 503 等瞬时错误：失败后延时自动重试（换 key 强制重新加载），最多 2 次；仍失败可点击占位手动重试
  const handleError = () => {
    if (attempt < 2) {
      setTimeout(() => setAttempt((a) => a + 1), 1500)
    } else {
      setFailed(true)
    }
  }
  if (failed) {
    const ext = (name.split('.').pop() || '').toLowerCase()
    const cls = VIDEO_EXTS.includes(ext) ? 'thumb-video'
      : RAW_EXTS.includes(ext) ? 'thumb-raw'
      : IMAGE_EXTS.includes(ext) ? 'thumb-image'
      : 'thumb-file'
    return (
      <div
        className={`thumb thumb-empty ${cls}`}
        title={`${name}\n${t('thumbnailFailed')}`}
        onClick={() => { setFailed(false); setAttempt(0) }}
      />
    )
  }
  const sizes = gridWidth ? Math.ceil(Math.max(gridWidth, Math.min(gridWidth * 1.25, window.innerHeight * 0.78))) : 0
  const candidates = gridWidth && src.startsWith('/api/preview?')
    ? [480, 960, 1600].map(size => src.replace('size=480', 'size=' + size) + ' ' + size + 'w').join(', ')
    : undefined
  return (
    <img key={attempt} className="thumb" src={src} alt={name} loading="lazy"
      srcSet={candidates} sizes={candidates ? sizes + 'px' : undefined}
      onLoad={({ currentTarget: image }) => {
        image.classList.toggle('portrait', image.naturalHeight > image.naturalWidth)
      }}
      onError={handleError} />
  )
}

function DuplicateDialog({ scan, close, reload }) {
  const { t } = useLanguage()
  const dialog = useRef(null)
  const [groups, setGroups] = useState(scan.results)
  const suggested = groups.flatMap(group => group.files.slice(1).map(file => file.id))
  const [selected, setSelected] = useState(() => new Set(suggested))
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [failure, setFailure] = useState('')
  useEffect(() => {
    const node = dialog.current
    node.showModal()
    return () => node.close()
  }, [])

  const plans = []
  let bytes = 0
  for (const { digest, files, size } of groups) {
    const remove = files.filter(file => selected.has(file.id)).map(file => file.id)
    if (!remove.length) continue
    const keep = files.find(file => !selected.has(file.id))
    plans.push({ digest, keep: keep.id, remove })
    bytes += size * remove.length
  }

  function toggle(files, id) {
    const next = new Set(selected)
    if (next.has(id)) next.delete(id)
    else {
      next.add(id)
      if (files.every(file => next.has(file.id))) {
        next.delete(files.find(file => file.id !== id).id)
      }
    }
    setSelected(next)
  }

  async function removeCopies() {
    if (!window.confirm(t('confirmCopies', { count: selected.size, size: fmtSize(bytes) }))) return
    setBusy(true)
    setFailure('')
    setNotice('')
    try {
      const result = await api.removeDuplicates(plans)
      const removed = new Set(result.removed)
      setGroups(groups.map(group => ({
        ...group, files: group.files.filter(file => !removed.has(file.id)),
      })).filter(group => group.files.length > 1))
      setSelected(new Set())
      setNotice(t('copiesRemoved', { count: removed.size }))
      if (result.skipped) setFailure(t('copiesSkipped', { count: result.skipped }))
    } catch (error) {
      setFailure(t(error.status === 409 ? 'copiesBusy' : 'copiesFailed'))
    } finally {
      reload()
      setBusy(false)
    }
  }

  return (
    <dialog ref={dialog} className="dupes" aria-labelledby="dupes-title"
      onCancel={event => { event.preventDefault(); if (!busy) close() }}>
      <div className="dupes-head">
        <div>
          <h2 id="dupes-title">{t('dupesTitle')}</h2>
          <p>{t('duplicateCount', { count: groups.length })}</p>
        </div>
        <button className="ghost" disabled={busy} onClick={close}>{t('closeDuplicates')}</button>
      </div>
      {notice && <p className="dupes-note" role="status">{notice}</p>}
      {failure && <p className="dupes-note warn" role="alert">{failure}</p>}
      {scan.skipped > 0 && <p className="dupes-note warn">{t('duplicateSkipped', { count: scan.skipped })}</p>}
      {groups.length > 0 && <>
        <div className="dupes-tools">
          <span>{t('dupesHint')}</span>
          <button className="ghost" disabled={busy} onClick={() => setSelected(new Set(selected.size ? [] : suggested))}>
            {t(selected.size ? 'clearCopies' : 'selectCopies')}
          </button>
        </div>
        <div className="dupes-list">
          {groups.map(({ digest, size, files }) => (
            <div className="dupes-group" key={digest}>
              <Thumb src={'/api/preview?size=160&v=2&id=' + files[0].id} name={files[0].path} />
              <div>{files.map(file => {
                const split = file.path.lastIndexOf('/') + 1
                const checked = selected.has(file.id)
                return (
                  <label key={file.id} className="dupes-row">
                    <span>
                      <strong>{file.path.slice(split)}</strong>
                      <small>{file.path.slice(0, split)} · {fmtSize(size)} <time>{fmtTime(file.synced_at)}</time></small>
                    </span>
                    <b className={checked ? 'remove' : ''}>{t(checked ? 'removeCopy' : 'keepCopy')}</b>
                    <input type="checkbox" checked={checked} disabled={busy} onChange={() => toggle(files, file.id)} />
                  </label>
                )
              })}</div>
            </div>
          ))}
        </div>
        <div className="dupes-foot">
          <span>{t('estimatedSpace')} <strong>{fmtSize(bytes)}</strong></span>
          <button disabled={!selected.size || busy} onClick={removeCopies}>
            <IconTrash /> {busy ? t('removingCopies') : t('deleteCopies', { count: selected.size })}
          </button>
        </div>
      </>}
    </dialog>
  )
}

function useThumbnailZoom() {
  const container = useRef(null)
  const anchor = useRef(null)
  const [width, setWidth] = useState(0)
  const [preferred, setPreferred] = useState(() => {
    try {
      const value = Number(localStorage.getItem('canon.thumbnailWidth'))
      if (value >= 110 && value <= 10000) return value
    } catch { /* Storage is optional in embedded windows. */ }
    return null
  })

  useLayoutEffect(() => {
    const node = container.current
    const resize = () => setWidth(node.clientWidth)
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(node)
    return () => observer.disconnect()
  }, [])

  // Include the 14px grid gap when converting a preferred width to a column count.
  const maxColumns = Math.max(1, Math.floor((width + 14) / 124))
  const defaultWidth = width < 560 ? 170 : 260
  const columns = Math.max(1, Math.min(maxColumns, Math.round((width + 14) / ((preferred ?? defaultWidth) + 14))))
  const resizeGrid = useCallback((count, card) => {
    const next = Math.max(1, Math.min(maxColumns, count))
    if (next === columns) return
    if (card) anchor.current = { card, top: card.getBoundingClientRect().top }
    const value = (width + 14) / next - 14
    setPreferred(value)
    try { localStorage.setItem('canon.thumbnailWidth', String(value)) } catch { /* Session only. */ }
  }, [columns, maxColumns, width])

  useLayoutEffect(() => {
    if (!anchor.current) return
    const { card, top } = anchor.current
    anchor.current = null
    if (card.isConnected) window.scrollBy(0, card.getBoundingClientRect().top - top)
  }, [columns])

  const wheel = useRef({ delta: 0, time: 0 })
  useEffect(() => {
    const node = container.current
    function zoom(event) {
      const grid = event.target.closest('.photo-grid')
      if (!event.target.closest('.thumb-zoom') && !(grid && (event.ctrlKey || event.metaKey))) return
      if (!event.deltaY) return
      event.preventDefault()
      const state = wheel.current
      if (event.timeStamp - state.time > 200 || state.delta * event.deltaY < 0) state.delta = 0
      state.time = event.timeStamp
      state.delta += event.deltaY * (event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? 100 : 1)
      if (Math.abs(state.delta) < 40) return
      resizeGrid(columns + Math.sign(state.delta), event.target.closest('.photo-card'))
      state.delta = 0
    }
    node.addEventListener('wheel', zoom, { passive: false })
    return () => node.removeEventListener('wheel', zoom)
  }, [columns, resizeGrid])

  return { container, columns, maxColumns, resizeGrid, gridWidth: (width + 14) / columns - 14 }
}

function FileList() {
  const { container, columns, maxColumns, resizeGrid, gridWidth } = useThumbnailZoom()
  const { t } = useLanguage()
  const [tab, setTab] = useState('synced')
  const [view, setView] = useState('grid')
  const [query, setQuery] = useState('')
  const [pending, setPending] = useState(null)
  const [pendingFailed, setPendingFailed] = useState(false)
  const [preview, setPreview] = useState(null)
  const [error, setError] = useState(null)
  const [scanning, setScanning] = useState(false)
  const [duplicates, setDuplicates] = useState(null)
  async function scanDuplicates() {
    setScanning(true)
    setDuplicates(null)
    setError(null)
    try {
      setDuplicates(await api.findDuplicates())
    } catch (err) {
      setError({ key: 'duplicateScanFailed', detail: err.message })
    } finally {
      setScanning(false)
    }
  }
  const [opOpen, setOpOpen] = useState(false) // 操作下拉展开状态
  // 缩略图分批渲染，已备份列表耗尽当前页后再请求下一页。
  const [visible, setVisible] = useState(50)
  const sentinelRef = useRef(null)

  const q = query.trim().toLowerCase()
  const isSynced = tab === 'synced'
  const backups = useBackedUpFiles(q)
  const files = backups.page?.items ?? []
  const pendingFiles = pending ?? []
  const ignoredCount = pendingFiles.filter((p) => p.ignored).length
  const hasOps = isSynced ? files.some((f) => f.exists === false) : ignoredCount > 0
  const currentList = isSynced
    ? files
    : q ? pendingFiles.filter((x) => x.path.split('/').pop().toLowerCase().includes(q)) : pendingFiles
  const shown = currentList.slice(0, visible)
  const loaded = isSynced ? backups.loaded : pending !== null || pendingFailed
  const listFailed = isSynced ? backups.firstPageFailed : pendingFailed
  const displayError = error ?? (listFailed ? { key: 'listLoadFailed' } : null)
  const moreLoaded = shown.length < currentList.length
  const moreAvailable = isSynced && Boolean(backups.page?.next_cursor)
  const { loadMore, loadingMore, nextPageFailed } = backups

  const openPreview = (idx) => {
    // Use all fetched files so the preview can also navigate beyond rendered thumbnails.
    const isP = tab === 'pending'
    const origins = new Map(Array.from(container.current.querySelectorAll('img.thumb'),
      img => [img.getAttribute('src'), img]))
    const list = currentList.map((x) => {
      const src = isP
        ? `/api/thumb?path=${encodeURIComponent(x.path)}`
        : `/api/preview?id=${encodeURIComponent(x.id)}`
      const thumb = isP ? src : src + '&size=' + (view === 'grid' ? 480 : 160) + '&v=2'
      return {
        src, thumb, origin: origins.get(thumb),
        name: x.path.split('/').pop(),
        // 已同步但文件被从备份目录删除：模态框内直接提示，不再发预览请求
        missing: !isP && x.exists === false,
        kind: isP ? 'thumb' : 'preview',
      }
    })
    setPreview({ list, index: idx })
  }

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let busy = false
    const load = async () => {
      if (busy) return
      busy = true
      try {
        const files = await api.pending({ signal })
        if (!signal.aborted) {
          setPending(files)
          setPendingFailed(false)
        }
      } catch {
        if (!signal.aborted) setPendingFailed(true)
      } finally {
        busy = false
      }
    }
    void load()
    const timer = setInterval(load, 5000)
    return () => {
      clearInterval(timer)
      controller.abort()
    }
  }, [])

  const [deleteNotice, setDeleteNotice] = useState(null)
  useEffect(() => {
    if (!deleteNotice || deleteNotice.busy) return
    const timer = setTimeout(() => setDeleteNotice(null), 6000)
    return () => clearTimeout(timer)
  }, [deleteNotice])

  const deleteFile = async (e, file, missing = false) => {
    e.stopPropagation()
    if (deleteNotice?.busy) return
    const name = file.dest?.split(/[\\/]/).pop() || file.path.split('/').pop()
    const count = file.linked_ids?.length ?? 1
    const prompt = missing ? 'confirmRemoveRecord' : count > 1 ? 'confirmSharedDelete' : 'confirmDeleteBackup'
    if (!window.confirm(t(prompt, { name, count }))) return
    setDeleteNotice({ key: 'deletingBackup', name, busy: true })
    try {
      const result = await api.deleteFile(file.id, file.linked_ids, missing, file.stamp)
      const key = missing ? 'recordRemoved' : result.deleted_file ? 'backupDeleted' : 'sharedBackupKept'
      setDeleteNotice({ key, name })
      setError(null)
      backups.reload()
    } catch (err) {
      const reasons = {
        backup_busy: 'deleteBusy', backup_permission: 'deletePermission', backup_changed: 'deleteChanged',
      }
      const key = reasons[err.message] || (err.status === 404 ? 'deleteChanged' : 'deleteFailed')
      setDeleteNotice({ key, name, failed: true, reason: err.message })
      backups.reload()
    }
  }

  // 一键移除全部已删除记录：仅清理 dest 已不存在的，存在的备份不受影响
  const cleanupMissing = async () => {
    if (!window.confirm(t('confirmCleanupMissing'))) return
    try {
      await api.cleanupMissing()
      setError(null)
      backups.reload()
    } catch (err) {
      setError({
        key: 'cleanupFailed',
        reason: err.status === 503 ? 'nasUnavailable' : null,
        detail: err.message,
      })
    }
  }

  // 批量清除手动删除留下的忽略记录：相机上仍存在的原文件将重新排队备份
  const clearIgnored = async () => {
    if (!window.confirm(t('confirmClearIgnored', { count: ignoredCount }))) return
    try {
      await api.clearIgnored()
      setError(null)
      setPending((ps) => ps.map((p) => ({ ...p, ignored: false })))
    } catch (err) {
      setError({ key: 'clearFailed', detail: err.message })
    }
  }

  // 点击下拉外部收起；切换 tab 时收起（下拉内容随 tab 变化）
  useEffect(() => {
    const close = (e) => {
      if (!e.target.closest('.op-menu')) setOpOpen(false)
    }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [])
  useEffect(() => setOpOpen(false), [tab])

  const restoreFile = async (e, camPath) => {
    e.stopPropagation()
    try {
      await api.restoreFile(camPath)
      setError(null)
      setPending((ps) => ps.map((p) => (p.path === camPath ? { ...p, ignored: false } : p)))
    } catch {
      setError({ key: 'restoreFailed' })
    }
  }

  useEffect(() => setVisible(50), [tab, view, q])

  // Reveal the next batch locally before requesting another server page.
  useEffect(() => {
    if (!sentinelRef.current || typeof IntersectionObserver === 'undefined') return
    const io = new IntersectionObserver(
      (entries) => {
        if (!entries[0].isIntersecting) return
        if (moreLoaded) setVisible((v) => v + 50)
        else if (moreAvailable && !loadingMore && !nextPageFailed) void loadMore()
      },
      { rootMargin: '300px' }
    )
    io.observe(sentinelRef.current)
    return () => io.disconnect()
  }, [tab, view, shown.length, moreLoaded, moreAvailable, loadingMore, nextPageFailed, loadMore])

  return (
    <div ref={container}>
      {deleteNotice && (
        <div className={`delete-notice${deleteNotice.failed ? ' failed' : ''}`} role="status">
          {t(deleteNotice.key, deleteNotice)}
        </div>
      )}
      <div className="tabs-row">
        <div className="seg-tabs">
          <button className={tab === 'synced' ? 'active' : ''} onClick={() => setTab('synced')}>
            <Icon paths={ICON_CHECK_CIRCLE} size={13} />
            {t('backedUp')} <span className="seg-count">{backups.total}</span>
          </button>
          <button className={tab === 'pending' ? 'active' : ''} onClick={() => setTab('pending')}>
            <Icon paths={ICON_HOURGLASS} size={13} />
            {t('pendingBackup')} <span className="seg-count">{pendingFiles.length - ignoredCount}</span>
          </button>
        </div>
        <div className="files-tools">
          <div className="search-box">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" /></svg>
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t('search')}
            />
          </div>
          {isSynced && (
            <button className="op-btn" disabled={scanning} onClick={scanDuplicates}>
              {t(scanning ? 'scanningDuplicates' : 'scanDuplicates')}
            </button>
          )}
          {hasOps && (
            <div className="op-menu">
              <button className="op-btn" onClick={() => setOpOpen((o) => !o)}>
                {t('actions')} <span className="op-caret">▾</span>
              </button>
              {opOpen && (
                <div className="op-dropdown">
                  {tab === 'synced' ? (
                    <button onClick={() => { setOpOpen(false); cleanupMissing() }}>
                      {t('removeMissing')}
                      <span className="op-desc">{t('removeMissingHint')}</span>
                    </button>
                  ) : (
                    <button onClick={() => { setOpOpen(false); clearIgnored() }}>
                      {t('clearIgnored', { count: ignoredCount })}
                      <span className="op-desc">{t('clearIgnoredHint')}</span>
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
          {view === 'grid' && maxColumns > 1 && (
            <div className="thumb-zoom" title={t('thumbnailZoomHint')}>
              <button type="button" aria-label={t('smallerThumbs')} disabled={columns === maxColumns}
                onClick={() => resizeGrid(columns + 1)}>−</button>
              <input type="range" min="1" max={maxColumns} value={maxColumns + 1 - columns}
                aria-label={t('thumbnailSize')} aria-valuetext={t('gridColumns', { count: columns })}
                onChange={event => resizeGrid(maxColumns + 1 - Number(event.target.value))} />
              <button type="button" aria-label={t('largerThumbs')} disabled={columns === 1}
                onClick={() => resizeGrid(columns - 1)}>+</button>
            </div>
          )}
          <div className="view-toggle">
            <button className={view === 'grid' ? 'active' : 'ghost'} onClick={() => setView('grid')} title={t('gridView')}><IconGrid /></button>
            <button className={view === 'list' ? 'active' : 'ghost'} onClick={() => setView('list')} title={t('listView')}><IconList /></button>
          </div>
        </div>
      </div>
      {isSynced && duplicates && (
        <DuplicateDialog scan={duplicates} close={() => setDuplicates(null)} reload={backups.reload} />
      )}
      {/* 只渲染当前 tab 的列表：display:none 不会阻止图片加载，双列表同时渲染会重复请求缩略图 */}
      {displayError && (
        <div className="error" style={{ margin: '0 0 10px' }}>
          {t(displayError.key, { reason: displayError.reason ? t(displayError.reason) : displayError.detail })}
        </div>
      )}
      {!loaded ? (
        <div className="muted" style={{ padding: '18px 0', textAlign: 'center' }}>{t('loading')}</div>
      ) : view === 'grid' ? (
        <div className="photo-grid" style={{ '--columns': columns }}>
          {shown.map((x, i) => {
            const isPending = tab === 'pending'
            const name = x.path.split('/').pop()
            const ignored = isPending && x.ignored
            // 已同步但文件被从备份目录删除：显示占位与「已删除」标记，不再请求缩略图
            const missing = !isPending && x.exists === false
            return (
              <div
                className={`photo-card${ignored ? ' ignored' : ''}${missing ? ' missing' : ''}`}
                key={x.id ?? x.path}
                onClick={() => openPreview(i)}
                title={missing ? `${x.path}\n${t('missingFile')}` : ignored ? `${x.path}\n${t('ignoredFile')}` : x.path}
              >
                {!isPending && (
                  <button
                    className="photo-del"
                    title={missing ? t('removeRecord') : t('deleteBackup')}
                    onClick={(e) => deleteFile(e, x, missing)}
                  >
                    <IconTrash />
                  </button>
                )}
                {ignored && <span className="ignored-tag">{t('ignored')}</span>}
                {missing && <span className="missing-tag">{t('deleted')}</span>}
                {missing ? (
                  <div className="thumb thumb-empty thumb-image" title={t('missingFile')} />
                ) : (
                  <Thumb
                    gridWidth={gridWidth}
                    src={isPending
                      ? `/api/thumb?path=${encodeURIComponent(x.path)}`
                      : `/api/preview?id=${encodeURIComponent(x.id)}&size=480&v=2`}
                    name={name}
                  />
                )}
                <div className="photo-foot">
                  <span className="photo-name">{name}</span>
                  {ignored ? (
                    <button className="restore-btn" onClick={(e) => restoreFile(e, x.path)}>{t('restoreBackup')}</button>
                  ) : missing ? (
                    <span className="photo-size"></span>
                  ) : (
                    <span className="photo-size">{isPending ? x.path.split('/').slice(-2)[0] : fmtSize(x.size)}</span>
                  )}
                </div>
              </div>
            )
          })}
          {shown.length === 0 && (
            <div className="grid-empty muted">{q ? t('noMatches') : tab === 'synced' ? t('noRecords') : t('noPending')}</div>
          )}
        </div>
      ) : tab === 'synced' ? (
        <div className="card">
        <table>
          <thead>
            <tr><th>{t('thumbnail')}</th><th>{t('file')}</th><th>{t('size')}</th><th>{t('backupLocation')}</th><th>{t('time')}</th><th></th></tr>
          </thead>
          <tbody>
            {shown.map((f, i) => {
              // 已同步但文件被从备份目录删除：封面显示占位，行内标记「已删除」
              const missing = f.exists === false
              return (
                <tr key={f.id} onClick={() => openPreview(i)} title={missing ? t('previewMissing') : t('preview')}>
                  <td>
                    {missing ? (
                      <div className="thumb thumb-empty thumb-image" title={t('missingFile')} />
                    ) : (
                      <Thumb src={`/api/preview?id=${encodeURIComponent(f.id)}&size=160&v=2`} name={f.path.split('/').pop()} />
                    )}
                  </td>
                  <td>
                    {f.path.split('/').pop()}
                    {missing && <span className="tag" style={{ marginLeft: 8 }}>{t('deleted')}</span>}
                  </td>
                  <td>{fmtSize(f.size)}</td>
                  <td>{f.dest}</td>
                  <td>{fmtTime(f.synced_at)}</td>
                  <td>
                    <button className="row-del" title={missing ? t('removeRecord') : t('deleteBackup')} onClick={(e) => deleteFile(e, f, missing)}>
                      <IconTrash />
                    </button>
                  </td>
                </tr>
              )
            })}
            {shown.length === 0 && <tr><td colSpan="6" className="muted">{t(q ? 'noMatches' : 'noRecords')}</td></tr>}
          </tbody>
        </table>
        </div>
      ) : (
        <div className="card">
        <table>
          <thead><tr><th>{t('thumbnail')}</th><th>{t('filesOnCamera')}</th><th></th></tr></thead>
          <tbody>
            {shown.map((p, i) => (
              <tr key={p.path} onClick={() => openPreview(i)} title={p.ignored ? t('ignoredFile') : t('preview')}>
                <td><Thumb src={`/api/thumb?path=${encodeURIComponent(p.path)}`} name={p.path.split('/').pop()} /></td>
                <td>
                  {p.path}
                  {p.ignored && <span className="tag" style={{ marginLeft: 8 }}>{t('ignored')}</span>}
                </td>
                <td>
                  {p.ignored && (
                    <button className="restore-btn" onClick={(e) => restoreFile(e, p.path)}>{t('restoreBackup')}</button>
                  )}
                </td>
              </tr>
            ))}
            {shown.length === 0 && <tr><td colSpan="3" className="muted">{t(q ? 'noMatches' : 'noPending')}</td></tr>}
          </tbody>
        </table>
        </div>
      )}
      {(moreLoaded || moreAvailable) && (
        <div ref={sentinelRef} className="muted" style={{ padding: '10px 0', textAlign: 'center' }}>
          {moreLoaded || loadingMore ? t('loadingMore') : (
            <button className="ghost" onClick={loadMore}>{t(nextPageFailed ? 'loadMoreRetry' : 'loadMore')}</button>
          )}
        </div>
      )}
      {preview && (
        <PreviewModal
          items={preview.list}
          index={preview.index}
          onClose={() => setPreview(null)}
        />
      )}
    </div>
  )
}

export default function App() {
  const { language, t } = useLanguage()
  const [status, setStatus] = useState(null)
  const [page, setPage] = useState('camera')
  const [retrying, setRetrying] = useState(false)

  const refresh = useCallback(() => {
    api.status().then(setStatus).catch(() => {})
  }, [])

  useEffect(() => {
    refresh()
    const t = setInterval(refresh, 2000)
    return () => clearInterval(t)
  }, [refresh])

  const syncNow = async () => {
    await api.sync().catch(() => {})
    refresh()
  }

  const resumeSync = async () => {
    await api.resumeSync().catch(() => {})
    refresh()
  }

  const stopSync = async () => {
    await api.stopSync().catch(() => {})
    refresh()
  }

  const retryConnect = async () => {
    setRetrying(true)
    await api.reconnect().catch(() => {})
    refresh()
    setRetrying(false)
  }

  if (!status) return <div className="app"><h1>{t('appHeading')}</h1><p className="muted">{t('connectingBackend')}</p></div>

  const error = (language === 'en' && status.last_error_en) || status.last_error
  const warning = (language === 'en' && status.camera_warning_en) || status.camera_warning

  return (
    <div className="layout">
      <Sidebar page={page} onNavigate={setPage} status={status} />
      <main className="content">
        <header>
          <div>
            <h1>{t(page)}</h1>
            <div className="page-subtitle">{t(PAGE_SUBTITLES[page])}</div>
          </div>
          <div className="header-actions">
            <StatusBadge status={status} />
            <button
              className={status.camera_online ? 'ghost' : ''}
              onClick={retryConnect}
              disabled={retrying || status.syncing}
            >
              {retrying ? t('reconnecting') : t('reconnect')}
            </button>
          </div>
        </header>
        {error && <div className="error">{error}</div>}
        {warning && !error && <div className="warning">{warning}</div>}
        {page === 'camera' && (
          <>
            <CameraPanel status={status} />
            <InfoCards status={status} />
            <Stats status={status} />
            <div className="bottom-grid">
              <SyncProgress status={status} onSync={syncNow} onStop={stopSync} onResume={resumeSync} />
              <RecentTransfers />
            </div>
          </>
        )}
        {page === 'files' && <FileList />}
        {page === 'settings' && <ConfigForm version={status.version} />}
      </main>
    </div>
  )
}
