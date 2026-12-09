// hal0 dashboard — component list hook.
//
// GET /api/updates/components → { components: [...], pending } (src/hal0/components/status.py).
// The list is read-only here: it shows what each component is on and whether it matches its pin.

import { useQuery } from '@tanstack/react-query'
import { apiGet } from '../client'

export interface ComponentRow {
  id: string
  name: string
  kind: string
  installed: string | null
  pinned: string | null
  status: string
  note?: string | null
  error?: string | null
}

export interface ComponentsPayload {
  components: ComponentRow[]
  pending: number
}

export function useComponents() {
  return useQuery({
    queryKey: ['updates', 'components'],
    queryFn: () => apiGet<ComponentsPayload>('/api/updates/components'),
  })
}
