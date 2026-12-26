package main

import (
	"encoding/json"
	"fmt"
	"reflect"
	"regexp"
	"slices"
	"strings"
)

// checks.go — the generator's cross-checks on what a case may claim:
// which redirects a scripted case must name, which request patterns a
// runner can read, and which expect fields a call can produce.

// ---- redirects_followed ----------------------------------------------------

// scriptedRedirects returns every redirect target an http script answers with:
// each 3xx response's Location header, split into the origin that serves the
// next hop and the path that server logs.
func scriptedRedirects(script HTTPScript) []RedirectTarget {
	var out []RedirectTarget
	for _, routes := range [][]httpRoute{script.Routes, script.SecondOriginRoutes, script.SecureOriginRoutes} {
		for _, route := range routes {
			for _, resp := range route.Responses {
				if resp.Status == nil || *resp.Status < 300 || *resp.Status > 399 {
					continue
				}
				// A redirect target is an origin and a path; the server's log is
				// compared without the query.
				loc, _, _ := strings.Cut(resp.Headers["Location"], "?")
				if rest, ok := strings.CutPrefix(loc, "{second-origin}"); ok {
					out = append(out, RedirectTarget{Origin: "second", Path: rest})
				} else if rest, ok := strings.CutPrefix(loc, "{secure-origin}"); ok {
					out = append(out, RedirectTarget{Origin: "secure", Path: rest})
				} else if rest, ok := strings.CutPrefix(loc, "https://"+proxiedHost); ok {
					out = append(out, RedirectTarget{Origin: "secure", Path: rest}) // where the stand-in proxy leads
				} else if rest, ok := strings.CutPrefix(loc, "{origin}"); ok {
					out = append(out, RedirectTarget{Origin: "primary", Path: rest})
				}
			}
		}
	}
	return out
}

// redirectProblem returns what is wrong with one case's redirects_followed
// against its script, or "".
func redirectProblem(c Case, script *HTTPScript) string {
	var scripted []RedirectTarget
	var first string
	if script != nil {
		scripted = scriptedRedirects(*script)
		for _, routes := range [][]httpRoute{script.Routes, script.SecondOriginRoutes, script.SecureOriginRoutes} {
			for _, route := range routes {
				for _, resp := range route.Responses {
					if first == "" && resp.Status != nil && *resp.Status >= 300 && *resp.Status <= 399 {
						first = fmt.Sprintf("%d at %s %s", *resp.Status, route.Method, route.Path)
					}
				}
			}
		}
	}
	named := c.Expect.Requests.RedirectsFollowed
	if first == "" {
		if len(named) != 0 {
			return fmt.Sprintf("case %s: its script answers no 3xx but expect.requests.redirects_followed is not empty", c.ID)
		}
		return ""
	}
	if len(named) == 0 {
		return fmt.Sprintf("case %s: its http script redirects (%s) but expect.requests.redirects_followed is empty", c.ID, first)
	}
	if len(c.Transports) != 1 || (c.Transports[0] != "http" && c.Transports[0] != "https") {
		return fmt.Sprintf("case %s: its http script redirects, so its transports must be [http] or [https] only", c.ID)
	}
	for _, n := range named {
		found := false
		for _, s := range scripted {
			if s == n {
				found = true
			}
		}
		if !found {
			return fmt.Sprintf("case %s: redirects_followed names %s %s, which no scripted Location points to", c.ID, n.Origin, n.Path)
		}
	}
	return ""
}

func checkRedirectsNamed(cases []Case, fs *FileSet) {
	for _, c := range cases {
		var script *HTTPScript
		if c.HTTPScript != nil {
			raw, ok := fs.files["http/"+*c.HTTPScript+".json"]
			if !ok {
				panic(fmt.Sprintf("genfixtures: case %q names http_script %q, which was never written", c.ID, *c.HTTPScript))
			}
			script = new(HTTPScript)
			if err := json.Unmarshal(raw, script); err != nil {
				panic(fmt.Sprintf("genfixtures: case %q's script %q does not parse as an HTTPScript: %v", c.ID, *c.HTTPScript, err))
			}
		}
		if p := redirectProblem(c, script); p != "" {
			panic("genfixtures: " + p)
		}
	}
}

// ---- request patterns ------------------------------------------------------

// A none_matching entry has exactly one of four forms, so that a runner needs
// no regular-expression engine to read it:
//
//	GET .*<lit>                      some GET line contains lit
//	GET .*<lit>$                     some GET line ends with lit
//	GET .*/manifests/(?!sha256:)     some GET of a manifest whose reference
//	                                 does not start with sha256:
//	<lit>                            some line contains lit
//
// lit is [A-Za-z0-9/._:-]+, matched literally.
var (
	patternGetLit = regexp.MustCompile(`^GET \.\*([A-Za-z0-9/._:-]+)(\$?)$`)
	patternLit    = regexp.MustCompile(`^[A-Za-z0-9/._:-]+$`)
)

const patternTagManifest = "GET .*/manifests/(?!sha256:)"

func requestPatternOK(p string) bool {
	return p == patternTagManifest || patternGetLit.MatchString(p) || patternLit.MatchString(p)
}

func requestPatternProblem(c Case) string {
	for _, p := range c.Expect.Requests.NoneMatching {
		if !requestPatternOK(p) {
			return fmt.Sprintf("case %s: unparseable request pattern %q", c.ID, p)
		}
	}
	return ""
}

func checkRequestPatterns(cases []Case) {
	for _, c := range cases {
		if p := requestPatternProblem(c); p != "" {
			panic("genfixtures: " + p)
		}
	}
}

// ---- expect fields by call kind --------------------------------------------

// callKind names the call a case drives, by the same prefixes the runners
// dispatch on. `open` is the registry-open driver (request.opens set).
func callKind(c Case) string {
	if c.Request.Opens != nil {
		return "open"
	}
	for _, p := range []string{"resolve-build", "prune", "goldens", "fixtures", "list-tags", "resolve-installed"} {
		if strings.HasPrefix(c.ID, p+"-") {
			return p
		}
	}
	return "ensure"
}

type expectField struct {
	name string
	set  func(Expect) bool
}

// expectFields is every expect field a call could be asked about, with how a
// case says it is set. ok and requests are always present and not listed.
var expectFields = []expectField{
	{"version", func(e Expect) bool { return e.Version != nil }},
	{"build", func(e Expect) bool { return e.Build != nil }},
	{"manifest", func(e Expect) bool { return e.Manifest != nil }},
	{"library_sha256", func(e Expect) bool { return e.LibrarySHA256 != nil }},
	{"signed_by", func(e Expect) bool { return e.SignedBy != nil }},
	{"record_signed_by", func(e Expect) bool { return e.RecordSignedBy != nil }},
	{"code", func(e Expect) bool { return e.Code != nil }},
	{"sleeps", func(e Expect) bool { return len(e.Sleeps) > 0 }},
	{"warnings", func(e Expect) bool { return len(e.Warnings) > 0 }},
	{"warnings_max", func(e Expect) bool { return e.WarningsMax != nil }},
	{"lock_after", func(e Expect) bool { return e.LockAfter != nil }},
	{"tags", func(e Expect) bool { return e.Tags != nil }},
	{"records_intact", func(e Expect) bool { return len(e.RecordsIntact) > 0 }},
	{"message_contains", func(e Expect) bool { return e.MessageContains != nil }},
	{"message_excludes", func(e Expect) bool { return len(e.MessageExcludes) > 0 }},
	{"resolutions", func(e Expect) bool { return e.Resolutions != nil }},
	{"prune", func(e Expect) bool { return e.Prune != nil }},
	{"stored_revocations", func(e Expect) bool { return len(e.StoredRevocations) > 0 }},
	{"content_excludes", func(e Expect) bool { return len(e.ContentExcludes) > 0 }},
	{"untouched", func(e Expect) bool { return e.Untouched }},
}

// What each call returns:
//
//	ensure             a build (version, build, manifest, library, signer), its
//	                   warnings, the lock it writes, the revocations it stores
//	open               the same, from the registry-open driver (no lock)
//	resolve-installed  a build and its warnings, from the cache alone
//	resolve-build      one resolution per platform and the warnings of the
//	                   resolve; no build
//	prune              what it removed and kept; no build, no warnings
//	list-tags          the published tags; no build, no warnings
//	goldens, fixtures  the signed document's manifest digest and bytes
//	                   (library_sha256) and the call's warnings (one per
//	                   unsigned thing taken under allow_unsigned); no version,
//	                   no build
//
// Every kind that fails may carry code, message_contains and message_excludes;
// a kind that sends requests may carry sleeps (resolve-installed sends none).
var expectFieldsByKind = map[string][]string{
	"ensure": {"version", "build", "manifest", "library_sha256", "signed_by", "record_signed_by", "code", "sleeps", "warnings",
		"warnings_max", "lock_after", "records_intact", "message_contains", "message_excludes", "content_excludes", "stored_revocations"},
	"open": {"version", "build", "manifest", "library_sha256", "signed_by", "record_signed_by", "code", "sleeps", "warnings",
		"warnings_max", "records_intact", "message_contains", "message_excludes", "content_excludes", "stored_revocations"},
	"resolve-installed": {"version", "build", "manifest", "library_sha256", "signed_by", "record_signed_by", "code", "warnings",
		"warnings_max", "records_intact", "message_contains", "message_excludes", "content_excludes"},
	"resolve-build": {"code", "sleeps", "warnings", "warnings_max", "message_contains", "message_excludes", "content_excludes", "resolutions"},
	"prune":         {"code", "records_intact", "message_contains", "message_excludes", "content_excludes", "prune"},
	"list-tags":     {"code", "sleeps", "message_contains", "message_excludes", "content_excludes", "tags"},
	"goldens": {"manifest", "library_sha256", "code", "sleeps", "warnings", "warnings_max",
		"message_contains", "message_excludes", "content_excludes"},
	"fixtures": {"manifest", "library_sha256", "code", "sleeps", "warnings", "warnings_max",
		"message_contains", "message_excludes", "content_excludes"},
}

func expectFitsKindProblem(c Case) string {
	kind := callKind(c)
	allowed := map[string]bool{"untouched": true} // any call can leave everything as it was
	for _, f := range expectFieldsByKind[kind] {
		allowed[f] = true
	}
	for _, f := range expectFields {
		if f.set(c.Expect) && !allowed[f.name] {
			return fmt.Sprintf("case %s: expect.%s is set on a %s call, which returns no %s", c.ID, f.name, kind, f.name)
		}
	}
	return ""
}

// signerProblem holds expect.signed_by to the cases whose call returns a build:
// one that has none asserts nothing about who signed what was returned, and one
// on a call that returns no build would be judged against nothing. A
// record_signed_by equal to signed_by says nothing a runner does not already
// require.
func signerProblem(c Case) string {
	returnsBuild := false
	for _, f := range expectFieldsByKind[callKind(c)] {
		returnsBuild = returnsBuild || f == "signed_by"
	}
	e := c.Expect
	if !e.OK || !returnsBuild {
		for _, f := range []struct {
			name string
			set  bool
		}{{"signed_by", e.SignedBy != nil}, {"record_signed_by", e.RecordSignedBy != nil}} {
			if f.set {
				return fmt.Sprintf("case %s: expect.%s is set on a case whose call returns no build", c.ID, f.name)
			}
		}
		return ""
	}
	if e.SignedBy == nil {
		return fmt.Sprintf("case %s: its call returns a build and expect.signed_by is missing (a key id, or null for no signer)", c.ID)
	}
	if e.RecordSignedBy != nil && signerText(*e.RecordSignedBy) == signerText(*e.SignedBy) {
		return fmt.Sprintf("case %s: expect.record_signed_by repeats expect.signed_by (%s); leave it out", c.ID, signerText(*e.SignedBy))
	}
	return ""
}

func signerText(s *string) string {
	if s == nil {
		return "null"
	}
	return *s
}

// callShapeProblem refuses request.calls on a call no runner repeats, and two
// shapes the four runners would read differently:
// request.opens on a case whose id does not say it opens (a runner that tests
// the id prefixes first would take another call), and an auth_on_second_origin
// of true on a case that also runs on a transport other than http (only the
// http server's log can say which origin saw a token).
func callShapeProblem(c Case) string {
	if c.Request.Opens != nil && !strings.HasPrefix(c.ID, "open-") {
		return fmt.Sprintf("case %s: request.opens is set on a case whose id does not start with open-", c.ID)
	}
	if c.Request.Calls != nil {
		if kind := callKind(c); kind != "ensure" {
			return fmt.Sprintf("case %s: request.calls is set on a %s call", c.ID, kind)
		}
		if *c.Request.Calls < 2 {
			return fmt.Sprintf("case %s: request.calls is %d; a case that makes one call leaves it out", c.ID, *c.Request.Calls)
		}
	}
	if p := stepsProblem(c); p != "" {
		return p
	}
	if listed := c.Request.Trust == "listed"; listed != (len(c.Request.TrustedKeys) > 0) {
		return fmt.Sprintf("case %s: request.trusted_keys goes with request.trust listed, and only with it", c.ID)
	}
	if a := c.Request.SignatureAlgorithm; a != "" && (a == corpusAlgorithm() || c.Request.Trust != "listed") {
		return fmt.Sprintf("case %s: request.signature_algorithm is %s, which is this corpus's own or has no trust list of its own", c.ID, a)
	}
	if c.Expect.Requests.AuthOnSecondOrigin {
		for _, t := range c.Transports {
			if t != "http" {
				return fmt.Sprintf("case %s: expect.requests.auth_on_second_origin is true on a case that also runs on %s", c.ID, t)
			}
		}
	}
	return ""
}

// authorizationProblem refuses an authorization entry no server log can answer:
// only the http and https transports have one, and a case has one entry for a
// place.
func authorizationProblem(c Case) string {
	seen := map[string]bool{}
	for _, a := range c.Expect.Requests.Authorization {
		at := a.Origin + " " + a.Path
		if seen[at] {
			return fmt.Sprintf("case %s: expect.requests.authorization names %s twice", c.ID, at)
		}
		seen[at] = true
		if want := "/v2/s-" + c.ID + "/"; !strings.HasPrefix(a.Path, want) {
			return fmt.Sprintf("case %s: expect.requests.authorization path %s is not under %s", c.ID, a.Path, want)
		}
		if a.Value != nil && *a.Value == "" {
			return fmt.Sprintf("case %s: expect.requests.authorization has an empty value for %s (null is a request with no header)", c.ID, at)
		}
	}
	if len(seen) > 0 {
		for _, t := range c.Transports {
			if t != "http" && t != "https" {
				return fmt.Sprintf("case %s: expect.requests.authorization is set on a case that also runs on %s, which has no server log", c.ID, t)
			}
		}
	}
	return ""
}

// stepsProblem holds request.steps to what a runner makes of it: one entry for
// each of the opens, the last of them the case's own request, and the case's
// warnings the steps' sum. A runner that made fewer opens, or asked in another
// way than the steps say, would otherwise have two texts to choose from.
func stepsProblem(c Case) string {
	steps := c.Request.Steps
	if steps == nil {
		if c.Request.RevocationCheckS != nil && c.Request.Opens == nil {
			return fmt.Sprintf("case %s: request.revocation_check_s is set on a case that opens nothing", c.ID)
		}
		if c.Request.RevocationRetryS != nil {
			return fmt.Sprintf("case %s: request.revocation_retry_s is set on a case with no open that waits", c.ID)
		}
		return ""
	}
	if c.Request.Opens == nil || *c.Request.Opens != len(steps) {
		return fmt.Sprintf("case %s: request.steps has %d opens and request.opens does not say so", c.ID, len(steps))
	}
	if len(steps) < 2 {
		return fmt.Sprintf("case %s: request.steps has one open, which the case's own request already says", c.ID)
	}
	if waits := slices.ContainsFunc(steps, func(s OpenStep) bool { return s.WaitS > 0 }); waits != (c.Request.RevocationRetryS != nil) {
		return fmt.Sprintf("case %s: request.revocation_retry_s and an open that waits come together", c.ID)
	}
	warnings := 0
	for i, s := range steps {
		warnings += len(s.Expect.Warnings)
		switch {
		case s.Expect.OK && (s.Expect.Manifest == nil || s.Expect.Code != nil || s.Expect.MessageContains != nil):
			return fmt.Sprintf("case %s: open %d succeeds, so it names a manifest and neither a code nor a message", c.ID, i+1)
		case !s.Expect.OK && (s.Expect.Manifest != nil || s.Expect.Code == nil || s.Expect.MessageContains == nil):
			return fmt.Sprintf("case %s: open %d fails, so it names a code and a message and no manifest", c.ID, i+1)
		}
	}
	last, r, e := steps[len(steps)-1], c.Request, c.Expect
	if r.Spelling != last.Spelling || c.Setup.Cache != last.Cache || !slices.Equal(r.Bases, last.Bases) || r.Trust != last.Trust ||
		r.AllowUnsigned != last.AllowUnsigned || r.AllowRevoked != last.AllowRevoked || r.RequireRevocationCheck != last.RequireRevocationCheck {
		return fmt.Sprintf("case %s: its request is not its last open's", c.ID)
	}
	if e.OK != last.Expect.OK || signerText(e.Code) != signerText(last.Expect.Code) || signerText(e.Manifest) != signerText(last.Expect.Manifest) ||
		signerText(e.MessageContains) != signerText(last.Expect.MessageContains) {
		return fmt.Sprintf("case %s: its expect is not its last open's", c.ID)
	}
	if e.Requests.Max != nil {
		return fmt.Sprintf("case %s: each of its opens says how many requests it makes, so expect.requests.max says nothing", c.ID)
	}
	if e.WarningsMax == nil || *e.WarningsMax != warnings {
		return fmt.Sprintf("case %s: its opens give %d warnings, and expect.warnings_max does not say so", c.ID, warnings)
	}
	return ""
}

// proxyProblem holds expect.proxy to the cases that have a stand-in proxy: those
// whose env names it, on a transport that has the fixture server.
func proxyProblem(c Case) string {
	named := false
	for _, v := range c.Env {
		named = named || strings.Contains(v, "{proxy}")
	}
	switch p := c.Expect.Proxy; {
	case named && p == "":
		return fmt.Sprintf("case %s: its env names {proxy} and expect.proxy is missing", c.ID)
	case !named && p != "":
		return fmt.Sprintf("case %s: expect.proxy is set and its env does not name {proxy}", c.ID)
	case p != "" && p != "unasked" && p != "tls" && p != "plain" && p != "untrusted":
		return fmt.Sprintf("case %s: expect.proxy is %q, not unasked, tls, plain or untrusted", c.ID, p)
	}
	for _, t := range c.Transports {
		if named && t != "http" && t != "https" {
			return fmt.Sprintf("case %s: its env names {proxy} on %s, which has no fixture server", c.ID, t)
		}
	}
	return ""
}

// decidedExceptions names every case in which one binding answers otherwise than
// the rest, with the binding. The four give one answer: a case comes on this list
// when the exception has been decided, never to let a difference pass, and every
// runner holds the same list.
var decidedExceptions = map[string][]string{
	"https-proxy":                                  {"python"},
	"https-proxy-certificate-expired":              {"python"},
	"https-proxy-certificate-next-base":            {"python"},
	"https-proxy-certificate-unknown-ca":           {"python"},
	"https-proxy-certificate-wrong-name":           {"python"},
	"https-proxy-http-base":                        {"python"},
	"https-proxy-http-base-certificate-expired":    {"python"},
	"https-proxy-http-base-certificate-unknown-ca": {"python"},
	"https-proxy-http-base-certificate-wrong-name": {"python"},
	"https-proxy-http-variable-alone":              {"python"},
	"https-proxy-https-variable-alone":             {"python"},
	"https-proxy-password":                         {"python"},
	"https-proxy-realm":                            {"python"},
	"https-proxy-redirect-http-to-https":           {"python"},
	"https-proxy-redirect-past-no-proxy":           {"python"},
	"https-proxy-redirect-target":                  {"python"},
}

// exceptionProblem holds expect_in to that list, both ways, and an exception to
// one that says why and that differs.
func exceptionProblem(c Case) string {
	for binding := range c.ExpectIn {
		if !slices.Contains(decidedExceptions[c.ID], binding) {
			return fmt.Sprintf("case %s: expect_in has an entry for %s, which is not on the list of decided exceptions", c.ID, binding)
		}
	}
	for _, binding := range decidedExceptions[c.ID] {
		e, held := c.ExpectIn[binding]
		if !held {
			return fmt.Sprintf("case %s: it is on the list of decided exceptions for %s and has no expect_in entry for it", c.ID, binding)
		}
		if strings.TrimSpace(e.Reason) == "" {
			return fmt.Sprintf("case %s: expect_in for %s gives no reason", c.ID, binding)
		}
		if reflect.DeepEqual(e.Expect, c.Expect) {
			return fmt.Sprintf("case %s: expect_in for %s is the same as expect", c.ID, binding)
		}
	}
	return ""
}

// checkExceptions checks the list against the corpus, and what each exception
// expects as if it were the case's own.
func checkExceptions(cases []Case) {
	ids := map[string]bool{}
	for _, c := range cases {
		ids[c.ID] = true
		for _, p := range []string{exceptionProblem(c), proxyProblem(c)} {
			if p != "" {
				panic("genfixtures: " + p)
			}
		}
		for _, e := range c.ExpectIn {
			c := c
			c.Expect, c.ExpectIn = e.Expect, nil
			checkExpectFitsKind([]Case{c})
			checkRequestPatterns([]Case{c})
			if p := proxyProblem(c); p != "" {
				panic("genfixtures: " + p)
			}
		}
	}
	for id := range decidedExceptions {
		if !ids[id] {
			panic("genfixtures: the list of decided exceptions names " + id + ", which is no case")
		}
	}
}

func checkExpectFitsKind(cases []Case) {
	for _, c := range cases {
		if p := expectFitsKindProblem(c); p != "" {
			panic("genfixtures: " + p)
		}
		if p := signerProblem(c); p != "" {
			panic("genfixtures: " + p)
		}
		if p := callShapeProblem(c); p != "" {
			panic("genfixtures: " + p)
		}
		if p := authorizationProblem(c); p != "" {
			panic("genfixtures: " + p)
		}
	}
}
