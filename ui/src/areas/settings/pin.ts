// What the Install version field accepts. The shapes are the updater's own
// (src/hal0/release/policy.py _PREVIEW, _FINAL, _NIGHTLY and updater.py _LEGACY_NIGHTLY_VERSION_RE):
// X.Y.Z, X.Y.Z-(alpha|beta|rc).N and X.Y.Z-nightly.<8 or 14 digits>, with no leading "v".
const VERSION = /^\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.(?:0|[1-9]\d*)|-nightly\.(?:\d{8}|\d{14}))?$/

export type PinProblem = 'malformed' | 'installed' | null

/** Why a typed version cannot be installed, or null when it can be tried. The box does not list releases to check against. */
export function pinProblem(typed: string, installed: string | undefined): PinProblem {
  const v = typed.trim()
  if (v === '') return null
  if (!VERSION.test(v)) return 'malformed'
  return installed !== undefined && v === installed ? 'installed' : null
}

/** A component's wanted version without its trailing "(pins <digest>)" detail, which stays in the tooltip. */
export const wantedVersion = (pinned: string) => pinned.replace(/\s*\(pins [^)]*\)\s*$/, '')
