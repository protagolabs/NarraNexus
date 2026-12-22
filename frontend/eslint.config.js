import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

// Dashboard v2 security (TDR-4 + security M-2): dashboard renders
// user-supplied text (events.final_output, bus_messages.content,
// session sender names). React's default text interpolation is safe;
// dangerouslySetInnerHTML is not. Ban it project-wide — we have no
// legitimate use case that offsets the XSS risk.
const noRawHtml = {
  selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
  message:
    "dangerouslySetInnerHTML is banned (Dashboard v2 security). " +
    "Use JSX text interpolation; React auto-escapes.",
}

// The desktop app runs on the system WebKit from macOS 12.0, and WebKit before
// 16.4 throws a SyntaxError on a lookbehind. At module scope that takes the whole
// chunk down, and neither the build nor jsdom notices.
const LOOKBEHIND = String.raw`/\(\?<[=!]/`
const noLookbehind = [
  `Literal[regex.pattern=${LOOKBEHIND}]`,
  `:matches(NewExpression, CallExpression)[callee.name='RegExp'] Literal[value=${LOOKBEHIND}]`,
  `:matches(NewExpression, CallExpression)[callee.name='RegExp'] TemplateElement[value.cooked=${LOOKBEHIND}]`,
].map((selector) => ({
  selector,
  message: 'Regex lookbehind breaks WebKit before 16.4 (macOS 12). Match the preceding character instead.',
}))

export default defineConfig([
  // `**/dist` (not just the root `dist`) so `npm run build:packages`'s build output under
  // `packages/*/dist` is ignored too — those are bundled/typegen artifacts, not source, and
  // a work tree with packages already built otherwise fails `npm run lint` non-deterministically
  // depending on build order (M-6, 2026-09 plugin-platform review).
  globalIgnores(['dist', '**/dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    rules: {
      'no-restricted-syntax': ['error', noRawHtml],
    },
  },
  {
    files: ['src/**/*.{ts,tsx}', 'packages/*/src/**/*.{ts,tsx}'],
    ignores: ['**/__tests__/**', '**/*.test.{ts,tsx}'],
    rules: {
      'no-restricted-syntax': ['error', noRawHtml, ...noLookbehind],
    },
  },
])
