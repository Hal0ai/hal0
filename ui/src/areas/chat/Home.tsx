// The empty chat: who you are talking to, the slot behind them, and a few ways to begin.
import { Icon, IconButton, SlotPill } from '../../ui'
import type { Agent, SlotLike } from '../../api/v2'
import type { Project, Session } from '../../api/v2/types'
import { AgentMark } from '../../ui'
import { toHash } from '../../app/route'
import { COPY, STARTERS, TEXT } from './copy'

/** Slot states in which a model is resident and can answer (src/hal0/slots/watchdog.py:158). */
export const LIVE_STATES = ['ready', 'serving', 'idle', 'warming', 'loaded']

export interface HomeProps {
  agent: Agent | null
  slot: SlotLike | null
  reach: number
  onOpenReach(): void
  onOpenAgent(name: string): void
  onAsk(text: string): void | Promise<void>
  /** The project this new chat starts in: the page then greets the project, not the box. */
  project?: Project | null
  /** The files of the project folder (names). */
  files?: string[]
  /** Past chats of the project, newest first. */
  recent?: Session[]
  onOpenProject?(slug: string): void
  /** Put `@file ` in the composer. */
  onMention?(file: string): void
  onOpenSession?(id: string): void
}

export function Home({ agent, slot, reach, onOpenReach, onOpenAgent, onAsk, project = null, files = [], recent = [], onOpenProject, onMention, onOpenSession }: HomeProps) {
  if (!agent) {
    return (
      <div className="chat-home">
        <h1 className="chat-hero">{COPY.label.chat}</h1>
        <p className="chat-lede">{TEXT.noAgent}</p>
        <button type="button" className="chat-starter" onClick={() => (window.location.hash = toHash({ area: 'agents', params: {} }))}>
          <span className="chat-starter-q">{COPY.label.manageAgents}</span>
        </button>
      </div>
    )
  }
  // An outside agent chats from its own terminal: its mark shows, its slot and starters do not.
  const outside = agent.kind !== 'hermes-profile'
  const off = outside || !slot || !LIVE_STATES.includes(slot.state)
  return (
    <div className="chat-home">
      {project ? (
        <div className="chat-pcrumb">
          <Icon name="folder" />
          {project.name}
        </div>
      ) : null}
      <h1 className="chat-hero">{project ? `${COPY.label.newChatIn} ${project.name}` : `What should ${agent.name} do?`}</h1>
      <p className="chat-lede" title={outside ? undefined : project?.instructions || agent.instructions || undefined}>
        {outside ? TEXT.outsideHome : project?.instructions || agent.instructions || TEXT.lede}
      </p>
      <div className="chat-board">
        <div className="chat-board-row">
          <span className="chat-jack">
            <AgentMark name={agent.name} />
            <span>{agent.name}</span>
          </span>
          <span className="chat-cord" aria-hidden="true" />
          {outside ? (
            <span className="chat-later">{COPY.label.later}</span>
          ) : slot ? (
            <span className="chat-sjack" data-off={off ? 'true' : undefined}>
              <span className="chat-sock" />
              <SlotPill slot={slot.name} kind="model" off={off} />
            </span>
          ) : (
            <span className="chat-sjack" data-off="true">
              <span className="chat-sock" />
              {TEXT.noAgentSlot}
            </span>
          )}
        </div>
        {!outside && slot?.model ? <div className="chat-board-model">{slot.model}</div> : null}
        <div className="chat-board-actions">
          {project ? (
            <>
              <button type="button" className="chat-reachbtn" data-tip={COPY.tip.folderChip} onClick={() => onOpenProject?.(project.slug)}>
                <Icon name="folder" />
                <span className="chat-path">{project.path}</span>
              </button>
              <span className="chat-reachbtn" data-tip={COPY.tip.filesCount}>
                <Icon name="file" />
                <span className="chat-reachbtn-n">{files.length}</span>
              </span>
            </>
          ) : null}
          <button type="button" className="chat-reachbtn" data-tip={COPY.tip.reachCount} onClick={onOpenReach}>
            <Icon name="link" />
            <span className="chat-reachbtn-n">{reach}</span>
          </button>
          <IconButton icon="edit" label={COPY.label.manageAgents} onClick={() => onOpenAgent(agent.name)} />
        </div>
      </div>
      <div className="chat-starters" role="group" aria-label={COPY.label.starters} hidden={outside}>
        {project
          ? [
              ...files.slice(0, 2).map((f) => (
                <button key={`f-${f}`} type="button" className="chat-starter" disabled={off} onClick={() => onMention?.(f)}>
                  <span className="chat-starter-q">{`${COPY.action.askAbout} ${f}`}</span>
                  <span className="chat-starter-s">{`@${f}`}</span>
                </button>
              )),
              ...recent.slice(0, 2).map((r) => (
                <button key={`r-${r.id}`} type="button" className="chat-starter" onClick={() => onOpenSession?.(r.id)}>
                  <span className="chat-starter-q">{`${COPY.action.continueChat}: ${r.title}`}</span>
                  <span className="chat-starter-s">{r.agent}</span>
                </button>
              )),
            ]
          : null}
        {project && (files.length > 0 || recent.length > 0) ? null : STARTERS.map((s) => (
          <button key={s.ask} type="button" className="chat-starter" disabled={off} onClick={() => void onAsk(s.ask)}>
            <span className="chat-starter-q">{s.ask}</span>
            <span className="chat-starter-s">{s.note}</span>
          </button>
        ))}
      </div>
    </div>
  )
}
