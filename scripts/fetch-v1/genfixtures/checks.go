package main

import (
	"encoding/json"
	"fmt"
	"regexp"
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
	for _, routes := range [][]httpRoute{script.Routes, script.SecondOriginRoutes} {
		for _, route := range routes {
			for _, resp := range route.Responses {
				if resp.Status == nil || *resp.Status < 300 || *resp.Status > 399 {
					continue
				}
				loc := resp.Headers["Location"]
				if rest, ok := strings.CutPrefix(loc, "{second-origin}"); ok {
					out = append(out, RedirectTarget{Origin: "second", Path: rest})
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
		for _, routes := range [][]httpRoute{script.Routes, script.SecondOriginRoutes} {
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
	if len(c.Transports) != 1 || c.Transports[0] != "http" {
		return fmt.Sprintf("case %s: its http script redirects, so its transports must be [http] only", c.ID)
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
		"warnings_max", "lock_after", "records_intact", "message_contains", "message_excludes", "stored_revocations"},
	"open": {"version", "build", "manifest", "library_sha256", "signed_by", "record_signed_by", "code", "sleeps", "warnings",
		"warnings_max", "records_intact", "message_contains", "message_excludes", "stored_revocations"},
	"resolve-installed": {"version", "build", "manifest", "library_sha256", "signed_by", "record_signed_by", "code", "warnings",
		"warnings_max", "records_intact", "message_contains", "message_excludes"},
	"resolve-build": {"code", "sleeps", "warnings", "warnings_max", "message_contains", "message_excludes", "resolutions"},
	"prune":         {"code", "records_intact", "message_contains", "message_excludes", "prune"},
	"list-tags":     {"code", "sleeps", "message_contains", "message_excludes", "tags"},
	"goldens": {"manifest", "library_sha256", "code", "sleeps", "warnings", "warnings_max",
		"message_contains", "message_excludes"},
	"fixtures": {"manifest", "library_sha256", "code", "sleeps", "warnings", "warnings_max",
		"message_contains", "message_excludes"},
}

func expectFitsKindProblem(c Case) string {
	kind := callKind(c)
	allowed := map[string]bool{}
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

// callShapeProblem refuses two shapes the four runners would read differently:
// request.opens on a case whose id does not say it opens (a runner that tests
// the id prefixes first would take another call), and an auth_on_second_origin
// of true on a case that also runs on a transport other than http (only the
// http server's log can say which origin saw a token).
func callShapeProblem(c Case) string {
	if c.Request.Opens != nil && !strings.HasPrefix(c.ID, "open-") {
		return fmt.Sprintf("case %s: request.opens is set on a case whose id does not start with open-", c.ID)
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
	}
}
