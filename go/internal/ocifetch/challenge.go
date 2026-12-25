package ocifetch

// challenge.go: how the WWW-Authenticate of a 401 is read
// (docs/guides/fetch-v1.md §2, rule 6; the grammar is RFC 9110 §11).

import (
	"regexp"
	"strings"
)

// challenge is one of the list: its parameters by their names in lower case.
type challenge struct {
	params   map[string]string
	repeated bool // it names a parameter twice
}

// token68Form is the other form of a challenge: one value and no parameters.
var token68Form = regexp.MustCompile(`^[A-Za-z0-9._~+/-]+=*`)

// bearerChallenge is what the first Bearer challenge in fields, the
// WWW-Authenticate fields of one answer in their order, asks for: its
// parameters, nil when there is no such challenge. readable is false when the
// fields, which are one list, cannot be read to its end, or when that challenge
// names a parameter twice.
func bearerChallenge(fields []string) (params map[string]string, readable bool) {
	var bearer, open *challenge // open is the one the next parameter belongs to
	// inScheme is set between a scheme and its first parameter, which no comma
	// divides.
	inScheme := false
	for s := strings.Join(fields, ","); ; {
		if !inScheme {
			if s = strings.TrimLeft(s, " \t,"); s == "" {
				break
			}
		}
		name, rest := cutToken(s)
		if name == "" {
			return nil, false
		}
		name = asciiLower(name)
		if afterEquals, isParam := strings.CutPrefix(strings.TrimLeft(rest, " \t"), "="); isParam {
			value, after, ok := cutValue(strings.TrimLeft(afterEquals, " \t"))
			if !ok || open == nil || !elementEnds(after) {
				return nil, false
			}
			if _, twice := open.params[name]; twice {
				open.repeated = true
			}
			open.params[name] = value
			s, inScheme = after, false
			continue
		}
		if inScheme {
			return nil, false
		}
		open = &challenge{params: map[string]string{}}
		if name == "bearer" && bearer == nil {
			bearer = open
		}
		s = rest
		if elementEnds(rest) {
			if !strings.HasPrefix(rest, " ") {
				open = nil // parameters follow a scheme only after a space
			}
			continue
		}
		if s = strings.TrimLeft(rest, " "); s == rest {
			return nil, false
		}
		if value := token68Form.FindString(s); value != "" && elementEnds(s[len(value):]) {
			s, open = s[len(value):], nil
			continue
		}
		inScheme = true
	}
	if bearer == nil {
		return nil, true
	}
	return bearer.params, !bearer.repeated
}

// elementEnds reports whether an element of the list ends where s begins.
func elementEnds(s string) bool {
	s = strings.TrimLeft(s, " \t")
	return s == "" || s[0] == ','
}

// cutToken divides s after the token it begins with, "" when it begins with
// none.
func cutToken(s string) (token, rest string) {
	n := 0
	for n < len(s) && isTokenByte(s[n]) {
		n++
	}
	return s[:n], s[n:]
}

func isTokenByte(b byte) bool {
	return 'a' <= b && b <= 'z' || 'A' <= b && b <= 'Z' || '0' <= b && b <= '9' || strings.IndexByte("!#$%&'*+-.^_`|~", b) >= 0
}

// cutValue divides s after the value of a parameter it begins with, a token or
// a quoted string, in which a backslash stands for the character after it.
func cutValue(s string) (value, rest string, ok bool) {
	if !strings.HasPrefix(s, `"`) {
		value, rest = cutToken(s)
		return value, rest, value != ""
	}
	var b strings.Builder
	for i := 1; i < len(s); i++ {
		if s[i] == '"' {
			return b.String(), s[i+1:], true
		}
		if s[i] == '\\' {
			if i++; i == len(s) {
				break
			}
		}
		if s[i] != '\t' && (s[i] < ' ' || s[i] == 0x7f) {
			break
		}
		b.WriteByte(s[i])
	}
	return "", "", false
}
