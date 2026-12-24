/**
 * How this package prints text for people: the command line's output, and the lines an open writes on standard error
 * itself.
 */

/**
 * `text` with a control character as `\\u{…}`, so that a name or a message from outside cannot drive a terminal. A line
 * feed, a tab and a backslash stay as they are. Half a surrogate pair, which has no UTF-8, is escaped too.
 */
export function printed(text: string): string {
  return text.replace(/[\p{Cc}\p{Cs}]/gu, (c) => (c === '\n' || c === '\t' ? c : `\\u{${(c.codePointAt(0) as number).toString(16)}}`));
}

/** Print each of a load's warnings on a line of its own. A warning can name a path or quote a registry. */
export function printWarnings(warnings: Iterable<string>): void {
  for (const w of warnings) process.stderr.write(`${printed(w)}\n`);
}
