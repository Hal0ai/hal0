/** Every settings section, wide and phone. SHOT_ONLY filters by section name. */
import { PHONE, WIDE, open, shoot, test } from './shot'

const only = process.env.SHOT_ONLY ? new RegExp(process.env.SHOT_ONLY) : null
const SECTIONS = ['access', 'network', 'updates', 'storage', 'hardware', 'secrets', 'health', 'backup', 'about']

for (const [tag, size] of [['d', WIDE], ['p', PHONE]] as const) {
  for (const id of SECTIONS) {
    if (only && !only.test(id)) continue
    test(`settings-${tag}-${id}`, async ({ page }) => {
      await open(page, `#settings/${id}`, size)
      await shoot(page, `${id}-${tag}-built`)
    })
  }
}
