// The Slots and models area: four tabs over the kept slot, model, profile and
// backend routes. The route picks the tab; the hash keeps the place.
import './slots.css'
import { useMemo, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api, apiGet } from '../../api/client'
import { V2, useAreaMutation, useAreaQuery } from '../../api/v2'
import { useBoxMemory } from '../../api/v2/boxMemory'
import type { Agent } from '../../api/v2/types'
import { toSlotLog } from '../../app/links'
import { toHash, type Route } from '../../app/route'
import { Button, ConfirmModal, EmptyState, PageHeader, Tabs, toast, Unavailable, bytes } from '../../ui'
import { COPY, say } from './copy'
import { applyPulls, memorySlot, backendRows, catalogRows, modelRows, attachSlots, profileRows, providerRows, pullRows, ROUTES, deviceKey, slotRows, fits, SLOT_TYPE, withParallel, type ModelRow, type SlotRow } from './rows'
import { ModelDrawer } from './ModelDrawer'
import { ModelsTab, type ModelAction } from './ModelsTab'
import { BackendsTab, type BackendAction } from './BackendsTab'
import { runtimeOptions, typedBody } from './profileTyped'
import { NpuTab } from './NpuTab'
import { npuTabVisible, type NpuOccupancy } from './npu'
import { ProfileModal, ProfilesTab, type ProfileAction, type ProfileForm } from './ProfilesTab'
import { profileFromTune } from './tuneProfile'
import { SlotDrawer } from './SlotDrawer'
import { SlotModals, type SlotModal, type SlotModalBody } from './SlotModals'
import { MemorySection } from './MemorySection'
import { SlotLimits } from './SlotLimits'
import { SlotsTab, type SlotAction } from './SlotsTab'
import { useNpuStart } from './useNpuStart'

export type TabId = 'slots' | 'models' | 'profiles' | 'backends' | 'npu'

const TAB_IDS: readonly TabId[] = ['slots', 'models', 'profiles', 'backends', 'npu']

interface RunnerImages {
  images?: unknown[]
  families?: unknown[]
}

const GB = 1024 ** 3

type Pending = Promise<unknown>

function tabOf(value: string | undefined): TabId {
  return TAB_IDS.includes(value as TabId) ? (value as TabId) : 'slots'
}

const fill = (t: string, v: Record<string, string>) => t.replace(/\{(\w+)\}/g, (_, k: string) => v[k] ?? '')

function deleteAffects(m: ModelRow | null, files = true): string[] {
  if (!m) return []
  const out: string[] = []
  if (m.bytes && files) out.push(fill(say('deleteFrees'), { size: bytes(m.bytes) }))
  if (m.slots.length > 0) out.push(fill(say('deleteSlotsEmpty'), { slots: m.slots.join(', ') }))
  return out
}

export function SlotsModelsView({ route }: { route: Route }) {
  const tab = tabOf(route.tab)
  const [pendingSlot, setPendingSlot] = useState<string | null>(null)

  const slotsQ = useAreaQuery<unknown[]>(['slots'], ROUTES.slots)
  const agentsQ = useAreaQuery<Agent[]>(['agents'], V2.agents)
  const modelsQ = useAreaQuery<{ models?: unknown[] }>(['models'], ROUTES.models)
  const profilesQ = useAreaQuery<unknown[]>(['profiles'], ROUTES.profiles)
  const imagesQ = useAreaQuery<RunnerImages>(['runner-images'], ROUTES.runnerImages)
  const catalogueQ = useAreaQuery<{ pullable?: unknown[] }>(['model-catalog'], ROUTES.catalogue)
  const pullsQ = useAreaQuery<unknown[]>(['model-pulls'], ROUTES.pulls)
  const systemQ = useAreaQuery<unknown>(['system-info'], '/api/system-info')
  const upstreamsQ = useAreaQuery<unknown[]>(['upstreams'], ROUTES.upstreams)

  const load = useAreaMutation('POST', (name: string) => ROUTES.load(name), { invalidate: [['slots']] })
  const unload = useAreaMutation('POST', (name: string) => ROUTES.unload(name), { invalidate: [['slots']] })
  const restart = useAreaMutation('POST', (name: string) => ROUTES.restart(name), { invalidate: [['slots']] })
  // A start the NPU refuses (another engine holds it) opens a confirm instead of failing.
  const npuStart = useNpuStart()
  const create = useAreaMutation('POST', () => ROUTES.slots, { invalidate: [['slots']] })
  const rename = useAreaMutation('POST', (body: { from: string; new_name: string }) => ROUTES.rename(body.from), { invalidate: [['slots']] })
  const setProfile = useAreaMutation('PUT', (body: { name: string; profile: string }) => ROUTES.config(body.name), { invalidate: [['slots']] })
  const putConfig = useAreaMutation('PUT', (body: { name: string; config: Record<string, unknown> }) => ROUTES.config(body.name), { invalidate: [['slots']], body: (b) => b.config })
  const checkUpdates = { run: async () => { await apiGet('/api/models/updates/check?refresh=1'); await qc.invalidateQueries({ queryKey: ['models'] }) } }
  const addProvider = useAreaMutation('POST', () => '/api/upstreams', { invalidate: [['upstreams']] })
  const swap = useAreaMutation('POST', (body: { name: string; model_id: string }) => ROUTES.swap(body.name), { invalidate: [['slots']] })
  const remove = useAreaMutation('DELETE', (body: { name: string }) => ROUTES.slot(body.name), { invalidate: [['slots']] })
  const pull = useAreaMutation('POST', (body: { id: string }) => ROUTES.modelPull(body.id), { invalidate: [['model-pulls'], ['models']] })
  const cancelPull = useAreaMutation('POST', (body: { id: string }) => ROUTES.modelPullCancel(body.id), { invalidate: [['model-pulls']] })
  const deleteModel = useAreaMutation('DELETE', (body: { id: string; deleteFiles: boolean }) => `${ROUTES.model(body.id)}?delete_files=${body.deleteFiles}`, { invalidate: [['models']], body: () => undefined })
  const updateModel = useAreaMutation('POST', (body: { id: string }) => ROUTES.modelUpdate(body.id), { invalidate: [['models'], ['model-pulls']] })
  const testProvider = useAreaMutation('POST', (body: { name: string }) => ROUTES.upstreamTest(body.name), { invalidate: [['upstreams']] })
  const removeProvider = useAreaMutation('DELETE', (body: { name: string }) => ROUTES.upstream(body.name), { invalidate: [['upstreams']] })
  const createProfile = useAreaMutation('POST', () => ROUTES.profiles, { invalidate: [['profiles']] })
  const restoreProfile = useAreaMutation('POST', (body: { name: string }) => `${ROUTES.profile(body.name)}/restore`, { invalidate: [['profiles']] })
  const updateProfile = useAreaMutation('PUT', (body: { name: string; body: Record<string, unknown> }) => ROUTES.profile(body.name), { invalidate: [['profiles']] })
  const deleteProfile = useAreaMutation('DELETE', (body: { name: string }) => ROUTES.profile(body.name), { invalidate: [['profiles']] })
  const pullImage = useAreaMutation('POST', (body: { id: string }) => ROUTES.runnerImagePull(body.id), { invalidate: [['runner-images']] })
  const syncImages = useAreaMutation('POST', () => ROUTES.runnerImagesSync, { invalidate: [['runner-images']] })
  const restartAffected = useAreaMutation('POST', () => ROUTES.runnerImagesRestartAffected, { invalidate: [['runner-images']] })
  const qc = useQueryClient()
  const [addingModel, setAddingModel] = useState(false)
  const [deleting, setDeleting] = useState<ModelRow | null>(null)
  const [deleteFiles, setDeleteFiles] = useState(true)
  const [drawer, setDrawer] = useState<SlotRow | null>(null)
  const [modelDrawer, setModelDrawer] = useState<ModelRow | null>(null)
  const saveModel = useAreaMutation('PUT', (body: { id: string; body: Record<string, unknown> }) => ROUTES.model(body.id), { invalidate: [['models']], body: (b) => b.body })
  const [modal, setModal] = useState<SlotModal | null>(null)
  // The new-profile form a slot's staged overrides opened (Save as profile).
  const [seeded, setSeeded] = useState<ProfileForm | null>(null)

  const registry = useMemo(() => (modelsQ.status === 'ok' ? modelRows(modelsQ.data.models ?? []) : []), [modelsQ])
  const rows = useMemo(
    () => slotRows(slotsQ.status === 'ok' ? slotsQ.data : [], agentsQ.status === 'ok' ? agentsQ.data : [], registry),
    [slotsQ, agentsQ, registry],
  )
  // A model row knows the slots that hold it only once the slot rows exist.
  // The memory slot holds a model too: delete and the model's chips must name it (it is not a row of the list).
  const holders = useMemo(
    () => slotRows(slotsQ.status === 'ok' ? slotsQ.data : [], [], registry, true),
    [slotsQ, registry],
  )
  const models = useMemo(() => attachSlots(registry, holders), [registry, holders])
  const runtimes = useMemo(() => (systemQ.status === 'ok' ? runtimeOptions(systemQ.data) : []), [systemQ])
  const profiles = useMemo(() => (profilesQ.status === 'ok' ? profileRows(profilesQ.data, rows) : []), [profilesQ, rows])
  const backends = useMemo(
    () => (imagesQ.status === 'ok' ? backendRows(imagesQ.data.images ?? [], imagesQ.data.families ?? [], rows) : []),
    [imagesQ, rows],
  )
  const pulls = useMemo(() => (pullsQ.status === 'ok' ? pullRows(pullsQ.data) : []), [pullsQ])
  const catalog = useMemo(
    () => (catalogueQ.status === 'ok' ? applyPulls(catalogRows(catalogueQ.data, models), pulls) : []),
    [catalogueQ, models, pulls],
  )
  const providers = useMemo(() => (upstreamsQ.status === 'ok' ? providerRows(upstreamsQ.data, rows) : []), [upstreamsQ, rows])
  // One budget feeds this page and Activity (ADR-0039); the GPU pool and the RAM are never summed.
  const memory = useBoxMemory()
  const totalBytes = memory ? memory.totalGb * GB : rows.reduce((n, r) => n + (r.memBytes ?? 0), 0)
  const otherBytes = memory ? memory.otherGb * GB : 0
  const freeBytes = Math.max(0, totalBytes - otherBytes - rows.reduce((n, r) => n + (r.memBytes ?? 0), 0))

  const updatesN = models.filter((m) => m.update).length
  const downloadsN = pulls.filter((p) => p.state === 'running').length
  const modelBadge = updatesN > 0 ? `${updatesN} ${updatesN === 1 ? COPY.label.updateOne : COPY.label.updateMany}` : downloadsN > 0 ? `${downloadsN} ${COPY.label.downloadingWord}` : undefined
  const backendUpdatesN = backends.filter((b) => b.update).length
  const backendBadge = backendUpdatesN > 0 ? `${backendUpdatesN} ${backendUpdatesN === 1 ? COPY.label.updateOne : COPY.label.updateMany}` : undefined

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
    if (kind === 'load') {
      const need = models.find((m) => m.id === row.model || m.name === row.model)?.bytes ?? 0
      if (need > 0 && !fits({ bytes: need }, freeBytes, null).ok) setModal({ kind: 'load', row })
      else void run(row.name, () => npuStart.run(row.name, 'load'), say('loadFailed'))
    }
    else if (kind === 'unload') void run(row.name, () => unload.run(row.name), say('unloadFailed'))
    else if (kind === 'restart') void run(row.name, () => npuStart.run(row.name, 'restart'), say('restartFailed'))
    else if (kind === 'swap') setModal({ kind: 'swap', row })
    else if (kind === 'rename') setModal({ kind: 'rename', row })
    else if (kind === 'delete') setModal({ kind: 'delete', row })
    else if (kind === 'logs') {
      window.location.hash = toHash(toSlotLog(row.name))
    }
  }

  const onModalConfirm = async (body: SlotModalBody) => {
    // The modal shows the plain sentence for the step that failed, not the transport's text.
    const failure = body.kind === 'rename' ? 'renameFailed' : body.kind === 'swap' || body.kind === 'profile' || body.kind === 'load' ? 'swapFailed' : body.kind === 'delete' ? 'deleteFailed' : null
    try {
      if (body.kind === 'create') {
        if (body.pullBackend) await pullImage.run({ id: body.pullBackend })
        await create.run({ name: body.name, type: SLOT_TYPE[body.job], model: body.model, profile: body.profile })
      } else if (body.kind === 'rename') {
        await rename.run({ from: body.row.name, new_name: body.name })
      } else if (body.kind === 'load') {
        for (const n of body.unload) await unload.run(n)
        await load.run(body.row.name)
      } else if (body.kind === 'profile') {
        await setProfile.run({ name: body.row.name, profile: body.profile })
      } else if (body.kind === 'swap') {
        for (const n of body.unload) await unload.run(n)
        await swap.run({ name: body.row.name, model_id: body.model })
      } else {
        await remove.run({ name: body.row.name })
      }
    } catch (e) {
      if (failure) throw new Error(say(failure))
      throw e
    }
    setModal(null)
  }

  const onModelAction = (action: ModelAction) => {
    if (action.kind === 'pull') void run(action.id ?? action.model?.id ?? '', () => pull.run({ id: action.id ?? action.model?.id ?? '' }), say('pullFailed'))
    else if (action.kind === 'cancel') void run(action.pull?.id ?? '', () => cancelPull.run({ id: action.pull?.id ?? '' }), say('cancelFailed'))
    else if (action.kind === 'delete') {
      setDeleteFiles(true)
      setDeleting(action.model ?? null)
    }
    else if (action.kind === 'update') void run(action.model?.id ?? '', () => updateModel.run({ id: action.model?.id ?? '' }), say('updateFailed'))
    else if (action.kind === 'update-all') {
      for (const m of models.filter((x) => x.update)) void run(m.id, () => updateModel.run({ id: m.id }), say('updateFailed'))
    } else if (action.kind === 'test') void run(action.provider?.name ?? '', () => testProvider.run({ name: action.provider?.name ?? '' }), say('testFailed'))
    else if (action.kind === 'remove') void run(action.provider?.name ?? '', () => removeProvider.run({ name: action.provider?.name ?? '' }), say('removeFailed'))
  }

  const onProfileAction = (action: ProfileAction) => {
    const profile = action.profile
    if (action.kind === 'save' && profile) {
      const flags = withParallel(action.flags ?? profile.flags, action.parallel ?? null)
      // Every typed row is sent, so a copy or a save keeps what the form showed and the stored profile held.
      const body = { name: action.name ?? profile.name, ctx_size: action.ctx ?? null, flags, ...typedBody(action.typed ?? profile.typed) }
      // A new name makes a duplicate; the same name edits the profile where it is, a built-in too.
      if (body.name !== profile.name) void run(body.name, () => createProfile.run(body), say('profileSaved'))
      else void run(profile.name, () => updateProfile.run({ name: profile.name, body }), say('profileSaved'))
    } else if (action.kind === 'restore' && profile) {
      void run(profile.name, () => restoreProfile.run({ name: profile.name }), say('profileRestored'))
    } else if (action.kind === 'delete' && profile) {
      void run(profile.name, () => deleteProfile.run({ name: profile.name }), say('profileDeleted'))
    }
  }

  const onBackendAction = (action: BackendAction) => {
    const row = action.backend
    if (!row) return
    if (action.kind === 'check') void run(row.id, () => syncImages.run({}), say('checkFailed'))
    else if (action.kind === 'install') void run(row.id, () => pullImage.run({ id: row.id }), say('installFailed'))
    else if (action.kind === 'apply-update') {
      void run(row.id, async () => {
        await pullImage.run({ id: row.id })
        await restartAffected.run({})
      }, say('updateFailed'))
    }
  }

  const npuQ = useAreaQuery<NpuOccupancy>(['npu-occupancy'], '/api/npu/occupancy')
  const showNpu = tab === 'npu' || npuTabVisible(npuQ.status === 'ok' ? npuQ.data : undefined, rows.map((r) => ({ device: deviceKey(r.backend.split('·').pop()?.trim() ?? r.backend) })))

  const goTab = (next: string) => {
    window.location.hash = toHash({ area: 'slots', tab: next, params: {} })
  }

  if (slotsQ.status === 'unavailable') {
    return <Unavailable reason={slotsQ.reason} retry={slotsQ.retry} />
  }

  return (
    <div className="slots-area">
      <PageHeader
        title={COPY.label.title}
        tip={COPY.tip.pageTip}
        tabs={
          <Tabs
            label={COPY.label.slots}
            value={tab}
            tabs={[
              { value: 'slots', label: COPY.tab.slots, count: rows.length },
              { value: 'models', label: COPY.tab.models, badge: modelBadge },
              { value: 'profiles', separate: true, label: COPY.tab.profiles, count: profiles.length },
              { value: 'backends', label: COPY.tab.backends, badge: backendBadge },
              ...(showNpu ? [{ value: 'npu', label: COPY.tab.npu }] : []),
            ]}
            onChange={goTab}
          />
        }
        actions={
          tab === 'slots' ? (
            <>
              <SlotLimits />
              <Button variant="primary" size="sm" icon="plus" onClick={() => setModal({ kind: 'create' })}>
                {COPY.label.newSlot}
              </Button>
            </>
          ) : tab === 'models' ? (
            <Button variant="primary" size="sm" icon="plus" onClick={() => setAddingModel(true)}>
              {COPY.label.addModel}
            </Button>
          ) : tab === 'backends' ? (
            <Button variant="ghost" size="sm" icon="update" onClick={() => void run('sync', () => syncImages.run({}), say('checkFailed'))}>
              {COPY.action.checkUpdates}
            </Button>
          ) : null
        }
      />
      {tab === 'slots' || tab === 'models' ? <MemorySection rows={rows} totalBytes={totalBytes} otherBytes={otherBytes} pool={memory?.pool ?? 'gpu'} /> : null}
      {tab === 'slots' ? (
        <SlotsTab rows={rows} pending={pendingSlot} onAction={onAction} onOpen={setDrawer} onCreate={(kind) => setModal({ kind: 'create', group: kind })} memory={memorySlot(slotsQ.status === 'ok' ? slotsQ.data : [])} onOpenMemory={() => { window.location.hash = toHash({ area: 'memory', params: {} }) }} />
      ) : tab === 'models' ? (
        <ModelsTab
          box={models}
          catalog={catalog}
          pulls={pulls}
          providers={providers}
          freeBytes={freeBytes}
          pending={pendingSlot}
          onAction={onModelAction}
          onModelsChanged={() => { void qc.invalidateQueries({ queryKey: ['models'] }); void qc.invalidateQueries({ queryKey: ['model-pulls'] }) }}
          slots={rows}
          onPut={async (slot, modelId) => { await swap.run({ name: slot, model_id: modelId }) }}
          onAddProvider={async (body) => { await addProvider.run(body) }}
          adding={addingModel}
          onAddingChange={setAddingModel}
          onOpen={setModelDrawer}
          onCheckUpdates={() => void run('check', () => checkUpdates.run(), say('checkFailed'))}
        />
      ) : tab === 'profiles' ? (
        <ProfilesTab profiles={profiles} runtimes={runtimes} pending={pendingSlot} onAction={onProfileAction} />
      ) : tab === 'npu' ? (
        <NpuTab sub={route.id} profiles={profiles} runtimes={runtimes} onProfileAction={onProfileAction} onOpenSlot={(name) => { const row = holders.find((r) => r.name === name); if (row) setDrawer(row) }} />
      ) : tab === 'backends' ? (
        <BackendsTab backends={backends} pending={pendingSlot} onAction={onBackendAction} />
      ) : (
        <EmptyState title={say('comingSoon')} />
      )}
      <ModelDrawer model={modelDrawer ? (models.find((m) => m.id === modelDrawer.id) ?? modelDrawer) : null} profiles={profiles} onClose={() => setModelDrawer(null)} onSave={async (id, body) => { await saveModel.run({ id, body }) }} />
      <SlotDrawer row={drawer} profiles={profiles} backends={backends} onClose={() => setDrawer(null)} onAction={onAction} onChangeProfile={(row) => setModal({ kind: 'profile', row })} runtimes={runtimes} onSaveAsProfile={(row, draft, stored) => { const base = profiles.find((p) => p.name === row.profile); if (base) { const made = profileFromTune(base, row.name, draft, stored, profiles.map((p) => p.name)); setSeeded({ kind: 'clone', profile: made.profile, name: made.name }) } }} onApplyTune={async (row, config) => { await putConfig.run({ name: row.name, config }); await restart.run(row.name); await qc.invalidateQueries({ queryKey: ['slots', 'config', row.name] }) }} />
      {seeded ? <ProfileModal form={seeded} profiles={profiles} runtimes={runtimes} onClose={() => setSeeded(null)} onAction={onProfileAction} /> : null}
      <ConfirmModal
        title={`${COPY.action.delete} ${deleting?.name ?? ''}`}
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        onConfirm={async () => {
          const id = deleting?.id ?? ''
          setDeleting(null)
          await run(id, () => deleteModel.run({ id, deleteFiles }), say('modelDeleteFailed'))
        }}
        confirmLabel={COPY.action.delete}
        cancelLabel={COPY.action.cancel}
        purpose={COPY.tip.deleteModelBody}
        affects={deleteAffects(deleting, deleteFiles)}
        typeToConfirm={deleting && deleting.slots.length > 0 ? deleting.id : undefined}
      >
        {deleting?.path ? <p className="slots-delete-path"><code>{deleting.path}</code>{deleting.bytes ? ` · ${bytes(deleting.bytes)}` : ''}</p> : null}
        <label className="slots-delete-files">
          <input type="checkbox" checked={deleteFiles} onChange={(e) => setDeleteFiles(e.target.checked)} /> {say('deleteFilesLabel')}
        </label>
        <p className="slots-delete-files-note">{deleteFiles ? COPY.tip.deleteFilesOn : COPY.tip.deleteFilesOff}</p>
      </ConfirmModal>
      {npuStart.dialog}
      <SlotModals
        modal={modal}
        models={models}
        profiles={profiles}
        backends={backends}
        slots={rows}
        freeBytes={freeBytes}
        onClose={() => setModal(null)}
        onConfirm={onModalConfirm}
      />
    </div>
  )
}
