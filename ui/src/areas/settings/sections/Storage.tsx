import { useState } from 'react'
import { useModelStore, useModelStoreMigrate, useModelStoreSet, type MigrationPlan } from '../../../api/hooks/useSettings'
import { Banner, Button, Card, EmptyState, ListGrid, Meter, Modal, StateMark, type Column } from '../../../ui'
import { bytes } from '../../../ui'
import { COPY, text } from '../copy'
import { Row } from '../Row'

interface StoreRow {
  path: string
  size: number
  free: number
  current: boolean
}

type Step = 'pick' | 'dry'

/** Storage: where the models live, how much room is left, and the move between folders. */
export function Storage() {
  const store = useModelStore()
  const setStore = useModelStoreSet()
  const migrate = useModelStoreMigrate()
  const [step, setStep] = useState<Step | null>(null)
  const [target, setTarget] = useState('')
  const [plan, setPlan] = useState<MigrationPlan | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const state = store.data
  const current = state?.current_state
  const rows: StoreRow[] = [
    ...(current ? [{ path: current.path, size: current.size_bytes, free: current.free_bytes, current: true }] : []),
    ...(state?.suggestions ?? [])
      .filter((s) => !s.is_current)
      .map((s) => ({ path: s.path, size: s.size_bytes, free: s.free_bytes, current: false })),
  ]

  const freeAt = (path: string): number | null => {
    const hit = rows.find((r) => r.path === path)
    return hit ? hit.free : null
  }
  const needed = plan?.size_bytes ?? 0
  const free = plan ? freeAt(plan.target) : null
  const short = free !== null && plan && !plan.same_filesystem ? Math.max(0, needed - free) : 0

  const columns: Column<StoreRow>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      cell: (r) => <StateMark tone={r.current ? 'ok' : 'idle'} tip={r.current ? COPY.state.current : COPY.state.other} />,
      phone: 'line',
    },
    { key: 'folder', header: COPY.header.folder, kind: 'text', cell: (r) => r.path, tip: (r) => r.path, phone: 'line' },
    { key: 'size', header: COPY.header.size, kind: 'num', cell: (r) => bytes(r.size), phone: 1 },
    { key: 'free', header: COPY.header.free, kind: 'num', cell: (r) => bytes(r.free), phone: 'drop' },
  ]

  const check = async (path: string) => {
    setBusy(true)
    setError(null)
    try {
      const out = await setStore.mutateAsync({ path })
      if (out.status === 'needs_migration') {
        setPlan(out.plan)
        setStep('dry')
      } else {
        setStep(null)
      }
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    } finally {
      setBusy(false)
    }
  }

  const go = async () => {
    setBusy(true)
    setError(null)
    try {
      await migrate.mutateAsync({ path: plan?.target ?? target })
      setStep(null)
      setPlan(null)
    } catch (e) {
      setError(e instanceof Error && e.message ? e.message : text('failed'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Card title={COPY.label.modelFolder}>
        <Row id="se-folder" label={COPY.label.modelFolder} tip={COPY.tip.modelFolder}>
          <span className="se-mono">{current?.path ?? ''}</span>
          <Button variant="ghost" size="sm" icon="folder" onClick={() => setStep('pick')}>
            {COPY.action.move}
          </Button>
        </Row>
      </Card>

      <Card title={COPY.label.space} tip={COPY.tip.space}>
        <Row id="se-space" label={COPY.label.space} tip={COPY.tip.space}>
          <Meter
            parts={[
              { key: 'models', value: current?.size_bytes ?? 0, tone: 'ok', tip: COPY.label.models },
              { key: 'free', value: current?.free_bytes ?? 0, tone: 'idle', tip: COPY.label.freeSpace },
            ]}
            total={(current?.size_bytes ?? 0) + (current?.free_bytes ?? 0)}
          />
        </Row>
        <ListGrid
          id="storage"
          columns={columns}
          groups={[{ key: 'storage', rows }]}
          rowKey={(r) => r.path}
          empty={<EmptyState title={text('noFolders')} />}
        />
      </Card>

      <Modal
        title={text('moveTitle')}
        open={step !== null}
        onClose={() => setStep(null)}
        footer={
          step === 'pick' ? (
            <>
              <Button variant="ghost" onClick={() => setStep(null)}>
                {COPY.action.cancel}
              </Button>
              <Button variant="primary" pending={busy} disabled={target === ''} onClick={() => void check(target)}>
                {COPY.action.check}
              </Button>
            </>
          ) : (
            <>
              <Button variant="ghost" onClick={() => setStep('pick')}>
                {COPY.action.back}
              </Button>
              <Button variant="primary" pending={busy} disabled={short > 0} onClick={() => void go()}>
                {COPY.action.move}
              </Button>
            </>
          )
        }
      >
        {error ? <Banner tone="err" title={error} /> : null}
        {step === 'pick' ? (
          <div className="se-opts" role="radiogroup" aria-label={COPY.label.modelFolder}>
            {rows.filter((r) => !r.current).map((r) => (
              <button
                key={r.path}
                type="button"
                role="radio"
                aria-checked={target === r.path}
                className="se-opt"
                onClick={() => setTarget(r.path)}
              >
                <span className="se-opt-text">
                  <b>{r.path}</b>
                  <span>{bytes(r.free)}</span>
                </span>
              </button>
            ))}
          </div>
        ) : (
          <div className="se-opts">
            <div className="se-opt">
              <span className="se-opt-text">
                <b>{COPY.label.files}</b>
                <span>{plan?.files_count ?? 0}</span>
              </span>
            </div>
            <div className="se-opt">
              <span className="se-opt-text">
                <b>{COPY.label.size}</b>
                <span>{bytes(needed)}</span>
              </span>
            </div>
            {short > 0 ? (
              <Banner tone="err" title={text('doesNotFit').replace('{short}', bytes(short))} />
            ) : (
              <Banner tone="ok" title={text('fits')} />
            )}
          </div>
        )}
      </Modal>
    </>
  )
}
