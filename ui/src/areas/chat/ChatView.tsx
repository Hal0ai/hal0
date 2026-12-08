// The chat area: past conversations on one side, the open conversation and its composer on the
// other. History is shown as plain text; lane C6 mounts the run tree and the merge card at the
// marked seam once the runs kit has landed.
import { useMemo, useState } from 'react'
import {
  V2,
  useAreaMutation,
  useAreaQuery,
  type Agent,
  type Grants,
  type SlotLike,
} from '../../api/v2'
import { chatSlots, useDeleteSession, useRenameSession, useSession, useSessions } from '../../api/v2/chat'
import type { Route } from '../../app/route'
import { Button, EmptyState, Unavailable } from '../../ui'
import { Composer, type ComposerMessage } from './Composer'
import { COPY, TEXT } from './copy'
import { useProjects } from './projects'
import { ReachDrawer } from './ReachDrawer'
import { EMPTY_RICH } from './stream'
import { Sessions, type GroupBy } from './Sessions'
import { Thread, type ThreadItem } from './Thread'

/** C6 seam: the run tree and the merge card of a delegated run mount here, beside the thread. */
function RunsSeam() {
  return null
}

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
  const sendRun = useAreaMutation<{ agent: string; slot: string; text: string; session: string | null }, unknown>(
    'POST',
    () => V2.runs,
    { invalidate: [['chat', 'session'], ['chat', 'sessions']] },
  )

  const [groupBy, setGroupBy] = useState<GroupBy>('date')
  const [activeId, setActiveId] = useState<string | null>(route.params.id ?? null)
  const [agentName, setAgentName] = useState<string | null>(null)
  const [reachOpen, setReachOpen] = useState(false)
  const open = useSession(activeId)

  const agentList = agents.status === 'ok' ? agents.data : []
  const agent = agentList.find((a) => a.name === agentName) ?? agentList[0] ?? null
  const slotList = slots.status === 'ok' ? slots.data : []
  const projectList = projects.status === 'ok' ? projects.data : []
  const projectNames = useMemo(() => Object.fromEntries(projectList.map((p) => [p.slug, p.name])), [projectList])
  const session = open.status === 'ok' ? open.data.session : null
  const project = projectList.find((p) => p.slug === session?.project) ?? null

  const items: ThreadItem[] =
    open.status === 'ok'
      ? open.data.turns.map((turn) => ({ turn, text: turn.text, rich: EMPTY_RICH, mode: 'plain', live: false, pendingApprovals: 0 }))
      : []

  if (agents.status === 'unavailable') return <Unavailable reason={agents.reason} retry={agents.retry} />

  return (
    <section className="chat">
      <Sessions
        sessions={sessions}
        groupBy={groupBy}
        activeId={activeId}
        groupLabels={projectNames}
        onOpen={setActiveId}
        onNew={() => setActiveId(null)}
        onRename={async (id, title) => void (await renameSession.run({ id, title }))}
        onDelete={async (id) => {
          await deleteSession.run({ id })
          if (id === activeId) setActiveId(null)
        }}
        onGroupBy={setGroupBy}
      />
      {items.length === 0 ? (
        <EmptyState title={TEXT.emptyThread} />
      ) : (
        <Thread
          items={items}
          projectNames={projectNames}
          onOpenGrants={(name) => {
            setAgentName(name)
            setReachOpen(true)
          }}
          onOpenRuns={() => {}}
        />
      )}
      <RunsSeam />
      {agent ? (
        <>
          <div className="chat-bar">
            <Button variant="ghost" size="sm" onClick={() => setReachOpen(true)}>
              {COPY.label.canReach}
            </Button>
          </div>
          <Composer
            agent={agent}
            agents={agentList}
            slots={chatSlots(slotList)}
            project={project}
            running={false}
            onSend={async (m: ComposerMessage) => {
              await sendRun.run({ agent: agent.name, slot: m.slot, text: m.text, session: activeId })
            }}
            onSteer={async () => {}}
            onStop={async () => {}}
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
    </section>
  )
}
