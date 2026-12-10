import { useEffect, useState } from 'react'
import { Banner, Button, Icon, Meter, TextInput, count, toast } from '../../ui'
import { useBankFigures, useReflect, useSaveBankMission, type BankRow } from '../../api/v2/memory'
import { KINDS } from './filter'
import { COPY, text } from './copy'

export interface BankBarProps {
  /** The id of the bank shown. */
  bank: string
  /** The bank's row, or undefined when the engine does not list it. */
  row: BankRow | undefined
}

const METER_TONE: Record<(typeof KINDS)[number], 'live' | 'warn' | 'ok'> = { fact: 'live', event: 'warn', learned: 'ok' }
const KIND_TIP: Record<(typeof KINDS)[number], string> = { fact: COPY.tip.kindFact, event: COPY.tip.kindEvent, learned: COPY.tip.kindLearned }

/** What the bank is for. A click opens an editor; Esc cancels, Ctrl or Cmd Enter saves. */
function Mission({ bank, row }: BankBarProps) {
  const save = useSaveBankMission()
  const known = row !== undefined
  const mission = row?.mission ?? ''
  const [editing, setEditing] = useState<string | null>(null)
  const [draft, setDraft] = useState('')

  // The editor belongs to the bank it was opened for; moving to another bank closes it.
  useEffect(() => setEditing(null), [bank])

  const open = () => {
    if (!known) return
    setEditing(bank)
    setDraft(mission)
  }
  const commit = async () => {
    if (editing === null) return
    const target = editing
    if (target !== bank || !known) {
      toast(text.missionGone)
      setEditing(null)
      return
    }
    const next = draft.trim()
    if (next === mission) {
      setEditing(null)
      return
    }
    try {
      await save.run({ bank: target, mission: next })
      toast(text.missionSaved(next !== ''))
      setEditing(null)
    } catch (e) {
      toast(text.missionFailed(e instanceof Error ? e.message : 'see the log'))
    }
  }

  if (editing !== null) {
    return (
      <form
        className="mm-mission mm-mission-edit"
        onSubmit={(e) => {
          e.preventDefault()
          void commit()
        }}
      >
        <textarea
          className="u-input mm-area"
          aria-label={COPY.label.mission}
          placeholder={COPY.text.missionPlaceholder}
          value={draft}
          autoFocus
          rows={3}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              // Handled here: the memory drawer closes on Esc, and this cancel must not close it too.
              e.stopPropagation()
              setEditing(null)
            }
            if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
              e.preventDefault()
              void commit()
            }
          }}
        />
        <div className="mm-mission-acts">
          <span className="mm-count">{COPY.text.missionHint}</span>
          <span className="mm-spacer" />
          <Button variant="ghost" size="sm" onClick={() => setEditing(null)}>
            {COPY.action.cancel}
          </Button>
          <button type="submit" className="u-btn u-btn-primary u-btn-sm" disabled={save.pending}>
            {COPY.action.save}
          </button>
        </div>
      </form>
    )
  }
  const tip = known ? text.missionTip(mission) : text.missionNotListed(bank)
  return (
    <button type="button" className="mm-mission" disabled={!known} aria-label={`${COPY.action.editMission}. ${tip}`} data-tip={tip} onClick={open}>
      {mission ? <span>{mission}</span> : <span className="mm-mission-none">{COPY.text.noMission}</span>}
      <Icon name="edit" />
    </button>
  )
}

/** Ask the bank a question. The engine answers from what the bank holds. */
function Reflect({ bank }: { bank: string }) {
  const reflect = useReflect()
  const [q, setQ] = useState('')
  const [asked, setAsked] = useState('')
  const [answer, setAnswer] = useState<string | null>(null)
  const [failure, setFailure] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  // Another bank is another conversation.
  useEffect(() => {
    setQ('')
    setAsked('')
    setAnswer(null)
    setFailure(null)
  }, [bank])

  const ask = async (question?: string) => {
    const words = (question ?? q).trim()
    if (!words || busy) return
    setQ(words)
    setAsked(words)
    setBusy(true)
    setFailure(null)
    setAnswer(null)
    try {
      setAnswer(await reflect.run({ bank, question: words }))
    } catch (e) {
      setFailure(e instanceof Error ? e.message : '')
    } finally {
      setBusy(false)
    }
  }
  const clear = () => {
    setQ('')
    setAsked('')
    setAnswer(null)
    setFailure(null)
  }

  return (
    <div className="mm-reflect">
      <div className="mm-reflect-row">
        <span className="mm-ask" data-tip={COPY.tip.reflect}>
          <Icon name="search" />
          <TextInput value={q} onChange={setQ} placeholder={COPY.text.reflectPlaceholder} label={COPY.label.reflect} onCommit={() => void ask()} />
        </span>
        {answer === null && failure === null && !busy
          ? [COPY.text.askWhyLag, COPY.text.askWhatBroke].map((s) => (
              <button key={s} type="button" className="mm-kind-btn" onClick={() => void ask(s)}>
                {s}
              </button>
            ))
          : null}
        {answer !== null ? (
          <Button variant="ghost" size="sm" onClick={clear}>
            {COPY.action.clear}
          </Button>
        ) : null}
        <Button variant="primary" size="sm" pending={busy} disabled={!q.trim()} onClick={() => void ask()}>
          {COPY.action.ask}
        </Button>
      </div>
      {busy ? <p className="mm-note">{COPY.text.reflecting}</p> : null}
      {failure !== null ? (
        <Banner
          tone="err"
          title={text.reflectFailed(failure)}
          action={
            <Button variant="ghost" size="sm" onClick={() => void ask(asked)}>
              {COPY.action.askAgain}
            </Button>
          }
        />
      ) : null}
      {answer !== null ? <p className="mm-answer">{answer}</p> : null}
    </div>
  )
}

/** The bar above one bank's memories: what it is for, what is in it, and a question box. */
export function BankBar({ bank, row }: BankBarProps) {
  const figures = useBankFigures(bank)
  const f = figures.status === 'ok' ? figures.data : null
  const total = f ? f.kinds.fact + f.kinds.event + f.kinds.learned : 0
  return (
    <section className="mm-bankbar" aria-label={COPY.label.bank}>
      <Mission bank={bank} row={row} />
      {f ? (
        <div className="mm-figs">
          <span className="mm-fig" data-tip={COPY.tip.composition}>
            <span className="mm-fig-k">{COPY.label.composition}</span>
            <Meter
              framed
              total={total}
              parts={KINDS.map((k) => ({ key: k, value: f.kinds[k], tone: METER_TONE[k], tip: `${text.kindLabel(k)}: ${f.kinds[k]}` }))}
            />
            <span className="mm-legend">
              {KINDS.map((k) => (
                <span key={k} className="mm-kind-btn" data-tip={KIND_TIP[k]} tabIndex={0}>
                  {text.kindLabel(k)}
                  <span className="mm-count">{count(f.kinds[k])}</span>
                </span>
              ))}
            </span>
          </span>
          <span className="mm-fig">
            <span className="mm-fig-k">{COPY.label.facts}</span>
            <span className="mm-fig-v">{count(f.facts)}</span>
          </span>
          <span className="mm-fig" data-tip={COPY.tip.figLinks}>
            <span className="mm-fig-k">{COPY.label.links}</span>
            <span className="mm-fig-v">{count(f.links)}</span>
          </span>
          <span className="mm-fig" data-tip={COPY.tip.figDocuments}>
            <span className="mm-fig-k">{COPY.label.documents}</span>
            <span className="mm-fig-v">{count(f.documents)}</span>
          </span>
        </div>
      ) : null}
      <Reflect bank={bank} />
    </section>
  )
}
