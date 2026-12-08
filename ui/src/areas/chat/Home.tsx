// The empty chat: who you are talking to, the slot behind them, and a few ways to begin.
import { AgentMark, Icon, laneOf } from '../../ui'
import type { Agent, SlotLike } from '../../api/v2'
import type { Project, Session } from '../../api/v2/types'
import { toHash } from '../../app/route'
import { NoAgent } from './NoAgent'
import { COPY, LEDE, STARTERS, TEXT } from './copy'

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
  if (!agent) return <NoAgent kind="empty" />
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
        {outside ? TEXT.outsideHome : project?.instructions || agent.instructions || LEDE}
      </p>
      <div className="chat-board">
        <div className="chat-board-row">
          <span className="chat-jack">
            <AgentMark name={agent.name} variant="tile" />
            <span>{agent.name}</span>
          </span>
          <span className="chat-cord" data-cut={off ? 'true' : undefined} aria-hidden="true" />
          {outside ? (
            <span className="chat-later">{COPY.label.later}</span>
          ) : slot ? (
            <span className="chat-sjack" data-lane={laneOf(slot.name)} data-off={off ? 'true' : undefined} data-tip={`hal0/${slot.name}`}>
              <span className="chat-sock" />
              {slot.name}
            </span>
          ) : (
            <span className="chat-sjack" data-off="true">
              <span className="chat-sock" />
              {TEXT.noAgentSlot}
            </span>
          )}
          {!outside && slot?.model ? <span className="chat-board-model">{slot.model}</span> : null}
        </div>
        <div className="chat-board-actions">
          {project ? (
            <>
              <button type="button" className="chat-mb" data-tip={COPY.tip.folderChip} onClick={() => onOpenProject?.(project.slug)}>
                <Icon name="folder" />
                <span className="chat-path">{project.path}</span>
              </button>
              <span className="chat-mb" data-tip={COPY.tip.filesCount}>
                <Icon name="file" />
                {files.length}
              </span>
            </>
          ) : null}
          <button type="button" className="chat-mb" data-tip={COPY.tip.reachCount} onClick={onOpenReach}>
            <Icon name="map" />
            {reach}
          </button>
          <button type="button" className="chat-mb" data-icon-only="true" aria-label={COPY.label.manageAgents} data-tip={COPY.label.manageAgents} onClick={() => onOpenAgent(agent.name)}>
            <Icon name="edit" />
          </button>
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
