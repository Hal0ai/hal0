import { useState } from 'react'
import { Banner, Button, Chip, ConfirmModal, EmptyState, Field, Icon, ListGrid, Menu, Modal, Select, StateMark, TextInput, Unavailable, relTime, type Column } from '../../ui'
import { bankLabel, useDeleteMentalModel, useEditMentalModel, useMentalModels, useRefreshMentalModel, useToggleMentalModel, type BankRow, type MentalModel } from '../../api/v2/memory'
import { COPY } from './copy'

export interface ModelsTabProps {
  banks: BankRow[]
  bank: string
  onBank: (id: string) => void
}

/** The mental models of one bank. */
export function ModelsTab({ banks, bank, onBank }: ModelsTabProps) {
  const modelsQ = useMentalModels(bank)
  const toggle = useToggleMentalModel()
  const edit = useEditMentalModel()
  const refresh = useRefreshMentalModel()
  const del = useDeleteMentalModel()
  const [renaming, setRenaming] = useState<MentalModel | null>(null)
  const [name, setName] = useState('')
  const [deleting, setDeleting] = useState<MentalModel | null>(null)
  const names = new Map(banks.map((b) => [b.id, b.name]))
  const report = (p: Promise<unknown>) => void p.catch(() => undefined)

  const columns: Column<MentalModel>[] = [
    {
      key: 'state',
      header: '',
      kind: 'mark',
      phone: 'line',
      cell: (m) => <StateMark tone={m.on ? 'ok' : 'idle'} tip={m.on ? COPY.tip.modelOn : COPY.tip.modelOff} />,
    },
    { key: 'name', header: COPY.label.modelName, kind: 'text', phone: 'line', tip: (m) => m.name, cell: (m) => m.name },
    {
      key: 'bank',
      header: COPY.header.bank,
      kind: 'pill',
      phone: 'drop',
      cell: (m) => <Chip tone="mem">{names.get(m.bank) ?? m.bank}</Chip>,
    },
    {
      key: 'refreshed',
      header: COPY.label.refreshed,
      kind: 'num',
      phone: 'drop',
      cell: (m) => (m.refreshed_at ? relTime(m.refreshed_at, new Date()) : ''),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (m) => (
        <Menu
          label={`${COPY.action.more} ${m.name}`}
          trigger={
            <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${m.name}`}>
              <Icon name="dots" />
            </button>
          }
          items={[
            { key: 'toggle', label: m.on ? COPY.action.turnModelOff : COPY.action.turnModelOn, onSelect: () => report(toggle.run({ bank: m.bank, id: m.id, on: !m.on })) },
            {
              key: 'rename',
              label: COPY.action.rename,
              onSelect: () => {
                setName(m.name)
                setRenaming(m)
              },
            },
            { key: 'refresh', label: COPY.action.refresh, onSelect: () => report(refresh.run({ bank: m.bank, id: m.id })) },
            { key: 'delete', label: COPY.action.delete, danger: true, onSelect: () => setDeleting(m) },
          ]}
        />
      ),
    },
  ]

  const error = toggle.error ?? edit.error ?? refresh.error ?? del.error
  const closeRename = () => setRenaming(null)

  return (
    <>
      <div className="mm-filters">
        <Select label={COPY.label.bank} value={bank} options={banks.map((b) => ({ value: b.id, label: bankLabel(b) }))} onChange={onBank} />
        <span className="mm-spacer" />
      </div>
      {error ? <Banner tone="err" title={error} /> : null}
      {modelsQ.status === 'unavailable' ? (
        <Unavailable reason={modelsQ.reason} retry={modelsQ.retry} />
      ) : (
        <ListGrid
          id="mental-models"
          columns={columns}
          groups={[{ key: 'models', rows: modelsQ.status === 'ok' ? modelsQ.data : [] }]}
          rowKey={(m) => m.id}
          empty={<EmptyState title={COPY.text.noModels} />}
        />
      )}
      <Modal
        title={COPY.action.rename}
        open={renaming !== null}
        onClose={closeRename}
        footer={
          <>
            <Button variant="ghost" onClick={closeRename}>
              {COPY.action.cancel}
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                if (!renaming || !name.trim()) return
                void edit.run({ bank: renaming.bank, id: renaming.id, name: name.trim() }).then(closeRename, () => undefined)
              }}
            >
              {COPY.action.save}
            </Button>
          </>
        }
      >
        <Field label={COPY.label.modelName}>
          <TextInput value={name} onChange={setName} label={COPY.label.modelName} />
        </Field>
      </Modal>
      <ConfirmModal
        title={COPY.action.delete}
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        onConfirm={async () => {
          if (deleting) await del.run({ bank: deleting.bank, id: deleting.id })
        }}
        confirmLabel={COPY.action.delete}
      >
        <p>{COPY.tip.deleteModel}</p>
      </ConfirmModal>
    </>
  )
}
