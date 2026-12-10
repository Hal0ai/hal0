import { Banner, Button } from '../../ui'
import type { PageNotice } from './notices'

/** The place for notices that concern the whole area. It renders nothing when there are none. */
export function NoticeSlot({ notices }: { notices: PageNotice[] }) {
  if (notices.length === 0) return null
  return (
    <div className="mm-notices" data-testid="mm-notices">
      {notices.map((n) => (
        <Banner
          key={n.id}
          tone={n.tone}
          title={n.title}
          tip={n.tip}
          action={
            n.action ? (
              <Button variant="ghost" size="sm" onClick={n.action.onClick}>
                {n.action.label}
              </Button>
            ) : undefined
          }
        />
      ))}
    </div>
  )
}
