import { api, isSignedOut, type ApiOptions } from '../../api/client'
import { useAuthChallengeStore } from '../../stores/useAuthChallengeStore'

/** One request to hal0-api. A 401 opens the sign-in surface, like every other route. */
export async function request<T>(path: string, options: ApiOptions = {}): Promise<T> {
  try {
    return await api<T>(path, options)
  } catch (e) {
    if (isSignedOut(e)) useAuthChallengeStore.getState().prompt()
    throw e
  }
}
