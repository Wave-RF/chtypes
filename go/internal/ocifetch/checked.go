package ocifetch

// checked.go — the one check of each kind of name that becomes part of a request
// or of a path (docs/guides/fetch-v1.md §3, "Checked names"): a version or tag, a
// digest, a platform, a repository, a registry's address, and an address's host
// and port. A name is checked whole and as it stands. The functions that build an
// address or a path take only what these let through.
// tests/fixtures/checked-names/cases.json is the table every binding answers
// alike.

import (
	"cmp"
	"encoding/hex"
	"errors"
	"fmt"
	"net/netip"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	repositoryPart = `[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*`
	platformMax    = 64 // characters
	hostLabelMax   = 63 // characters
	portDigitsMax  = 5
)

var (
	tagForm        = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$`)
	digestForm     = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)
	platformForm   = regexp.MustCompile(`^[a-z0-9_]+(?:-[a-z0-9_]+){1,3}$`)
	repositoryForm = regexp.MustCompile(`^` + repositoryPart + `(?:/` + repositoryPart + `)*$`)
	// hostLabel is one label of a host that is a name, hostNumber a last label
	// that makes the host an IPv4 address or nothing.
	hostLabel  = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
	hostNumber = regexp.MustCompile(`^(?:[0-9]+|0[xX][0-9A-Fa-f]*)$`)
)

// SpellingError is a name that the caller asked for and that is refused before
// anything is read or requested: a version or tag, a platform, or the digest a
// signed fetch names (docs/guides/fetch-v1.md §3). It is distinct from the shared
// CHTYPES_* codes: a bad request never reaches the point of talking to a source.
type SpellingError struct {
	Spelling string
	Kind     string // what Spelling was to be, "a platform" or "a digest"; "" for a version or tag
	Hint     string
}

func (e *SpellingError) Error() string {
	what := e.Kind
	if what == "" {
		what = "a valid v1 version spelling"
	}
	if e.Hint == "" {
		return fmt.Sprintf("chtypes: %q is not %s", e.Spelling, what)
	}
	return fmt.Sprintf("chtypes: %q is not %s (%s)", e.Spelling, what, e.Hint)
}

func isTag(text string) bool { return tagForm.MatchString(text) }

func isPlatform(text string) bool {
	return len(text) <= platformMax && platformForm.MatchString(text)
}

func isRepository(text string) bool { return repositoryForm.MatchString(text) }

// CheckSpelling refuses a version or tag that is not to be asked for, with a
// *SpellingError. What is no version but a tag all the same is asked for: the
// registry's tag lookup answers for it.
func CheckSpelling(spelling string) error {
	if !isTag(spelling) {
		return &SpellingError{Spelling: spelling,
			Hint: `a version or a tag has 1 to 128 letters, digits, ".", "_" and "-", and does not begin with "." or "-"`}
	}
	if spellingRefuseHintRegex.MatchString(spelling) {
		return &SpellingError{Spelling: spelling,
			Hint: `v1 spells versions exactly as "SELECT version()" does, e.g. "26.8.15.10": no "v" prefix, no "-lts"/"-stable" suffix`}
	}
	return nil
}

// CheckPlatform is the platform the caller asked for by key, or a *SpellingError
// for one that is malformed or that this SDK does not know.
func CheckPlatform(key string) (Platform, error) {
	if !isPlatform(key) {
		return Platform{}, &SpellingError{Spelling: key, Kind: "a platform", Hint: `one is "<os>-<architecture>", such as "linux-arm64"`}
	}
	p, ok := platformByKey(key)
	if !ok {
		known := make([]string, 0, len(Platforms))
		for _, k := range Platforms {
			known = append(known, k.Key)
		}
		return Platform{}, &SpellingError{Spelling: key, Kind: "a platform this SDK knows", Hint: "one of " + strings.Join(known, ", ")}
	}
	return p, nil
}

// checkAskedDigest refuses a reference of a signed fetch that is no digest.
func checkAskedDigest(ref string) error {
	if !Digest(ref).Valid() {
		return &SpellingError{Spelling: ref, Kind: "a digest", Hint: `a signed fetch names a manifest by "sha256:" and 64 characters of 0-9a-f`}
	}
	return nil
}

// checkRepositorySuffix refuses what a signed fetch adds to each address when it
// is neither empty nor a "/" and a repository name.
func checkRepositorySuffix(suffix string) error {
	if name, ok := strings.CutPrefix(suffix, "/"); suffix == "" || ok && isRepository(name) {
		return nil
	}
	return newError(CodeSourceIncompatible, "", "", "", nil, `the repository %q is malformed: it is empty, or a "/" and a repository name`, suffix)
}

// checkAddress reads the address of a registry, as an option, the environment or
// the channel gives it: the address that every later step uses, with its scheme in
// lower case and no "/" at its end, or CHTYPES_SOURCE_INCOMPATIBLE. The first thing
// that is wrong names the refusal, in this order: the scheme, user information, a
// host that is missing, a character no address has, a query or a fragment, the
// host, the port, the path (§2, rule 9). portUsable is false for a well-formed
// address whose port is none: it cannot be reached, and its path is not looked at.
func checkAddress(text string) (address string, portUsable bool, err error) {
	refuse := func(cause error, what string) (string, bool, error) {
		err := newError(CodeSourceIncompatible, "", "", "", cause, "the base %s", what)
		err.endsCall = true
		return "", false, err
	}
	refused := func(what string) (string, bool, error) { return refuse(nil, what) }
	malformed := func() (string, bool, error) { return refuse(errMalformed, unreadableBase+" is malformed") }
	scheme, rest := splitScheme(text)
	authority, path := rest, ""
	if end := strings.IndexAny(rest, "/?#"); end >= 0 {
		authority, path = rest[:end], rest[end:]
	}
	switch {
	case scheme != "" && !slices.Contains(AllowedSchemes, scheme):
		return refused(unreadableBase + " has a scheme that is not https, http or file")
	case strings.Contains(authority, "@"):
		return refused(printableBase(text) + " was given with user information, which is not accepted; set " + EnvTokenName + " instead")
	case scheme == "":
		return refused(unreadableBase + " is not a URL")
	case scheme == "file":
		if _, ok := filePath(rest); !ok {
			return malformed()
		}
		return "file://" + strings.TrimRight(rest, "/"), true, nil
	}

	host, port, ported := splitHost(authority)
	onePort := !strings.Contains(port, ":")
	switch {
	case host == "" && onePort:
		return refused(scheme + "://(unreadable host) names no host")
	case !urlText(rest) || strings.ContainsAny(rest, "%?#"):
		return malformed()
	case !isHost(host) || !onePort:
		return malformed()
	case ported && portNumber(port) == 0:
		return scheme + "://" + rest, false, nil
	}
	repository := strings.TrimRight(strings.TrimPrefix(path, "/"), "/")
	if !isRepository(repository) {
		return malformed()
	}
	return scheme + "://" + authority + "/" + repository, true, nil
}

// checkAddresses is checkAddress of a call's whole list, before anything is sent to
// any of them. An address that is no URL, or that has another scheme, user
// information or no host, is reported before one that is malformed in another way,
// wherever each stands: a list that was cut at a password's comma is told what is
// wrong with it. Of two of one kind the first is reported.
func checkAddresses(texts []string) ([]string, error) {
	addresses := make([]string, len(texts))
	var malformed error
	for i, text := range texts {
		address, _, err := checkAddress(text)
		switch {
		case errors.Is(err, errMalformed):
			malformed = cmp.Or(malformed, err)
		case err != nil:
			return nil, err
		}
		addresses[i] = address
	}
	return addresses, malformed
}

// errMalformed marks the refusal of an address that is malformed in another way
// than by its scheme, user information or a missing host.
var errMalformed = errors.New("malformed")

// errNoPort stands for the port of an address that is none.
var errNoPort = errors.New("the port is no number from 1 to 65535")

// unreachable is the error of a request to an address whose port is none. Where
// the port stands can be a password, so nothing but the scheme is shown.
func unreachable(address string) *FetchError {
	scheme, _ := splitScheme(address)
	return newError(CodeSourceUnreachable, "", "", "", errNoPort,
		"the base %s://(unreadable host) cannot be reached: %v", scheme, errNoPort)
}

// checkTokenAddress refuses an address the download token may not be sent to:
// plain http to a host that is not loopback (§2, rule 8).
func checkTokenAddress(address string) error {
	scheme, rest := splitScheme(address)
	authority, _, _ := strings.Cut(rest, "/")
	if host, _, _ := splitHost(authority); scheme != "http" || isLoopbackHost(host) {
		return nil
	}
	shown := printableBase(address)
	return newError(CodeSourceIncompatible, "", "", shown, nil,
		"%s is set, and it is sent only over https or over http to loopback, not to the base %s", EnvTokenName, shown)
}

// filePath decodes, once, the path of a file address: what follows its "file://",
// which is no host and an absolute path. ok is false for one that is malformed.
func filePath(written string) (path string, ok bool) {
	if !strings.HasPrefix(written, "/") || strings.ContainsAny(written, `?#\`) || strings.ContainsFunc(written, isControl) {
		return "", false
	}
	decoded := make([]byte, 0, len(written))
	for i := 0; i < len(written); i++ {
		if written[i] != '%' {
			decoded = append(decoded, written[i])
			continue
		}
		if i+3 > len(written) {
			return "", false
		}
		octet, err := hex.DecodeString(written[i+1 : i+3])
		if err != nil || octet[0] == '/' || octet[0] == '\\' || isControl(rune(octet[0])) {
			return "", false
		}
		decoded = append(decoded, octet[0])
		i += 2
	}
	path = strings.TrimRight(string(decoded), "/")
	if path == "" || !utf8.ValidString(path) {
		return "", false
	}
	for part := range strings.SplitSeq(path, "/") {
		if part == "." || part == ".." {
			return "", false
		}
	}
	return path, true
}

func isControl(r rune) bool { return r < ' ' || r == 0x7f }

// splitHost parts the authority of a URL, one without user information, at the ':'
// that ends its host: the first one, or the one after an address in brackets.
// ported is false when there is none.
func splitHost(authority string) (host, port string, ported bool) {
	from := 0
	if strings.HasPrefix(authority, "[") {
		from = max(0, strings.IndexByte(authority, ']'))
	}
	colon := strings.IndexByte(authority[from:], ':')
	if colon < 0 {
		return authority, "", false
	}
	return authority[:from+colon], authority[from+colon+1:], true
}

// isHost is the one check of a host, of a configured address, of a redirect's
// target and of a realm alike: a name, four decimal numbers, or an IPv6 address in
// brackets (docs/guides/fetch-v1.md §3, "The host"). A name has no limit as a
// whole: one that is too long does not resolve.
func isHost(host string) bool {
	if inner, bracketed := strings.CutPrefix(host, "["); bracketed {
		inner, closed := strings.CutSuffix(inner, "]")
		addr, err := netip.ParseAddr(inner)
		return closed && err == nil && addr.Is6() && addr.Zone() == "" && !strings.Contains(inner, ".")
	}
	if hostNumber.MatchString(host[strings.LastIndexByte(host, '.')+1:]) {
		addr, err := netip.ParseAddr(host)
		return err == nil && addr.Is4()
	}
	for label := range strings.SplitSeq(host, ".") {
		if len(label) > hostLabelMax || !hostLabel.MatchString(label) || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
	}
	return true
}

// portNumber is the one check of a port, of a configured address, of a redirect's
// target and of a realm alike: the number that one to five digits name, or 0 when
// text names none from 1 to 65535.
func portNumber(text string) int {
	if text == "" || len(text) > portDigitsMax || strings.Trim(text, "0123456789") != "" {
		return 0
	}
	n, err := strconv.Atoi(text)
	if err != nil || n > 65535 {
		return 0
	}
	return n
}

// readAuthority is the host, without an address's brackets, and the port of an
// authority that can be asked: one without user information, whose host isHost and
// whose port, if it has one, portNumber accepts.
func readAuthority(authority string) (host, port string, ok bool) {
	host, port, ported := splitHost(authority)
	if !isHost(host) || ported && portNumber(port) == 0 {
		return "", "", false
	}
	return strings.Trim(host, "[]"), port, true
}

// isLoopback reports whether u's text names loopback (isLoopbackHost).
func isLoopback(u *url.URL) bool {
	host, _, _ := splitHost(u.Host)
	return isLoopbackHost(host)
}

// isLoopbackHost reports whether host is loopback: localhost in any case, four
// decimal numbers without leading zeros in 127.0.0.0/8, or [::1]. Every other
// spelling of a loopback address is not loopback here.
func isLoopbackHost(host string) bool {
	if host == "[::1]" || asciiLower(host) == "localhost" {
		return true
	}
	addr, err := netip.ParseAddr(host)
	return err == nil && addr.Is4() && addr.As4()[0] == 127
}

// checkIndex refuses an index that holds a malformed digest or platform anywhere,
// before anything is asked for under it. A well-formed platform that this SDK does
// not know is no fault: it is passed over.
func checkIndex(idx *ImageIndex, request, source string) error {
	for _, m := range idx.Manifests {
		if !m.Digest.Valid() {
			return newError(CodeArtifactCorrupt, request, "", source, nil, "index at %s holds a malformed digest %s", source, printableDigest(m.Digest))
		}
		if m.Platform != nil && !isPlatform(m.Platform.key()) {
			return newError(CodeArtifactCorrupt, request, "", source, nil, "index at %s holds a malformed platform %s", source, printableValue(m.Platform.key()))
		}
	}
	return nil
}

// checkManifest refuses a manifest whose config or layer is named by a malformed
// digest.
func checkManifest(m *ImageManifest, request, source string) error {
	for _, d := range append([]Descriptor{m.Config}, m.Layers...) {
		if !d.Digest.Valid() {
			return newError(CodeArtifactCorrupt, request, "", source, nil, "manifest at %s holds a malformed digest %s", source, printableDigest(d.Digest))
		}
	}
	return nil
}
