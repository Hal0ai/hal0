import './image.css'
import { useRoute, type Route } from '../../app/route'
import { Banner, Button, PageHeader, Tabs, toast } from '../../ui'
import { COPY } from './copy'
import { GalleryTab } from './GalleryTab'
import { GenerateTab } from './GenerateTab'
import { ModelsTab } from './ModelsTab'
import { MonitorTab } from './MonitorTab'
import { useRestart, useStatus } from './api'

/** The tabs. */
export const IMAGE_TABS = ['generate', 'gallery', 'models', 'monitor'] as const
export type ImageTab = (typeof IMAGE_TABS)[number]

export function tabOf(value: string | undefined): ImageTab {
  return (IMAGE_TABS as readonly string[]).includes(value ?? '') ? (value as ImageTab) : 'generate'
}

const TAB_LIST = IMAGE_TABS.map((t) => ({ value: t, label: COPY.tab[t] }))

/** The GPU gate has no credential, so no render can start. Shown over every tab. */
export function GateBlocked() {
  const status = useStatus()
  if (status.status !== 'ok' || status.data.gate?.state !== 'no_credential') return null
  return <Banner tone="err" title={String(COPY.text.gateBlocked)} tip={COPY.tip.gateBlocked} />
}

/** The engine runs an older GPU gate than this hal0 ships. A restart loads the current one. */
export function GateStale() {
  const status = useStatus()
  const restart = useRestart()
  if (status.status !== 'ok' || status.data.gate?.state !== 'stale') return null
  return (
    <Banner
      tone="warn"
      title={String(COPY.text.gateStale)}
      tip={COPY.tip.gateStale}
      action={
        <Button variant="ghost" icon="refresh" pending={restart.pending} onClick={() => void restart.run().catch(() => toast(String(COPY.text.restartFailed)))}>
          {COPY.action.restart}
        </Button>
      }
    />
  )
}

export function ImageView({ route }: { route: Route }) {
  const [, go] = useRoute()
  const tab = tabOf(route.tab)
  return (
    <div className="im-area">
      <PageHeader
        title={COPY.label.area}
        tip={String(COPY.text.pageTip)}
        tabs={<Tabs label={COPY.label.area} value={tab} tabs={TAB_LIST} onChange={(t) => go({ area: 'image', tab: t, params: {} })} />}
      />
      <GateBlocked />
      <GateStale />
      {tab === 'generate' ? <GenerateTab /> : null}
      {tab === 'gallery' ? <GalleryTab /> : null}
      {tab === 'models' ? <ModelsTab /> : null}
      {tab === 'monitor' ? <MonitorTab /> : null}
    </div>
  )
}
