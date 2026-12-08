// The composer: what to say, to whom, on which slot, and what to attach.
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent as ReactClipboardEvent,
  type DragEvent,
  type KeyboardEvent,
} from 'react'
import { canSee, chatSlots } from '../../api/v2/chat'
import type { Agent, Project, SlotLike } from '../../api/v2/types'
import { Button, Icon, IconButton, Menu } from '../../ui'
import { ProjectPicker } from './ProjectPicker'
import { COPY, TEXT } from './copy'

export interface ComposerMessage {
  text: string
  slot: string
  image?: File
  files: string[]
}

export interface ComposerProps {
  agent: Agent
  agents: Agent[]
  slots: SlotLike[]
  project: Project | null
  running: boolean
  /** The files of the project folder, the ones a message may mention. */
  files?: string[]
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
}

const MENTION = /@([\w./-]*)$/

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
}: ComposerProps) {
  const [text, setText] = useState('')
  const [slot, setSlot] = useState(agent.grants.default_slot)
  const [image, setImage] = useState<File | null>(null)
  const [filesMentioned, setFilesMentioned] = useState<string[]>([])
  const [sending, setSending] = useState(false)
  const [refusal, setRefusal] = useState<string | null>(null)
  const [mention, setMention] = useState<{ query: string; at: number } | null>(null)
  const [preview, setPreview] = useState<string | null>(null)
  const area = useRef<HTMLTextAreaElement>(null)
  const fileInput = useRef<HTMLInputElement>(null)

  // "Ask about <file>" on the project home puts the mention in the box.
  const prefillN = prefill?.n
  useEffect(() => {
    if (!prefill || prefill.n === 0) return
    setText(prefill.text)
    setFilesMentioned((m) => (m.includes(prefill.text.trim().slice(1)) ? m : [...m, prefill.text.trim().slice(1)]))
    area.current?.focus()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefillN])

  // The slots this agent may use: the chat slots its grants name.
  const allowed = useMemo(
    () => chatSlots(slots).filter((s) => agent.grants.slots.includes(s.name)),
    [slots, agent.grants.slots],
  )
  const chosen = allowed.find((s) => s.name === slot) ?? allowed[0]

  // Another agent starts on its own slot.
  useEffect(() => {
    setSlot(agent.grants.default_slot)
  }, [agent.name, agent.grants.default_slot])

  // The preview of the attached image, when the browser can make one.
  useEffect(() => {
    if (!image || typeof URL.createObjectURL !== 'function') {
      setPreview(null)
      return
    }
    const url = URL.createObjectURL(image)
    setPreview(url)
    return () => URL.revokeObjectURL(url)
  }, [image])

  const refusals = (file: File) => {
    if (!file.type.startsWith('image/')) return TEXT.fileRefused
    if (chosen && !canSee(chosen)) return TEXT.imageRefused
    return null
  }

  const attach = (file: File | undefined) => {
    if (!file) return
    const why = refusals(file)
    if (why) {
      setRefusal(why)
      return
    }
    setRefusal(null)
    setImage(file)
  }

  const send = async () => {
    const body = text.trim()
    if (!body || sending) return
    setSending(true)
    try {
      await onSend({ text: body, slot: chosen?.name ?? '', image: image ?? undefined, files: filesMentioned })
      setText('')
      setImage(null)
      setFilesMentioned([])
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

  const onChange = (e: ChangeEvent<HTMLTextAreaElement>) => {
    const value = e.target.value
    setText(value)
    const caret = e.target.selectionStart || value.length
    const head = value.slice(0, caret)
    const m = MENTION.exec(head)
    setMention(m ? { query: m[1], at: caret - m[1].length - 1 } : null)
  }

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      if (running) void steer()
      else void send()
    }
  }

  const pickMention = (name: string) => {
    const el = area.current
    const caret = el?.selectionStart ?? text.length
    const next = `${text.slice(0, mention?.at ?? caret)}@${name} ${text.slice(caret)}`
    setText(next)
    setFilesMentioned((f) => (f.includes(name) ? f : [...f, name]))
    setMention(null)
  }

  const onPaste = (e: ReactClipboardEvent<HTMLTextAreaElement>) => {
    const list = e.clipboardData?.items
    const items = list ? Array.from(list as ArrayLike<DataTransferItem>) : []
    const picture = items.find((i) => i.type.startsWith('image/'))
    const file = picture?.getAsFile()
    if (file) {
      e.preventDefault()
      attach(file)
    }
  }

  const onDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault()
    const file = e.dataTransfer?.files?.[0]
    if (file) attach(file)
  }

  const candidates = mention ? files.filter((f) => f.toLowerCase().includes(mention.query.toLowerCase())).slice(0, 8) : []

  return (
    <div className="chat-composer" onDrop={onDrop} onDragOver={(e) => e.preventDefault()}>
      {image ? (
        <div className="chat-attach-row">
          {preview ? <img className="chat-attach-thumb" src={preview} alt={image.name} /> : null}
          <span className="chat-attach-name">{image.name}</span>
          <IconButton icon="close" label={COPY.action.close} onClick={() => setImage(null)} />
        </div>
      ) : null}
      {candidates.length > 0 ? (
        <ul className="chat-mentions">
          {candidates.map((f) => (
            <li key={f}>
              <button type="button" className="chat-mention" onClick={() => pickMention(f)}>
                {f}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      <textarea
        ref={area}
        className="chat-input"
        value={text}
        rows={1}
        aria-label={COPY.label.message}
        placeholder={`${COPY.label.message} ${agent.name}`}
        onChange={onChange}
        onKeyDown={onKeyDown}
        onPaste={onPaste}
      />
      {refusal ? (
        <p className="chat-refusal" role="alert">
          {refusal}
        </p>
      ) : null}
      <div className="chat-composer-row">
        <input
          ref={fileInput}
          type="file"
          accept="image/*"
          className="chat-file-input"
          onChange={(e) => attach(e.target.files?.[0])}
        />
        <IconButton icon="clip" label={COPY.label.attach} onClick={() => fileInput.current?.click()} />
        <Menu
          label={COPY.label.switchAgent}
          trigger={
            <button type="button" className="chat-pick chat-pick-agent">
              {`${COPY.label.to} ${agent.name}`}
            </button>
          }
          items={agents.map((a) => ({
            key: a.name,
            label: a.name,
            onSelect: () => onSwitchAgent(a.name),
          }))}
        />
        <Menu
          label={COPY.label.slot}
          trigger={
            <button type="button" className="chat-pick chat-pick-slot">
              {`${COPY.label.slotWord} ${chosen?.name ?? COPY.label.nothing}`}
            </button>
          }
          items={allowed.map((s) => ({
            key: s.name,
            label: s.name,
            onSelect: () => setSlot(s.name),
          }))}
        />
        {onPickProject ? (
          <ProjectPicker project={project} projects={projects} inChat={inChat} onPick={onPickProject} onNewProject={() => onNewProject?.()} />
        ) : project ? (
          <span className="chat-pchip" data-on="true">
            <Icon name="folder" />
            {project.name}
          </span>
        ) : null}
        <span className="chat-spacer" />
        {running ? (
          <>
            <Button variant="ghost" size="sm" icon="stop" onClick={() => void onStop()}>
              {COPY.action.stop}
            </Button>
            <button type="button" className="chat-send" aria-label={COPY.action.steer} disabled={!text.trim()} onClick={() => void steer()}>
              <Icon name="send" />
            </button>
          </>
        ) : (
          <button type="button" className="chat-send" aria-label={COPY.action.send} aria-busy={sending || undefined} disabled={sending || !text.trim()} onClick={() => void send()}>
            <Icon name="send" />
          </button>
        )}
      </div>
    </div>
  )
}
