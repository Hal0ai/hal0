import type { Tone } from '../../ui'
import { COPY } from './copy'

/** The status word of the Hermes service and its tone (1.9 agent-phase.ts STATUS). */
export function phaseWord(phase: string): { word: string; tone: Tone } {
  switch (phase) {
    case 'serving':
      return { word: String(COPY.label.phaseServing), tone: 'ok' }
    case 'ready':
      return { word: String(COPY.label.phaseReady), tone: 'warn' }
    case 'installed':
      return { word: String(COPY.label.phaseInstalled), tone: 'warn' }
    case 'degraded':
      return { word: String(COPY.label.phaseDegraded), tone: 'warn' }
    case 'down':
      return { word: String(COPY.label.phaseDown), tone: 'err' }
    case 'broken':
      return { word: String(COPY.label.phaseBroken), tone: 'err' }
    case 'working':
      return { word: String(COPY.label.phaseWorking), tone: 'live' }
    case 'not_installed':
      return { word: String(COPY.label.phaseNotInstalled), tone: 'idle' }
    default:
      return { word: String(COPY.label.phaseUnknown), tone: 'idle' }
  }
}

const REASON_LABELS: Record<string, string> = {
  gateway_down: String(COPY.label.reasonGatewayDown),
  api_unhealthy: String(COPY.label.reasonApiUnhealthy),
  provision_failed: String(COPY.label.reasonProvisionFailed),
  provision_warn: String(COPY.label.reasonProvisionWarn),
  doctor_drift: String(COPY.label.reasonDoctorDrift),
  approvals_drift: String(COPY.label.reasonApprovalsDrift),
}

/** A reason's label; an unknown one reads as its name with spaces. */
export function reasonLabel(reason: string): string {
  return REASON_LABELS[reason] ?? String(reason || '').replace(/_/g, ' ')
}

/** Only this many reasons show; the rest are counted. */
export const TOP_REASONS = 3
