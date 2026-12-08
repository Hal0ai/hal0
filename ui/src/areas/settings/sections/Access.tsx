import { useState } from 'react'
import { useAuthStatus } from '../../../api/hooks/useAuthStatus'
import { useSetRequireAuth } from '../../../api/hooks/useAuthActions'
import { useAuthExposure } from '../../../api/hooks/useAuthExposure'
import { Card, ConfirmModal, KeyValue, Switch } from '../../../ui'
import { ApplyMark, useApplyClass } from '../apply-class'
import { COPY, text } from '../copy'
import { KeysTable } from '../KeysTable'
import { Row } from '../Row'

/** Access: sign-in, the keys of every install, and what the box lets through. */
export function Access() {
  const status = useAuthStatus()
  const setRequire = useSetRequireAuth()
  const exposure = useAuthExposure()
  const signInClass = useApplyClass('security.require_auth')
  const [askOff, setAskOff] = useState(false)

  const on = status.data?.auth_required ?? true
  const rules = exposure.data?.rules ?? []
  const open = rules.filter((r) => r.auth_class === 'open').length
  const admin = rules.filter((r) => r.auth_class === 'admin').length

  return (
    <>
      <Card title={COPY.label.signIn}>
        <Row
          id="se-signin"
          label={COPY.label.signIn}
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
      </Card>

      <Card title={COPY.label.keys} tip={COPY.tip.keys}>
        <div id="se-keys" tabIndex={-1}>
          <KeysTable />
        </div>
      </Card>

      <Card title={COPY.label.reach} tip={COPY.tip.reach}>
        <Row id="se-reach" label={COPY.label.reach} tip={COPY.tip.reach}>
          <KeyValue
            rows={[
              { label: COPY.label.openRoutes, value: open },
              { label: COPY.label.adminRoutes, value: admin },
            ]}
          />
        </Row>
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
