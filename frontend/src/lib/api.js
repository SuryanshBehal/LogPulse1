// Thin fetch wrapper: errors surface as real exceptions with the server's message.
export async function api(path, opts = {}) {
  const res = await fetch(`/api${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail ?? detail
      if (detail && typeof detail === 'object') {
        const err = new Error(detail.message || JSON.stringify(detail))
        err.detail = detail
        throw err
      }
    } catch (e) {
      if (e?.detail) throw e
      /* body was not JSON */
    }
    throw new Error(`${res.status}: ${detail}`)
  }
  return res.json()
}

export async function uploadLogs(formData) {
  const res = await fetch('/api/datasets/upload', { method: 'POST', body: formData })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail ?? detail
      if (detail && typeof detail === 'object') {
        const err = new Error(detail.message || JSON.stringify(detail))
        err.detail = detail
        throw err
      }
    } catch (e) {
      if (e?.detail) throw e
    }
    throw new Error(`${res.status}: ${detail}`)
  }
  return res.json()
}

export const setProvider = (provider) =>
  api('/llm/provider', { method: 'POST', body: JSON.stringify({ provider }) })
export const deleteDataset = (ds, force = false) =>
  api(`/datasets/${ds}?force=${force ? 'true' : 'false'}`, { method: 'DELETE' })
export const runDataset = (ds) => api(`/datasets/${ds}/run`, { method: 'POST' })
export const stopDataset = (ds) => api(`/datasets/${ds}/stop`, { method: 'POST' })
export const submitReview = (ds, approve, note) =>
  api(`/datasets/${ds}/review`, { method: 'POST', body: JSON.stringify({ approve, note }) })
export const liveStart = (ds, start, speed) => api(`/datasets/${ds}/live/start?start=${start}&speed=${speed}`, { method: 'POST' })
export const liveStop = (ds) => api(`/datasets/${ds}/live/stop`, { method: 'POST' })
export const liveSpeed = (ds, speed) => api(`/datasets/${ds}/live/speed?speed=${speed}`, { method: 'POST' })
