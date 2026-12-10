import { api, type ApiOptions } from '../../api/client'
import { promptForRefusedAction } from '../../lib/queryClient'

/** One request to hal0-api. A refused action opens the sign-in dialog; a refused read does not. */
export async function request<T>(path: string, options: ApiOptions = {}): Promise<T> {
  try {
    return await api<T>(path, options)
  } catch (e) {
    if ((options.method ?? 'GET').toUpperCase() !== 'GET') promptForRefusedAction(e)
    throw e
  }
}
