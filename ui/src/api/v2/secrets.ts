import { Hal0Error, api } from '../client'
import { V2 } from './endpoints'

export { useSecrets, useSecretDelete, type SecretEntry } from '../hooks/useSecrets'

/** Keep the write outside the mutation cache, which retains its input and error. */
export async function writeSecret(name: string, value: string): Promise<void> {
  try {
    await api(V2.secret(name), { method: 'PUT', body: { value }, redirect: 'error' })
  } catch (error) {
    if (error instanceof Hal0Error && typeof error.message === 'string' && !error.message.includes(value)) {
      throw new Error(error.message)
    }
    throw new Error()
  }
}
