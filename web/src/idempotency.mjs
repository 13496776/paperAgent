/** Retain an opaque key after an uncertain response so a manual retry uses the same key. */
export function createIdempotencyKeys({ storage, cryptoImpl } = {}) {
  const memory = new Map()
  const cryptoApi = cryptoImpl ?? globalThis.crypto
  let persistent
  try { persistent = storage ?? globalThis.sessionStorage } catch { persistent = undefined }

  async function acquire(scope, method, path, body = '') {
    const signature = JSON.stringify([scope, method, path, body])
    let storageKey
    if (cryptoApi?.subtle) {
      const bytes = await cryptoApi.subtle.digest('SHA-256', new TextEncoder().encode(signature))
      storageKey = 'paperagent:idem:' + Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('')
    }
    const memoryKey = storageKey ?? signature
    let key = memory.get(memoryKey)
    if (!key && storageKey) {
      try { key = persistent?.getItem(storageKey) ?? undefined } catch { /* Memory-only fallback. */ }
    }
    if (!key) {
      key = cryptoApi.randomUUID()
      memory.set(memoryKey, key)
      if (storageKey) {
        try { persistent?.setItem(storageKey, key) } catch { /* Memory-only fallback. */ }
      }
    }
    return {
      key,
      release() {
        memory.delete(memoryKey)
        if (storageKey) {
          try { persistent?.removeItem(storageKey) } catch { /* Optional storage. */ }
        }
      },
    }
  }
  return { acquire }
}
