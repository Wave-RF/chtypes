package ocifetch

// redirect.go — where a request may go (docs/guides/fetch-v1.md §2, "Redirects
// and credentials"): one place reads every URL that is not this package's own,
// a Location, a Bearer challenge's realm and a configured base. Each is decided
// on its text first; net/url reads it only afterwards, and a URL whose host or
// port it reads differently is refused. tests/fixtures/redirect-rules/cases.json
// is the table every binding answers alike.

import (
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

// refusal says why a URL is not used, "" when it is. It never holds any part
// of the URL.
type refusal string

const (
	refusedScheme     refusal = "it names a scheme other than http and https"
	refusedUnparsable refusal = "it is not a URL this package reads"
	refusedDowngrade  refusal = "it leads from https to http"
	refusedOrigin     refusal = "the request was not made over https, nor over http to loopback"
)

// schemePrefix is what makes a Location name a scheme rather than a path.
var schemePrefix = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]*:`)

// urlText reports whether text has only the characters a URL sent in a header
// can have: printable ASCII, without a space and without a backslash, which
// some parsers read as a slash.
func urlText(text string) bool {
	for i := 0; i < len(text); i++ {
		if text[i] <= ' ' || text[i] >= 0x7f || text[i] == '\\' {
			return false
		}
	}
	return text != ""
}

// baseScheme is how a base that is a URL begins. A "://" further on, in a path or
// a query, makes no URL of it.
var baseScheme = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]*://`)

// parseHTTPURL reads a whole http or https URL. Its host and its port are judged on
// the text by the checks a configured address has (checked.go), so what one parser
// reads as an address and another as a name is neither.
func parseHTTPURL(text string) (*url.URL, refusal) {
	if !urlText(text) {
		return nil, refusedUnparsable
	}
	scheme := schemePrefix.FindString(text)
	if scheme == "" {
		return nil, refusedUnparsable
	}
	rest, whole := strings.CutPrefix(text[len(scheme):], "//")
	if s := asciiLower(scheme); !whole || (s != "http:" && s != "https:") {
		return nil, refusedScheme
	}
	authority := rest
	if end := strings.IndexAny(rest, "/?#"); end >= 0 {
		authority = rest[:end]
	}
	host, port, ok := readAuthority(authority)
	if !ok {
		return nil, refusedUnparsable
	}
	u, err := url.Parse(text)
	if err != nil || u.User != nil || u.Hostname() != host || u.Port() != port {
		return nil, refusedUnparsable
	}
	u.Fragment, u.RawFragment = "", ""
	return u, ""
}

// asciiLower lowers A to Z and nothing else.
func asciiLower(s string) string {
	b := []byte(s)
	for i, c := range b {
		if c >= 'A' && c <= 'Z' {
			b[i] = c + ('a' - 'A')
		}
	}
	return string(b)
}

// nextHop is where a Location sent by from leads, or why it is not followed.
func nextHop(from *url.URL, location string) (*url.URL, refusal) {
	if !urlText(location) {
		return nil, refusedUnparsable
	}
	var next *url.URL
	var why refusal
	switch {
	case schemePrefix.MatchString(location):
		next, why = parseHTTPURL(location)
	case strings.HasPrefix(location, "//"):
		next, why = parseHTTPURL(from.Scheme + ":" + location)
	default:
		if !strings.ContainsAny(location[:1], "/?#") {
			location = "./" + location // a colon in its first segment is no scheme
		}
		var err error
		if next, err = from.Parse(location); err != nil {
			return nil, refusedUnparsable
		}
		next.Fragment, next.RawFragment = "", ""
	}
	if why != "" {
		return nil, why
	}
	if from.Scheme == "https" && next.Scheme != "https" {
		return nil, refusedDowngrade
	}
	return next, ""
}

// locationOf is a redirect's one Location, "" when it has none or several:
// neither names a place to go.
func locationOf(h http.Header) string {
	if all := h.Values("Location"); len(all) == 1 {
		return all[0]
	}
	return ""
}

// realmURL is the token endpoint a Bearer challenge from the URL from names, or
// why it is not asked: a token is exchanged only for a request made over https
// or over http to loopback, and only at an https realm, which for loopback http
// may also be a loopback http one.
func realmURL(from *url.URL, realm string) (*url.URL, refusal) {
	if !mayExchange(from) {
		return nil, refusedOrigin
	}
	u, why := parseHTTPURL(realm)
	if why != "" {
		return nil, why
	}
	if u.Scheme != "https" && (from.Scheme == "https" || !isLoopback(u)) {
		return nil, refusedDowngrade
	}
	return u, ""
}

// mayExchange reports whether a 401 from u may be answered with a token at all.
func mayExchange(u *url.URL) bool { return u.Scheme == "https" || isLoopback(u) }

// originText is where a redirect led or what a realm names, as a message shows
// it: a scheme and a host with its port. A host that does not have the form of
// one is not shown.
func originText(u *url.URL) string {
	if !hostForm.MatchString(u.Hostname()) {
		return u.Scheme + "://(unreadable host)"
	}
	return u.Scheme + "://" + u.Host
}

// sameOrigin reports whether a and b share a scheme, a host and a port: the
// host without ASCII case and with no other folding, a missing port the
// scheme's own.
func sameOrigin(a, b *url.URL) bool {
	return a.Scheme == b.Scheme && asciiLower(a.Hostname()) == asciiLower(b.Hostname()) && portOf(a) == portOf(b)
}

func portOf(u *url.URL) int {
	switch port := u.Port(); {
	case port != "":
		return portNumber(port)
	case u.Scheme == "https":
		return 443
	default:
		return 80
	}
}

// splitScheme is the scheme at the start of a base, in lower case, and what
// follows its "://"; "" and the whole text for a base that has none.
func splitScheme(base string) (scheme, rest string) {
	start := baseScheme.FindString(base)
	return asciiLower(strings.TrimSuffix(start, "://")), base[len(start):]
}

// checkToken refuses a configured download token that cannot be sent as it is,
// for every call, whatever its bases are. setting is where it came from. The
// message holds neither the token nor its length.
func checkToken(token, setting string) error {
	if token == "" || bearerTokenForm.MatchString(token) {
		return nil
	}
	return newError(CodeSourceIncompatible, "", "", "", nil, "%s holds a line break or another character that is not allowed", setting)
}

// bearerTokenForm is what a Bearer credential looks like (RFC 6750 §2.1).
var bearerTokenForm = regexp.MustCompile(`^[A-Za-z0-9._~+/-]+=*$`)

// isBearerToken reports whether a realm's answer is a token to send.
func isBearerToken(token string) bool {
	return len(token) <= AnonymousTokenMaxBytes && bearerTokenForm.MatchString(token)
}

// printableURL is a URL the client started from as a message shows it: its
// scheme in lower case, its host with the port, and its path, never user
// information, a query or a fragment (which a file URL does not have: those
// characters are its path's). A host or a path that is no text to print is not
// shown at all, and nothing is shown of a URL with another scheme than
// AllowedSchemes.
func printableURL(text string) string {
	if !baseScheme.MatchString(text) {
		if strings.Contains(text, "://") {
			return "(not a URL)"
		}
		return text // a source that is no URL: "cache", a directory, nothing
	}
	scheme, rest := splitScheme(text)
	if !slices.Contains(AllowedSchemes, scheme) {
		return unreadableBase
	}
	if end := strings.IndexAny(rest, "?#"); end >= 0 && scheme != "file" {
		rest = rest[:end]
	}
	authority, path := rest, ""
	if slash := strings.IndexByte(rest, '/'); slash >= 0 {
		authority, path = rest[:slash], rest[slash:]
	}
	authority = authority[strings.LastIndexByte(authority, '@')+1:]
	host, _, ok := readAuthority(authority)
	if (!ok || !hostForm.MatchString(host)) && (scheme != "file" || authority != "") {
		return scheme + "://(unreadable host)"
	}
	if !utf8.ValidString(path) || strings.ContainsFunc(path, func(r rune) bool { return !unicode.IsPrint(r) }) {
		path = "/(unreadable path)"
	}
	return scheme + "://" + authority + path
}

// printableBase is a configured base as a message, or a printed object, shows it.
func printableBase(base string) string {
	if baseScheme.FindString(base) == "" {
		return unreadableBase
	}
	return printableURL(base)
}

// ShownBases is bases as a printed object shows them, nil for nil.
func ShownBases(bases []string) []string {
	shown := slices.Clone(bases)
	for i, b := range shown {
		shown[i] = printableBase(b)
	}
	return shown
}

// unreadableBase stands for a base that is no URL, or whose scheme is unknown.
// Which part of such a text is a host, and which may be a password, cannot be
// told, so none of it is shown.
const unreadableBase = "(not shown)"

// hostForm is a host as a message may name it.
var hostForm = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,255}$`)
