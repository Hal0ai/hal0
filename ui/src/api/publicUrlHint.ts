// What the dashboard says in place of a link hal0 would not build. `GET /api/config/urls` returns
// `openwebui` / `comfyui` as "" with `openwebui_reason` / `comfyui_reason` set to this value when
// the dashboard was reached through a reverse proxy and no address is declared for the app: the
// proxy's :3001 / :8188 is not the app (src/hal0/api/routes/config.py, PROXY_NEEDS_PUBLIC_URL).
//
// The address is a hal0.toml [network] setting (`openwebui_public_url` / `comfyui_public_url`,
// #4185), edited on Settings ▸ Network, so the hint sends the operator to a page that can store
// it. It used to name HAL0_<APP>_PUBLIC_URL in /etc/hal0/api.env, which no dashboard page writes.

export const PROXY_NEEDS_PUBLIC_URL = 'proxy_needs_public_url'

/** Where the address is set: the Settings ▸ Network page (`#settings/<section>` routing). */
export const PUBLIC_URL_SETTINGS_HASH = '#settings/network'

const APP_NAME = { OPENWEBUI: 'Open WebUI', COMFYUI: 'ComfyUI' } as const

/** The hint shown in place of the link. */
export const publicUrlHint = (app: keyof typeof APP_NAME) =>
  `Set the ${APP_NAME[app]} address in Settings → Network`
