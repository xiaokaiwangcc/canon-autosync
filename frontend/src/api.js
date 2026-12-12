async function req(path, options) {
  const resp = await fetch(path, options)
  if (!resp.ok) {
    // 优先透传后端 detail（如 NAS 掉线的具体提示），否则退化为状态码
    let message = `${resp.status} ${resp.statusText}`
    try {
      const body = await resp.json()
      if (body.detail) message = body.detail
    } catch { /* 非 JSON 响应，保留状态码 */ }
    const error = new Error(message)
    error.status = resp.status
    throw error
  }
  return resp.json()
}

export const api = {
  status: () => req('/api/status'),
  config: () => req('/api/config'),
  linkBackups: (params) => req('/api/camera/link-backups', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params),
  }),
  cameraFingerprint: ({ camera_ip, camera_port }) => req('/api/camera/fingerprint', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ camera_ip, camera_port }),
  }),
  saveConfig: (cfg) =>
    req('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg),
    }),
  sync: () => req('/api/sync', { method: 'POST' }),
  resumeSync: () => req('/api/sync/resume', { method: 'POST' }),
  stopSync: () => req('/api/sync/stop', { method: 'POST' }),
  reconnect: () => req('/api/reconnect', { method: 'POST' }),
  files: (offset = 0, limit = 100, { q, cursor, signal, transfersOnly } = {}) => {
    const params = new URLSearchParams({ offset, limit })
    if (q) params.set('q', q)
    if (cursor) params.set('cursor', cursor)
    if (transfersOnly) params.set('transfers_only', 'true')
    return req(`/api/files?${params}`, { signal })
  },
  deleteFile: (path, linkedIds = [], recordOnly = false, stamp) => {
    const params = new URLSearchParams({ path })
    if (recordOnly) params.set('record_only', 'true')
    if (stamp) params.set('stamp', stamp)
    for (const id of linkedIds) params.append('linked', id)
    return req(`/api/files?${params}`, { method: 'DELETE' })
  },
  removeDuplicates: (selections) => req('/api/files/duplicates/remove', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(selections),
  }),
  findDuplicates: () => req('/api/files/duplicates', { method: 'POST' }),
  cleanupMissing: () => req('/api/files/cleanup-missing', { method: 'POST' }),
  clearIgnored: () => req('/api/files/clear-ignored', { method: 'POST' }),
  restoreFile: (path) => req(`/api/files/restore?path=${encodeURIComponent(path)}`, { method: 'POST' }),
  pending: (options) => req('/api/pending', options),
}
