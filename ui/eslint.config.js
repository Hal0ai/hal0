// hal0-ui ESLint flat config.
//
// The installed toolchain has no TypeScript parser, so `.ts`/`.tsx` are checked by `npm run typecheck`
// (strict tsc, undefined identifiers included) and by the source lints under src/ui/__tests__ (tokens,
// lists, copy, inline style, dangerouslySetInnerHTML). ESLint covers the plain JavaScript that remains.
import globals from 'globals'

export default [
  { ignores: ['dist/**', 'node_modules/**', 'tests/**', 'playwright-report/**', '**/*.ts', '**/*.tsx'] },
  {
    files: ['**/*.{js,mjs,jsx}'],
    languageOptions: {
      ecmaVersion: 'latest',
      sourceType: 'module',
      parserOptions: { ecmaFeatures: { jsx: true } },
      globals: { ...globals.browser, ...globals.node },
    },
    rules: {
      'no-undef': 'error',
      'no-restricted-syntax': [
        'error',
        { selector: 'JSXAttribute[name.name="dangerouslySetInnerHTML"]', message: 'Render elements, not HTML strings.' },
      ],
    },
  },
]
