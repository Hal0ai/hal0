import { useState } from 'react'
import { useSettings, useSettingsNetworkEdit } from '../../../api/hooks/useSettings'
import { useMdnsAdvertise, useServices } from '../../../api/hooks/useServices'
import { Card, ConfirmModal, Field, Switch, TextInput } from '../../../ui'
import { ApplyMark, useApplyClass } from '../apply-class'
import { COPY, text } from '../copy'
import { Row } from '../Row'
import { useSetting } from '../pending'

/** An absolute http or https address, or nothing. */
export const isPublicUrl = (v: string): boolean => {
  const s = v.trim()
  if (s === '') return true
  try {
    const u = new URL(s)
    return u.protocol === 'http:' || u.protocol === 'https:'
  } catch {
    return false
  }
}

/** A change of address that moves the box off the origin this session is on. */
const cutsSession = (v: string): boolean => {
  const s = v.trim()
  if (s === '') return false
  try {
    return new URL(s).origin !== window.location.origin
  } catch {
    return false
  }
}

const splitOrigins = (v: string): string[] =>
  v
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)

/** Network: the address people reach the box on, the origins it trusts, and its name. */
export function Network() {
  const settings = useSettings()
  const edit = useSettingsNetworkEdit()
  const mdns = useMdnsAdvertise()
  const services = useServices()
  const urlClass = useApplyClass('network.public_url')
  const originsClass = useApplyClass('network.extra_origins')

  const net = (settings.data?.network ?? {}) as { public_url?: string | null; extra_origins?: string[] }
  const savedUrl = net.public_url ?? ''
  const savedOrigins = (net.extra_origins ?? []).join(', ')

  const [urlError, setUrlError] = useState<string | null>(null)
  const [askUrl, setAskUrl] = useState<string | null>(null)
  // What is being typed. A field is written to the box when the person leaves it
  // or presses Enter, never on each key: a half-typed address is not an address.
  const [urlDraft, setUrlDraft] = useState<string | null>(null)
  const [originsDraft, setOriginsDraft] = useState<string | null>(null)

  const url = useSetting<string>(
    {
      key: 'network.public_url',
      section: COPY.label.network,
      label: COPY.label.publicUrl,
      saved: savedUrl,
      applyClass: urlClass.applyClass,
      service: urlClass.service,
    },
    async (v) => {
      await edit.mutateAsync({ public_url: v.trim() === '' ? null : v.trim() })
    },
  )

  const origins = useSetting<string>(
    {
      key: 'network.extra_origins',
      section: COPY.label.network,
      label: COPY.label.origins,
      saved: savedOrigins,
      applyClass: originsClass.applyClass,
      service: originsClass.service,
    },
    async (v) => {
      const next = splitOrigins(v)
      const before = splitOrigins(savedOrigins)
      await edit.mutateAsync({
        add_origins: next.filter((o) => !before.includes(o)),
        remove_origins: before.filter((o) => !next.includes(o)),
      })
    },
  )

  const mdnsOff = services.mdns ? !services.mdns.available : false
  const advertise = services.mdns?.base_advertised ?? false
  const localName = useSetting<boolean>(
    {
      key: 'network.local_name',
      section: COPY.label.network,
      label: COPY.label.localName,
      saved: advertise,
      applyClass: 'now',
    },
    async (v) => {
      await mdns.mutateAsync(v)
    },
  )

  return (
    <>
      <Card title={COPY.label.publicUrl}>
        <Row
          id="se-public_url"
          label={text('pubRow')}
          desc={COPY.tip.publicUrl}
          mark={<ApplyMark info={urlClass} />}
        >
          <Field label={COPY.label.publicUrl} error={urlError ?? url.error ?? undefined}>
            <TextInput
              value={urlDraft ?? url.value}
              mono
              invalid={urlError !== null}
              label={COPY.label.publicUrl}
              onChange={(v) => {
                setUrlDraft(v)
                setUrlError(null)
              }}
              onCommit={() => {
                if (urlDraft === null) return
                if (!isPublicUrl(urlDraft)) {
                  setUrlError(text('invalidUrl'))
                  return
                }
                const v = urlDraft
                if (v.trim() === url.value.trim()) {
                  setUrlDraft(null)
                  return
                }
                if (cutsSession(v)) {
                  setAskUrl(v)
                  return
                }
                void url.set(v).then((ok) => ok && setUrlDraft(null))
              }}
            />
          </Field>
        </Row>
      </Card>

      <Card title={COPY.label.localName}>
        <Row id="se-local_name" label={text('nameRow')} desc={mdnsOff ? text('nameUnavailable') : COPY.tip.localName}>
          <Switch
            checked={localName.value}
            label={text('nameRow')}
            disabled={mdnsOff}
            pending={localName.busy}
            onChange={(next) => void localName.set(next)}
          />
        </Row>
      </Card>

      <Card title={COPY.label.origins}>
        <Row
          id="se-origins"
          label={text('originsRow')}
          desc={COPY.tip.origins}
          mark={<ApplyMark info={originsClass} />}
        >
          <Field label={COPY.label.origins} error={origins.error ?? undefined}>
            <TextInput
              value={originsDraft ?? origins.value}
              mono
              label={COPY.label.origins}
              onChange={setOriginsDraft}
              onCommit={() => {
                if (originsDraft === null) return
                const v = originsDraft
                if (splitOrigins(v).join(', ') === splitOrigins(origins.value).join(', ')) {
                  setOriginsDraft(null)
                  return
                }
                void origins.set(v).then((ok) => ok && setOriginsDraft(null))
              }}
            />
          </Field>
        </Row>
      </Card>

      <ConfirmModal
        title={text('touchSessionTitle')}
        open={askUrl !== null}
        onClose={() => setAskUrl(null)}
        onConfirm={async () => {
          if (askUrl === null) return
          const ok = await url.set(askUrl)
          setAskUrl(null)
          if (ok) setUrlDraft(null)
        }}
        confirmLabel={COPY.action.save}
      >
        <p>{text('touchSession')}</p>
      </ConfirmModal>
    </>
  )
}
