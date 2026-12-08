// The chat area: past conversations on one side, the open conversation and its composer on the
// other. History is shown as plain text; lane C6 mounts the run tree and the merge card at the
// marked seam once the runs kit has landed.
import './chat.css'
import { useEffect, useMemo, useState } from 'react'
import { V2, useAreaMutation, useAreaQuery, type AreaQuery, type Agent, type Grants, type SlotLike } from '../../api/v2'
import { useStartRun, useStopRun } from '../../api/v2/runs'
import type { Run, Session } from '../../api/v2/types'
import { chatSlots, useDeleteSession, useRenameSession, useSession, useSessions } from '../../api/v2/chat'
import { usePatchAgentGrants } from '../../api/v2/agents'
import { toAgentGrants } from '../../app/links'
import { toHash, type Route } from '../../app/route'
import { AgentMark, Icon, IconButton, Menu, Unavailable } from '../../ui'
import { Composer, type ComposerMessage } from './Composer'
import { COPY, TEXT } from './copy'
import { Home } from './Home'
import { useProjects } from './projects'
import { ReachDrawer } from './ReachDrawer'
import { EMPTY_RICH, useChatStream } from './stream'
import { Sessions, type GroupBy } from './Sessions'
import { Thread, type ThreadItem } from './Thread'

/** A conversation of this page session: the messages sent in it and the run each one started. */
interface Convo {
  id: string
  title: string
  agent: string
  project: string | null
  sent: { run: Run; task: string }[]
}

/** The conversations of this page session, kept across a visit to another area (the box stores none yet, #4501). */
let kept: { convos: Convo[]; curId: string | null; ended: Record<string, string> } = { convos: [], curId: null, ended: {} }

/** Forget the kept conversations (tests start from none). */
export function resetKeptChats(): void {
  kept = { convos: [], curId: null, ended: {} }
}

export function View({ route }: { route: Route }) {
  const agents = useAreaQuery<Agent[]>(['chat', 'agents'], V2.agents)
  const slots = useAreaQuery<SlotLike[]>(['chat', 'slots'], '/api/slots')
  const sessions = useSessions()
  const projects = useProjects()
  const renameSession = useRenameSession()
  const deleteSession = useDeleteSession()
  const patchGrants = usePatchAgentGrants()
  const startRun = useStartRun()
  // The conversations of this page session, kept here because the chat sessions route is not on the box.
  // Each holds the messages sent, oldest first; the last one is the run being streamed, the earlier ones
  // keep the text they ended with.
  const [convos, setConvos] = useState<Convo[]>(kept.convos)
  const [queued, setQueued] = useState<string | null>(null)
  const [curId, setCurId] = useState<string | null>(kept.curId)
  const [ended, setEnded] = useState<Record<string, string>>(kept.ended)
  // Leaving the area unmounts this view; what was said stays here, so coming back finds the conversation.
  useEffect(() => {
    kept = { convos, curId, ended }
  }, [convos, curId, ended])
  const sent = convos.find((c) => c.id === curId)?.sent ?? []
  const liveRun = sent.length > 0 ? sent[sent.length - 1].run : null
  const stream = useChatStream(liveRun?.id ?? null)
  const stopRun = useStopRun(liveRun?.id ?? '')

  const [groupBy, setGroupBy] = useState<GroupBy>('date')
  const [activeId, setActiveId] = useState<string | null>(route.params.id ?? null)
  const [agentName, setAgentName] = useState<string | null>(null)
  const [reachOpen, setReachOpen] = useState(false)
  const [sideOpen, setSideOpen] = useState(false)
  const open = useSession(activeId)
  // The project a new conversation starts in, when it was begun from a project group.
  const [newProject, setNewProject] = useState<string | null>(null)
  const startOver = () => {
    setActiveId(null)
    setCurId(null)
    setNewProject(null)
  }

  const agentList = agents.status === 'ok' ? agents.data : []
  const agent = agentList.find((a) => a.name === agentName) ?? agentList[0] ?? null
  const slotList = slots.status === 'ok' ? slots.data : []
  const projectList = projects.status === 'ok' ? projects.data : []
  const projectNames = useMemo(() => Object.fromEntries(projectList.map((p) => [p.slug, p.name])), [projectList])
  const session = open.status === 'ok' ? open.data.session : null
  const project = projectList.find((p) => p.slug === (session?.project ?? newProject)) ?? null

  const localRows: Session[] = convos.map((c) => ({
    id: c.id,
    title: c.title,
    agent: c.agent,
    project: c.project,
    updated_at: new Date().toISOString(),
  }))
  const listed: AreaQuery<Session[]> =
    sessions.status === 'ok'
      ? { status: 'ok', data: [...localRows, ...sessions.data] }
      : sessions.status === 'unavailable'
        ? { status: 'ok', data: localRows }
        : sessions

  const history: ThreadItem[] =
    open.status === 'ok'
      ? open.data.turns.map((turn) => ({ turn, text: turn.text, rich: EMPTY_RICH, mode: 'rich', live: false, pendingApprovals: 0 }))
      : []
  // A run that was started is live until it ends, also before its first event: a message sent then waits for it.
  const over = stream.status === 'done' || stream.status === 'failed'
  const running = liveRun !== null && !over
  const live: ThreadItem[] = sent
    .filter(({ run }) => !history.some((i) => i.turn.run_id === run.id))
    .flatMap(({ run, task }): ThreadItem[] => {
      const current = run.id === liveRun?.id
      const text = current ? stream.text : ended[run.id] ?? ''
      return [
        { turn: { id: `ask-${run.id}`, role: 'user', text: task }, text: task, rich: EMPTY_RICH, mode: 'rich', live: false, pendingApprovals: 0 },
        {
          turn: { id: `live-${run.id}`, role: 'agent', text, agent: run.agent, slot: run.slot, run_id: run.id },
          text,
          rich: current ? stream.rich : EMPTY_RICH,
          mode: current ? stream.mode : 'rich',
          live: current && running,
          pendingApprovals: current ? stream.rich.approvals.filter((a) => a.state === 'pending').length : 0,
        },
      ]
    })
  const waiting: ThreadItem[] =
    queued !== null
      ? [{ turn: { id: 'ask-queued', role: 'user', text: queued }, text: queued, rich: EMPTY_RICH, mode: 'rich', live: false, pendingApprovals: 0 }]
      : []
  const items = [...history, ...live, ...waiting]

  // A finished run keeps its text, so the next message can stream into the same place.
  useEffect(() => {
    if (liveRun && over) setEnded((e) => (e[liveRun.id] === stream.text ? e : { ...e, [liveRun.id]: stream.text }))
  }, [liveRun, over, stream.text])

  const send = async (m: ComposerMessage) => {
    if (!agent) return
    // Once the last run is over, the next message continues its conversation.
    const continues = liveRun && over && liveRun.agent === agent.name ? liveRun.id : undefined
    // A refusal is shown under the thread (startRun.error), not thrown at the composer.
    const started = await startRun
      .run({ agent: agent.name, task: m.text, writes: false, project: project?.slug, continues })
      .catch(() => null)
    if (!started) return
    // The answer of the run before is kept as it stands, whatever the stream has done since.
    if (liveRun) setEnded((e) => (e[liveRun.id] ? e : { ...e, [liveRun.id]: stream.text }))
    const turn = { run: started, task: m.text }
    if (curId) setConvos((all) => all.map((c) => (c.id === curId ? { ...c, sent: [...c.sent, turn] } : c)))
    else {
      const id = `local-${started.id}`
      setConvos((all) => [...all, { id, title: m.text, agent: started.agent, project: project?.slug ?? null, sent: [turn] }])
      setCurId(id)
    }
  }
  // A message sent while an answer is still coming waits for it, then continues the conversation.
  useEffect(() => {
    if (queued !== null && over && agent) {
      const text = queued
      setQueued(null)
      void send({ text, files: [], slot: '' })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queued, over])

  if (agents.status === 'unavailable') return <Unavailable reason={agents.reason} retry={agents.retry} />

  const reach = agent ? agent.grants.slots.length + agent.grants.tools.length + agent.grants.may_run.length : 0
  const title = session?.title ?? COPY.label.newChat
  const defaultSlot = agent ? chatSlots(slotList).find((s) => s.name === agent.grants.default_slot) ?? null : null

  return (
    <section className="chat">
      <aside className="chat-side" data-open={sideOpen ? 'true' : undefined}>
        <Sessions
          sessions={listed}
          projects={projectList}
          onClose={() => setSideOpen(false)}
          onNewChatIn={(slug) => {
            startOver()
            setNewProject(slug)
            const pa = projectList.find((p) => p.slug === slug)?.default_agent
            if (pa && agentList.some((a) => a.name === pa)) setAgentName(pa)
            setSideOpen(false)
          }}
          activeId={curId ?? activeId}
          groupBy={groupBy}
          groupLabels={projectNames}
          onOpen={(id) => {
            if (convos.some((c) => c.id === id)) {
              setActiveId(null)
              setCurId(id)
            } else {
              setCurId(null)
              setActiveId(id)
            }
            setSideOpen(false)
          }}
          onNew={() => {
            startOver()
            setSideOpen(false)
          }}
          onRename={async (id, title) => {
            if (convos.some((c) => c.id === id)) setConvos((all) => all.map((c) => (c.id === id ? { ...c, title } : c)))
            else await renameSession.run({ id, title })
          }}
          onDelete={async (id) => {
            if (convos.some((c) => c.id === id)) {
              setConvos((all) => all.filter((c) => c.id !== id))
              if (id === curId) setCurId(null)
              return
            }
            await deleteSession.run({ id })
            if (id === activeId) startOver()
          }}
          onGroupBy={setGroupBy}
        />
      </aside>
      <div className="chat-main">
        <header className="chat-head">
          <span className="chat-menu">
            <IconButton icon="menu" label={COPY.label.conversations} onClick={() => setSideOpen((o) => !o)} />
          </span>
          {agent ? (
            <Menu
              label={COPY.label.switchAgent}
              trigger={
                <button type="button" className="chat-agsw">
                  <AgentMark name={agent.name} />
                  <span className="chat-agsw-name">{agent.name}</span>
                  <Icon name="down" />
                </button>
              }
              items={agentList.map((a) => ({ key: a.name, label: a.name, onSelect: () => setAgentName(a.name) }))}
            />
          ) : null}
          {project ? (
            <>
              <span className="chat-projtop" data-tip={project.name}>
                <Icon name="folder" />
                {project.name}
              </span>
              <span className="chat-slash" aria-hidden="true">
                /
              </span>
            </>
          ) : null}
          <span className="chat-title">{title}</span>
          <span className="chat-spacer" />
          {agent ? (
            <button type="button" className="chat-reachbtn" data-tip={COPY.tip.reachCount} onClick={() => setReachOpen(true)}>
              <Icon name="link" />
              {COPY.label.canReach}
              <span className="chat-reachbtn-n">{reach}</span>
            </button>
          ) : null}
          <IconButton icon="plus" label={COPY.label.newChat} onClick={() => startOver()} />
        </header>
        <div className="chat-scroll">
          <div className="chat-col">
            {items.length === 0 ? (
              <Home
                agent={agent}
                slot={defaultSlot}
                reach={reach}
                onOpenReach={() => setReachOpen(true)}
                onOpenAgent={(name) => {
                  window.location.hash = toHash(toAgentGrants(name))
                }}
                onAsk={(text) => send({ text, files: [], slot: defaultSlot?.name ?? agent?.grants.default_slot ?? '' })}
              />
            ) : (
              <Thread
                items={items}
                projectNames={projectNames}
                onOpenGrants={(name) => {
                  window.location.hash = toHash(toAgentGrants(name))
                }}
                onOpenRuns={() => {}}
              />
            )}
            {startRun.error ? (
              <p className="chat-error" role="alert">
                {startRun.error}
              </p>
            ) : null}
          </div>
        </div>
        {agent ? (
          <>
            <Composer
              agent={agent}
              agents={agentList}
              slots={chatSlots(slotList)}
              project={project}
              running={running}
              onSend={send}
              onSteer={async (text) => setQueued(text)}
              onStop={async () => stopRun.stop()}
              onSwitchAgent={setAgentName}
            />
            <ReachDrawer
              agent={agent}
              slots={chatSlots(slotList)}
              project={project}
              open={reachOpen}
              onClose={() => setReachOpen(false)}
              onPatchGrants={async (grants) => void (await patchGrants.run({ name: agent.name, grants }))}
            />
          </>
        ) : null}
      </div>
    </section>
  )
}
