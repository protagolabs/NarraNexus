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
    ['another request', `bind this ${LINK} then write the weekly report`],
    ['a negated request', `don't bind ${LINK}`],
    ['two sessions', `${LINK} ${LINK.replace('AbCd12', 'EfGh34')}`],
    ['two paths of one session', `${LINK} ${LINK.replace('/auto', '')}`],
    ['another URL', `${LINK} https://example.com/a`],
    ['unknown Chinese wording', `${LINK}\u7136\u540e\u5199\u5468\u62a5`],
  ])('asks for the link on its own: %s', (_name, text) => {
    expect(classifyBindDraft(text, false)).toEqual(NOT_ALONE);
  });

  it('asks for the link on its own when attachments are pending', () => {
    expect(classifyBindDraft(LINK, true)).toEqual(NOT_ALONE);
  });

  it('counts a repeated link once', () => {
    expect(classifyBindDraft(`${LINK}\n${LINK}?again=1`, false)).toMatchObject({ kind: 'bind', url: LINK });
  });
});
