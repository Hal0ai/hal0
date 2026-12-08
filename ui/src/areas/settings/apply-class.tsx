import { useApplyPlan } from '../../api/hooks/useSettings'
import { StateMark } from '../../ui'
import { COPY } from './copy'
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

/** The mark that says how a setting applies. The words live in its tip. */
export function ApplyMark({ info }: { info: ApplyInfo }) {
  const tone = info.applyClass === 'now' ? 'ok' : info.applyClass === 'service' ? 'warn' : 'err'
  const tip =
    info.applyClass === 'now'
      ? COPY.tip.applyNow
      : info.applyClass === 'service'
        ? fill(COPY.tip.applyService, { svc: info.service ?? '' })
        : COPY.tip.applyHal0
  return <StateMark tone={tone} tip={tip} />
}
