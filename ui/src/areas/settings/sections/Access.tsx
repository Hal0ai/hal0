import { useState } from 'react'
import { useAuthStatus } from '../../../api/hooks/useAuthStatus'
import { useSetRequireAuth } from '../../../api/hooks/useAuthActions'
import { useAuthExposure } from '../../../api/hooks/useAuthExposure'
import { useAreaQuery } from '../../../api/v2'
import { V2 } from '../../../api/v2/endpoints'
import type { Agent } from '../../../api/v2/types'
import { Button, Card, ConfirmModal, KeyValue, Switch } from '../../../ui'
import { ApplyMark, useApplyClass } from '../apply-class'
import { COPY, text } from '../copy'
import { KeysTable } from '../KeysTable'
import { NewKey } from '../NewKey'
import { Row } from '../Row'

/** Access: sign-in, the keys of every install, and what the box lets through. */
export function Access() {
  const status = useAuthStatus()
  const setRequire = useSetRequireAuth()
  const exposure = useAuthExposure()
  const signInClass = useApplyClass('security.require_auth')
  const [askOff, setAskOff] = useState(false)
  const [adding, setAdding] = useState(false)
  const agents = useAreaQuery<Agent[]>(['settings', 'agents'], V2.agents)

  const on = status.data?.auth_required ?? true
  const rules = exposure.data?.rules ?? []
  const open = rules.filter((r) => r.auth_class === 'open').length
  const admin = rules.filter((r) => r.auth_class === 'admin').length

  return (
    <>
      <Card title={COPY.label.signInCard}>
        <Row
          id="se-signin"
          label={COPY.label.signIn}
          icon="lock"
          desc={on ? COPY.tip.signIn : COPY.tip.signInOff}
          mark={<ApplyMark info={signInClass} />}
        >
          <Switch
            checked={on}
            label={COPY.label.signIn}
            pending={setRequire.isPending}
            onChange={(next) => {
              if (!next) {
                setAskOff(true)
                return
              }
              void setRequire.mutateAsync(true).catch(() => undefined)
            }}
          />
        </Row>
        <Row id="se-adminkey" label={COPY.label.adminKey} desc={COPY.tip.adminKeyDesc}>
          <span className="se-dim">{status.data?.has_admin_key ? COPY.label.adminKeySet : COPY.label.adminKeyUnset}</span>
        </Row>
      </Card>

      <Card
        title={COPY.label.keys}
        tip={COPY.tip.keys}
        actions={
          <Button variant="primary" size="sm" icon="plus" onClick={() => setAdding(true)}>
            {COPY.action.newKeyBtn}
          </Button>
        }
      >
        <div id="se-keys" tabIndex={-1}>
          <KeysTable />
        </div>
      </Card>
      <NewKey open={adding} agents={agents.status === 'ok' ? agents.data : []} onClose={() => setAdding(false)} />

      <Card title={COPY.label.reach} tip={COPY.tip.reach}>
        <div id="se-reach" tabIndex={-1}>
          <KeyValue
            rows={[
              { label: COPY.label.openRoutes, value: open },
              { label: COPY.label.adminRoutes, value: admin },
            ]}
          />
        </div>
      </Card>

      <ConfirmModal
        title={text('signInOffTitle')}
        open={askOff}
        onClose={() => setAskOff(false)}
        onConfirm={async () => {
          await setRequire.mutateAsync(false)
          setAskOff(false)
        }}
        confirmLabel={COPY.action.turnOff}
      >
        <p>{COPY.tip.signInAsk}</p>
      </ConfirmModal>
    </>
  )
}
