// One knowledge page, read: its text drawn as safe markdown. The page is fetched when it is
// opened, not when the tree is passed over.
import { Drawer, Unavailable } from '../../../ui'
import { useKnowledgePage } from '../../../api/v2/memory'
import { COPY } from '../copy'
import { Markdown } from './Markdown'

export interface PageDrawerProps {
  bank: string
  id: string
  name: string
  onClose: () => void
}

export function PageDrawer({ bank, id, name, onClose }: PageDrawerProps) {
  const page = useKnowledgePage(bank, id)
  return (
    <Drawer title={name} open onClose={onClose}>
      {page.status === 'unavailable' ? <Unavailable reason={page.reason} retry={page.retry} /> : null}
      {page.status === 'ok' ? (
        <div className="mm-sec">{page.data.body ? <Markdown text={page.data.body} /> : <p className="mm-drawer-text">{COPY.text.pageNotWritten}</p>}</div>
      ) : null}
    </Drawer>
  )
}
