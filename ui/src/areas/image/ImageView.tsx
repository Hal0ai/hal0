import './image.css'
import { useRoute, type Route } from '../../app/route'
import { PageHeader, Tabs } from '../../ui'
import { COPY } from './copy'
import { GalleryTab } from './GalleryTab'
import { GenerateTab } from './GenerateTab'
import { ModelsTab } from './ModelsTab'
import { MonitorTab } from './MonitorTab'

/** The tabs. */
export const IMAGE_TABS = ['generate', 'gallery', 'models', 'monitor'] as const
export type ImageTab = (typeof IMAGE_TABS)[number]

export function tabOf(value: string | undefined): ImageTab {
  return (IMAGE_TABS as readonly string[]).includes(value ?? '') ? (value as ImageTab) : 'generate'
}

const TAB_LIST = IMAGE_TABS.map((t) => ({ value: t, label: COPY.tab[t] }))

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
      {tab === 'generate' ? <GenerateTab /> : null}
      {tab === 'gallery' ? <GalleryTab /> : null}
      {tab === 'models' ? <ModelsTab /> : null}
      {tab === 'monitor' ? <MonitorTab /> : null}
    </div>
  )
}
