// The slot drawer: what one slot is, who calls it and what went wrong.
import { useState } from 'react'
import { toHash } from '../../app/route'
import { useAreaQuery } from '../../api/v2'
import { AgentMarks, Button, bytes, Drawer, Icon, SlotPill, StateMark } from '../../ui'
import { COPY, say } from './copy'
import { copyWithToast } from '../../ui/CopyButton'
import { ROUTES, ctxLabel, deviceKey, stateTip, stateTone, type BackendRow, type ProfileRow, type SlotRow } from './rows'
import type { SlotAction } from './SlotsTab'

export interface SlotDrawerProps {
  row: SlotRow | null
  profiles: ProfileRow[]
  backends: BackendRow[]
  onClose(): void
  onAction(action: SlotAction): void
  onChangeProfile(row: SlotRow): void
}

const openTab = (tab: string) => {
  window.location.hash = toHash({ area: 'slots', tab, params: {} })
}

export function SlotDrawer({ row, profiles, backends, onClose, onAction, onChangeProfile }: SlotDrawerProps) {
  const [fold, setFold] = useState(false)
  const resolved = useAreaQuery<{ argv: string[] | null }>(['slots', 'resolved', row?.name ?? ''], row ? ROUTES.resolved(row.name) : '', { enabled: row !== null })
  const profile = row ? profiles.find((p) => p.name === row.profile) ?? null : null
  const backend = row ? backends.find((b) => b.slots.includes(row.name)) ?? null : null
  const act = (kind: SlotAction['kind']) => () => row && onAction({ kind, row })
  const live = row?.state === 'loaded' || row?.state === 'loading'
  const primary = live ? (
    <Button variant="ghost" size="sm" onClick={act('unload')}>{COPY.action.unload}</Button>
  ) : row?.model ? (
    <Button variant="ghost" size="sm" onClick={act('load')}>{COPY.action.load}</Button>
  ) : null
  return (
    <Drawer
      title={row?.name ?? ''}
      open={row !== null}
      onClose={onClose}
      footer={
        row ? (
          <>
            {primary}
            {row.state === 'loaded' || row.state === 'failed' ? <Button variant="ghost" size="sm" onClick={act('restart')}>{COPY.action.restart}</Button> : null}
            <span className="slots-drawer-gap" />
            <Button variant="ghost" size="sm" onClick={act('rename')}>{COPY.action.rename}</Button>
            <Button variant="danger" size="sm" onClick={act('delete')}>{COPY.action.delete}</Button>
          </>
        ) : null
      }
    >
      {row ? (
        <div className="slots-drawer">
          <div className="slots-drawer-state">
            <SlotPill slot={row.name} kind={row.kind} off={row.state !== 'loaded'} />
            <StateMark tone={stateTone(row.state)} tip={stateTip(row)} />
          </div>
          {row.state === 'failed' && row.reason ? (
            <div className="slots-drawer-bad" role="alert">
              <Icon name="warn" />
              <span>{row.reason}</span>
              <Button variant="ghost" size="sm" onClick={act('swap')}>{COPY.action.swap}</Button>
              <Button variant="ghost" size="sm" onClick={act('logs')}>{COPY.action.logs}</Button>
            </div>
          ) : null}
          <h3 className="slots-drawer-head">{COPY.label.address}</h3>
          <button type="button" className="slots-drawer-addr" onClick={() => copyWithToast(row.address)} aria-label={`${COPY.label.address} ${row.address}`}>
            <span>{row.address}</span>
            <Icon name="copy" />
          </button>
          <h3 className="slots-drawer-head">{COPY.label.model}</h3>
          <div className="slots-drawer-model">
            <b>{row.modelName ?? row.model ?? COPY.label.noModel}</b>
            <Button variant="ghost" size="sm" icon="put" onClick={act('swap')}>{COPY.action.swap}</Button>
          </div>
          <div className="slots-tiles">
            <span><i>{COPY.label.runsOn}</i><b>{deviceKey(row.backend.split('·').pop()?.trim() ?? row.backend).toUpperCase()}</b></span>
            <span><i>{COPY.label.memoryHead}</i><b>{row.memBytes === null ? '–' : bytes(row.memBytes)}</b></span>
            <span><i>{COPY.label.speed}</i><b>{row.tokensPerS && row.tokensPerS > 0 ? `${Math.round(row.tokensPerS)} ${COPY.label.tokPerS}` : '–'}</b></span>
            <span><i>{COPY.label.context}</i><b>{row.ctx ? ctxLabel(row.ctx) : '–'}</b></span>
          </div>
          <h3 className="slots-drawer-head">{COPY.label.profile}</h3>
          <div className="slots-drawer-box">
            <div>
              <i>{COPY.label.profile}</i>
              <b>{row.profile ?? '–'}</b>
              <span>{profile ? [profile.ctx ? `${ctxLabel(profile.ctx)} context` : null, profile.parallel ? `${profile.parallel} at once` : null].filter(Boolean).join(', ') : ''}</span>
              <Button variant="ghost" size="sm" onClick={() => onChangeProfile(row)}>{COPY.action.change}</Button>
            </div>
            <div>
              <i>{COPY.label.backend}</i>
              <b>{backend?.label ?? row.backend}</b>
              <span>{backend ? backend.build : ''}{backend?.update && backend.next ? <em> {backend.next} {COPY.label.buildReady}</em> : null}</span>
              <Button variant="ghost" size="sm" onClick={() => openTab('backends')}>{COPY.action.open}</Button>
            </div>
          </div>
          <h3 className="slots-drawer-head">{COPY.label.callers}</h3>
          {row.callers.length > 0 ? (
            <button type="button" className="slots-drawer-agents" onClick={() => { window.location.hash = toHash({ area: 'agents', params: {} }) }} aria-label={COPY.label.callers}>
              <AgentMarks names={row.callers} />
            </button>
          ) : (
            <p className="slots-drawer-note">{COPY.label.nothingCalls.replace('{address}', row.address)}</p>
          )}
          <h3 className="slots-drawer-head">{COPY.label.launchCommand}</h3>
          {resolved.status === 'ok' && resolved.data.argv ? (
            <div className="slots-command-box">
              <code className="slots-command">{resolved.data.argv.join(' ')}</code>
              <div className="slots-command-actions">
                <Button variant="ghost" size="sm" icon="copy" onClick={() => copyWithToast((resolved.data.argv ?? []).join(' '))}>{COPY.label.launchCopy}</Button>
              </div>
            </div>
          ) : resolved.status === 'unavailable' ? (
            <p className="slots-drawer-note">{say('commandFailed')}</p>
          ) : resolved.status === 'ok' ? (
            <p className="slots-drawer-note">{say('launchNone')}</p>
          ) : null}
          <button type="button" className="slots-fold" aria-expanded={fold} onClick={() => setFold(!fold)}>
            <Icon name={fold ? 'down' : 'right'} />
            <b>{COPY.label.backendDetails}</b>
            <span>{backend ? `${backend.label} ${backend.build}` : row.backend}</span>
          </button>
          {fold ? (
            <dl className="slots-fold-body">
              <dt>{COPY.label.backend}</dt>
              <dd>{backend?.label ?? row.backend}</dd>
              <dt>{COPY.label.build}</dt>
              <dd>{backend?.build ?? '–'}</dd>
              <dt>{COPY.label.image}</dt>
              <dd>{backend?.image ?? '–'}</dd>
              <dt>{COPY.label.channel}</dt>
              <dd>{backend?.channel ?? '–'}</dd>
              <dt>{COPY.label.log}</dt>
              <dd>
                <Button variant="ghost" size="sm" icon="file" onClick={act('logs')}>{COPY.action.logs}</Button>
              </dd>
            </dl>
          ) : null}
        </div>
      ) : null}
    </Drawer>
  )
}
