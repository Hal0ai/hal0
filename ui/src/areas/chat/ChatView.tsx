// The chat area: past conversations on one side, the open conversation and its composer on the
// other. History is shown as plain text; lane C6 mounts the run tree and the merge card at the
// marked seam once the runs kit has landed.
import './chat.css'
import './sessions.css'
import { useEffect, useMemo, useState } from 'react'
import { V2, useAreaMutation, useAreaQuery, type AreaQuery, type Agent, type Grants, type SlotLike } from '../../api/v2'
import { useAutoApprove } from './useAutoApprove'
import { useRunTree, useStartRun, useSteerRun, useStopRun } from '../../api/v2/runs'
import type { Run, Session } from '../../api/v2/types'
import { chatSlots, useDeleteSession, useRenameSession, useSession, useSessions } from '../../api/v2/chat'
import { usePatchAgentGrants } from '../../api/v2/agents'
import { toActivityRuns, toAgentGrants } from '../../app/links'
import { toHash, type Route } from '../../app/route'
import { AgentMark, Icon, IconButton, Menu } from '../../ui'
import { AgentInfoContext, reachOf, slotLoaded } from './agentInfo'
import { Composer, type ComposerMessage } from './Composer'
import { Hal0Error } from '../../api/client'
import { COPY, TEXT } from './copy'
import { Home } from './Home'
import { NoAgent } from './NoAgent'
import { agentMenuItems } from './agentMenu'
import { ProjectCrumb } from './ProjectCrumb'
import { ProjectDrawer } from './ProjectDrawer'
import { ProjectModal, type ProjectForm } from './ProjectModal'
import { dropProjectMeta, setProjectMeta } from './projectMeta'
import { useCreateProject, useDeleteProject, useProjectFiles, useProjects, useSaveProject } from './projects'
import { setProject as setSessionProject, usePrefs } from './sessionPrefs'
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

/** The conversations of this page session, a cache in front of the box's sessions (`/api/chat/sessions`), so a visit to another area keeps a chat that is still streaming. A refresh drops it and the box answers instead (#4501). */
let kept: {
  convos: Convo[]
  curId: string | null
  ended: Record<string, string>
} = { convos: [], curId: null, ended: {} }

/** Forget the kept conversations (tests start from none). */
export function resetKeptChats(): void {
  kept = { convos: [], curId: null, ended: {} }
}

export function View({ route }: { route: Route }) {
  const agents = useAreaQuery<Agent[]>(['chat', 'agents'], V2.agents)
  const slots = useAreaQuery<SlotLike[]>(['chat', 'slots'], '/api/slots')
  const sessions = useSessions()
  const projects = useProjects()
  const prefs = usePrefs()
  const createProject = useCreateProject()
  const saveProject = useSaveProject()
  const deleteProject = useDeleteProject()
  const renameSession = useRenameSession()
  const deleteSession = useDeleteSession()
  const patchGrants = usePatchAgentGrants()
  const startRun = useStartRun()
  // The conversations begun in this page session. The box keeps every conversation; these are the ones whose
  // runs this page is still following.
  // Each holds the messages sent, oldest first; the last one is the run being streamed, the earlier ones
  // keep the text they ended with.
  const [convos, setConvos] = useState<Convo[]>(kept.convos)
  const [queued, setQueued] = useState<string | null>(null)
  // The message that has left the composer while the box makes a run of it: the thread says so at once.
  const [sendingText, setSendingText] = useState<string | null>(null)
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
  const streamOver = stream.status === 'done' || stream.status === 'failed'
  const liveTree = useRunTree(liveRun?.id ?? '', {
    refetchMs: (data) => {
      if (streamOver) return false
      const state = stream.run?.state ?? data?.state ?? liveRun?.state ?? null
      return state === 'queued' || state === 'queued-for-swap' ? 2000 : false
    },
  })
  // Kept in memory only: a reload turns it off.
  const [autoApprove, setAutoApprove] = useState(false)
  useAutoApprove(liveRun?.id ?? null, autoApprove, liveRun?.agent)
  const steerRun = useSteerRun(liveRun?.id ?? '')
  const unloadSlot = useAreaMutation('POST', (name: string) => `/api/slots/${encodeURIComponent(name)}/unload`, {
    invalidate: [['chat', 'slots']],
  })
  // The notes sent to a run that was still working, shown under the answer as "You steered".
  const [steered, setSteered] = useState<{ runId: string; text: string }[]>([])

  const [groupBy, setGroupBy] = useState<GroupBy>('date')
  const [activeId, setActiveId] = useState<string | null>(route.params.id ?? null)
  // The open conversation is named in the address, so a refresh finds it again: a chat begun here by its
  // first run (`run:<id>`, which the box resolves to Hermes's session), one opened from the list by its id.
  const openConvo = convos.find((c) => c.id === curId)
  const addressId = openConvo ? `run:${openConvo.sent[0].run.id}` : curId === null ? activeId : curId
  useEffect(() => {
    if (route.area !== 'chat') return
    const next = toHash({ area: 'chat', params: addressId ? { id: addressId } : {} })
    if (window.location.hash !== next) window.history.replaceState(null, '', next)
  }, [addressId, route.area])
  const [agentName, setAgentName] = useState<string | null>(null)
  const [reachOpen, setReachOpen] = useState(false)
  const [sideOpen, setSideOpen] = useState(false)
  const open = useSession(activeId)
  // The project a new conversation starts in, when it was begun from a project group.
  const [newProject, setNewProject] = useState<string | null>(null)
  // The project panel (a slug), and the project form: null is closed, 'new' makes one, a slug edits it.
  const [drawerSlug, setDrawerSlug] = useState<string | null>(null)
  const [formFor, setFormFor] = useState<'new' | string | null>(null)
  // The composer shows "Ask about <file>" text a new `n` at a time.
  const [prefill, setPrefill] = useState<{ text: string; n: number }>({
    text: '',
    n: 0,
  })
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
  const openId = curId ?? activeId
  const curConvo = convos.find((c) => c.id === curId)
  // A chat moved to another project (or out of one) in this browser wins over what it was begun with.
  const projectSlug = openId
    ? openId in prefs.project
      ? prefs.project[openId] || null
      : curConvo
        ? curConvo.project
        : (session?.project ?? null)
    : newProject
  const project = projectList.find((p) => p.slug === projectSlug) ?? null
  const projectFiles = useProjectFiles(project?.slug)
  const drawerFiles = useProjectFiles(drawerSlug)
  const fileInfos = projectFiles.status === 'ok' ? projectFiles.data.files : []
  const fileNames = projectFiles.status === 'ok' ? projectFiles.data.files.map((f) => f.path) : []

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
      ? open.data.turns.map((turn) => ({
          turn,
          text: turn.text,
          rich: turn.rich ? { ...EMPTY_RICH, ...turn.rich } : EMPTY_RICH,
          mode: 'rich',
          live: false,
          pendingApprovals: 0,
        }))
      : []
  // A run that was started is live until it ends, also before its first event: a message sent then waits for it.
  const over = stream.status === 'done' || stream.status === 'failed'
  const running = liveRun !== null && !over
  const live: ThreadItem[] = sent
    .filter(({ run }) => !history.some((i) => i.turn.run_id === run.id))
    .flatMap(({ run, task }): ThreadItem[] => {
      const current = run.id === liveRun?.id
      const text = current ? stream.text : (ended[run.id] ?? '')
      return [
        {
          turn: { id: `ask-${run.id}`, role: 'user', text: task },
          text: task,
          rich: EMPTY_RICH,
          mode: 'rich',
          live: false,
          pendingApprovals: 0,
        },
        {
          turn: {
            id: `live-${run.id}`,
            role: 'agent',
            text,
            agent: run.agent,
            slot: run.slot,
            run_id: run.id,
          },
          text,
          rich: current ? stream.rich : EMPTY_RICH,
          mode: current ? stream.mode : 'rich',
          live: current && running,
          pendingApprovals: current ? stream.rich.approvals.filter((a) => a.state === 'pending').length : 0,
          status: current
            ? {
                runState: stream.run?.state ?? (liveTree.status === 'ok' ? liveTree.data.state : null) ?? run.state ?? null,
                streamStatus: stream.status,
                startedAt: run.started_at,
                queueReason:
                  (liveTree.status === 'ok' ? liveTree.data.queue_reason : undefined) ??
                  stream.run?.queue_reason ??
                  run.queue_reason,
                onStop: async () => stopRun.stop(),
              }
            : null,
        },
      ]
    })
  const waiting: ThreadItem[] =
    queued !== null
      ? [
          {
            turn: { id: 'ask-queued', role: 'user', text: queued },
            text: queued,
            rich: EMPTY_RICH,
            mode: 'rich',
            live: false,
            pendingApprovals: 0,
          },
        ]
      : []
  const sendingItems: ThreadItem[] =
    sendingText !== null
      ? [
          { turn: { id: 'ask-sending', role: 'user', text: sendingText }, text: sendingText, rich: EMPTY_RICH, mode: 'rich', live: false, pendingApprovals: 0 },
          {
            turn: { id: 'reply-sending', role: 'agent', text: '', agent: agent?.name },
            text: '',
            rich: EMPTY_RICH,
            mode: 'rich',
            live: false,
            pendingApprovals: 0,
            status: { runState: null, streamStatus: 'idle', sending: true },
          },
        ]
      : []
  const items = [...history, ...live, ...waiting, ...sendingItems]

  // A finished run keeps its text, so the next message can stream into the same place.
  useEffect(() => {
    if (liveRun && over) setEnded((e) => (e[liveRun.id] === stream.text ? e : { ...e, [liveRun.id]: stream.text }))
  }, [liveRun, over, stream.text])

  const send = async (m: ComposerMessage) => {
    if (!agent) return
    // Once the last run is over, the next message continues its conversation.
    const continues = liveRun && over && liveRun.agent === agent.name ? liveRun.id : undefined
    // A refusal is shown under the thread (startRun.error), not thrown at the composer.
    setSendingText(m.text)
    const started = await startRun
      .run({
        agent: agent.name,
        task: m.text,
        writes: false,
        project: project?.slug,
        continues,
        // The slot is sent only when it is not the agent's own: the route checks the grant.
        slot: m.slot && m.slot !== agent.grants.default_slot ? m.slot : undefined,
        files: m.files.length > 0 && project ? m.files : undefined,
      })
      .catch(() => null)
    if (!started) {
      setSendingText(null)
      return
    }
    // The answer of the run before is kept as it stands, whatever the stream has done since.
    if (liveRun) setEnded((e) => (e[liveRun.id] ? e : { ...e, [liveRun.id]: stream.text }))
    const turn = { run: started, task: m.text }
    if (curId) setConvos((all) => all.map((c) => (c.id === curId ? { ...c, sent: [...c.sent, turn] } : c)))
    else {
      const id = `local-${started.id}`
      setConvos((all) => [
        ...all,
        {
          id,
          title: m.text,
          agent: started.agent,
          project: project?.slug ?? null,
          sent: [turn],
        },
      ])
      setCurId(id)
    }
    setSendingText(null)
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

  // A chat is moved to a project (or out of one) from the composer or the crumb.
  const moveChat = (slug: string | null) => {
    if (openId) {
      setSessionProject(openId, slug ?? '')
      if (curConvo) setConvos((all) => all.map((c) => (c.id === openId ? { ...c, project: slug } : c)))
    } else {
      setNewProject(slug)
      const pa = projectList.find((p) => p.slug === slug)?.default_agent
      if (pa && agentList.some((a) => a.name === pa)) setAgentName(pa)
    }
  }
  const newChatIn = (slug: string) => {
    startOver()
    setNewProject(slug)
    const pa = projectList.find((p) => p.slug === slug)?.default_agent
    if (pa && agentList.some((a) => a.name === pa)) setAgentName(pa)
    setSideOpen(false)
  }
  const rowsOf = (slug: string) =>
    listed.status === 'ok' ? listed.data.filter((s) => (s.id in prefs.project ? prefs.project[s.id] : (s.project ?? '')) === slug) : []
  const submitProject = async (form: ProjectForm) => {
    const meta = {
      name: form.name,
      default_agent: form.default_agent,
      instructions: form.instructions,
    }
    if (formFor === 'new') {
      const made = await createProject.run({ path: form.path })
      setProjectMeta(made.slug, meta)
      setFormFor(null)
      if (made.slug) {
        setDrawerSlug(null)
        moveChat(made.slug)
      }
    } else if (formFor) {
      setProjectMeta(formFor, meta)
      setFormFor(null)
    }
  }
  const removeProject = async ({ slug, keep_chats }: { slug: string; keep_chats: boolean }) => {
    const rows = rowsOf(slug)
    try {
      await deleteProject.run({ slug })
    } catch (e) {
      // The box refuses while a run in the project is unfinished; say why, under the dialog.
      if (e instanceof Hal0Error && e.code === 'project.runs_live') throw new Error(String(COPY.text.projectRunsLive))
      throw e
    }
    // Chats are kept in this browser, so what happens to them is done here.
    for (const r of rows) {
      if (keep_chats) setSessionProject(r.id, '')
      else if (convos.some((c) => c.id === r.id)) {
        setConvos((all) => all.filter((c) => c.id !== r.id))
        if (r.id === curId) setCurId(null)
      } else await deleteSession.run({ id: r.id }).catch(() => undefined)
    }
    if (keep_chats) setConvos((all) => all.map((c) => (c.project === slug ? { ...c, project: null } : c)))
    dropProjectMeta(slug)
    if (newProject === slug) setNewProject(null)
    setDrawerSlug(null)
  }
  const drawerProject = projectList.find((p) => p.slug === drawerSlug) ?? null
  const formProject = formFor && formFor !== 'new' ? (projectList.find((p) => p.slug === formFor) ?? null) : null

  if (agents.status === 'unavailable') {
    return (
      <section className="chat">
        <div className="chat-main">
          <div className="chat-scroll">
            <div className="chat-col">
              <NoAgent kind="failed" reason={agents.reason} retry={agents.retry} />
            </div>
          </div>
        </div>
      </section>
    )
  }

  const reach = agent ? reachOf(agent) : 0
  const title = session?.title ?? COPY.label.newChat
  const defaultSlot = agent ? (chatSlots(slotList).find((s) => s.name === agent.grants.default_slot) ?? null) : null

  return (
    <section className="chat">
      <aside className="chat-side" data-open={sideOpen ? 'true' : undefined}>
        <Sessions
          sessions={listed}
          projects={projectList}
          onClose={() => setSideOpen(false)}
          onNewChatIn={newChatIn}
          onOpenProject={(slug) => setDrawerSlug(slug)}
          onEditProject={(slug) => setFormFor(slug)}
          onNewProject={() => setFormFor('new')}
          onDeleteProject={(slug) => setDrawerSlug(slug)}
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
                  <AgentMark name={agent.name} variant="tile" />
                  <span className="chat-agsw-name">{agent.name}</span>
                  <Icon name="down" />
                </button>
              }
              className="chat-mpop"
              start
              title={TEXT.talkTo}
              items={agentMenuItems(agentList, slotList, agent.name, setAgentName)}
            />
          ) : null}
          {project ? (
            <ProjectCrumb
              project={project}
              inChat={openId !== null}
              onNewChat={() => newChatIn(project.slug)}
              onEdit={() => setFormFor(project.slug)}
              onDetails={() => setDrawerSlug(project.slug)}
              onReach={() => setReachOpen(true)}
              onRemoveChat={() => moveChat(null)}
            />
          ) : null}
          <span className="chat-title">{title}</span>
          <span className="chat-spacer" />
          {agent ? (
            <button type="button" className="chat-reachbtn" data-tip={COPY.tip.reachCount} onClick={() => setReachOpen(true)}>
              <Icon name="map" />
              <span className="chat-reachbtn-label">{COPY.label.canReach}</span>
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
                onAsk={(text) =>
                  send({
                    text,
                    files: [],
                    slot: defaultSlot?.name ?? agent?.grants.default_slot ?? '',
                  })
                }
                project={project}
                files={fileNames}
                recent={project ? rowsOf(project.slug).slice(0, 2) : []}
                onOpenProject={(slug) => setDrawerSlug(slug)}
                onMention={(f) => setPrefill((p) => ({ text: `@${f} `, n: p.n + 1 }))}
                onOpenSession={(id) => {
                  if (convos.some((c) => c.id === id)) {
                    setActiveId(null)
                    setCurId(id)
                  } else {
                    setCurId(null)
                    setActiveId(id)
                  }
                }}
              />
            ) : (
              <AgentInfoContext.Provider
                value={{
                  agents: agentList,
                  slots: slotList,
                  onReach: (name) => {
                    setAgentName(name)
                    setReachOpen(true)
                  },
                  onEdit: (name) => {
                    window.location.hash = toHash(toAgentGrants(name))
                  },
                }}
              >
                <Thread
                  items={items}
                  projectNames={projectNames}
                  onOpenGrants={(name) => {
                    window.location.hash = toHash(toAgentGrants(name))
                  }}
                  onOpenRuns={() => {
                    window.location.hash = toHash(toActivityRuns())
                  }}
                />
              </AgentInfoContext.Provider>
            )}
            {queued !== null ? (
              <div className="chat-steered">
                <div className="chat-steered-row">
                  <b>{TEXT.queued}</b>
                  <span>{queued}</span>
                </div>
              </div>
            ) : null}
            {liveRun && steered.some((x) => x.runId === liveRun.id) ? (
              <div className="chat-steered">
                {steered
                  .filter((x) => x.runId === liveRun.id)
                  .map((x, i) => (
                    <div className="chat-steered-row" key={`${x.runId}-${i}`}>
                      <b>{TEXT.steered}</b>
                      <span>{x.text}</span>
                    </div>
                  ))}
              </div>
            ) : null}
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
              projects={projectList}
              inChat={openId !== null}
              onPickProject={moveChat}
              onNewProject={() => setFormFor('new')}
              files={fileInfos}
              prefill={prefill}
              running={running}
              autoApprove={{ on: autoApprove, onChange: setAutoApprove }}
              onSend={send}
              onSteer={async (text) => {
                // A run that is still working takes the note now; a finished one gets it as the next message.
                if (liveRun && running) {
                  const done = await steerRun.run({ text }).then(
                    () => true,
                    () => false,
                  )
                  if (done) setSteered((all) => [...all, { runId: liveRun.id, text }])
                } else setQueued(text)
              }}
              onUnloadSlot={async (name) => void (await unloadSlot.run(name))}
              onStop={async () => stopRun.stop()}
              onSwitchAgent={setAgentName}
            />
            <ReachDrawer
              agent={agent}
              agents={agentList}
              slots={chatSlots(slotList)}
              project={project}
              open={reachOpen}
              onOpenAgents={(name) => {
                window.location.hash = toHash(toAgentGrants(name))
              }}
              onClose={() => setReachOpen(false)}
              onPatchGrants={async (grants) => void (await patchGrants.run({ name: agent.name, grants }))}
            />
          </>
        ) : null}
      </div>
      {drawerProject && agent ? (
        <ProjectDrawer
          project={drawerProject}
          agents={agentList}
          sessions={rowsOf(drawerProject.slug)}
          slots={slotList}
          leadSlot={agent.grants.default_slot}
          open
          files={drawerFiles.status === 'ok' ? drawerFiles.data.files : []}
          filesTruncated={drawerFiles.status === 'ok' ? drawerFiles.data.truncated : false}
          onClose={() => setDrawerSlug(null)}
          onEdit={(p) => setFormFor(p.slug)}
          onDelete={removeProject}
          onChange={async (patch) => void (await saveProject.run({ ...drawerProject, ...patch }))}
        />
      ) : null}
      {formFor && (formFor === 'new' || formProject) ? (
        <ProjectModal project={formProject} agents={agentList} onSave={submitProject} onClose={() => setFormFor(null)} />
      ) : null}
    </section>
  )
}
