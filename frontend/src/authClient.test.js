import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { createAuthClient } from './authClient.js'

const API = 'http://gateway.test'

// A stand-in for callApi. `handler(path, options)` returns { ok, status, data }.
// Every call is recorded so tests can check exactly what was sent.
function setup({ session, handler }) {
  const calls = []
  const changes = []

  async function call(apiBase, path, options = {}) {
    calls.push({ path, token: options.token, body: options.body })
    return handler(path, options)
  }

  const client = createAuthClient({
    apiBase: API,
    onSessionChange: (next) => changes.push(next),
    call,
  })
  client.setSession(session)

  return {
    client,
    calls,
    changes,
    session: () => client.getSession(),
    replace: (next) => client.setSession(next),
  }
}

const ok = (data = {}) => ({ ok: true, status: 200, data })
const unauthorized = () => ({ ok: false, status: 401, data: { detail: 'x' } })
const signedIn = { token: 'access-1', refreshToken: 'refresh-1', username: 'sam' }

// Answers 401 to the old access token and 200 to the one from the refresh.
function expiringServer(extra = {}) {
  return (path, options) => {
    if (path === '/api/v1/auth/refresh') {
      return ok({ access_token: 'access-2', refresh_token: 'refresh-2' })
    }
    if (extra[path]) return extra[path](options)
    return options.token === 'access-2' ? ok({ keys: [] }) : unauthorized()
  }
}

describe('authedCall', () => {
  it('sends the access token and returns the result', async () => {
    const t = setup({ session: signedIn, handler: () => ok({ keys: [1] }) })

    const result = await t.client.authedCall('/api/v1/keys')

    assert.equal(result.status, 200)
    assert.deepEqual(t.calls.map((c) => [c.path, c.token]), [['/api/v1/keys', 'access-1']])
  })

  it('renews an expired access token and retries once', async () => {
    const t = setup({ session: signedIn, handler: expiringServer() })

    const result = await t.client.authedCall('/api/v1/keys')

    assert.equal(result.status, 200)
    assert.deepEqual(
      t.calls.map((c) => [c.path, c.token]),
      [
        ['/api/v1/keys', 'access-1'],
        ['/api/v1/auth/refresh', undefined],
        ['/api/v1/keys', 'access-2'],
      ],
    )
    assert.deepEqual(t.calls[1].body, { refresh_token: 'refresh-1' })
  })

  it('stores both new tokens and keeps the username', async () => {
    const t = setup({ session: signedIn, handler: expiringServer() })

    await t.client.authedCall('/api/v1/keys')

    const expected = { token: 'access-2', refreshToken: 'refresh-2', username: 'sam' }
    assert.deepEqual(t.session(), expected)
    assert.deepEqual(t.changes, [expected]) // the UI is told exactly once
  })

  it('does not try to renew when there is no refresh token', async () => {
    const t = setup({ session: { token: 'access-1', username: 'sam' }, handler: () => unauthorized() })

    const result = await t.client.authedCall('/api/v1/keys')

    assert.equal(result.status, 401)
    assert.equal(t.calls.length, 1)
  })

  it('returns the 401 and keeps the session untouched when renewing fails', async () => {
    const t = setup({
      session: signedIn,
      handler: (path) => (path === '/api/v1/auth/refresh' ? unauthorized() : unauthorized()),
    })

    const result = await t.client.authedCall('/api/v1/keys')

    assert.equal(result.status, 401)
    assert.deepEqual(t.session(), signedIn)
    assert.deepEqual(t.changes, [])
    assert.equal(t.calls.filter((c) => c.path === '/api/v1/auth/refresh').length, 1)
  })

  it('does not renew for errors other than 401', async () => {
    const t = setup({ session: signedIn, handler: () => ({ ok: false, status: 409, data: {} }) })

    const result = await t.client.authedCall('/api/v1/keys/generate', { method: 'POST' })

    assert.equal(result.status, 409)
    assert.equal(t.calls.length, 1)
  })

  it('passes the method and body through on the retry', async () => {
    const seen = []
    const t = setup({
      session: signedIn,
      handler: expiringServer({
        '/api/v1/keys/generate': (options) => {
          seen.push(options)
          return options.token === 'access-2' ? ok() : unauthorized()
        },
      }),
    })

    await t.client.authedCall('/api/v1/keys/generate', { method: 'POST', body: { a: 1 } })

    assert.equal(seen.length, 2)
    assert.ok(seen.every((o) => o.method === 'POST' && o.body.a === 1))
  })

  it('shares ONE renewal between requests that expire together', async () => {
    // A refresh token works once. A second use of it looks like a stolen token,
    // and the gateway ends the whole session, so concurrent 401s must not each refresh.
    const t = setup({ session: signedIn, handler: expiringServer() })

    const results = await Promise.all([
      t.client.authedCall('/api/v1/keys'),
      t.client.authedCall('/api/v1/keys'),
      t.client.authedCall('/api/v1/keys'),
    ])

    assert.ok(results.every((r) => r.status === 200))
    assert.equal(t.calls.filter((c) => c.path === '/api/v1/auth/refresh').length, 1)
  })

  it('does not renew again when another request already did', async () => {
    let release
    const gate = new Promise((resolve) => {
      release = resolve
    })
    const t = setup({
      session: signedIn,
      handler: async (path, options) => {
        if (path === '/api/v1/auth/refresh') {
          return ok({ access_token: 'access-2', refresh_token: 'refresh-2' })
        }
        if (options.token === 'access-2') return ok()
        await gate // the old-token request is slow, so its 401 arrives late
        return unauthorized()
      },
    })

    const slow = t.client.authedCall('/api/v1/keys') // sent with access-1, held open
    t.replace({ token: 'access-2', refreshToken: 'refresh-2', username: 'sam' }) // renewed elsewhere
    release()
    const result = await slow

    assert.equal(result.status, 200)
    assert.equal(t.calls.filter((c) => c.path === '/api/v1/auth/refresh').length, 0)
  })

  it('can renew again later, after the first renewal finished', async () => {
    let round = 1
    const t = setup({
      session: { token: 'stale', refreshToken: 'refresh-1', username: 'sam' },
      handler: (path, options) => {
        if (path === '/api/v1/auth/refresh') {
          round += 1
          return ok({ access_token: `access-${round}`, refresh_token: `refresh-${round}` })
        }
        return options.token === `access-${round}` ? ok() : unauthorized()
      },
    })

    await t.client.authedCall('/api/v1/keys') // first renewal
    t.replace({ ...t.session(), token: 'expired-again' }) // the new token expires later too
    await t.client.authedCall('/api/v1/keys') // second renewal

    assert.equal(t.calls.filter((c) => c.path === '/api/v1/auth/refresh').length, 2)
    assert.equal(t.session().refreshToken, 'refresh-3')
  })

  it('does not bring a session back after the user logged out meanwhile', async () => {
    const t = setup({
      session: signedIn,
      handler: (path) => {
        if (path === '/api/v1/auth/refresh') {
          t.replace(null) // the user clicked Log out while the renewal was in flight
          return ok({ access_token: 'access-2', refresh_token: 'refresh-2' })
        }
        return unauthorized()
      },
    })

    const result = await t.client.authedCall('/api/v1/keys')

    assert.equal(result.status, 401)
    assert.equal(t.session(), null)
    assert.deepEqual(t.changes, [])
  })
})

describe('logout', () => {
  it('revokes the refresh token on the gateway', async () => {
    const t = setup({ session: signedIn, handler: () => ({ ok: true, status: 204, data: null }) })

    await t.client.logout()

    assert.deepEqual(t.calls.map((c) => [c.path, c.body]), [
      ['/api/v1/auth/logout', { refresh_token: 'refresh-1' }],
    ])
  })

  it('does nothing without a refresh token', async () => {
    const t = setup({ session: { token: 'a', username: 'sam' }, handler: () => ok() })

    await t.client.logout()

    assert.equal(t.calls.length, 0)
  })

  it('still succeeds when the gateway cannot be reached', async () => {
    const t = setup({
      session: signedIn,
      handler: () => {
        throw new TypeError('network down')
      },
    })

    await assert.doesNotReject(t.client.logout())
  })
})
