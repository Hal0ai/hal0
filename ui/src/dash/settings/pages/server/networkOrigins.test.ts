// #2382 — the pure half of the Settings ▸ Network panel.

import { describe, expect, it } from 'vitest'
import { NAV_GROUPS, VALID_IDS } from '../../SettingsNav.jsx'
import {
  APP_URL_FIELDS,
  appUrlSourceNote,
  networkFormDirty,
  networkFormsEqual,
  networkEditBody,
  networkFormFromSettings,
  networkSaveError,
  parseOriginLines,
} from './networkOrigins.js'

describe('network origins form', () => {
  it('reads a box with no [network] section as empty', () => {
    const empty = { publicUrl: '', origins: '', openwebuiUrl: '', comfyuiUrl: '', hermesUrl: '' }
    expect(networkFormFromSettings({ security: {} })).toEqual(empty)
    expect(networkFormFromSettings(null)).toEqual(empty)
  })

  it('sends nothing when the form matches the live section', () => {
    const live = { network: { public_url: 'https://hal0.example.com', extra_origins: ['http://box.lan:8080', 'https://b.example'] } }
    const form = networkFormFromSettings(live)
    expect(networkEditBody(form, live)).toBeNull()
    expect(networkFormDirty(form, live)).toBe(false)
  })

  it('sends origins as a diff, never the whole list', () => {
    const live = { network: { public_url: null, extra_origins: ['http://a:1', 'https://b'] } }
    // b removed, c added, a untouched: an origin someone else added to the
    // list on disk since this page loaded is not in the body, so it stays.
    expect(networkEditBody({ publicUrl: '', origins: 'http://a:1\n\n https://c ' }, live)).toEqual({
      add_origins: ['https://c'],
      remove_origins: ['https://b'],
    })
    expect(parseOriginLines('')).toEqual([])
  })

  it('sets public_url, or clears it with null', () => {
    const live = { network: { public_url: 'https://old.example', extra_origins: [] } }
    expect(networkEditBody({ publicUrl: ' https://new.example ', origins: '' }, live)).toEqual({ public_url: 'https://new.example' })
    expect(networkEditBody({ publicUrl: '  ', origins: '' }, live)).toEqual({ public_url: null })
  })

  it('marks an edit dirty', () => {
    const live = { network: { public_url: null, extra_origins: [] } }
    expect(networkFormDirty({ publicUrl: 'https://x', origins: '' }, live)).toBe(true)
    expect(networkFormDirty({ publicUrl: '', origins: 'http://a:1' }, live)).toBe(true)
  })

  it('surfaces the per-field validation reason', () => {
    const err = Object.assign(new Error('hal0 config failed schema validation'), {
      details: { 'network.extra_origins': "Value error, origin 'https://x/p' must be scheme://host[:port] only" },
    })
    expect(networkSaveError(err)).toBe("origin 'https://x/p' must be scheme://host[:port] only")
    expect(networkSaveError(new Error('boom'))).toBe('boom')
  })

  it('compares forms by normalised content', () => {
    expect(networkFormsEqual({ publicUrl: ' https://x ', origins: 'a\n\nb' }, { publicUrl: 'https://x', origins: 'a, b' })).toBe(true)
    expect(networkFormsEqual({ publicUrl: '', origins: 'a' }, { publicUrl: '', origins: 'a\nb' })).toBe(false)
  })
})

// #4185 — the companion apps' addresses behind a reverse proxy live in the same section.
describe('network app links form', () => {
  const live = {
    network: {
      public_url: 'https://hal0.example.com',
      extra_origins: ['http://box.lan:8080'],
      openwebui_public_url: 'https://chat.example.com',
      comfyui_public_url: null,
    },
  }

  it('names the three [network] keys the server accepts, each with a form field', () => {
    expect(APP_URL_FIELDS.map((f) => f.key)).toEqual(['openwebui_public_url', 'comfyui_public_url', 'hermes_public_url'])
    const seeded: Record<string, string> = networkFormFromSettings({
      network: Object.fromEntries(APP_URL_FIELDS.map((f) => [f.key, `https://${f.form}.example.com`])),
    })
    for (const f of APP_URL_FIELDS) expect(seeded[f.form]).toBe(`https://${f.form}.example.com`)
  })

  it('seeds each field from its key, empty when unset or absent', () => {
    const form = networkFormFromSettings(live)
    expect(form.openwebuiUrl).toBe('https://chat.example.com')
    expect(form.comfyuiUrl).toBe('')
    expect(form.hermesUrl).toBe('')
    expect(networkEditBody(form, live)).toBeNull()
    expect(networkFormDirty(form, live)).toBe(false)
  })

  it('sends only the address that changed, and clears one with null', () => {
    const form = networkFormFromSettings(live)
    expect(networkEditBody({ ...form, comfyuiUrl: ' https://comfyui.example.com ' }, live)).toEqual({
      comfyui_public_url: 'https://comfyui.example.com',
    })
    expect(networkEditBody({ ...form, openwebuiUrl: '  ' }, live)).toEqual({ openwebui_public_url: null })
    expect(networkEditBody({ ...form, hermesUrl: 'https://hermes.example.com', openwebuiUrl: '' }, live)).toEqual({
      openwebui_public_url: null,
      hermes_public_url: 'https://hermes.example.com',
    })
  })

  it('marks an address edit dirty and compares it trimmed', () => {
    const form = networkFormFromSettings(live)
    expect(networkFormDirty({ ...form, hermesUrl: 'https://hermes.example.com' }, live)).toBe(true)
    expect(networkFormsEqual({ ...form, openwebuiUrl: ' https://chat.example.com ' }, form)).toBe(true)
    expect(networkFormsEqual({ ...form, openwebuiUrl: 'https://talk.example.com' }, form)).toBe(false)
  })

  it('says under the field when the link still comes from api.env', () => {
    const [openwebui, comfyui, hermes] = APP_URL_FIELDS
    const urls = {
      openwebui: 'https://old-chat.example.com',
      openwebui_source: 'env',
      comfyui: 'https://comfyui.example.com',
      comfyui_source: 'setting',
      hermes: '',
      hermes_source: '',
    }
    expect(appUrlSourceNote(openwebui, urls)).toBe(
      'Currently from HAL0_OPENWEBUI_PUBLIC_URL in api.env: https://old-chat.example.com. An address saved here replaces it.',
    )
    // The setting holds the address, or nothing is declared: the field speaks for itself.
    expect(appUrlSourceNote(comfyui, urls)).toBeNull()
    expect(appUrlSourceNote(hermes, urls)).toBeNull()
  })

  it('says nothing before the links load, or on a hal0 that sends no source', () => {
    for (const f of APP_URL_FIELDS) {
      expect(appUrlSourceNote(f, undefined)).toBeNull()
      expect(appUrlSourceNote(f, { openwebui: 'http://hal0.example:3001', comfyui: '', hermes: '' })).toBeNull()
    }
  })

  it('names each app\'s own variable', () => {
    expect(APP_URL_FIELDS.map((f) => [f.app, f.env])).toEqual([
      ['openwebui', 'HAL0_OPENWEBUI_PUBLIC_URL'],
      ['comfyui', 'HAL0_COMFYUI_PUBLIC_URL'],
      ['hermes', 'HAL0_HERMES_PUBLIC_URL'],
    ])
  })

  it('surfaces the server reason for a refused address', () => {
    const err = Object.assign(new Error('hal0 config failed schema validation'), {
      details: { 'network.openwebui_public_url': "Value error, openwebui_public_url 'chat.example.com' must start with http:// or https://" },
    })
    expect(networkSaveError(err)).toBe("openwebui_public_url 'chat.example.com' must start with http:// or https://")
  })
})

describe('Settings ▸ Network route', () => {
  it('is its own page in the GENERAL group, not a panel on Security', () => {
    const general = NAV_GROUPS.find((g: any) => g.title === 'GENERAL')
    expect(general?.items.map((i: any) => i.id)).toEqual(['overview', 'security', 'network', 'doctor'])
    expect(VALID_IDS).toContain('network')
  })
})
