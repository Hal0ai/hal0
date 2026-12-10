// The composer: what to say, to whom, on which slot, and which project files to attach.
import { useEffect, useMemo, useRef, useState, type ChangeEvent, type KeyboardEvent } from 'react'
import { chatSlots } from '../../api/v2/chat'
import type { Agent, Project, SlotLike } from '../../api/v2/types'
import { toSlot } from '../../app/links'
import { toHash } from '../../app/route'
import { Icon, IconButton, Menu, SlotPill, Switch, bytes } from '../../ui'
import { slotLoaded } from './agentInfo'
import { agentMenuItems } from './agentMenu'
import { ComposerPopover } from './ComposerPopover'
import { PTEXT } from './popoverCopy'
import './popovers.css'
import { ProjectPicker } from './ProjectPicker'
import { COPY, TEXT } from './copy'

export interface ComposerMessage {
  text: string
  slot: string
  /** Project-relative paths the message names: the attached ones and the @mentioned ones. */
  files: string[]
}

export interface ComposerFile {
  path: string
  size: number
}

export interface ComposerProps {
  agent: Agent
  agents: Agent[]
  slots: SlotLike[]
  project: Project | null
  running: boolean
  /** The files of the project folder, the ones a message may attach or mention. */
  files?: ComposerFile[]
  onSend(msg: ComposerMessage): Promise<void>
  onSteer(text: string): Promise<void>
  onStop(): Promise<void>
  onSwitchAgent(name: string): void
  /** The projects to pick from; the picker is drawn only with `onPickProject`. */
  projects?: Project[]
  /** True when a conversation is open, so the picker moves it. */
  inChat?: boolean
  onPickProject?(slug: string | null): void
  onNewProject?(): void
  /** Put this text in the box and focus it; a new `n` puts it again. */
  prefill?: { text: string; n: number }
  /** Unload a slot; without it the slot popover is read only. */
  onUnloadSlot?(name: string): Promise<void>
  /** The session-only switch that answers gated calls with approve; drawn only when given. */
  autoApprove?: { on: boolean; onChange(on: boolean): void }
}

const MENTION = /(^|\s)@([\w./-]*)$/

export function Composer({
  agent,
  agents,
  slots,
  project,
  running,
  files = [],
  onSend,
  onSteer,
  onStop,
  onSwitchAgent,
  projects = [],
  inChat = false,
  onPickProject,
  onNewProject,
  prefill,
  onUnloadSlot,
  autoApprove,
}: ComposerProps) {
  const [text, setText] = useState('')
  const [slot, setSlot] = useState(agent.grants.default_slot)
  const [attached, setAttached] = useState<string[]>([])
  const [mentioned, setMentioned] = useState<string[]>([])
  const [sending, setSending] = useState(false)
  const [mention, setMention] = useState<{
    query: string
    at: number
    i: number
  } | null>(null)
  const area = useRef<HTMLTextAreaElement>(null)
  const sizes = useMemo(() => new Map(files.map((f) => [f.path, f.size])), [files])

  // "Ask about <file>" on the project home puts the mention in the box.
  const prefillN = prefill?.n
  useEffect(() => {
    if (!prefill || prefill.n === 0) return
    setText(prefill.text)
    const name = prefill.text.trim().slice(1)
    setMentioned((m) => (m.includes(name) ? m : [...m, name]))
    area.current?.focus()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefillN])

  // An outside agent chats from its own terminal, so there is nothing to type to here.
  const outside = agent.kind !== 'hermes-profile'

  // The slots this agent may use: the chat slots its grants name.
  const allowed = useMemo(() => chatSlots(slots).filter((s) => agent.grants.slots.includes(s.name)), [slots, agent.grants.slots])
  const chosen = allowed.find((s) => s.name === slot) ?? allowed[0]

  // Another agent starts on its own slot.
  useEffect(() => {
    setSlot(agent.grants.default_slot)
  }, [agent.name, agent.grants.default_slot])

  // A project's files do not follow the chat into another project.
  useEffect(() => {
    setAttached([])
    setMentioned([])
  }, [project?.slug])

  const slotOf = (a: Agent) => slots.find((s) => s.name === a.grants.default_slot)

  const send = async () => {
    const body = text.trim()
    if (!body || sending) return
    setSending(true)
    try {
      const named = [...new Set([...attached, ...mentioned.filter((f) => body.includes(`@${f}`))])]
      await onSend({ text: body, slot: chosen?.name ?? '', files: named })
      setText('')
      setAttached([])
      setMentioned([])
      setMention(null)
    } finally {
      setSending(false)
    }
  }

  const steer = async () => {
    const body = text.trim()
    if (!body) return
    await onSteer(body)
    setText('')
  }

  const candidates = mention ? files.filter((f) => f.path.toLowerCase().includes(mention.query.toLowerCase())).slice(0, 8) : []

  const onChange = (e: ChangeEvent<HTMLTextAreaElement>) => {
    const value = e.target.value
    setText(value)
    const caret = e.target.selectionStart || value.length
    const m = project ? MENTION.exec(value.slice(0, caret)) : null
    setMention(m ? { query: m[2], at: caret - m[2].length - 1, i: 0 } : null)
  }

  const pickMention = (name: string) => {
    const caret = area.current?.selectionStart ?? text.length
    setText(`${text.slice(0, mention?.at ?? caret)}@${name} ${text.slice(caret)}`)
    setMentioned((f) => (f.includes(name) ? f : [...f, name]))
    setMention(null)
    area.current?.focus()
  }

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (mention && candidates.length > 0) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault()
        const step = e.key === 'ArrowDown' ? 1 : -1
        setMention({
          ...mention,
          i: (mention.i + step + candidates.length) % candidates.length,
        })
        return
      }
      if (e.key === 'Enter' || e.key === 'Tab') {
        e.preventDefault()
        pickMention(candidates[Math.min(mention.i, candidates.length - 1)].path)
        return
      }
      if (e.key === 'Escape') {
        setMention(null)
        return
      }
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      if (running) void steer()
      else void send()
    }
  }

  const attach = (path: string) => setAttached((a) => (a.includes(path) ? a : [...a, path]))

  return (
    <div className="chat-composer">
      {attached.length > 0 ? (
        <div className="chat-attach-row">
          {attached.map((p) => (
            <span className="chat-att" key={p}>
              <span className="chat-att-ic">
                <Icon name="file" />
              </span>
              <span className="chat-att-t">
                <span className="chat-att-name">{p}</span>
                <span className="chat-att-sub">{`${bytes(sizes.get(p) ?? 0)} · ${TEXT.fromFolder}`}</span>
              </span>
              <IconButton icon="close" label={`${TEXT.removeFile} ${p}`} onClick={() => setAttached((a) => a.filter((x) => x !== p))} />
            </span>
          ))}
        </div>
      ) : null}
      {candidates.length > 0 && project ? (
        <div className="chat-mentions" role="listbox" aria-label={TEXT.mentionHead}>
          <div className="chat-mention-head">{`${TEXT.filesIn} ${project.path}`}</div>
          {candidates.map((f, k) => (
            <button
              type="button"
              role="option"
              key={f.path}
              aria-selected={k === (mention?.i ?? 0)}
              className="chat-mention"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => pickMention(f.path)}
            >
              <Icon name="file" />
              <span className="chat-mention-name">{f.path}</span>
              <span className="chat-mention-size">{bytes(f.size)}</span>
            </button>
          ))}
        </div>
      ) : null}
      <textarea
        ref={area}
        className="chat-input"
        value={text}
        rows={1}
        aria-label={COPY.label.message}
        disabled={outside}
        placeholder={outside ? TEXT.outsideComposer : running ? `${TEXT.steerHint} ${agent.name} ${TEXT.works}` : `${COPY.label.message} ${agent.name}`}
        onChange={onChange}
        onKeyDown={onKeyDown}
      />
      <div className="chat-composer-row">
        {autoApprove ? (
          <label className="chat-auto-approve" data-tip={COPY.tip.autoApprove} data-testid="chat-auto-approve">
            <Switch checked={autoApprove.on} label={COPY.label.autoApprove} onChange={autoApprove.onChange} />
            <span>{COPY.label.autoApprove}</span>
          </label>
        ) : null}
        {project ? (
          <ComposerPopover
            label={COPY.label.attach}
            className="chat-pop-attach"
            trigger={
              <button type="button" className="u-iconbtn" aria-label={COPY.label.attach} data-tip={COPY.tip.attach}>
                <Icon name="clip" />
              </button>
            }
          >
            {(close) => (
              <>
                <div className="chat-pop-head">{`${TEXT.fromPath} ${project.path}`}</div>
                {files.length === 0 ? <div className="chat-pop-note">{TEXT.noFiles}</div> : null}
                <div className="chat-pop-list">
                  {files.slice(0, 30).map((f) => (
                    <button
                      type="button"
                      className="chat-pop-opt"
                      key={f.path}
                      onClick={() => {
                        attach(f.path)
                        close()
                      }}
                    >
                      <span className="chat-pop-tile">
                        <Icon name="file" />
                      </span>
                      <span className="chat-pop-opt-t">
                        <b>{f.path}</b>
                        <span>{bytes(f.size)}</span>
                      </span>
                    </button>
                  ))}
                </div>
                <div className="chat-pop-note">{TEXT.mentionTip}</div>
              </>
            )}
          </ComposerPopover>
        ) : (
          <IconButton icon="clip" label={COPY.label.attach} disabledReason={TEXT.attachNeedsProject} />
        )}
        {onPickProject ? (
          <ProjectPicker
            project={project}
            projects={projects}
            inChat={inChat}
            onPick={onPickProject}
            onNewProject={() => onNewProject?.()}
          />
        ) : project ? (
          <span className="chat-pchip" data-on="true">
            <Icon name="folder" />
            {project.name}
          </span>
        ) : null}
        <span className="chat-to">
          <span className="chat-to-word">{COPY.label.to}</span>
          <Menu
            label={COPY.label.switchAgent}
            className="chat-mpop"
            up
            title={TEXT.talkTo}
            trigger={
              <button type="button" className="chat-pick chat-pick-agent" data-tip={TEXT.switchAgentTip}>
                {agent.name}
                <Icon name="down" />
              </button>
            }
            items={agentMenuItems(agents, slots, agent.name, onSwitchAgent)}
          />
          <span className="chat-to-dot">·</span>
          <ComposerPopover
            label={COPY.label.slot}
            className="chat-pop-slot"
            trigger={
              <button type="button" className="chat-pick chat-pick-slot" data-tip={TEXT.slotTip}>
                {`${COPY.label.slotWord} ${chosen?.name ?? COPY.label.nothing}`}
              </button>
            }
          >
            {(close) => (
              <>
                {chosen ? (
                  <>
                    <div className="chat-pop-slotinfo-head">
                      <SlotPill slot={chosen.name} kind="model" />
                      <span>{slotLoaded(chosen) ? TEXT.loaded : String(chosen.state)}</span>
                    </div>
                    <div className="chat-kv">
                      <div className="chat-kv-row">
                        <span>{TEXT.model}</span>
                        <span>{chosen.model || COPY.label.nothing}</span>
                      </div>
                      {chosen.mem_mb ? (
                        <div className="chat-kv-row">
                          <span>{PTEXT.slotMemory}</span>
                          <span>{`${(chosen.mem_mb / 1024).toFixed(1)} GB`}</span>
                        </div>
                      ) : null}
                      {chosen.metrics?.ctx ? (
                        <div className="chat-kv-row">
                          <span>{PTEXT.slotContext}</span>
                          <span>{`${Math.round(chosen.metrics.ctx / 1024)}k`}</span>
                        </div>
                      ) : null}
                      {chosen.metrics?.tokens_per_sec || chosen.metrics?.toks ? (
                        <div className="chat-kv-row">
                          <span>{PTEXT.slotSpeed}</span>
                          <span>{`${Math.round(chosen.metrics.tokens_per_sec ?? chosen.metrics.toks ?? 0)} tok/s`}</span>
                        </div>
                      ) : null}
                      <div className="chat-kv-row">
                        <span>{PTEXT.slotAgents}</span>
                        <span>{agents.filter((a) => a.grants.default_slot === chosen.name).map((a) => a.name).join(', ') || COPY.label.nothing}</span>
                      </div>
                    </div>
                  </>
                ) : (
                  <div className="chat-pop-note">{TEXT.noSlot}</div>
                )}
                {allowed.length > 1 ? (
                  <div className="chat-pop-list" role="radiogroup" aria-label={COPY.label.slot}>
                    <div className="chat-pop-head">{TEXT.useSlot}</div>
                    {allowed.map((s) => (
                      <button
                        type="button"
                        role="radio"
                        aria-checked={s.name === chosen?.name}
                        className="chat-pop-opt chat-slot-opt"
                        key={s.name}
                        onClick={() => {
                          setSlot(s.name)
                          close()
                        }}
                      >
                        <span className="chat-pop-opt-t">
                          <b>{s.name}</b>
                          <span>{slotLoaded(s) ? s.model : TEXT.notLoaded}</span>
                        </span>
                        {s.name === chosen?.name ? <Icon name="ok" /> : null}
                      </button>
                    ))}
                  </div>
                ) : null}
                {chosen && onUnloadSlot && slotLoaded(chosen) ? (
                  <button
                    type="button"
                    className="chat-pop-opt chat-slot-unload"
                    onClick={() => {
                      void onUnloadSlot(chosen.name)
                      close()
                    }}
                  >
                    <Icon name="stop" />
                    <span className="chat-pop-opt-t">
                      <b>{TEXT.unloadSlot}</b>
                    </span>
                  </button>
                ) : null}
                {chosen ? (
                  <>
                    <div className="chat-pop-rule" />
                    <button
                      type="button"
                      className="chat-pop-opt chat-slot-open"
                      onClick={() => {
                        close()
                        window.location.hash = toHash(toSlot(chosen.name))
                      }}
                    >
                      <span className="chat-pop-opt-t">
                        <b>{PTEXT.openSlots}</b>
                      </span>
                      <Icon name="right" />
                    </button>
                  </>
                ) : null}
              </>
            )}
          </ComposerPopover>
        </span>
        <span className="chat-spacer" />
        {running ? (
          <>
            <IconButton icon="stop" label={COPY.action.stop} onClick={() => void onStop()} />
            <button
              type="button"
              className="chat-send chat-send-steer"
              aria-label={COPY.action.steer} data-tip={COPY.action.steer}
              disabled={!text.trim()}
              onClick={() => void steer()}
            >
              {COPY.action.steer}
            </button>
          </>
        ) : (
          <button
            type="button"
            className="chat-send"
            aria-label={COPY.action.send} data-tip={COPY.action.send}
            aria-busy={sending || undefined}
            disabled={outside || sending || !text.trim()}
            onClick={() => void send()}
          >
            <Icon name="send" />
          </button>
        )}
      </div>
    </div>
  )
}
