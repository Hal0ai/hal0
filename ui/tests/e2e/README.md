# hal0 2.0 end-to-end specs (Playwright)

Specs live in `specs/`, one per area plus `shell.spec.ts`. They import `test` and `expect` from `fixtures/v2Mock.ts`,
which serves the 2.0 routes from `src/mocks/v2` and fails a test on any console error or warning, page error, or request
that leaves the dev server's origin.

```bash
npx playwright test --workers=2               # all specs against the Vite dev server, mock data
npx playwright test tests/e2e/specs/shell.spec.ts
HAL0_E2E_LIVE=1 npx playwright test           # live mode: the dev-server proxy reaches a real hal0-api
```

Helpers: `helpers/viewports.ts` (`forEachViewport` runs a body at 1440x900 and 390x844), `helpers/lists.ts`
(`expectAlignedList(page, id)`, `expectNoSidewaysScroll`), `helpers/text.ts` (`expectCleanText`).
`list-coverage.test.ts` (a vitest file) fails when a `ListGrid id` in source is not checked by some spec.

Playwright is a heavy job: run it with `--workers=2`, one run at a time. The suite asserts DOM and computed style; there are no image baselines.

## Running in the Playwright container

When the host has no browsers installed, run the suite in Microsoft's image. The tag must match the `@playwright/test`
version in `package-lock.json`; run as the host user with a writable `HOME`:

```bash
PW="$(node -p "require('./package-lock.json').packages['node_modules/@playwright/test'].version")"
docker run --rm --network host -u "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD":/work -w /work \
  "mcr.microsoft.com/playwright:v${PW}-noble" \
  npx playwright test --reporter=line
```
