// Package printed is how this module prints text for people: the command line's
// output, and the lines an open writes on standard error itself.
package printed

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Text is s with a control character as \u{…} and a byte that is not valid
// UTF-8 as \xNN, so that a name or a message from outside cannot drive a
// terminal. A line feed, a tab and a backslash stay as they are.
func Text(s string) string {
	var out strings.Builder
	for len(s) > 0 {
		r, n := utf8.DecodeRuneInString(s)
		switch {
		case r == utf8.RuneError && n == 1:
			fmt.Fprintf(&out, `\x%02x`, s[0])
		case unicode.IsControl(r) && r != '\n' && r != '\t':
			fmt.Fprintf(&out, `\u{%x}`, r)
		default:
			out.WriteString(s[:n])
		}
		s = s[n:]
	}
	return out.String()
}

// OneLine is a path where a script reads it, always on one line: s with every
// control character, the line feed and the tab too, U+2028 and U+2029 as \u{…}.
// Everything else, a byte that is not valid UTF-8 too, stays as it is.
func OneLine(s string) string {
	var out strings.Builder
	for len(s) > 0 {
		r, n := utf8.DecodeRuneInString(s)
		if unicode.IsControl(r) || r == '\u2028' || r == '\u2029' {
			fmt.Fprintf(&out, `\u{%x}`, r)
		} else {
			out.WriteString(s[:n])
		}
		s = s[n:]
	}
	return out.String()
}
