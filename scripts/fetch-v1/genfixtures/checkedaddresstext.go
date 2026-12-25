package main

import (
	"regexp"
	"strconv"
	"strings"
)

// The texts of a refused address (docs/guides/fetch-v1.md §2, rule 9).
const (
	unreadableHost  = "(unreadable host)"
	textNoURL       = "the base (not shown) is not a URL"
	textOtherScheme = "the base (not shown) has a scheme that is not https, http or file"
	textMalformed   = "the base (not shown) is malformed"
	textUser        = " was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead"
)

var (
	addressScheme = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9+.-]*://`)
	portDigits    = regexp.MustCompile(`^[0-9]{1,5}$`)
)

// split gives an address's scheme in lower case, with its "://", and what stands
// before and from the first /, ? or # behind it.
func splitAddress(address string) (scheme, authority, rest string) {
	scheme = addressScheme.FindString(address)
	rest = address[len(scheme):]
	if i := strings.IndexAny(rest, "/?#"); i >= 0 {
		return strings.ToLower(scheme), rest[:i], rest[i:]
	}
	return strings.ToLower(scheme), rest, ""
}

// refusedText is what a call says of a malformed address: the first thing that is
// wrong with it, in the order of rule 9.
func refusedText(address string) string {
	scheme, authority, rest := splitAddress(address)
	at := strings.LastIndex(authority, "@")
	switch {
	case scheme == "" && at >= 0:
		return "the base (not shown)" + textUser
	case scheme == "":
		return textNoURL
	case scheme != "https://" && scheme != "http://" && scheme != "file://":
		return textOtherScheme
	case at >= 0:
		shown, host := scheme+unreadableHost, authority[at+1:]
		if name, port, hasPort := splitHost(host); hostFits(name) && (!hasPort || usablePort(port)) {
			path, _, _ := strings.Cut(rest, "?")
			path, _, _ = strings.Cut(path, "#")
			shown = scheme + host + path
		}
		return "the base " + shown + textUser
	case scheme != "file://" && (authority == "" || authority[0] == ':' && !strings.Contains(authority[1:], ":")):
		return "the base " + scheme + unreadableHost + " names no host"
	}
	return textMalformed
}

func usablePort(port string) bool {
	n, err := strconv.Atoi(port)
	return portDigits.MatchString(port) && err == nil && n > 0 && n <= 65535
}

// addressParts are the parts of an address that its text does not hold: all of
// it, the user information, the password, the host with all that follows a colon,
// without its last colon and up to its first, and the path with all that follows. A part of one character, or one that stands in
// the text or in what a binding puts around it, can't be asked for.
func addressParts(address, text string) []string {
	const around = "chtypes: CHTYPES_SOURCE_INCOMPATIBLE: CHTYPES_SOURCE_UNREACHABLE https: http: file:"
	_, authority, rest := splitAddress(address)
	user, host := "", authority
	if i := strings.LastIndex(authority, "@"); i >= 0 {
		user, host = authority[:i+1], authority[i+1:]
	}
	_, password, _ := strings.Cut(strings.TrimSuffix(user, "@"), ":")
	name := host
	if i := strings.LastIndex(host, ":"); i > strings.LastIndex(host, "]") {
		name = host[:i]
	}
	first, _, _ := splitHost(host)
	parts := []string{}
	seen := map[string]bool{}
	for _, part := range []string{authority + rest, user, password, host, name, first, rest} {
		if len([]rune(part)) < 2 || seen[part] || strings.Contains(around+text, part) {
			continue
		}
		seen[part] = true
		parts = append(parts, part)
	}
	return parts
}

// saysNothingOf holds a refused call to rule 9's text for the first malformed one
// of its bases, and to none of the parts of any of them. {base} is an address of
// the run's own, of which the host over http and the end of the path are known.
func (c *Case) saysNothingOf(bases []string) {
	const own, ownAddress = "{base}", "http://127.0.0.1:1/chtypes/v1"
	var text string
	for _, base := range bases {
		if base != own && !strings.Contains(refusedText(strings.Replace(base, own, ownAddress, 1)), textMalformed) {
			text = refusedText(strings.Replace(base, own, ownAddress, 1))
			break
		}
		if base != own {
			text = textMalformed
		}
	}
	if text == "" {
		panic("genfixtures: case " + c.ID + ": no base of it is malformed")
	}
	seen := map[string]bool{}
	hide := func(parts ...string) {
		for _, part := range parts {
			if !seen[part] {
				seen[part] = true
				c.Expect.MessageExcludes = append(c.Expect.MessageExcludes, part)
			}
		}
	}
	for _, base := range bases {
		before, suffix, isOwn := strings.Cut(base, own)
		if !isOwn {
			hide(addressParts(base, text)...)
			continue
		}
		hide("127.0.0.1", "chtypes/v1")
		if len([]rune(before+suffix)) > 1 {
			hide(before + suffix)
		}
	}
	c.Expect.MessageContains = strp(text)
}
