import { useEffect, useState } from 'react'
import { Banner, Button, Card, ConfirmModal, EmptyState, Field, Icon, ListGrid, Menu, Modal, Segmented, StateMark, Switch, TextInput, Unavailable, relTime, type Column } from '../../ui'
import {
  modelState,
  useDeleteDirective,
  useDeleteMentalModel,
  useDirectives,
  useKnowledgeTree,
  useMentalModels,
  useRefreshMentalModel,
  useRefreshWhen,
  useSaveDirective,
  useSaveMentalModel,
  useToggleDirective,
  type BankRow,
  type Directive,
  type DirectivePriority,
  type KnowledgeNode,
  type MentalModel,
} from '../../api/v2/memory'
import { BankPicker } from './BankPicker'
import { ModelDrawer } from './ModelDrawer'
import { MemoryArea } from './MemoryArea'
import { COPY } from './copy'
import { shortError } from './knowledge/errors'
import { PageDrawer } from './knowledge/PageDrawer'
import { PageTree } from './knowledge/PageTree'
import { SummaryStrip, type SummaryCell } from './knowledge/SummaryStrip'
import { lastSuccessAt, pagesOf, watchOutcome, type RefreshWatch } from './knowledge/tree'
import './knowledge/knowledge.css'

export interface KnowledgeTabProps {
  banks: BankRow[]
  bank: string
  onBank: (id: string) => void
  /** False when the memory engine is stopped: a refresh would not run. */
  engineOn?: boolean
  /** The page or mental model that is open; it lives in the address. */
  openId?: string | null
  onOpen?: (id: string | null) => void
  /** Go to the Operations tab, where an unfinished refresh is listed. */
  onOpenOperations?: () => void
}

/** A refresh the tab started and is watching: the model's marks as they were, and what became of it. */
interface Run {
  phase: 'running' | 'done' | 'failed' | 'overdue' | 'error'
  watch: RefreshWatch
  error?: string
}

/** How often a running refresh is looked at again. */
const WATCH_EVERY_MS = 4000

type ModelModal = { id?: string; name: string; question: string }
type RuleModal = { id?: string; rule: string; priority: DirectivePriority }

const PRIORITIES: DirectivePriority[] = ['high', 'normal', 'low']
const PRIORITY_TIP: Record<DirectivePriority, string> = { high: COPY.tip.priorityHigh, normal: COPY.tip.priorityNormal, low: COPY.tip.priorityLow }

/** What one mental model's mark says, in tone. */
const tone = (m: MentalModel) => (modelState(m) === 'fresh' ? 'ok' : modelState(m) === 'stale' ? 'warn' : 'err')

/** The knowledge of one bank: the mental models agents read, and the directives they follow. */
export function KnowledgeTab(props: KnowledgeTabProps) {
  // What the tab watches belongs to the bank: choosing another starts over.
  return <KnowledgeBank key={props.bank} {...props} />
}

function KnowledgeBank({ banks, bank, onBank, engineOn = true, openId: addressed = null, onOpen, onOpenOperations }: KnowledgeTabProps) {
  const [runs, setRuns] = useState<Record<string, Run>>({})
  const watching = Object.values(runs).some((r) => r.phase === 'running')
  const modelsQ = useMentalModels(bank, { refetchMs: watching ? WATCH_EVERY_MS : undefined })
  const treeQ = useKnowledgeTree(bank)
  const rulesQ = useDirectives(bank)
  const whenQ = useRefreshWhen()
  const saveModel = useSaveMentalModel()
  const refresh = useRefreshMentalModel()
  const delModel = useDeleteMentalModel()
  const saveRule = useSaveDirective()
  const toggleRule = useToggleDirective()
  const delRule = useDeleteDirective()

  // What is open is the address, so a link opens the same thing; it is kept here too so the tab
  // answers a click before the address has been read back.
  const [openId, setOpen] = useState<string | null>(addressed)
  useEffect(() => setOpen(addressed), [addressed])
  const setOpenId = (id: string | null) => {
    setOpen(id)
    onOpen?.(id)
  }
  const [, setTick] = useState(0)
  const [modelModal, setModelModal] = useState<ModelModal | null>(null)
  const [ruleModal, setRuleModal] = useState<RuleModal | null>(null)
  const [tried, setTried] = useState(false)
  const [deletingModel, setDeletingModel] = useState<MentalModel | null>(null)
  const [deletingRule, setDeletingRule] = useState<Directive | null>(null)

  const current = banks.find((b) => b.id === bank)
  const bankName = current?.name ?? bank
  const models = modelsQ.status === 'ok' ? modelsQ.data : []
  const rules = rulesQ.status === 'ok' ? rulesQ.data : []
  const tree: KnowledgeNode[] = treeQ.status === 'ok' ? treeQ.data : []
  const pages = pagesOf(tree)
  const open = models.find((m) => m.id === openId) ?? null
  const openPage = pages.find((p) => p.id === openId) ?? null
  // A missing address is told only once both lists have been read: one that failed cannot say.
  const readAll = modelsQ.status === 'ok' && treeQ.status === 'ok'
  const missing = openId !== null && readAll && !open && !openPage
  const behind = models.filter((m) => modelState(m) !== 'fresh')
  const error = saveModel.error ?? refresh.error ?? delModel.error
  const refreshWhen = whenQ.status === 'ok' ? whenQ.data : null

  const watchOf = (m: MentalModel): RefreshWatch => ({ refreshedAt: m.refreshed_at, stale: m.stale, failed: m.refresh_failed, since: Date.now() })
  /** Ask for a refresh and watch the model until its marks say how it went. */
  const startRefresh = async (m: MentalModel) => {
    const watch = watchOf(m)
    setRuns((r) => ({ ...r, [m.id]: { phase: 'running', watch } }))
    try {
      await refresh.run({ bank: m.bank, id: m.id })
    } catch (e) {
      setRuns((r) => ({ ...r, [m.id]: { phase: 'error', watch, error: shortError(e) } }))
    }
  }
  const run = (m: MentalModel) => void startRefresh(m)
  const quiet = (p: Promise<unknown>) => void p.catch(() => undefined)
  const refreshAll = () => {
    void (async () => {
      for (const m of behind) await startRefresh(m)
    })()
  }
  const isRunning = (id: string) => runs[id]?.phase === 'running'

  // Read each running refresh off the model's own marks; look again while any runs, so one
  // that never changes anything is called overdue.
  useEffect(() => {
    if (!watching) return
    const t = setInterval(() => setTick((n) => n + 1), WATCH_EVERY_MS)
    return () => clearInterval(t)
  }, [watching])
  useEffect(() => {
    if (!watching || modelsQ.status !== 'ok') return
    const now = Date.now()
    const changed: Record<string, Run> = {}
    for (const [id, r] of Object.entries(runs)) {
      if (r.phase !== 'running') continue
      const m = models.find((x) => x.id === id)
      const phase = watchOutcome(r.watch, m ? { refreshedAt: m.refreshed_at, stale: m.stale, failed: m.refresh_failed } : null, now)
      if (phase !== 'running') changed[id] = { ...r, phase }
    }
    if (Object.keys(changed).length) setRuns((r) => ({ ...r, ...changed }))
  })
  const outcomes = Object.values(runs)
  const runMessage = outcomes.some((r) => r.phase === 'running')
    ? COPY.text.refreshRunning
    : outcomes.some((r) => r.phase === 'overdue')
      ? COPY.text.refreshOverdue
      : outcomes.some((r) => r.phase === 'failed')
        ? COPY.text.refreshFailed
        : outcomes.find((r) => r.phase === 'error')
          ? COPY.text.refreshNotStarted(outcomes.find((r) => r.phase === 'error')?.error ?? '')
          : outcomes.some((r) => r.phase === 'done')
            ? COPY.text.refreshFinished
            : ''

  const last = lastSuccessAt(models.filter((m) => m.content).map((m) => ({ refreshedAt: m.refreshed_at })))
  const dids = COPY.text.summaryDid
  const cells: SummaryCell[] = [
    { id: 'pages', label: COPY.text.summaryPages, value: treeQ.status === 'ok' ? pages.length : null, note: treeQ.status === 'ok' ? (pages.filter((p) => p.stale || p.failed).length ? COPY.text.summaryOutOfDate(pages.filter((p) => p.stale || p.failed).length) : '') : dids },
    { id: 'models', label: COPY.text.summaryModels, value: modelsQ.status === 'ok' ? models.length : null, note: modelsQ.status !== 'ok' ? dids : behind.length ? COPY.text.summaryOutOfDate(behind.length) : COPY.text.summaryModelsHint },
    { id: 'rules', label: COPY.text.summaryRules, value: rulesQ.status === 'ok' ? rules.length : null, note: rulesQ.status !== 'ok' ? dids : rules.length ? COPY.text.summaryActive(rules.filter((d) => d.active).length) : COPY.text.summaryRulesHint },
    {
      id: 'last',
      label: COPY.text.summaryLast,
      value: modelsQ.status !== 'ok' || treeQ.status === 'loading' ? null : models.length + pages.length === 0 ? null : last ? relTime(last, new Date()) : COPY.text.summaryNever,
      note: models.length + pages.length === 0 ? COPY.text.summaryNothing : last ? last : COPY.text.summaryNoRefresh,
    },
  ]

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
            disabled={!engineOn || isRunning(m.id)}
            pending={isRunning(m.id)}
            onClick={() => run(m)}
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
              { key: 'refresh', label: COPY.action.refresh, disabled: !engineOn || isRunning(m.id), onSelect: () => run(m) },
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
      cell: (d) => <Switch label={d.rule} checked={d.active} pending={toggleRule.pending} onChange={(active) => quiet(toggleRule.run({ bank: d.bank, id: d.id, active }))} />,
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
      {saveRule.error ? <Banner tone="err" title={COPY.text.notSaved(shortError(saveRule.error))} /> : null}
      {toggleRule.error ? <Banner tone="err" title={COPY.text.notChanged(shortError(toggleRule.error))} /> : null}
      {delRule.error ? <Banner tone="err" title={COPY.text.notDeleted(shortError(delRule.error))} /> : null}
      {missing ? <Banner tone="warn" title={COPY.text.missing(bankName)} action={<Button variant="ghost" size="sm" onClick={() => setOpenId(null)}>{COPY.action.clear}</Button>} /> : null}
      <SummaryStrip cells={cells} />
      <p className="kn-status" role="status" data-tone={runs && outcomes.some((r) => r.phase === 'failed' || r.phase === 'error') ? 'err' : undefined}>
        {runMessage}
        {outcomes.some((r) => r.phase === 'overdue') && !outcomes.some((r) => r.phase === 'running') && onOpenOperations ? (
          <Button variant="ghost" size="sm" onClick={onOpenOperations}>{COPY.text.openOperations}</Button>
        ) : null}
      </p>

      <Card
        title={COPY.label.mentalModels}
        tip={COPY.tip.mentalModels}
        actions={
          <span className="mm-card-actions">
            {behind.length > 1 ? (
              <Button variant="ghost" size="sm" icon="refresh" disabled={!engineOn} pending={watching} onClick={refreshAll}>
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

      {treeQ.status === 'unavailable' || pages.length > 0 ? (
        <Card title={COPY.text.pagesTitle} tip={COPY.text.pagesTip}>
          {treeQ.status === 'unavailable' ? (
            <Unavailable reason={treeQ.reason} retry={treeQ.retry} />
          ) : (
            <div className="kn-scroll">
              <PageTree tree={tree} openId={openId} onOpen={(id) => setOpenId(id)} label={COPY.text.pagesTreeLabel} />
            </div>
          )}
        </Card>
      ) : null}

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
          refreshing={isRunning(open.id)}
          onClose={() => setOpenId(null)}
          onRefresh={() => run(open)}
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
      {openPage ? <PageDrawer bank={bank} id={openPage.id} name={openPage.name} onClose={() => setOpenId(null)} /> : null}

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
