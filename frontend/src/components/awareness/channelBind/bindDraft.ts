/**
 * @file_name: bindDraft.ts
 * @description: Decides whether a chat draft is a NarraMessenger bind command.
 *
 * A bind link carries a one-time credential, so detection is deliberately
 * broader than validation: whatever looks like a guide link but is not exactly
 * one bind command is blocked, never handed to the model. The backend's
 * `_parse_bind_command` reads the same link forms; both suites run
 * `tests/narramessenger_module/bind_link_cases.json`.
 */

export type BindDraft =
  | { kind: 'none' }
  | { kind: 'bind'; url: string; host: string }
  | { kind: 'blocked'; reason: 'unrecognized' | 'notAlone' };

type BindLink = Pick<Extract<BindDraft, { kind: 'bind' }>, 'url' | 'host'>;

const OFFICIAL_HOSTS = new Set(['api.netmind.chat', 'api-test.netmind.chat']);
const GUIDE_PATH = /^\/[\w-]+\/setup-guide(?:\/auto)?\.md$/;

const GUIDE_HINT = /(?<![a-z0-9.-])api(?:-test)?\.netmind\.chat\.?(?::\d+)?\/\S*\/setup-guide/i;
// One URL: quotes, brackets, Markdown marks and non-ASCII text end it, and so does the next URL.
const URL_RUN = /https?:\/\/(?:(?!https?:\/\/)[\w\-./~:%?#@!$&+,;=])+/gi;
const TRAILING_PUNCTUATION = /[.,;:!?_~]+$/;

// Wording that may surround the link: NarraMessenger's own sentence and short
// "bind this" requests. The escapes are the Chinese for: please, help me, read,
// and, follow, instructions, use, this, the, link, (object marker), my, agent,
// bind, to, (softener).
const BIND_WORDING = new RegExp(
  '\\b(?:please|read|use|follow|and|the|this|my|link|instructions|to|bind|with|agent|narra(?:messenger)?)\\b'
  + '|\u8bf7|\u5e2e\u6211|\u9605\u8bfb|\u5e76|\u6309\u7167|\u8bf4\u660e|\u7528|\u8fd9\u4e2a|\u8be5|\u94fe\u63a5'
  + '|\u628a|\u6211\u7684|\u667a\u80fd\u4f53|\u7ed1\u5b9a|\u5230|\u4e00\u4e0b',
  'gi',
);

/** Undo width variants, invisible characters, Markdown escapes and percent-encoding that would hide a link. */
function unmask(text: string): string {
  return text
    .normalize('NFKC')
    .replace(/[\\\u00ad\u200b-\u200f\u2060\ufeff]/g, '')
    .replace(/%([2-7][0-9a-f])/gi, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)));
}

const looksLikeGuide = (text: string) => GUIDE_HINT.test(unmask(text));

function parseBindLink(candidate: string): BindLink | null {
  const [bare] = candidate.replace(TRAILING_PUNCTUATION, '').split(/[?#]/, 1);
  let parsed: URL;
  try {
    parsed = new URL(bare);
  } catch {
    return null;
  }
  const { hostname: host, pathname } = parsed;
  // A link the URL parser had to rewrite (credentials, port, dot segments) is not one we were given.
  const rewritten = bare.replace(/^https?:\/\//i, '').toLowerCase() !== `${host}${pathname}`.toLowerCase();
  if (rewritten || !OFFICIAL_HOSTS.has(host) || !GUIDE_PATH.test(pathname)) return null;
  return { url: `https://${host}${pathname}`, host };
}

export function classifyBindDraft(text: string, hasAttachments: boolean): BindDraft {
  if (!looksLikeGuide(text)) return { kind: 'none' };

  const links: (BindLink | null)[] = [];
  const wording = text.replace(URL_RUN, (candidate) => {
    if (!looksLikeGuide(candidate)) return candidate;
    links.push(parseBindLink(candidate));
    return ' ';
  });
  const [link] = links;
  if (!link || links.includes(null)) return { kind: 'blocked', reason: 'unrecognized' };

  const alone = !hasAttachments
    && links.every((other) => other?.url === link.url)
    && !/[\p{L}\p{N}]/u.test(wording.replace(BIND_WORDING, ''));
  return alone ? { kind: 'bind', ...link } : { kind: 'blocked', reason: 'notAlone' };
}
