import { useState } from 'react'
import { Banner, Button, Chip, Drawer, EmptyState, Field, Icon, ListGrid, Menu, Modal, Select, StateMark, TextInput, Unavailable, relTime, type Column } from '../../ui'
import { bankLabel, useKnowledgePage, useKnowledgePages, useNewKnowledgePage, useRefreshMentalModel, type BankRow, type KnowledgePage } from '../../api/v2/memory'
import { COPY } from './copy'

export interface KnowledgeTabProps {
  banks: BankRow[]
  bank: string
  onBank: (id: string) => void
}

function PageDrawer({ page, onClose }: { page: KnowledgePage; onClose: () => void }) {
  const q = useKnowledgePage(page.bank, page.id)
  return (
    <Drawer title={page.title} open onClose={onClose}>
      {q.status === 'loading' ? null : q.status === 'unavailable' ? (
        <Unavailable reason={q.reason} retry={q.retry} />
      ) : (
        <p className="mm-drawer-text">{q.data.content}</p>
      )}
    </Drawer>
  )
}

/** The knowledge pages of one bank. */
export function KnowledgeTab({ banks, bank, onBank }: KnowledgeTabProps) {
  const pagesQ = useKnowledgePages(bank)
  const create = useNewKnowledgePage()
  const refresh = useRefreshMentalModel()
  const [open, setOpen] = useState<KnowledgePage | null>(null)
  const [adding, setAdding] = useState(false)
  const [title, setTitle] = useState('')
  const [tried, setTried] = useState(false)
  const names = new Map(banks.map((b) => [b.id, b.name]))

  const columns: Column<KnowledgePage>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (p) => <StateMark tone={p.state === 'fresh' ? 'ok' : 'warn'} tip={p.state === 'fresh' ? COPY.state.fresh : COPY.state.stale} />,
    },
    { key: 'page', header: COPY.label.page, kind: 'text', phone: 'line', tip: (p) => p.title, cell: (p) => p.title },
    {
      key: 'bank',
      header: COPY.header.bank,
      kind: 'pill',
      phone: 'drop',
      cell: (p) => <Chip tone="mem">{names.get(p.bank) ?? p.bank}</Chip>,
    },
    {
      key: 'updated',
      header: COPY.label.updated,
      kind: 'num',
      phone: 'drop',
      cell: (p) => relTime(p.updated_at, new Date()),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (p) => (
        <Menu
          label={`${COPY.action.more} ${p.title}`}
          trigger={
            <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${p.title}`}>
              <Icon name="dots" />
            </button>
          }
          items={[
            { key: 'open', label: COPY.action.open, onSelect: () => setOpen(p) },
            ...(p.model_id
              ? [{ key: 'refresh', label: COPY.action.refresh, onSelect: () => void refresh.run({ bank: p.bank, id: p.model_id as string }).catch(() => undefined) }]
              : []),
          ]}
        />
      ),
    },
  ]

  const close = () => {
    setAdding(false)
    setTitle('')
    setTried(false)
  }
  const submit = async () => {
    setTried(true)
    if (!title.trim()) return
    try {
      await create.run({ bank, title: title.trim() })
      close()
    } catch {
      /* the hook keeps the message */
    }
  }
  const error = create.error ?? refresh.error

  return (
    <>
      <div className="mm-filters">
        <Select label={COPY.label.bank} value={bank} options={bankOptions(banks)} onChange={onBank} />
        <span className="mm-spacer" />
        <Button variant="primary" size="sm" onClick={() => setAdding(true)}>
          {COPY.action.newPage}
        </Button>
      </div>
      {error ? <Banner tone="err" title={error} /> : null}
      {pagesQ.status === 'unavailable' ? (
        <Unavailable reason={pagesQ.reason} retry={pagesQ.retry} />
      ) : (
        <ListGrid
          id="knowledge"
          columns={columns}
          groups={[{ key: 'knowledge', rows: pagesQ.status === 'ok' ? pagesQ.data : [] }]}
          rowKey={(p) => p.id}
          onRowClick={setOpen}
          empty={<EmptyState title={COPY.text.noPages} />}
        />
      )}
      {open ? <PageDrawer page={open} onClose={() => setOpen(null)} /> : null}
      <Modal
        title={COPY.action.newPage}
        open={adding}
        onClose={close}
        footer={
          <>
            <Button variant="ghost" onClick={close}>
              {COPY.action.cancel}
            </Button>
            <Button variant="primary" onClick={() => void submit()}>
              {COPY.action.create}
            </Button>
          </>
        }
      >
        <Field label={COPY.label.pageTitle} tip={COPY.tip.pageTitle} error={tried && !title.trim() ? COPY.text.titleRequired : undefined}>
          <TextInput value={title} onChange={setTitle} label={COPY.label.pageTitle} />
        </Field>
      </Modal>
    </>
  )
}

function bankOptions(banks: BankRow[]) {
  return banks.map((b) => ({ value: b.id, label: bankLabel(b) }))
}
