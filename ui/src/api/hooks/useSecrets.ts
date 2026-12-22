// hal0 v3 dashboard — secrets hooks (Phase B1).
//
// Backs Settings → Secrets. List + add + remove. Values are plain text in
// api.env (mode 0600) until #4469; the API never returns one.

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiDelete, apiGet, apiPut } from '../client'
import { ENDPOINTS } from '../endpoints'

export interface SecretEntry {
  name: string
  set: boolean
  masked?: string
  updated_at?: string | null
  /** #1450 — a reserved HAL0_* service-config / auth key: listed, never mutable. */
  protected?: boolean
}

export function useSecrets() {
  return useQuery({
    queryKey: ['secrets'],
    queryFn: async () => {
      const body = await apiGet<{ secrets: SecretEntry[] }>(ENDPOINTS.secrets)
      return body?.secrets ?? []
    },
  })
}

export function useSecretSet() {
  const qc = useQueryClient()
  return useMutation({
    // Contract: PUT /api/secrets/{name} { value } → 204 (non-empty value)
    mutationFn: ({ name, value }: { name: string; value: string }) =>
      apiPut(ENDPOINTS.secret(name), { value }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['secrets'] }),
  })
}

export function useSecretDelete() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (name: string) => apiDelete(ENDPOINTS.secret(name)),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['secrets'] }),
  })
}
