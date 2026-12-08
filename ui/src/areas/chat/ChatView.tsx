// The chat area: past conversations on one side, the open conversation and its composer on the
// other. History is shown as plain text; lane C6 mounts the run tree and the merge card at the
// marked seam once the runs kit has landed.
import './chat.css'
import { useEffect, useMemo, useState } from 'react'
import { V2, useAreaMutation, useAreaQuery, type Agent, type Grants, type SlotLike } from '../../api/v2'
import { useStartRun, useSteerRun, useStopRun } from '../../api/v2/runs'
import type { Run } from '../../api/v2/types'
import { chatSlots, useDeleteSession, useRenameSession, useSession, useSessions } from '../../api/v2/chat'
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

export function View({ route }: { route: Route }) {
  const agents = useAreaQuery<Agent[]>(['chat', 'agents'], V2.agents)
  const slots = useAreaQuery<SlotLike[]>(['chat', 'slots'], '/api/slots')
  const sessions = useSessions()
  const projects = useProjects()
  const renameSession = useRenameSession()
  const deleteSession = useDeleteSession()
  const patchGrants = useAreaMutation<{ name: string; grants: Grants }, Agent>('PATCH', (b) => V2.agentGrants(b.name), {
    invalidate: [['chat', 'agents']],
  })
  const startRun = useStartRun()
  // The messages sent in this conversation, oldest first. The last one is the run being streamed;
  // the earlier ones keep the text they ended with.
  const [sent, setSent] = useState<{ run: Run; task: string }[]>([])
  const [ended, setEnded] = useState<Record<string, string>>({})
  const liveRun = sent.length > 0 ? sent[sent.length - 1].run : null
  const stream = useChatStream(liveRun?.id ?? null)
  const steer = useSteerRun(liveRun?.id ?? '')
  const stopRun = useStopRun(liveRun?.id ?? '')

  const [groupBy, setGroupBy] = useState<GroupBy>('date')
  const [activeId, setActiveId] = useState<string | null>(route.params.id ?? null)
  const [agentName, setAgentName] = useState<string | null>(null)
  const [reachOpen, setReachOpen] = useState(false)
  const [sideOpen, setSideOpen] = useState(false)
  const open = useSession(activeId)
  const startOver = () => {
    setActiveId(null)
    setSent([])
    setEnded({})
  }

  const agentList = agents.status === 'ok' ? agents.data : []
  const agent = agentList.find((a) => a.name === agentName) ?? agentList[0] ?? null
  const slotList = slots.status === 'ok' ? slots.data : []
  const projectList = projects.status === 'ok' ? projects.data : []
  const projectNames = useMemo(() => Object.fromEntries(projectList.map((p) => [p.slug, p.name])), [projectList])
  const session = open.status === 'ok' ? open.data.session : null
  const project = projectList.find((p) => p.slug === session?.project) ?? null

  const history: ThreadItem[] =
    open.status === 'ok'
      ? open.data.turns.map((turn) => ({ turn, text: turn.text, rich: EMPTY_RICH, mode: 'rich', live: false, pendingApprovals: 0 }))
      : []
  const running = stream.status === 'streaming'
  const over = stream.status === 'done' || stream.status === 'failed'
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
  const items = [...history, ...live]

  // A finished run keeps its text, so the next message can stream into the same place.
  useEffect(() => {
    if (liveRun && over) setEnded((e) => (e[liveRun.id] === stream.text ? e : { ...e, [liveRun.id]: stream.text }))
  }, [liveRun, over, stream.text])

  if (agents.status === 'unavailable') return <Unavailable reason={agents.reason} retry={agents.retry} />

  const send = async (m: ComposerMessage) => {
    if (!agent) return
    // Once the last run is over, the next message continues its conversation.
    const continues = liveRun && over && liveRun.agent === agent.name ? liveRun.id : undefined
    // A refusal is shown under the thread (startRun.error), not thrown at the composer.
    const started = await startRun
      .run({ agent: agent.name, task: m.text, writes: false, project: project?.slug, continues })
      .catch(() => null)
    if (started) setSent((all) => [...all, { run: started, task: m.text }])
  }
  const reach = agent ? agent.grants.slots.length + agent.grants.tools.length + agent.grants.may_run.length : 0
  const title = session?.title ?? COPY.label.newChat
  const defaultSlot = agent ? chatSlots(slotList).find((s) => s.name === agent.grants.default_slot) ?? null : null

  return (
    <section className="chat">
      <aside className="chat-side" data-open={sideOpen ? 'true' : undefined}>
        <Sessions
          sessions={sessions}
          groupBy={groupBy}
          activeId={activeId}
          groupLabels={projectNames}
          onOpen={(id) => {
            startOver()
            setActiveId(id)
            setSideOpen(false)
          }}
          onNew={() => {
            startOver()
            setSideOpen(false)
          }}
          onRename={async (id, title) => void (await renameSession.run({ id, title }))}
          onDelete={async (id) => {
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
              onSteer={async (text) => void (await steer.run({ text }))}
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
