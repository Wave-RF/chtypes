/**
 * How the `WWW-Authenticate` of a 401 is read (`docs/guides/fetch-v1.md` §2,
 * rule 6; the grammar is RFC 9110 §11).
 */

const TOKEN = /^[A-Za-z0-9!#$%&'*+.^_`|~-]+/;
/** A quoted string, in which a backslash stands for the character after it. */
const QUOTED = /^"((?:[^"\\\p{Cc}]|[\t\u0080-\u009f]|\\(?:\P{Cc}|[\t\u0080-\u009f]))*)"/u;
/** The other form of a challenge: one value and no parameters. */
const TOKEN68 = /^[A-Za-z0-9._~+/-]+=*/;
const ELEMENT_ENDS = /^[ \t]*(,|$)/;

interface Challenge {
  /** Its parameters, by their names in lower case. */
  readonly params: Map<string, string>;
  /** It names a parameter twice. */
  repeated: boolean;
}

/** What the challenges of one 401 ask for. */
export interface BearerChallenge {
  /** The first Bearer challenge's parameters, `undefined` when there is no such challenge. */
  readonly params: ReadonlyMap<string, string> | undefined;
  /** `false` when the fields cannot be read to their end, or that challenge names a parameter twice. */
  readonly readable: boolean;
}

const UNREADABLE: BearerChallenge = { params: undefined, readable: false };

/** The value of a parameter `s` begins with, a token or a quoted string, and what follows it. */
function cutValue(s: string): { readonly value: string; readonly rest: string } | undefined {
  const quoted = QUOTED.exec(s);
  if (quoted !== null) return { value: quoted[1]!.replace(/\\([\s\S])/g, '$1'), rest: s.slice(quoted[0].length) };
  const token = TOKEN.exec(s);
  return token === null ? undefined : { value: token[0], rest: s.slice(token[0].length) };
}

/** What the first Bearer challenge in `fields`, the `WWW-Authenticate` fields of one answer in their order, asks for. The fields are one list. */
export function bearerChallenge(fields: readonly string[]): BearerChallenge {
  let bearer: Challenge | undefined;
  // The challenge the next parameter belongs to.
  let open: Challenge | undefined;
  // Set between a scheme and its first parameter, which no comma divides.
  let inScheme = false;
  let s = fields.join(',');
  for (;;) {
    if (!inScheme) {
      s = s.replace(/^[ \t,]+/, '');
      if (s === '') break;
    }
    const name = TOKEN.exec(s)?.[0];
    if (name === undefined) return UNREADABLE;
    const rest = s.slice(name.length);
    const equals = /^[ \t]*=[ \t]*/.exec(rest);
    if (equals !== null) {
      const cut = cutValue(rest.slice(equals[0].length));
      if (cut === undefined || open === undefined || !ELEMENT_ENDS.test(cut.rest)) return UNREADABLE;
      const key = name.toLowerCase();
      if (open.params.has(key)) open.repeated = true;
      open.params.set(key, cut.value);
      s = cut.rest;
      inScheme = false;
      continue;
    }
    if (inScheme) return UNREADABLE;
    open = { params: new Map(), repeated: false };
    if (bearer === undefined && name.toLowerCase() === 'bearer') bearer = open;
    if (ELEMENT_ENDS.test(rest)) {
      s = rest;
      if (!rest.startsWith(' ')) open = undefined; // parameters follow a scheme only after a space
      continue;
    }
    s = rest.replace(/^ +/, '');
    if (s === rest) return UNREADABLE;
    const value = TOKEN68.exec(s)?.[0];
    if (value !== undefined && ELEMENT_ENDS.test(s.slice(value.length))) {
      s = s.slice(value.length);
      open = undefined;
      continue;
    }
    inScheme = true;
  }
  return { params: bearer?.params, readable: bearer?.repeated !== true };
}
