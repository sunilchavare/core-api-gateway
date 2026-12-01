// Talking to the gateway as a signed-in user.
//
// The access token lasts 30 minutes. When a call comes back 401, this client
// swaps the refresh token for a new pair and retries the call once, so the
// user is not sent back to the login form every half hour.

export async function callApi(apiBase, path, { method = 'GET', token, body } = {}) {
  const headers = {}

  if (token) {
    headers.Authorization = `Bearer ${token}`
  }

  if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }

  const res = await fetch(`${apiBase}${path}`, {
    method,
    headers,
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  })

  const text = await res.text()

  try {
    return { ok: res.ok, status: res.status, data: text ? JSON.parse(text) : null }
  } catch {
    // Not JSON (for example a plain-text 500 page): report the status only.
    return { ok: res.ok, status: res.status, data: null }
  }
}

// The client keeps the signed-in session, { token, refreshToken, username },
// and tells `onSessionChange` when a renewal replaces the tokens, so the UI
// can follow. Login and logout are reported to the client with setSession.
// `call` is injectable so the logic can be tested without a network.
export function createAuthClient({ apiBase, onSessionChange, call = callApi }) {
  let session = null
  let renewing = null

  function getSession() {
    return session
  }

  function setSession(next) {
    session = next
  }

  // A refresh token works only once, and using it a second time looks like a
  // stolen token, so the gateway ends the whole session. When several requests
  // expire together they must therefore share ONE renewal.
  function renew(used) {
    if (!renewing) {
      renewing = call(apiBase, '/api/v1/auth/refresh', {
        method: 'POST',
        body: { refresh_token: used.refreshToken },
      })
        .then((result) => {
          const latest = session

          // Logged out while waiting: do not bring the session back.
          if (!result.ok || !latest) {
            return null
          }

          const next = {
            ...latest,
            token: result.data.access_token,
            refreshToken: result.data.refresh_token,
          }
          session = next
          onSessionChange?.(next)
          return next
        })
        .finally(() => {
          renewing = null
        })
    }

    return renewing
  }

  // Like callApi, but uses the session's token and renews it after a 401.
  // A 401 that is still a 401 after renewing (or with nothing to renew with)
  // is returned as is: the caller treats it as "session expired".
  async function authedCall(path, options = {}) {
    const used = session
    const result = await call(apiBase, path, { ...options, token: used?.token })

    if (result.status !== 401 || !used?.refreshToken) {
      return result
    }

    // Another request may have renewed the tokens while this one was in flight.
    const current = session
    if (current && current.token !== used.token) {
      return call(apiBase, path, { ...options, token: current.token })
    }

    const renewed = await renew(used)
    if (!renewed) {
      return result
    }

    return call(apiBase, path, { ...options, token: renewed.token })
  }

  // Ends the session on the gateway so the refresh token stops working.
  // Best effort: the user is logged out locally even if this call fails.
  async function logout() {
    const refreshToken = session?.refreshToken

    if (!refreshToken) {
      return
    }

    try {
      await call(apiBase, '/api/v1/auth/logout', {
        method: 'POST',
        body: { refresh_token: refreshToken },
      })
    } catch {
      // Nothing useful to do: the local session is cleared by the caller.
    }
  }

  return { authedCall, logout, getSession, setSession }
}
