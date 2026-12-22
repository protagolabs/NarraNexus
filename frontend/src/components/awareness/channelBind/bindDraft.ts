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

// The host boundary is a consumed character: WebKit before 16.4 cannot parse a lookbehind.
const GUIDE_HINT = /(?:^|[^a-z0-9.-])api(?:-test)?\.netmind\.chat\.?(?::\d+)?\/\S*\/setup-guide/i;
// Whitespace, quotes, angle brackets, a closing square bracket and non-ASCII
// text cannot be part of a pasted URL. Everything else can, so it is kept.
// The first group is the marks that open right in front of it.
const URL_RUN = /([*_~|'({]{0,8})(https?:\/\/[!#-;=?-\\^_a-~]+)/gi;
const SENTENCE_PUNCTUATION = '.,;:!?';
const CLOSING_MARK: Record<string, string> = { '*': '*', _: '_', '~': '~', '|': '|', "'": "'", '(': ')', '{': '}' };
// May end a bind command. A question mark may not: "bind this?" asks.
const OUTER_PUNCTUATION = ' .,;:!\u3002\uff0c\uff1b\uff1a\uff01';
const INVISIBLE = /[\u00ad\u200b-\u200f\u2060\ufeff]/g;

// Stands for the link in a draft whose wording is being checked.
const LINK = '\ue000';
const WRAPPED_LINK = new RegExp(
  `(["'\`*_~|])${LINK}\\1|<${LINK}>|\\[${LINK}\\]|\\(${LINK}\\)|\\{${LINK}\\}`
  + `|\u201c${LINK}\u201d|\u2018${LINK}\u2019|\uff08${LINK}\uff09|[\u300a\u300c\u300e\u3010]${LINK}[\u300b\u300d\u300f\u3011]`,
  'g',
);

const EN_AGENT = '(?:(?:this|the|my) )?agent';
const TO_NARRA = '(?:to narra(?:messenger)? )?';
// In Chinese: "[please] [help me]", "bind [softener]", "[my | this] [agent | link]", "[to Narra]".
const ZH_ASK = '(?:\u8bf7)?(?:\u5e2e\u6211)?';
const ZH_BIND = '\u7ed1\u5b9a(?:\u4e00\u4e0b)?';
const ZH_OBJECT = '(?:\u6211\u7684|\u8fd9\u4e2a|\u8be5)? ?(?:\u667a\u80fd\u4f53|\u94fe\u63a5|agent)?';
const ZH_TO_NARRA = '(?: ?\u5230 ?narra(?:messenger)?)?';

// The whole draft has to be one of these.
const BIND_COMMAND = new RegExp(`^(?:${[
  LINK,
  `(?:please )?read ${LINK} and follow the instructions to bind ${EN_AGENT} to narra(?:messenger)?`,
  `(?:please )?bind (?:(?:this|the|my) )?(?:(?:agent|link|narra(?:messenger)?) )?${TO_NARRA}(?:(?:with|using|via) )?${LINK}`,
  `(?:please )?(?:use|open|follow) ${LINK} to bind(?: ${EN_AGENT})?(?: to narra(?:messenger)?)?`,
  `(?:please )?(?:use|open|follow) (?:this|the) link to bind ${EN_AGENT} ${TO_NARRA}${LINK}`,
  `(?:narra )?(?:bind )?link ${LINK}`,
  `narra bind ${LINK}`,
  `${ZH_ASK}${ZH_BIND}${ZH_OBJECT}${ZH_TO_NARRA} ${LINK}`,
  // "[please] use LINK to bind", "[please] take LINK and bind it"
  `${ZH_ASK}[\u7528\u628a] ${LINK} \u6765?${ZH_BIND}${ZH_OBJECT}${ZH_TO_NARRA}`,
  `${LINK} ${ZH_ASK}${ZH_BIND}${ZH_OBJECT}${ZH_TO_NARRA}`,
  // "[please] read LINK and follow the instructions to bind"
  `${ZH_ASK}\u9605\u8bfb ${LINK} \u5e76\u6309\u7167\u8bf4\u660e${ZH_BIND}${ZH_OBJECT}${ZH_TO_NARRA}`,
].join('|')})$`);

/** Undo width variants, invisible characters, Markdown escapes and percent-encoding that would hide a link. */
function unmask(text: string): string {
  return text
    .normalize('NFKC')
    .replace(INVISIBLE, '')
    .replace(/\\(?=[-._:/])/g, '')
    .replace(/\\/g, '/')
    .replace(/%([2-7][0-9a-f])/gi, (_, hex: string) => String.fromCharCode(parseInt(hex, 16)));
}

const looksLikeGuide = (text: string) => GUIDE_HINT.test(unmask(text));

// A loop, because `/[…]+$/` takes quadratic time on a long run in the middle of a draft.
function trimEnd(text: string, chars: string): string {
  let end = text.length;
  while (end > 0 && chars.includes(text[end - 1])) end -= 1;
  return text.slice(0, end);
}

/**
 * The URL without sentence punctuation and without marks that wrap it in pairs.
 * An unmatched closing mark stays, because it is a legal path character. Null
 * when a Markdown mark opens and never closes.
 */
function unwrapUrl(openers: string, run: string): string | null {
  let url = trimEnd(run, SENTENCE_PUNCTUATION);
  for (const opener of openers) { // outermost first
    if (url.endsWith(CLOSING_MARK[opener])) url = trimEnd(url.slice(0, -1), SENTENCE_PUNCTUATION);
    else if ('*_~'.includes(opener)) return null;
  }
  return url;
}

function parseBindLink(pasted: string): BindLink | null {
  const [bare] = pasted.split(/[?#]/, 1);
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

/** Whether a draft with its links replaced by LINK says nothing but "bind this". */
function isBindCommand(wording: string): boolean {
  let text = wording.replace(INVISIBLE, '');
  for (let previous = ''; previous !== text;) {
    previous = text;
    text = text.replace(WRAPPED_LINK, LINK);
  }
  const spaced = text
    .replace(/\s+/g, ' ')
    .replace(new RegExp(` ?[:\uff1a]? ?${LINK}`, 'g'), ` ${LINK} `)
    .replace(/ +/g, ' ')
    .replace(new RegExp(`${LINK}(?: ${LINK})+`, 'g'), LINK);
  return BIND_COMMAND.test(trimEnd(spaced, OUTER_PUNCTUATION).trim().toLowerCase());
}

export function classifyBindDraft(text: string, hasAttachments: boolean): BindDraft {
  if (!looksLikeGuide(text)) return { kind: 'none' };

  const links: (BindLink | null)[] = [];
  const wording = text.replace(URL_RUN, (match, openers: string, run: string) => {
    if (!looksLikeGuide(run)) return match;
    const url = unwrapUrl(openers, run);
    links.push(url === null ? null : parseBindLink(url));
    return LINK;
  });
  const [link] = links;
  if (!link || links.includes(null)) return { kind: 'blocked', reason: 'unrecognized' };

  const alone = !hasAttachments && links.every((other) => other?.url === link.url) && isBindCommand(wording);
  return alone ? { kind: 'bind', ...link } : { kind: 'blocked', reason: 'notAlone' };
}
