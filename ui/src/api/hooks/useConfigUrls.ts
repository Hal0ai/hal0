// hal0 v3 dashboard — service URL discovery hook.
//
// Wraps GET /api/config/urls (src/hal0/api/routes/config.py). The backend
// derives reachable hostnames from the request host, so the dashboard never
// hardcodes where sibling services live — the same links work on localhost,
// a raw LAN IP, an mDNS `hal0.local` name, or a custom reverse-proxy domain.
//
// Per-service `*_enabled` flags say whether to advertise a link at all:
//   - openwebui: false on a host with the unit down; otherwise points at
//     the declared address ([network].openwebui_public_url, Settings ▸ Network)
//     or the default http://<host>:3001 fallback.
//   - hermes:    false unless [network].hermes_public_url is set — the dashboard
//     binds loopback-only (127.0.0.1:9119), so there's no host:port fallback.

import { useQuery } from '@tanstack/react-query'
import { apiGet } from '../client'
import { ENDPOINTS } from '../endpoints'

export interface ConfigUrls {
  api: string
  openwebui: string
  openwebui_enabled: boolean
  // Why `openwebui` is "" : 'proxy_needs_public_url' when the dashboard was reached through a
  // reverse proxy and [network].openwebui_public_url is not set (the proxy's :3001 is not Open WebUI).
  // "" whenever the link is set. Absent from an older hal0.
  openwebui_reason?: string
  /** Direct LAN-IP fallback when the name based link may not resolve. */
  openwebui_ip?: string
  hermes: string
  hermes_enabled: boolean
  // ComfyUI's own web UI. Defaults to http://<host>:8188 (the request host and ComfyUI's port);
  // a reverse-proxy deploy sets [network].comfyui_public_url to a clean HTTPS hostname so the link
  // isn't blocked as mixed content.
  comfyui: string
  // True only when `comfyui` is the URL the operator declared ([network].comfyui_public_url), which
  // answers wherever they declared it for. False for the derived http://<host>:8188. Absent from
  // an older hal0.
  comfyui_public?: boolean
  // True while ComfyUI binds the LAN ([network].comfyui_listen = "lan", the default), so the
  // derived http://<host>:8188 answers from other machines too. False under "loopback", where it
  // answers on the box itself only. Absent from an older hal0 (which was always loopback).
  comfyui_lan?: boolean
  // 'proxy_needs_public_url' when `comfyui` is "" for the same reason as `openwebui_reason`
  // ([network].comfyui_public_url unset behind a proxy). "" whenever the link is set. Absent from an
  // older hal0.
  comfyui_reason?: string
  /** Direct LAN-IP fallback when the name based link may not resolve. */
  comfyui_ip?: string
  // Where each declared address came from (#4185): 'setting' for hal0.toml
  // [network].<app>_public_url, 'env' for HAL0_<APP>_PUBLIC_URL in api.env (read only while the
  // setting is empty), '' when none is declared. Settings ▸ Network shows 'env' under the empty
  // field, so a link the page did not set explains itself. Absent from an older hal0.
  openwebui_source?: PublicUrlSource
  comfyui_source?: PublicUrlSource
  hermes_source?: PublicUrlSource
}

export type PublicUrlSource = '' | 'setting' | 'env'

export const CONFIG_URLS_KEY = ['config', 'urls'] as const

export function useConfigUrls() {
  return useQuery({
    queryKey: CONFIG_URLS_KEY,
    queryFn: () => apiGet<ConfigUrls>(ENDPOINTS.configUrls),
    // Hostnames/ports only change on a redeploy or a Settings ▸ Network save (which invalidates
    // this key) — cache generously so the sidebar widget doesn't refetch on every mount.
    staleTime: 60_000,
  })
}
