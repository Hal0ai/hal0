import { useState } from 'react'
import { useSettings, useSettingsUpdate } from '../../api/hooks/useSettings'
import { Select } from '../../ui'
import { isUtilitySlot } from '../../api/v2/agents'
import type { SlotLike } from '../../api/v2/types'
import { COPY } from './copy'

const AUTO = ''
const OFF = 'off'

/** Which text slot an agent's helper calls (titles, compression, tool summaries) go to. */
export function HelperSlot({ slots }: { slots: SlotLike[] }) {
  const settings = useSettings()
  const update = useSettingsUpdate()
  const [error, setError] = useState<string | undefined>()
  const saved = String((settings.data?.agents as { helper_slot?: string } | undefined)?.helper_slot ?? AUTO)
  const text = slots.filter((s) => !isUtilitySlot(s) && String(s.type ?? '').toLowerCase() === 'llm')
  const options = [
    { value: AUTO, label: String(COPY.label.helperAuto) },
    ...text.map((s) => ({ value: s.name, label: s.name })),
    { value: OFF, label: String(COPY.label.helperOff) },
  ]
  if (saved && !options.some((o) => o.value === saved)) options.push({ value: saved, label: saved })
  return (
    <div className="agents-helper-control">
      <Select
        label={String(COPY.label.helperSlot)}
        value={saved}
        options={options}
        onChange={(v) => {
          setError(undefined)
          update.mutate({ agents: { helper_slot: v } }, { onError: (e) => setError(e.message) })
        }}
      />
      {error ? <p className="agents-error" role="alert">{error}</p> : null}
    </div>
  )
}
