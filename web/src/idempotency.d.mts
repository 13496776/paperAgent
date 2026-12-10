export function createIdempotencyKeys(options?: {storage?: Storage, cryptoImpl?: Crypto}): {
  acquire(scope: string, method: string, path: string, body?: string): Promise<{key: string, release(): void}>
}
