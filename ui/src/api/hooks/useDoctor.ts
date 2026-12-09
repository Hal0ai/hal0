// hal0 dashboard — doctor verdict hook.
//
// GET /api/doctor → { verdict, diagnoses: [...] } (src/hal0/api/routes/doctor.py).
// The checks run on the server each time the route is read, so "run the checks"
// is a refetch. Nothing is polled: a run is something the person asks for.

import { useQuery } from '@tanstack/react-query'
import { apiGet } from '../client'
import { ENDPOINTS } from '../endpoints'

export interface DoctorEvidence {
  kind: string
  summary: string
  data: Record<string, unknown>
}

export interface DoctorNextStep {
  kind: 'command' | 'manual' | 'doc'
  label: string
  target: string
}

export interface DoctorDiagnosis {
  id: string
  severity: string
  confidence: string
  summary: string
  detail: string
  fixable: boolean
  evidence: DoctorEvidence[]
  next_steps: DoctorNextStep[]
}

export interface DoctorReport {
  verdict: string
  diagnoses: DoctorDiagnosis[]
}

/** Off until `enabled`: the first run is the person's click. */
export function useDoctor(enabled: boolean) {
  return useQuery({
    queryKey: ['doctor'],
    queryFn: () => apiGet<DoctorReport>(ENDPOINTS.doctor),
    enabled,
    staleTime: 0,
    gcTime: 0,
  })
}
