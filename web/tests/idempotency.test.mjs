import assert from 'node:assert/strict'
import { webcrypto } from 'node:crypto'
import { test } from 'node:test'
import { createIdempotencyKeys } from '../src/idempotency.mjs'

test('retains the same opaque key across reloads and releases only after confirmation', async () => {
  const data = new Map()
  const storage = {getItem: k => data.get(k) ?? null, setItem: (k, v) => data.set(k, v), removeItem: k => data.delete(k)}
  const manager = createIdempotencyKeys({storage, cryptoImpl: webcrypto})
  const first = await manager.acquire('alice', 'POST', '/api/sessions/s/plan', '{"question":"private"}')
  const restored = await createIdempotencyKeys({storage, cryptoImpl: webcrypto})
    .acquire('alice', 'POST', '/api/sessions/s/plan', '{"question":"private"}')
  assert.equal(first.key, restored.key)
  assert.equal([...data.keys()].some(k => k.includes('private')), false)
  assert.notEqual(first.key, (await manager.acquire('bob', 'POST', '/api/sessions/s/plan', '{"question":"private"}')).key)
  restored.release()
  const afterSuccess = await createIdempotencyKeys({storage, cryptoImpl: webcrypto})
    .acquire('alice', 'POST', '/api/sessions/s/plan', '{"question":"private"}')
  assert.notEqual(first.key, afterSuccess.key)
})

test('falls back to memory when browser storage is blocked', async () => {
  const storage = {getItem() { throw Error('blocked') }, setItem() { throw Error('blocked') }, removeItem() { throw Error('blocked') }}
  const manager = createIdempotencyKeys({storage, cryptoImpl: webcrypto})
  const one = await manager.acquire('alice', 'DELETE', '/api/corpus/1')
  const two = await manager.acquire('alice', 'DELETE', '/api/corpus/1')
  assert.equal(one.key, two.key)
  one.release()
  assert.notEqual(one.key, (await manager.acquire('alice', 'DELETE', '/api/corpus/1')).key)
})
