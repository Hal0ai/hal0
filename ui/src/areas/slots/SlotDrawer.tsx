// The slot drawer: what one slot is, who calls it and what went wrong.
import { useRef, useState } from 'react'
import { isHalogen, type RuntimeOption } from './profileTyped'
import { stagedKeys } from './tuneProfile'
import { QuickTuning, tuneBody, tuneDirty, tuneInvalid, type TuneDraft, type TuneStored } from './QuickTuning'
import { toHash } from '../../app/route'
import { useAreaQuery } from '../../api/v2'
import { breakerChip } from './breaker'
import { AgentMarks, Button, bytes, Chip, Drawer, Icon, IconButton, SlotPill, StateMark, toast } from '../../ui'
import { COPY, say } from './copy'
import { GgmlSlotForm } from './GgmlSlotForm'
import { isXdna, npuSlotsOf } from './npuSlots'
import { copyWithToast } from '../../ui/CopyButton'
import { ROUTES, ctxLabel, deviceKey, profileTune, stateTip, stateTone, type BackendRow, type ProfileRow, type SlotRow } from './rows'
import type { SlotAction } from './SlotsTab'

export interface SlotDrawerProps {
  row: SlotRow | null
  profiles: ProfileRow[]
  backends: BackendRow[]
  onClose(): void
  onAction(action: SlotAction): void
  onChangeProfile(row: SlotRow): void
  /** Save the slot's own tuning and restart it. */
  onApplyTune(row: SlotRow, body: Record<string, unknown>): Promise<void>
  /** Open the new-profile form seeded with the slot's staged values. */
  onSaveAsProfile?(row: SlotRow, draft: TuneDraft, stored: TuneStored): void
  /** The runtimes the box knows; the speculation row hides n-gram on one that has no drafter. */
  runtimes?: RuntimeOption[]
}

const openTab = (tab: string) => {
  window.location.hash = toHash({ area: 'slots', tab, params: {} })
}

/** One drawer per slot: staged edits, and a save still running, belong to the slot they were made on. */
export function SlotDrawer(props: SlotDrawerProps) {
  const slot = useRef('')
  // Closing keeps the last slot, so the drawer is the same one while it slides out.
  if (props.row) slot.current = props.row.name
  return <OneSlotDrawer key={slot.current} {...props} />
}

function OneSlotDrawer({ row, profiles, backends, onClose, onAction, onChangeProfile, onApplyTune, onSaveAsProfile, runtimes = [] }: SlotDrawerProps) {
  const [fold, setFold] = useState(false)
  const [draft, setDraft] = useState<TuneDraft>({})
  const [applying, setApplying] = useState(false)
  const config = useAreaQuery<{ tune?: Record<string, unknown>; n_gpu_layers?: number; threads?: number }>(['slots', 'config', row?.name ?? ''], row ? ROUTES.config(row.name) : '', { enabled: row !== null })
  const stored: TuneStored = { tune: config.status === 'ok' ? (config.data.tune ?? {}) : {}, n_gpu_layers: config.status === 'ok' ? (config.data.n_gpu_layers ?? -1) : -1, threads: config.status === 'ok' ? (config.data.threads ?? 0) : 0 }
  const dirty = tuneDirty(draft, stored)
  const invalid = tuneInvalid(draft)
  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots, { enabled: row !== null })
  const xdnaSlot = row && slotsQ.status === 'ok' ? npuSlotsOf(slotsQ.data).find((s) => s.name === row.name && isXdna(s)) : undefined
  const resolved = useAreaQuery<{ argv: string[] | null }>(['slots', 'resolved', row?.name ?? ''], row ? ROUTES.resolved(row.name) : '', { enabled: row !== null })
  const profile = row ? profiles.find((p) => p.name === row.profile) ?? null : null
  const backend = row ? backends.find((b) => b.slots.includes(row.name)) ?? null : null
  const act = (kind: SlotAction['kind']) => () => row && onAction({ kind, row })
  const live = row?.state === 'loaded' || row?.state === 'loading'
  const apply = async () => {
    if (!row || !dirty || invalid) return
    setApplying(true)
    try {
      await onApplyTune(row, tuneBody(draft))
      setDraft({})
    } catch (e) {
      toast(e instanceof Error ? e.message : String(e))
    } finally {
      setApplying(false)
    }
  }
  return (
    <Drawer
      title={row?.name ?? ''}
      open={row !== null}
      onClose={onClose}
      footer={
        row ? (
          <div className="slots-drawer-foot">
            <div className="slots-drawer-foot-row">
              {live ? <Button variant="ghost" icon="stop" onClick={act('unload')}>{COPY.action.unload}</Button> : null}
              {!live && row.model ? <Button variant="ghost" icon="play" onClick={act('load')}>{COPY.action.load}</Button> : null}
              {row.state === 'loaded' || row.state === 'failed' ? <Button variant="ghost" icon="refresh" onClick={act('restart')}>{COPY.action.restart}</Button> : null}
              <Button variant="ghost" icon="edit" onClick={act('rename')}>{COPY.action.rename}</Button>
              <span className="slots-drawer-gap" />
              {profile && onSaveAsProfile && stagedKeys(draft, stored).length > 0 && !invalid ? <Button variant="ghost" icon="copy" onClick={() => onSaveAsProfile(row, draft, stored)}>{COPY.action.saveAsProfile}</Button> : null}
              {dirty ? <Button variant="ghost" onClick={() => setDraft({})}>{COPY.action.revert}</Button> : null}
              <Button variant="primary" icon="refresh" disabled={!dirty || invalid} pending={applying} onClick={() => void apply()}>{COPY.action.applyRestart}</Button>
            </div>
            <div className="slots-drawer-foot-row">
              <Button variant="danger" icon="trash" onClick={act('delete')}>{COPY.action.delete}</Button>
            </div>
          </div>
        ) : null
      }
    >
      {row ? (
        <div className="slots-drawer">
          <div className="slots-drawer-state">
            <SlotPill slot={row.name} kind={row.kind} off={row.state !== 'loaded'} />
            <StateMark tone={stateTone(row.state)} tip={stateTip(row)} />
            {(() => {
              const chip = breakerChip(row.breaker)
              return chip ? <Chip tone={chip.tone === 'neutral' ? undefined : chip.tone} tip={chip.tooltip}>{chip.label}</Chip> : null
            })()}
          </div>
          {row.state === 'failed' && row.reason ? (
            <div className="slots-drawer-bad" role="alert">
              <Icon name="warn" />
              <span>{row.reason}</span>
              <IconButton icon="put" label={COPY.action.swap} onClick={act('swap')} />
              <IconButton icon="file" label={COPY.action.logs} onClick={act('logs')} />
            </div>
          ) : null}
          <h3 className="slots-drawer-head">{COPY.label.address}</h3>
          <button type="button" className="slots-drawer-addr" onClick={() => copyWithToast(row.address)} aria-label={`${COPY.label.address} ${row.address}`} data-tip={`${COPY.label.address} ${row.address}`}>
            <span>{row.address}</span>
            <Icon name="copy" />
          </button>
          <h3 className="slots-drawer-head">{COPY.label.model}</h3>
          <div className="slots-drawer-model">
            <b>{row.modelName ?? row.model ?? COPY.label.noModel}</b>
            <IconButton icon="put" label={COPY.action.swap} onClick={act('swap')} />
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
          <h3 className="slots-drawer-head">{COPY.label.quickTuning}</h3>
          <QuickTuning tune={profile ? { ...profileTune(profile.flags, profile.ctx), speculation: profile.typed.speculation } : null} stored={stored} draft={draft} onChange={setDraft} noNgram={isHalogen(runtimes.find((r) => r.key === profile?.typed.runner))} liveAcceptance={row.state === 'loaded' ? row.liveAcceptance ?? null : undefined} />
          {xdnaSlot ? (
            <>
              <h3 className="slots-drawer-head" data-tip={COPY.tip.npuEngineBlock} tabIndex={0}>{COPY.label.engine}</h3>
              <GgmlSlotForm key={xdnaSlot.name} mode="edit" variant="engine" slot={xdnaSlot} />
            </>
          ) : null}
          <h3 className="slots-drawer-head">{COPY.label.callers}</h3>
          {row.callers.length > 0 ? (
            <button type="button" className="slots-drawer-agents" onClick={() => { window.location.hash = toHash({ area: 'agents', params: {} }) }} aria-label={COPY.label.callers} data-tip={COPY.label.callers}>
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
                <IconButton icon="copy" label={COPY.label.launchCopy} onClick={() => copyWithToast((resolved.data.argv ?? []).join(' '))} />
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
                <IconButton icon="file" label={COPY.action.logs} onClick={act('logs')} />
              </dd>
            </dl>
          ) : null}
        </div>
      ) : null}
    </Drawer>
  )
}
