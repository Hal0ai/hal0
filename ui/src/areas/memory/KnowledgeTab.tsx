import { useState } from 'react'
import { Banner, Button, Card, ConfirmModal, EmptyState, Field, Icon, ListGrid, Menu, Modal, Segmented, StateMark, Switch, TextInput, Unavailable, relTime, type Column } from '../../ui'
import {
  modelState,
  useDeleteDirective,
  useDeleteMentalModel,
  useDirectives,
  useMentalModels,
  useRefreshMentalModel,
  useRefreshWhen,
  useSaveDirective,
  useSaveMentalModel,
  useToggleDirective,
  type BankRow,
  type Directive,
  type DirectivePriority,
  type MentalModel,
} from '../../api/v2/memory'
import { BankPicker } from './BankPicker'
import { ModelDrawer } from './ModelDrawer'
import { MemoryArea } from './MemoryArea'
import { COPY } from './copy'

export interface KnowledgeTabProps {
  banks: BankRow[]
  bank: string
  onBank: (id: string) => void
  /** False when the memory engine is stopped: a refresh would not run. */
  engineOn?: boolean
}

type ModelModal = { id?: string; name: string; question: string }
type RuleModal = { id?: string; rule: string; priority: DirectivePriority }

const PRIORITIES: DirectivePriority[] = ['high', 'normal', 'low']
const PRIORITY_TIP: Record<DirectivePriority, string> = { high: COPY.tip.priorityHigh, normal: COPY.tip.priorityNormal, low: COPY.tip.priorityLow }

/** What one mental model's mark says, in tone. */
const tone = (m: MentalModel) => (modelState(m) === 'fresh' ? 'ok' : modelState(m) === 'stale' ? 'warn' : 'err')

/** The knowledge of one bank: the mental models agents read, and the directives they follow. */
export function KnowledgeTab({ banks, bank, onBank, engineOn = true }: KnowledgeTabProps) {
  const modelsQ = useMentalModels(bank)
  const rulesQ = useDirectives(bank)
  const whenQ = useRefreshWhen()
  const saveModel = useSaveMentalModel()
  const refresh = useRefreshMentalModel()
  const delModel = useDeleteMentalModel()
  const saveRule = useSaveDirective()
  const toggleRule = useToggleDirective()
  const delRule = useDeleteDirective()

  const [openId, setOpenId] = useState<string | null>(null)
  const [modelModal, setModelModal] = useState<ModelModal | null>(null)
  const [ruleModal, setRuleModal] = useState<RuleModal | null>(null)
  const [tried, setTried] = useState(false)
  const [deletingModel, setDeletingModel] = useState<MentalModel | null>(null)
  const [deletingRule, setDeletingRule] = useState<Directive | null>(null)

  const current = banks.find((b) => b.id === bank)
  const bankName = current?.name ?? bank
  const models = modelsQ.status === 'ok' ? modelsQ.data : []
  const rules = rulesQ.status === 'ok' ? rulesQ.data : []
  const open = models.find((m) => m.id === openId) ?? null
  const behind = models.filter((m) => modelState(m) !== 'fresh')
  const error = saveModel.error ?? refresh.error ?? delModel.error ?? saveRule.error ?? toggleRule.error ?? delRule.error
  const refreshWhen = whenQ.status === 'ok' ? whenQ.data : null

  const run = (p: Promise<unknown>) => void p.catch(() => undefined)
  const refreshAll = () => {
    void (async () => {
      for (const m of behind) await refresh.run({ bank: m.bank, id: m.id }).catch(() => undefined)
    })()
  }

  const modelColumns: Column<MentalModel>[] = [
    { key: 'state', header: '', kind: 'mark', phone: 'line', cell: (m) => <StateMark tone={tone(m)} tip={COPY.text.stateTip(modelState(m))} /> },
    {
      key: 'name',
      header: COPY.header.name,
      kind: 'text',
      phone: 'line',
      tip: (m) => `${m.name}. ${m.question}`,
      cell: (m) => (
        <span className="mm-text">
          <span className="mm-text-line">{m.name}</span>
          <span className="mm-text-line mm-text-sub">{m.question}</span>
        </span>
      ),
    },
    {
      key: 'refreshed',
      header: COPY.header.refreshed,
      kind: 'num',
      phone: 'line',
      tip: (m) => m.refreshed_at ?? '',
      cell: (m) => (m.content && m.refreshed_at ? relTime(m.refreshed_at, new Date()) : ''),
    },
    {
      key: 'refresh',
      header: '',
      kind: 'actions',
      phone: 'drop',
      cell: (m) => (
        <span onClick={(e) => e.stopPropagation()}>
          <Button
            variant="ghost"
            size="sm"
            icon="refresh"
            disabled={!engineOn}
            pending={refresh.pending}
            onClick={() => run(refresh.run({ bank: m.bank, id: m.id }))}
          >
            {COPY.action.refreshNow}
          </Button>
        </span>
      ),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (m) => (
        <span onClick={(e) => e.stopPropagation()}>
          <Menu
            label={`${COPY.action.more} ${m.name}`}
            trigger={
              <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${m.name}`} data-tip={`${COPY.action.more} ${m.name}`}>
                <Icon name="dots" />
              </button>
            }
            items={[
              { key: 'read', label: COPY.action.open, onSelect: () => setOpenId(m.id) },
              { key: 'refresh', label: COPY.action.refresh, disabled: !engineOn, onSelect: () => run(refresh.run({ bank: m.bank, id: m.id })) },
              { key: 'edit', label: COPY.action.edit, onSelect: () => setModelModal({ id: m.id, name: m.name, question: m.question }) },
              { key: 'delete', label: COPY.action.delete, danger: true, onSelect: () => setDeletingModel(m) },
            ]}
          />
        </span>
      ),
    },
  ]

  const ruleColumns: Column<Directive>[] = [
    {
      key: 'on',
      header: '',
      kind: 'pill',
      phone: 'line',
      cell: (d) => <Switch label={d.rule} checked={d.active} pending={toggleRule.pending} onChange={(active) => run(toggleRule.run({ bank: d.bank, id: d.id, active }))} />,
    },
    { key: 'rule', header: COPY.label.rule, kind: 'text', phone: 'line', tip: (d) => d.rule, cell: (d) => <span className={d.active ? undefined : 'mm-off'}>{d.rule}</span> },
    {
      key: 'priority',
      header: COPY.label.priority,
      kind: 'pill',
      phone: 'line',
      cell: (d) => (
        <span className="mm-pri" data-pri={d.priority} data-tip={PRIORITY_TIP[d.priority]} tabIndex={0}>
          {COPY.text.priorityLabel(d.priority)}
        </span>
      ),
    },
    {
      key: 'actions',
      header: '',
      kind: 'actions',
      phone: 'line',
      cell: (d) => (
        <Menu
          label={`${COPY.action.more} ${d.rule}`}
          trigger={
            <button type="button" className="u-iconbtn" aria-label={`${COPY.action.more} ${d.rule}`} data-tip={`${COPY.action.more} ${d.rule}`}>
              <Icon name="dots" />
            </button>
          }
          items={[
            { key: 'edit', label: COPY.action.edit, onSelect: () => setRuleModal({ id: d.id, rule: d.rule, priority: d.priority }) },
            { key: 'delete', label: COPY.action.delete, danger: true, onSelect: () => setDeletingRule(d) },
          ]}
        />
      ),
    },
  ]

  const saveModelNow = async (m: ModelModal) => {
    const was = models.find((x) => x.id === m.id)
    await saveModel.run({ bank, id: m.id, name: m.name.trim(), question: m.question.trim(), questionChanged: was ? was.question !== m.question.trim() : false })
    setModelModal(null)
  }
  const saveRuleNow = async (r: RuleModal) => {
    const was = rules.find((x) => x.id === r.id)
    await saveRule.run({ bank, id: r.id, rule: r.rule.trim(), priority: was && was.priority === r.priority ? undefined : r.priority })
    setRuleModal(null)
  }

  const emptyModels = (
    <EmptyState
      title={`${COPY.text.modelsEmpty(bankName)}. ${COPY.text.modelsEmptyHint}`}
      action={
        <Button variant="ghost" size="sm" onClick={() => setModelModal({ name: '', question: '' })}>
          {COPY.text.newModelTitle}
        </Button>
      }
    />
  )
  const emptyRules = (
    <EmptyState
      title={`${COPY.text.rulesEmpty(bankName)}. ${COPY.text.rulesEmptyHint}`}
      action={
        <Button variant="ghost" size="sm" onClick={() => setRuleModal({ rule: '', priority: 'normal' })}>
          {COPY.text.newRuleTitle}
        </Button>
      }
    />
  )

  return (
    <>
      <div className="mm-filters">
        <BankPicker banks={banks} bank={bank} onBank={onBank} />
      </div>
      {error ? <Banner tone="err" title={error} /> : null}

      <Card
        title={COPY.label.mentalModels}
        tip={COPY.tip.mentalModels}
        actions={
          <span className="mm-card-actions">
            {behind.length > 1 ? (
              <Button variant="ghost" size="sm" icon="refresh" disabled={!engineOn} pending={refresh.pending} onClick={refreshAll}>
                {COPY.text.refreshStale(behind.length)}
              </Button>
            ) : null}
            <Button variant="primary" size="sm" icon="plus" onClick={() => setModelModal({ name: '', question: '' })}>
              {COPY.action.newModel}
            </Button>
          </span>
        }
      >
        {modelsQ.status === 'unavailable' ? (
          <Unavailable reason={modelsQ.reason} retry={modelsQ.retry} />
        ) : (
          <ListGrid id="mental-models" columns={modelColumns} groups={[{ key: 'models', rows: models }]} rowKey={(m) => m.id} onRowClick={(m) => setOpenId(m.id)} empty={emptyModels} />
        )}
      </Card>

      <Card
        title={COPY.label.directives}
        tip={COPY.tip.directives}
        actions={
          <Button variant="primary" size="sm" icon="plus" onClick={() => setRuleModal({ rule: '', priority: 'normal' })}>
            {COPY.action.newDirective}
          </Button>
        }
      >
        {rulesQ.status === 'unavailable' ? (
          <Unavailable reason={rulesQ.reason} retry={rulesQ.retry} />
        ) : (
          <ListGrid id="directives" columns={ruleColumns} groups={[{ key: 'rules', rows: rules }]} rowKey={(d) => d.id} empty={emptyRules} />
        )}
      </Card>

      {open ? (
        <ModelDrawer
          model={open}
          bankName={bankName}
          refreshes={refreshWhen}
          engineOn={engineOn}
          refreshing={refresh.pending}
          onClose={() => setOpenId(null)}
          onRefresh={() => run(refresh.run({ bank: open.bank, id: open.id }))}
          onEdit={() => {
            setOpenId(null)
            setModelModal({ id: open.id, name: open.name, question: open.question })
          }}
          onDelete={() => {
            setOpenId(null)
            setDeletingModel(open)
          }}
        />
      ) : null}

      <Modal
        title={modelModal?.id ? COPY.text.editModelTitle : COPY.text.newModelTitle}
        open={modelModal !== null}
        onClose={() => {
          setModelModal(null)
          setTried(false)
        }}
        footer={
          <>
            <span className="mm-why">{modelModal?.id ? COPY.text.changingRefreshes : COPY.text.writtenOnce(bankName)}</span>
            <Button variant="ghost" onClick={() => setModelModal(null)}>
              {COPY.action.cancel}
            </Button>
            <Button
              variant="primary"
              pending={saveModel.pending}
              onClick={() => {
                if (!modelModal) return
                if (!modelModal.name.trim() || !modelModal.question.trim()) return setTried(true)
                setTried(false)
                void saveModelNow(modelModal).catch(() => undefined)
              }}
            >
              {modelModal?.id ? COPY.action.save : COPY.action.create}
            </Button>
          </>
        }
      >
        {modelModal ? (
          <>
            <Field label={COPY.label.modelName} error={tried && !modelModal.name.trim() ? COPY.text.nameRequired : undefined}>
              <TextInput value={modelModal.name} onChange={(name) => setModelModal({ ...modelModal, name })} label={COPY.label.modelName} invalid={tried && !modelModal.name.trim()} />
            </Field>
            <Field label={COPY.label.questionAsk} tip={COPY.text.askedIn(bankName)} error={tried && !modelModal.question.trim() ? COPY.text.questionRequired : undefined}>
              <MemoryArea value={modelModal.question} onChange={(question) => setModelModal({ ...modelModal, question })} label={COPY.label.questionAsk} invalid={tried && !modelModal.question.trim()} />
            </Field>
            <p className="mm-note">{COPY.text.askedIn(bankName)}</p>
          </>
        ) : null}
      </Modal>

      <Modal
        title={ruleModal?.id ? COPY.text.editRuleTitle : COPY.text.newRuleTitle}
        open={ruleModal !== null}
        onClose={() => {
          setRuleModal(null)
          setTried(false)
        }}
        footer={
          <>
            <Button variant="ghost" onClick={() => setRuleModal(null)}>
              {COPY.action.cancel}
            </Button>
            <Button
              variant="primary"
              pending={saveRule.pending}
              onClick={() => {
                if (!ruleModal) return
                if (!ruleModal.rule.trim()) return setTried(true)
                setTried(false)
                void saveRuleNow(ruleModal).catch(() => undefined)
              }}
            >
              {ruleModal?.id ? COPY.action.save : COPY.action.create}
            </Button>
          </>
        }
      >
        {ruleModal ? (
          <>
            <Field label={COPY.label.rule} error={tried && !ruleModal.rule.trim() ? COPY.text.ruleRequired : undefined}>
              <MemoryArea value={ruleModal.rule} onChange={(rule) => setRuleModal({ ...ruleModal, rule })} label={COPY.label.rule} invalid={tried && !ruleModal.rule.trim()} />
            </Field>
            <div className="mm-field-row">
              <span className="mm-field-label">{COPY.label.priority}</span>
              <Segmented
                label={COPY.label.priority}
                value={ruleModal.priority}
                options={PRIORITIES.map((p) => ({ value: p, label: COPY.text.priorityLabel(p), tip: PRIORITY_TIP[p] }))}
                onChange={(priority) => setRuleModal({ ...ruleModal, priority })}
              />
            </div>
          </>
        ) : null}
      </Modal>

      <ConfirmModal
        title={deletingModel ? COPY.text.deleteModelTitle(deletingModel.name) : ''}
        open={deletingModel !== null}
        onClose={() => setDeletingModel(null)}
        onConfirm={async () => {
          if (deletingModel) await delModel.run({ bank: deletingModel.bank, id: deletingModel.id })
        }}
        confirmLabel={COPY.action.delete}
        cancelLabel={COPY.action.cancel}
      >
        <p>{COPY.text.deleteModelBody}</p>
      </ConfirmModal>
      <ConfirmModal
        title={COPY.text.deleteRuleTitle}
        open={deletingRule !== null}
        onClose={() => setDeletingRule(null)}
        onConfirm={async () => {
          if (deletingRule) await delRule.run({ bank: deletingRule.bank, id: deletingRule.id })
        }}
        confirmLabel={COPY.action.delete}
        cancelLabel={COPY.action.cancel}
      >
        <p>{deletingRule?.rule ?? COPY.text.deleteRuleBody}</p>
        <p>{COPY.text.deleteRuleBody}</p>
      </ConfirmModal>
    </>
  )
}
