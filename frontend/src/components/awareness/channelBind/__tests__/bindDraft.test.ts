/**
 * @file_name: bindDraft.test.ts
 * @description: Which chat drafts are bind commands, which are blocked, and which are ordinary chat.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

import { classifyBindDraft } from '../bindDraft';

// Shared with tests/narramessenger_module/test_matrix_bind_service.py.
const cases = JSON.parse(
  readFileSync(resolve(__dirname, '../../../../../../tests/narramessenger_module/bind_link_cases.json'), 'utf-8'),
) as { valid: [string, string][]; invalid: string[] };

const LINK = 'https://api.netmind.chat/AbCd12/setup-guide/auto.md';
const OFFICIAL = `Please read ${LINK} and follow the instructions to bind the agent to Narra.`;
// Built only from words the bind commands use themselves.
const SECOND_INSTRUCTIONS = ['Read my instructions.', 'Please use the link.', 'Follow this agent.', 'Bind my agent.'];
const NOT_ALONE = { kind: 'blocked', reason: 'notAlone' };
const UNRECOGNIZED = { kind: 'blocked', reason: 'unrecognized' };

describe('classifyBindDraft', () => {
  it.each(cases.valid)('binds %s', (text, url) => {
    expect(classifyBindDraft(text, false)).toEqual({ kind: 'bind', url, host: new URL(url).host });
  });

  it.each(cases.invalid)('blocks %s', (text) => {
    expect(classifyBindDraft(text, false)).toEqual(UNRECOGNIZED);
  });

  it.each([
    ['zero-width character', LINK.replace('setup', 'se\u200btup')],
    ['Markdown escapes', LINK.replace('-guide', '\\-guide').replace('api.', 'api\\.')],
    ['fullwidth scheme separator', LINK.replace('://', '\uff1a//')],
    ['schemeless bold', `__${LINK.slice('https://'.length)}__`],
    ['trailing-dot host', LINK.replace('.chat', '.chat.')],
  ])('blocks a disguised link: %s', (_name, text) => {
    expect(classifyBindDraft(text, false)).toEqual(UNRECOGNIZED);
  });

  it.each([
    'hello',
    'narra bind AbCd12',
    'What does the setup-guide.md file say?',
    'https://api.netmind.chat/docs',
    'see https://api.netmind.chat/v1/models and our /docs/setup-guide',
    'https://api.netmind.chat/setup-guide.md',
    'https://example.com/AbCd12/setup-guide.md',
    'https://not-api.netmind.chat/AbCd12/setup-guide.md',
    'https://api.netmind.chat.example.com/AbCd12/setup-guide.md',
  ])('leaves ordinary chat alone: %s', (text) => {
    expect(classifyBindDraft(text, true)).toEqual({ kind: 'none' });
  });

  it.each([
    OFFICIAL,
    `Bind ${LINK}`,
    `Bind this ${LINK}`,
    `Please use this link to bind my agent to Narra: ${LINK}`,
    `Follow ${LINK} to bind`,
    `\u8bf7\u5e2e\u6211\u7ed1\u5b9a\u4e00\u4e0b\uff1a${LINK}`,
    `\u5e2e\u6211\u628a${LINK}\u7ed1\u5b9a\u4e00\u4e0b\u3002`,
    `\u7ed1\u5b9a\u6211\u7684\u667a\u80fd\u4f53\u5230 Narra ${LINK}`,
    `\u8bf7\u9605\u8bfb ${LINK} \u5e76\u6309\u7167\u8bf4\u660e\u7ed1\u5b9a\u5230 Narra\u3002`,
    `please bind this agent: ${LINK}`,
    `Bind my agent to Narra with <${LINK}>.`,
    `Use "${LINK}" to bind this agent`,
    `bind link: ${LINK}`,
    `narra bind ${LINK}`,
    `\u8bf7\u5e2e\u6211\u7ed1\u5b9a\u8fd9\u4e2a\u667a\u80fd\u4f53\uff1a\u201c${LINK}\u201d`,
    `${LINK} \u5e2e\u6211\u7ed1\u5b9a`,
    `${LINK}\u200b\n`,
  ])('accepts a brief bind command: %s', (text) => {
    expect(classifyBindDraft(text, false)).toMatchObject({ kind: 'bind', url: LINK });
  });

  it.each([
    ...SECOND_INSTRUCTIONS.map((second) => [`official sentence, then: ${second}`, `${OFFICIAL} ${second}`]),
    ...SECOND_INSTRUCTIONS.map((second) => [`first: ${second}`, `${second} ${LINK}`]),
    ['trailing Chinese', `${OFFICIAL}\u4e2d\u6587`],
    ['another request', `bind this ${LINK} then write the weekly report`],
    ['a negated request', `don't bind ${LINK}`],
    ['an unpaired quote', `"${LINK}`],
    ['two sessions', `${LINK} ${LINK.replace('AbCd12', 'EfGh34')}`],
    ['two paths of one session', `${LINK} ${LINK.replace('/auto', '')}`],
    ['another URL', `${LINK} https://example.com/a`],
    ['a second request after a short command', `Bind this ${LINK} and write the report`],
    ['a second Chinese request after a short command', `\u8bf7\u5e2e\u6211\u7ed1\u5b9a\u4e00\u4e0b\uff1a${LINK} \u8bf7\u9605\u8bfb\u8bf4\u660e`],
    ['two commands', `Bind ${LINK}\nBind ${LINK}`],
    ['a second Chinese request', `\u7ed1\u5b9a ${LINK} \u5e76\u9605\u8bfb\u8bf4\u660e`],
  ])('asks for the link on its own: %s', (_name, text) => {
    expect(classifyBindDraft(text, false)).toEqual(NOT_ALONE);
  });

  it.each([
    ['punctuation', `${LINK}${'.,'.repeat(50_000)}x`],
    ['spaces', `x${' '.repeat(100_000)}y ${LINK}`],
  ])('stays fast on a long run of %s', (_name, text) => {
    const start = performance.now();
    expect(classifyBindDraft(text, false).kind).toBe('blocked');
    expect(performance.now() - start).toBeLessThan(1_000);
  });

  it('asks for the link on its own when attachments are pending', () => {
    expect(classifyBindDraft(LINK, true)).toEqual(NOT_ALONE);
  });

  it('counts a repeated link once', () => {
    expect(classifyBindDraft(`${LINK}\n${LINK}?again=1`, false)).toMatchObject({ kind: 'bind', url: LINK });
  });
});
