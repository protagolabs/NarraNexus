// @vitest-environment node
/**
 * @file_name: no-regex-lookbehind.test.ts
 * @description: Shipped sources have no regex lookbehind, which WebKit before 16.4 cannot parse.
 *
 * The rule lives in eslint.config.js. CI reports lint without failing on it, so
 * this test runs the rule on every shipped file that has the characters at all.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { ESLint } from 'eslint';
import { describe, expect, it } from 'vitest';

const ROOT = resolve(__dirname, '../..');
const eslint = new ESLint({ cwd: ROOT });

async function lookbehinds(code: string, filePath: string): Promise<number[]> {
  const [result] = await eslint.lintText(code, { filePath });
  return result.messages.filter((m) => m.message.includes('lookbehind')).map((m) => m.line);
}

describe('regex lookbehind', () => {
  it.each([
    'export const a = /(?<!x)y/;',
    'export const a = /(?<=x)y/u;',
    "export const a = new RegExp('(?<!x)y');",
    "export const a = RegExp('b' + '(?<=x)y', 'g');",
    'export const a = (b: string) => new RegExp(`(?<=${b})y`);',
  ])('is refused in shipped code: %s', async (code) => {
    expect(await lookbehinds(code, join(ROOT, 'src/lib/probe.ts'))).toEqual([1]);
    expect(await lookbehinds(code, join(ROOT, 'packages/sdk/src/probe.ts'))).toEqual([1]);
  });

  it('leaves named groups, plain strings and tests alone', async () => {
    const allowed = "export const a = /(?<year>x)(?=y)(?!z)/;\nexport const b = 'write (?<!x) here';";
    expect(await lookbehinds(allowed, join(ROOT, 'src/lib/probe.ts'))).toEqual([]);
    expect(await lookbehinds('export const a = /(?<!x)y/;', join(ROOT, 'src/lib/__tests__/probe.test.ts'))).toEqual([]);
  });

  it('is absent from every shipped source file', async () => {
    const files = ['src', ...readdirSync(join(ROOT, 'packages')).map((name) => `packages/${name}/src`)]
      .flatMap((dir) => readdirSync(join(ROOT, dir), { recursive: true, encoding: 'utf8' }).map((name) => join(ROOT, dir, name)))
      .filter((file) => /\.tsx?$/.test(file));
    expect(files.length).toBeGreaterThan(300);
    const offenders: string[] = [];
    for (const file of files) {
      const code = readFileSync(file, 'utf8');
      if (!/\(\?<[=!]/.test(code)) continue;
      offenders.push(...(await lookbehinds(code, file)).map((line) => `${file}:${line}`));
    }
    expect(offenders).toEqual([]);
  });
});
