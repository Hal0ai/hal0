// The Slots and models area: four tabs over the kept slot, model, profile and
// backend routes. The route picks the tab; the hash keeps the place.
import { useMemo, useState } from 'react'
import { V2, useAreaMutation, useAreaQuery } from '../../api/v2'
import type { Agent } from '../../api/v2/types'
import { toHash, type Route } from '../../app/route'
import { Button, EmptyState, Tabs, toast, Unavailable } from '../../ui'
import { COPY, say } from './copy'
import { backendRows, modelRows, profileRows, ROUTES, slotRows, type SlotRow } from './rows'
import { SlotDrawer } from './SlotDrawer'
import { SlotModals, type SlotModal, type SlotModalBody } from './SlotModals'
import { SlotsTab, type SlotAction } from './SlotsTab'

export type TabId = 'slots' | 'models' | 'profiles' | 'backends'

const TAB_IDS: readonly TabId[] = ['slots', 'models', 'profiles', 'backends']

interface Hardware {
  vram_total_mb?: number
  gtt_total_mb?: number
  ram_total_mb?: number
}

interface RunnerImages {
  images?: unknown[]
  families?: unknown[]
}

const MB = 1024 * 1024

type Pending = Promise<unknown>

function tabOf(value: string | undefined): TabId {
  return TAB_IDS.includes(value as TabId) ? (value as TabId) : 'slots'
}

export function SlotsModelsView({ route }: { route: Route }) {
  const tab = tabOf(route.tab)
  const [pendingSlot, setPendingSlot] = useState<string | null>(null)

  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots)
  const agentsQ = useAreaQuery<Agent[]>(['agents'], V2.agents)
  const modelsQ = useAreaQuery<{ models?: unknown[] }>(['models'], ROUTES.models)
  const profilesQ = useAreaQuery<unknown[]>(['profiles'], ROUTES.profiles)
  const imagesQ = useAreaQuery<RunnerImages>(['runner-images'], ROUTES.runnerImages)
  const hardwareQ = useAreaQuery<Hardware>(['hardware'], ROUTES.hardware)

  const load = useAreaMutation('POST', (name: string) => ROUTES.load(name), { invalidate: [['slots']] })
  const unload = useAreaMutation('POST', (name: string) => ROUTES.unload(name), { invalidate: [['slots']] })
  const restart = useAreaMutation('POST', (name: string) => ROUTES.restart(name), { invalidate: [['slots']] })
  const create = useAreaMutation('POST', () => ROUTES.slots, { invalidate: [['slots']] })
  const rename = useAreaMutation('POST', (body: { from: string; to: string }) => ROUTES.rename(body.from), { invalidate: [['slots']] })
  const swap = useAreaMutation('POST', (body: { name: string; model: string }) => ROUTES.swap(body.name), { invalidate: [['slots']] })
  const remove = useAreaMutation('DELETE', (body: { name: string }) => ROUTES.slot(body.name), { invalidate: [['slots']] })
  const [drawer, setDrawer] = useState<SlotRow | null>(null)
  const [modal, setModal] = useState<SlotModal | null>(null)

  const models = useMemo(() => (modelsQ.status === 'ok' ? modelRows(modelsQ.data.models ?? []) : []), [modelsQ])
  const rows = useMemo(
    () => slotRows(slotsQ.status === 'ok' ? slotsQ.data : [], agentsQ.status === 'ok' ? agentsQ.data : [], models),
    [slotsQ, agentsQ, models],
  )
  const profiles = useMemo(() => (profilesQ.status === 'ok' ? profileRows(profilesQ.data, rows) : []), [profilesQ, rows])
  const backends = useMemo(
    () => (imagesQ.status === 'ok' ? backendRows(imagesQ.data.images ?? [], imagesQ.data.families ?? [], rows) : []),
    [imagesQ, rows],
  )
  const totalBytes = useMemo(() => {
    if (hardwareQ.status !== 'ok') return rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
    const h = hardwareQ.data
    const mb = (h.vram_total_mb ?? 0) + (h.gtt_total_mb ?? 0) + (h.ram_total_mb ?? 0)
    return mb > 0 ? mb * MB : rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  }, [hardwareQ, rows])

  const run = async (name: string, call: () => Pending, failure: string) => {
    setPendingSlot(name)
    try {
      await call()
    } catch (e) {
      toast(e instanceof Error ? e.message : failure)
    } finally {
      setPendingSlot(null)
    }
  }

  const onAction = (action: SlotAction) => {
    const { kind, row } = action
    if (kind === 'load') void run(row.name, () => load.run(row.name), say('loadFailed'))
    else if (kind === 'unload') void run(row.name, () => unload.run(row.name), say('unloadFailed'))
    else if (kind === 'restart') void run(row.name, () => restart.run(row.name), say('restartFailed'))
    else if (kind === 'swap') setModal({ kind: 'swap', row })
    else if (kind === 'rename') setModal({ kind: 'rename', row })
    else if (kind === 'delete') setModal({ kind: 'delete', row })
    else if (kind === 'logs') {
      window.location.hash = toHash({ area: 'activity', tab: 'logs', params: { slot: row.name } })
    }
  }

  const onModalConfirm = async (body: SlotModalBody) => {
    if (body.kind === 'create') {
      await create.run({ name: body.name, type: body.job, model: body.model, profile: body.profile })
    } else if (body.kind === 'rename') {
      await rename.run({ from: body.row.name, to: body.name })
    } else if (body.kind === 'swap') {
      await swap.run({ name: body.row.name, model: body.model })
    } else {
      await remove.run({ name: body.row.name })
    }
    setModal(null)
  }

  const goTab = (next: string) => {
    window.location.hash = toHash({ area: 'slots', tab: next, params: {} })
  }

  if (slotsQ.status === 'unavailable') {
    return <Unavailable reason={slotsQ.reason} retry={slotsQ.retry} />
  }

  return (
    <div className="slots-area">
      <div className="slots-bar">
        <Tabs
          label={COPY.label.slots}
          value={tab}
          tabs={[
            { value: 'slots', label: COPY.tab.slots, count: rows.length },
            { value: 'models', label: COPY.tab.models, count: models.length },
            { value: 'profiles', label: COPY.tab.profiles, count: profiles.length },
            { value: 'backends', label: COPY.tab.backends, count: backends.length },
          ]}
          onChange={goTab}
        />
        <Button variant="ghost" size="sm" icon="plus" onClick={() => setModal({ kind: 'create' })}>
          {COPY.label.newSlot}
        </Button>
      </div>
      {tab === 'slots' ? (
        <SlotsTab rows={rows} totalBytes={totalBytes} pending={pendingSlot} onAction={onAction} onOpen={setDrawer} />
      ) : (
        <EmptyState title={say('comingSoon')} />
      )}
      <SlotDrawer row={drawer} onClose={() => setDrawer(null)} onAction={onAction} />
      <SlotModals
        modal={modal}
        models={models}
        profiles={profiles}
        slots={rows}
        freeBytes={Math.max(0, totalBytes - rows.reduce((n, r) => n + (r.memBytes ?? 0), 0))}
        onClose={() => setModal(null)}
        onConfirm={onModalConfirm}
      />
    </div>
  )
}
