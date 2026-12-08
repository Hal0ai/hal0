import { useApplyPlan } from '../../api/hooks/useSettings'
import { COPY, text } from './copy'
import { applyClassOf, fill, type ApplyClass } from './pending'

export interface ApplyInfo {
  applyClass: ApplyClass
  service?: string
}

/**
 * How a setting applies, from the backend's apply-plan registry
 * (`GET /api/settings/apply-plan`). A key the registry does not name applies at once.
 */
export function useApplyClass(path: string): ApplyInfo {
  const plan = useApplyPlan()
  const entry = plan.data?.registry?.[path]
  return { applyClass: applyClassOf(entry?.apply_class), service: entry?.services?.[0] }
}

/** The pill that says how a setting applies. Nothing for an instant one. */
export function ApplyMark({ info }: { info: ApplyInfo }) {
  if (info.applyClass === 'now') return null
  const tip = info.applyClass === 'service' ? fill(COPY.tip.applyService, { svc: info.service ?? '' }) : COPY.tip.applyHal0
  const word = info.applyClass === 'service' ? fill(text('restartsSvc'), { svc: info.service ?? '' }) : text('restartsHal0')
  return (
    <span className={`se-cls${info.applyClass === 'hal0' ? ' self' : ''}`} data-tip={tip}>
      {word}
    </span>
  )
}
