// What a project is: the agent that works in it, where its folder is, what it tells the agent,
// the tag its memories carry and how many conversations it holds.
import type { Agent, Project, Session } from '../../api/v2/types'
import { AgentMark, KeyValue } from '../../ui'
import { COPY } from './copy'
import { TagChip } from './TagChip'

export interface ProjectHomeProps {
  project: Project
  agents: Agent[]
  sessions: Session[]
}

export function ProjectHome({ project, agents, sessions }: ProjectHomeProps) {
  const agent = agents.find((a) => a.name === project.default_agent)
  const count = sessions.filter((s) => s.project === project.slug).length
  return (
    <KeyValue
      rows={[
        {
          label: COPY.label.defaultAgent,
          value: agent ? <AgentMark name={agent.name} /> : project.default_agent,
          tip: agent?.name,
        },
        { label: COPY.label.folder, value: <span className="chat-path">{project.path}</span>, tip: project.path },
        { label: COPY.label.instructions, value: project.instructions || COPY.label.nothing },
        {
          label: COPY.label.memory,
          value: <TagChip tag={`project:${project.slug}`} names={{ [project.slug]: project.name }} />,
        },
        { label: COPY.label.conversations, value: String(count) },
      ]}
    />
  )
}
