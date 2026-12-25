package main

import (
	"bytes"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/klauspost/compress/zstd"
)

// selftest.go — proves --check actually catches drift, the same discipline
// every gate in this repository follows (scripts/lint-public.sh,
// scripts/lint-spelling.sh, ...): a checker nobody has seen fail is not a
// checker. Runs entirely in a throwaway temp directory; never touches the
// real tests/fixtures/fetch-v1/ tree.
func runSelftest(root string) {
	fs := buildAll()
	if len(fs.Paths()) == 0 {
		fatalf("selftest: buildAll produced zero files")
	}

	selftestOnlineTagsExist()
	selftestCacheLayoutsExist()
	selftestLocationHeaders()
	selftestBasesAreNamed()
	selftestBase2ScriptsCanSucceed()
	selftestRedirectsNamed()
	selftestRequestPatterns()
	selftestAddresses()
	selftestExpectFitsKind()
	selftestSigner()
	selftestCallShape()
	selftestExceptions()
	selftestProxy()
	selftestSteps()
	selftestKeepRule()
	selftestLinks()
	selftestCompareTwoRealVersions()
	selftestZstdWindowDeclaration()

	tmp, err := os.MkdirTemp("", "genfixtures-selftest-*")
	if err != nil {
		fatalf("selftest: %v", err)
	}
	defer os.RemoveAll(tmp)

	if err := fs.WriteTo(tmp); err != nil {
		fatalf("selftest: writing to temp dir: %v", err)
	}

	// 1. A fresh write must diff clean against itself.
	clean := fs.Diff(tmp, managedPrefixes)
	if len(clean) != 0 {
		fatalf("selftest: a fresh --write is not clean against its own --check:\n  %v", clean)
	}

	// 2. Flipping one byte of one file must be caught.
	victim := fs.Paths()[0]
	victimPath := filepath.Join(tmp, victim)
	content, err := os.ReadFile(victimPath)
	if err != nil {
		fatalf("selftest: %v", err)
	}
	flipped := append([]byte(nil), content...)
	flipped[0] ^= 0xFF
	if err := os.WriteFile(victimPath, flipped, 0o644); err != nil {
		fatalf("selftest: %v", err)
	}
	problems := fs.Diff(tmp, managedPrefixes)
	if len(problems) == 0 {
		fatalf("selftest: flipping a byte of %s was not caught by --check", victim)
	}

	// 3. Restore it, delete a different file entirely (an "extra file on
	// disk" the generator no longer produces must also be caught — this is
	// what protects a deleted case from leaving its old fixture behind).
	if err := os.WriteFile(victimPath, content, 0o644); err != nil {
		fatalf("selftest: %v", err)
	}
	// Always under trees/ (never beside victim, which may itself be
	// cases.json at the tree root — a prefix Diff walks as a single named
	// file, not a directory, so a sibling placed next to it would never be
	// scanned by any managed-prefix walk).
	extraPath := filepath.Join(tmp, "trees", "unexpected-extra-file.json")
	if err := os.WriteFile(extraPath, []byte("{}"), 0o644); err != nil {
		fatalf("selftest: %v", err)
	}
	problems = fs.Diff(tmp, managedPrefixes)
	if len(problems) == 0 {
		fatalf("selftest: an extra file under a managed prefix was not caught by --check")
	}
	foundExtra := false
	for _, p := range problems {
		if len(p) >= len("extra on disk") && p[:len("extra on disk")] == "extra on disk" {
			foundExtra = true
		}
	}
	if !foundExtra {
		fatalf("selftest: the extra-file problem was not reported as such:\n  %v", problems)
	}

	// 4. Deleting a file the generator DOES produce must be caught as missing.
	if err := os.Remove(extraPath); err != nil {
		fatalf("selftest: %v", err)
	}
	if err := os.Remove(victimPath); err != nil {
		fatalf("selftest: %v", err)
	}
	problems = fs.Diff(tmp, managedPrefixes)
	if len(problems) == 0 {
		fatalf("selftest: a missing generated file was not caught by --check")
	}
}

// selftestOnlineTagsExist proves checkOnlineTagsExist (cases.go) actually
// catches the exact defect class it exists for: an online, non-frozen,
// non-refusal case whose request spelling names a tag its own tree does
// not have — exactly the bug existing-install-noop and index-race-reapply
// shipped with before this generator checked for it. Never touches a real
// tree: the planted mismatch is a throwaway fake, deregistered afterward.
func selftestOnlineTagsExist() {
	fake := NewTree("selftest-online-tags-exist-fake")
	fake.PutManifest("1.2.3.4", ociIndexMediaType, []byte("{}\n"))
	defer delete(allTrees, fake.Name)

	bad := newCase("selftest-planted-mismatch", fake.Name, "file")
	bad.Request.Spelling = "9.9.9.9" // deliberately not "1.2.3.4", the only tag `fake` has

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkOnlineTagsExist did not catch a planted online-case/tag mismatch")
			}
		}()
		checkOnlineTagsExist([]Case{bad})
	}()

	// And the inverse: a case whose spelling DOES match a real tag must
	// never be flagged — a checker that fires on everything is as useless
	// as one that fires on nothing.
	good := newCase("selftest-planted-match", fake.Name, "file")
	good.Request.Spelling = "1.2.3.4"
	checkOnlineTagsExist([]Case{good})

	// Every exemption this check grants must actually exempt: offline,
	// frozen, and an explicit refusal, each paired with a spelling that
	// still would not resolve, so a checker that forgot to look at these
	// fields would otherwise panic here.
	offlineCase := newCase("selftest-planted-offline", fake.Name, "file")
	offlineCase.Request.Spelling = "9.9.9.9"
	offlineCase.Request.Offline = true
	checkOnlineTagsExist([]Case{offlineCase})

	frozenCase := newCase("selftest-planted-frozen", fake.Name, "file")
	frozenCase.Request.Spelling = "9.9.9.9"
	frozenCase.Request.Frozen = true
	checkOnlineTagsExist([]Case{frozenCase})

	refusalCase := newCase("selftest-planted-refusal", fake.Name, "file")
	refusalCase.Request.Spelling = "9.9.9.9"
	refusalCase.Expect.OK = false
	checkOnlineTagsExist([]Case{refusalCase})
}

// selftestCacheLayoutsExist proves checkCacheLayoutsExist (cases.go)
// actually catches the exact defect class preseed-oras shipped with: a
// case naming setup.cache for a layouts/ directory nothing backs. Never
// touches a real tree or the real excludedFromManagement list (it is
// restored before returning).
func selftestCacheLayoutsExist() {
	fs := NewFileSet()
	fs.Put("layouts/written-layout/oci-layout", []byte("{}\n"))

	good := newCase("selftest-cache-good", "selftest-cache-tree", "file")
	good.Setup.Cache = "written-layout"
	checkCacheLayoutsExist([]Case{good}, fs)

	// A planted mismatch: setup.cache names a directory nobody wrote and
	// which is not declared externally-provided either.
	bad := newCase("selftest-cache-bad", "selftest-cache-tree", "file")
	bad.Setup.Cache = "nonexistent-layout"
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkCacheLayoutsExist did not catch a planted missing-layout case")
			}
		}()
		checkCacheLayoutsExist([]Case{bad}, fs)
	}()

	// newCase's own default, "empty" (model.go), names no layouts/
	// directory at all and must never be flagged.
	emptyCase := newCase("selftest-cache-empty", "selftest-cache-tree", "file")
	checkCacheLayoutsExist([]Case{emptyCase}, fs)

	// An externally-provided exemption (excludedFromManagement) that is NOT
	// actually present on disk must still be caught — a case depending on
	// one must be GATED on its presence (cachecases.go's preseed-oras is
	// the real example), never emitted unconditionally. A fake, never-real
	// name proves this without depending on whether the real
	// layouts/oras-preseed/ happens to have landed in this checkout.
	const fakeExemptName = "selftest-fake-externally-provided-layout"
	savedExemptions := excludedFromManagement
	excludedFromManagement = append(append([]string{}, savedExemptions...), "layouts/"+fakeExemptName)
	defer func() { excludedFromManagement = savedExemptions }()

	exemptButAbsent := newCase("selftest-cache-exempt-absent", "selftest-cache-tree", "file")
	exemptButAbsent.Setup.Cache = fakeExemptName
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkCacheLayoutsExist did not catch an externally-provided layout absent on disk")
			}
		}()
		checkCacheLayoutsExist([]Case{exemptButAbsent}, fs)
	}()
}

// selftestLocationHeaders proves validateLocationHeaders (httpcases.go)
// actually catches the exact defect class redirect-cross-origin-drops-auth
// and redirect-limit both shipped with: a doubled scheme, and a Location
// value missing the router's own "/v2/s-<id>/" prefix.
func selftestLocationHeaders() {
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: validateLocationHeaders did not catch a doubled scheme")
			}
		}()
		validateLocationHeaders("selftest-case", []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{
			{Status: intp(302), Headers: map[string]string{"Location": "http://{origin}/v2/s-selftest-case/x"}},
		}}})
	}()

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: validateLocationHeaders did not catch a Location missing the /v2/s-<id>/ prefix")
			}
		}()
		validateLocationHeaders("selftest-case", []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{
			{Status: intp(302), Headers: map[string]string{"Location": "{origin}/v2/chtypes/v1/manifests/x"}},
		}}})
	}()

	// Well-formed Location headers, on both placeholders, must never be
	// flagged — nor may a response with no Location header at all (most of
	// them).
	validateLocationHeaders("selftest-case", []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{
		{Status: intp(302), Headers: map[string]string{"Location": "{origin}/v2/s-selftest-case/chtypes/v1/manifests/x"}},
		{Status: intp(302), Headers: map[string]string{"Location": "{second-origin}/v2/s-selftest-case/chtypes/v1/manifests/x"}},
		{Status: intp(503)},
	}}})
}

// selftestBasesAreNamed proves checkBasesAreNamed refuses a case with no base at
// all, or with an empty variable, and takes one whose base is the variable's.
func selftestBasesAreNamed() {
	refused := func(env map[string]string) (caught bool) {
		defer func() { caught = recover() != nil }()
		c := newCase("selftest-no-base", "selftest-tree", "http")
		c.Request.Bases, c.Env = []string{}, env
		checkBasesAreNamed([]Case{c})
		return false
	}
	if !refused(nil) || !refused(map[string]string{C.Registry.EnvBases: " , "}) {
		fatalf("selftest: checkBasesAreNamed did not catch a case that names no base")
	}
	if refused(map[string]string{"CHTYPES_ARTIFACTS_URL": "https://a.test/r"}) {
		fatalf("selftest: checkBasesAreNamed refused a case whose base is the variable's")
	}
}

// selftestBase2ScriptsCanSucceed proves checkBase2ScriptsCanSucceed
// (cases.go) actually catches the exact defect class mirror-failover-5xx
// and mirror-failover-digest-404 both shipped with: a {base2} case whose
// second origin cannot ever actually serve success (missing entirely, or
// present but all failures).
func selftestBase2ScriptsCanSucceed() {
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkBase2ScriptsCanSucceed did not catch a {base2} case with no http_script")
			}
		}()
		noScript := newCase("selftest-base2-no-script", "selftest-tree", "http")
		noScript.Request.Bases = []string{"{base}", "{base2}"}
		checkBase2ScriptsCanSucceed([]Case{noScript}, NewFileSet())
	}()

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkBase2ScriptsCanSucceed did not catch empty second_origin_routes")
			}
		}()
		fs := NewFileSet()
		fs.Put("http/selftest-base2-empty.json", canonicalJSON(HTTPScript{
			Schema: 1, ID: "selftest-base2-empty", Tree: "selftest-tree",
			Routes:             []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{{FromTree: true}}}},
			SecondOriginRoutes: []httpRoute{},
		}))
		c := newCase("selftest-base2-empty", "selftest-tree", "http")
		c.HTTPScript = strp("selftest-base2-empty")
		c.Request.Bases = []string{"{base}", "{base2}"}
		checkBase2ScriptsCanSucceed([]Case{c}, fs)
	}()

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: checkBase2ScriptsCanSucceed did not catch all-failure second_origin_routes")
			}
		}()
		fs := NewFileSet()
		fs.Put("http/selftest-base2-allfail.json", canonicalJSON(HTTPScript{
			Schema: 1, ID: "selftest-base2-allfail", Tree: "selftest-tree",
			Routes:             []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{{Status: intp(503)}}}},
			SecondOriginRoutes: []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{{Status: intp(503)}}}},
		}))
		c := newCase("selftest-base2-allfail", "selftest-tree", "http")
		c.HTTPScript = strp("selftest-base2-allfail")
		c.Request.Bases = []string{"{base}", "{base2}"}
		checkBase2ScriptsCanSucceed([]Case{c}, fs)
	}()

	// The inverse: a genuinely succeeding second_origin_routes must pass.
	fsGood := NewFileSet()
	fsGood.Put("http/selftest-base2-good.json", canonicalJSON(HTTPScript{
		Schema: 1, ID: "selftest-base2-good", Tree: "selftest-tree",
		Routes:             []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{{Status: intp(503)}}}},
		SecondOriginRoutes: []httpRoute{{Method: "GET", Path: "/x", Responses: []httpResponse{{FromTree: true}}}},
	}))
	good := newCase("selftest-base2-good", "selftest-tree", "http")
	good.HTTPScript = strp("selftest-base2-good")
	good.Request.Bases = []string{"{base}", "{base2}"}
	checkBase2ScriptsCanSucceed([]Case{good}, fsGood)

	// A case that does not use {base2} at all must never be flagged, even
	// with no script and no fs entries.
	plain := newCase("selftest-base2-not-used", "selftest-tree", "http")
	checkBase2ScriptsCanSucceed([]Case{plain}, NewFileSet())
}

// selftestCompareTwoRealVersions proves mustCompareTwoRealVersions
// (trust.go) actually catches the exact defect class predicate-wrong-version
// shipped with: a symbolic (non-version) request spelling, a symbolic
// predicate version, and the two being equal (no actual mismatch).
func selftestCompareTwoRealVersions() {
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: mustCompareTwoRealVersions did not catch a symbolic (non-version) request spelling")
			}
		}()
		mustCompareTwoRealVersions("selftest-case", "t-wrong-version", "26.7.1.1")
	}()

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: mustCompareTwoRealVersions did not catch a symbolic predicate version")
			}
		}()
		mustCompareTwoRealVersions("selftest-case", "26.8.1.5", "not-a-version")
	}()

	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: mustCompareTwoRealVersions did not catch two equal versions")
			}
		}()
		mustCompareTwoRealVersions("selftest-case", "26.8.1.5", "26.8.1.5")
	}()

	// The inverse: two distinct, real versions must never be flagged.
	mustCompareTwoRealVersions("selftest-case", "26.8.1.5", "26.7.1.1")
}

// selftestZstdWindowDeclaration proves mustDeclareOversizeWindow
// (tarzstd.go) actually catches the exact defect class zstd-window-too-large
// shipped with: a frame whose Window_Descriptor byte does NOT declare a
// windowLog above limits.zstd_window_log_max (because zstd.WithWindowSize
// does not raise the declared window for small content), and the
// Single_Segment case where there is no Window_Descriptor byte at all.
func selftestZstdWindowDeclaration() {
	base := zstdEncode([]byte("selftest payload, deliberately tiny"), zstd.WithSingleSegment(false))

	// A planted TOO-SMALL window (exponent 5 => windowLog 15, under the
	// cap) must be caught.
	tooSmall := append([]byte(nil), base...)
	patchZstdWindowDescriptor(tooSmall, 5)
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: mustDeclareOversizeWindow did not catch a planted too-small window")
			}
		}()
		mustDeclareOversizeWindow(tooSmall)
	}()

	// The inverse: a genuinely oversized declaration must never be flagged.
	oversize := append([]byte(nil), base...)
	patchZstdWindowDescriptor(oversize, 25)
	mustDeclareOversizeWindow(oversize)

	// A Single_Segment frame has no Window_Descriptor byte at all — must be
	// caught too, not panic on a nil dereference or silently pass.
	singleSegment := zstdEncode([]byte("selftest payload, deliberately tiny"), zstd.WithSingleSegment(true))
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: mustDeclareOversizeWindow did not catch a Single_Segment frame (no Window_Descriptor to check)")
			}
		}()
		mustDeclareOversizeWindow(singleSegment)
	}()

	// And patchZstdWindowDescriptor itself must refuse to silently corrupt a
	// byte that is not actually a Window_Descriptor.
	func() {
		defer func() {
			if r := recover(); r == nil {
				fatalf("selftest: patchZstdWindowDescriptor did not refuse a Single_Segment frame")
			}
		}()
		patchZstdWindowDescriptor(append([]byte(nil), singleSegment...), 25)
	}()
}

// wantProblem fails the selftest unless got is exactly want.
func wantProblem(check, got, want string) {
	if got != want {
		fatalf("selftest: %s: got %q, want %q", check, got, want)
	}
}

// selftestRedirectsNamed proves redirectProblem catches a scripted redirect
// that its case does not name, a name no Location points to, and a name on a
// script that never redirects; and passes the well-formed pair.
func selftestRedirectsNamed() {
	script := &HTTPScript{Routes: []httpRoute{{Method: "GET", Path: "/v2/chtypes/v1/manifests/26.12", Responses: []httpResponse{
		{Status: intp(302), Headers: map[string]string{"Location": "{second-origin}/v2/s-planted-redirect/x"}},
	}}}}
	plain := &HTTPScript{Routes: []httpRoute{{Method: "GET", Path: "/v2/chtypes/v1/manifests/26.12", Responses: []httpResponse{{FromTree: true}}}}}

	c := newCase("planted-redirect", "http-basic", "http")
	wantProblem("redirect named", redirectProblem(c, script),
		"case planted-redirect: its http script redirects (302 at GET /v2/chtypes/v1/manifests/26.12) but expect.requests.redirects_followed is empty")

	c.Expect.Requests.RedirectsFollowed = []RedirectTarget{{Origin: "second", Path: "/v2/s-planted-redirect/y"}}
	wantProblem("redirect target", redirectProblem(c, script),
		"case planted-redirect: redirects_followed names second /v2/s-planted-redirect/y, which no scripted Location points to")

	c.Expect.Requests.RedirectsFollowed = []RedirectTarget{{Origin: "primary", Path: "/v2/s-planted-redirect/x"}}
	wantProblem("redirect origin", redirectProblem(c, script),
		"case planted-redirect: redirects_followed names primary /v2/s-planted-redirect/x, which no scripted Location points to")

	c.Expect.Requests.RedirectsFollowed = []RedirectTarget{{Origin: "second", Path: "/v2/s-planted-redirect/x"}}
	wantProblem("redirect well formed", redirectProblem(c, script), "")

	c.Transports = []string{"file", "http"}
	if redirectProblem(c, script) == "" {
		fatalf("selftest: a redirecting case on more than the http transport was not caught")
	}

	plainCase := newCase("planted-plain", "http-basic", "http")
	plainCase.Expect.Requests.RedirectsFollowed = []RedirectTarget{{Origin: "primary", Path: "/v2/s-planted-plain/x"}}
	if redirectProblem(plainCase, plain) == "" {
		fatalf("selftest: a redirects_followed entry on a script with no 3xx was not caught")
	}
	plainCase.Expect.Requests.RedirectsFollowed = []RedirectTarget{}
	wantProblem("no redirect", redirectProblem(plainCase, plain), "")
	wantProblem("no script", redirectProblem(newCase("planted-file", "t", "file"), nil), "")
}

// selftestExceptions proves exceptionProblem holds expect_in to the list, both
// ways, and refuses an exception with no reason and one that is none.
func selftestExceptions() {
	c := newCase("line-ok", "t", "file")
	c.ExpectIn = map[string]Exception{"python": {Reason: "planted", Expect: Expect{}}}
	wantProblem("an exception nobody decided", exceptionProblem(c),
		"case line-ok: expect_in has an entry for python, which is not on the list of decided exceptions")
	c = newCase("https-proxy", "t", "https")
	wantProblem("a decided exception that is missing", exceptionProblem(c),
		"case https-proxy: it is on the list of decided exceptions for python and has no expect_in entry for it")
	c.ExpectIn = map[string]Exception{"python": {Reason: " ", Expect: Expect{}}}
	wantProblem("an exception with no reason", exceptionProblem(c), "case https-proxy: expect_in for python gives no reason")
	c.ExpectIn = map[string]Exception{"python": {Reason: "planted", Expect: c.Expect}}
	wantProblem("an exception that is none", exceptionProblem(c), "case https-proxy: expect_in for python is the same as expect")
	c.ExpectIn = map[string]Exception{"python": {Reason: "planted", Expect: Expect{}}, "go": {Reason: "planted", Expect: Expect{}}}
	wantProblem("another binding's", exceptionProblem(c),
		"case https-proxy: expect_in has an entry for go, which is not on the list of decided exceptions")
	delete(c.ExpectIn, "go")
	wantProblem("a decided exception", exceptionProblem(c), "")
}

// selftestProxy proves proxyProblem ties expect.proxy to a case that names the
// stand-in proxy.
func selftestProxy() {
	c := newCase("planted-proxy", "t", "https")
	c.Expect.Proxy = "tls"
	wantProblem("a proxy no variable names", proxyProblem(c), "case planted-proxy: expect.proxy is set and its env does not name {proxy}")
	c.Env = map[string]string{"HTTPS_PROXY": "http://{proxy}"}
	wantProblem("a proxy", proxyProblem(c), "")
	c.Expect.Proxy = ""
	wantProblem("a proxy nothing is asked of", proxyProblem(c), "case planted-proxy: its env names {proxy} and expect.proxy is missing")
	c.Expect.Proxy = "direct"
	wantProblem("an unknown word", proxyProblem(c), `case planted-proxy: expect.proxy is "direct", not unasked, tls, plain or untrusted`)
	c.Expect.Proxy, c.Transports = "tls", []string{"file"}
	wantProblem("no server", proxyProblem(c), "case planted-proxy: its env names {proxy} on file, which has no fixture server")
}

// selftestRequestPatterns proves requestPatternProblem accepts the four forms
// a runner reads and refuses anything else, an unclosed group included.
func selftestRequestPatterns() {
	c := newCase("planted", "t", "file")
	c.Expect.Requests.NoneMatching = []string{"GET .*/manifests/(26"}
	wantProblem("unparseable pattern", requestPatternProblem(c), `case planted: unparseable request pattern "GET .*/manifests/(26"`)

	for _, ok := range []string{
		"GET .*/blobs/sha256:0a1b", "GET .*/manifests/26.8$", "GET .*/manifests/(?!sha256:)", "never-contacted", "--fp-",
	} {
		c.Expect.Requests.NoneMatching = []string{ok}
		wantProblem("accepted pattern "+ok, requestPatternProblem(c), "")
	}
	for _, bad := range []string{"GET .*/a+", "GET /a", "GET .*", "a b", "", "GET .*/manifests/(?!sha256:)$", "^GET .*/a"} {
		c.Expect.Requests.NoneMatching = []string{bad}
		if requestPatternProblem(c) == "" {
			fatalf("selftest: request pattern %q was not refused", bad)
		}
	}
}

// selftestExpectFitsKind proves expectFitsKindProblem refuses a field the
// call cannot produce, naming the case, the field and the kind.
func selftestExpectFitsKind() {
	c := newCase("list-tags-planted", "t", "file")
	c.Expect.Version = strp("26.8")
	wantProblem("version on a listing", expectFitsKindProblem(c),
		"case list-tags-planted: expect.version is set on a list-tags call, which returns no version")

	c = newCase("list-tags-planted", "t", "file")
	c.Expect.Build = strp("20261001.183455")
	wantProblem("build on a listing", expectFitsKindProblem(c),
		"case list-tags-planted: expect.build is set on a list-tags call, which returns no build")

	c = newCase("resolve-build-planted", "t", "file")
	c.Expect.Build = strp("20261001.183455")
	wantProblem("build on a resolve", expectFitsKindProblem(c),
		"case resolve-build-planted: expect.build is set on a resolve-build call, which returns no build")

	c = newCase("goldens-planted", "t", "file")
	c.Expect.Version = strp("26.8")
	if expectFitsKindProblem(c) == "" {
		fatalf("selftest: a version on a goldens call was not refused")
	}

	c = newCase("line-ok", "t", "file")
	c.Expect.Version = strp("26.8")
	c.Expect.Build = strp("20261001.183455")
	wantProblem("a build on an ensure", expectFitsKindProblem(c), "")
}

// selftestSigner proves signerProblem refuses a case that returns a build and
// names no signer, a signer on a case that returns no build, and a record's
// signer that repeats the build's; and passes null, which is a value.
func selftestSigner() {
	const missing = ": its call returns a build and expect.signed_by is missing (a key id, or null for no signer)"
	for _, id := range []string{"line-ok", "resolve-installed-planted", "open-planted"} {
		c := newCase(id, "t", "file")
		if id == "open-planted" {
			c.Request.Opens = intp(1)
		}
		wantProblem("no signer on "+id, signerProblem(c), "case "+id+missing)
		c.Expect.SignedBy = noSigner()
		wantProblem("a null signer on "+id, signerProblem(c), "")
		c.Expect.SignedBy = signedBy(testKey)
		wantProblem("a signer on "+id, signerProblem(c), "")
	}

	c := newCase("planted-refused", "t", "file")
	c.Expect.OK = false
	wantProblem("no signer on a refusal", signerProblem(c), "")
	c.Expect.SignedBy = noSigner()
	wantProblem("a signer on a refusal", signerProblem(c),
		"case planted-refused: expect.signed_by is set on a case whose call returns no build")

	c = newCase("goldens-planted", "t", "file")
	wantProblem("no signer on a goldens call", signerProblem(c), "")
	c.Expect.RecordSignedBy = signedBy(testKey)
	wantProblem("a record's signer on a goldens call", signerProblem(c),
		"case goldens-planted: expect.record_signed_by is set on a case whose call returns no build")

	c = newCase("planted-record", "t", "file")
	c.Expect.SignedBy = noSigner()
	c.Expect.RecordSignedBy = signedBy(testKey)
	wantProblem("a record with another signer", signerProblem(c), "")
	c.Expect.RecordSignedBy = noSigner()
	wantProblem("a record's signer said twice", signerProblem(c),
		"case planted-record: expect.record_signed_by repeats expect.signed_by (null); leave it out")
}

// selftestCallShape proves callShapeProblem refuses request.calls on a call no
// runner repeats and a count of one, request.opens on a case
// whose id is not an open- id, and auth_on_second_origin on a case that runs
// on more than the http transport; and passes the well-formed cases.
// selftestSteps plants each way a case's opens and its own text can differ.
func selftestSteps() {
	planted := func(edit func(c *Case)) Case {
		c := newCase("open-planted", "t", "file")
		two := []OpenStep{
			{Spelling: "1.1", Cache: "a", Bases: []string{"{base}"}, Trust: "test", Expect: StepExpect{OK: true, Manifest: strp("m"), Warnings: []string{"w"}, Requests: 2}},
			{Spelling: "1.1", Cache: "a", Bases: []string{"{base}"}, Trust: "test", Expect: StepExpect{Code: strp("C"), MessageContains: strp("why"), Warnings: []string{}, Requests: 3}},
		}
		c.setSteps(two, PlatformArtifact{})
		edit(&c)
		return c
	}
	wantProblem("opens as the case says", callShapeProblem(planted(func(*Case) {})), "")
	for _, p := range []struct {
		what, want string
		edit       func(c *Case)
	}{
		{"one open too few", "case open-planted: request.steps has 1 opens and request.opens does not say so",
			func(c *Case) { c.Request.Steps = c.Request.Steps[:1] }},
		{"steps with no opens", "case open-planted: request.steps has 2 opens and request.opens does not say so",
			func(c *Case) { c.Request.Opens = nil }},
		{"one open as a step", "case open-planted: request.steps has one open, which the case's own request already says",
			func(c *Case) { c.Request.Steps, c.Request.Opens = c.Request.Steps[:1], intp(1) }},
		{"a success with a code", "case open-planted: open 1 succeeds, so it names a manifest and neither a code nor a message",
			func(c *Case) { c.Request.Steps[0].Expect.Code = strp("C") }},
		{"a failure with no message", "case open-planted: open 2 fails, so it names a code and a message and no manifest",
			func(c *Case) { c.Request.Steps[1].Expect.MessageContains = nil }},
		{"a wait for nothing", "case open-planted: request.revocation_retry_s and an open that waits come together",
			func(c *Case) { c.Request.Steps[1].WaitS = 1 }},
		{"another request", "case open-planted: its request is not its last open's",
			func(c *Case) { c.Request.Trust = "release" }},
		{"another outcome", "case open-planted: its expect is not its last open's",
			func(c *Case) { c.Expect.Code = strp("D") }},
		{"a second count of requests", "case open-planted: each of its opens says how many requests it makes, so expect.requests.max says nothing",
			func(c *Case) { c.Expect.Requests.Max = intp(5) }},
		{"another count of warnings", "case open-planted: its opens give 1 warnings, and expect.warnings_max does not say so",
			func(c *Case) { c.Expect.WarningsMax = intp(2) }},
	} {
		wantProblem(p.what, callShapeProblem(planted(p.edit)), p.want)
	}
	c := newCase("planted-deadline", "t", "file")
	deadline := 1.0
	c.Request.RevocationCheckS = &deadline
	retried := newCase("planted-retry", "t", "file")
	retried.Request.RevocationRetryS = &deadline
	wantProblem("a time to wait with no open", callShapeProblem(retried), "case planted-retry: request.revocation_retry_s is set on a case with no open that waits")
	wantProblem("a deadline with no open", callShapeProblem(c), "case planted-deadline: request.revocation_check_s is set on a case that opens nothing")
}

// selftestKeepRule breaks the rule for what a process keeps in one way at a
// time, and requires a case that would then expect something else: a part of the
// rule no case depends on is a part a binding could leave out.
func selftestKeepRule() {
	if !revocationCorpus() {
		return
	}
	if len(keptOpens) == 0 {
		fatalf("selftest: no case opens several times in one process")
	}
	broken := brokenRules()
	for _, name := range slices.Sorted(maps.Keys(broken)) {
		var changed []string
		for _, id := range slices.Sorted(maps.Keys(keptOpens)) {
			if !bytes.Equal(canonicalJSON(theRule.steps(keptOpens[id])), canonicalJSON(broken[name].steps(keptOpens[id]))) {
				changed = append(changed, id)
			}
		}
		if len(changed) == 0 {
			fatalf("selftest: no case changes when %s", name)
		}
		fmt.Printf("selftest: when %s, %d cases change: %s\n", name, len(changed), strings.Join(changed, " "))
	}
}

func selftestCallShape() {
	c := newCase("resolve-build-planted", "t", "file")
	c.Request.Opens = intp(2)
	wantProblem("opens on a resolve", callShapeProblem(c),
		"case resolve-build-planted: request.opens is set on a case whose id does not start with open-")

	c = newCase("open-planted", "t", "file")
	c.Request.Opens = intp(2)
	wantProblem("opens on an open", callShapeProblem(c), "")

	c = newCase("goldens-planted", "t", "file")
	c.Request.Calls = intp(2)
	wantProblem("calls on a goldens call", callShapeProblem(c),
		"case goldens-planted: request.calls is set on a goldens call")

	c = newCase("planted-calls", "t", "file")
	c.Request.Calls = intp(1)
	wantProblem("one call spelled out", callShapeProblem(c),
		"case planted-calls: request.calls is 1; a case that makes one call leaves it out")
	c.Request.Calls = intp(2)
	wantProblem("two calls", callShapeProblem(c), "")

	c = newCase("planted-auth", "t", "http", "file")
	c.Expect.Requests.AuthOnSecondOrigin = true
	wantProblem("auth on two transports", callShapeProblem(c),
		"case planted-auth: expect.requests.auth_on_second_origin is true on a case that also runs on file")

	c = newCase("planted-auth", "t", "http")
	c.Expect.Requests.AuthOnSecondOrigin = true
	wantProblem("auth on http alone", callShapeProblem(c), "")

	c = newCase("resolve-installed-planted", "t", "file")
	c.Expect.Sleeps = []float64{4}
	wantProblem("sleeps on a resolve-installed", expectFitsKindProblem(c),
		"case resolve-installed-planted: expect.sleeps is set on a resolve-installed call, which returns no sleeps")
}

// selftestLinks proves that a link is written as one, that --check sees one that
// leads elsewhere, one that a file replaced and one that is gone, and that no
// link has an absolute target.
func selftestLinks() {
	tmp, err := os.MkdirTemp("", "genfixtures-links-*")
	if err != nil {
		fatalf("selftest: %v", err)
	}
	defer os.RemoveAll(tmp)
	fs := NewFileSet()
	fs.Put("trees/file", []byte("x"))
	fs.Link("trees/link", "file")
	link := filepath.Join(tmp, "trees", "link")
	must := func(errs ...error) {
		for _, err := range errs {
			if err != nil {
				fatalf("selftest: links: %v", err)
			}
		}
	}
	diff := func(want string) {
		got := strings.Join(fs.Diff(tmp, []string{"trees"}), "; ")
		if got != want {
			fatalf("selftest: links: --check says %q, want %q", got, want)
		}
	}
	must(fs.WriteTo(tmp))
	diff("")
	must(os.Remove(link), os.Symlink("elsewhere", link))
	diff("link differs: trees/link")
	must(os.Remove(link), os.WriteFile(link, []byte("x"), 0o644))
	diff("link differs: trees/link")
	must(os.Remove(link))
	diff("missing on disk: trees/link")
	defer func() {
		if recover() == nil {
			fatalf("selftest: a link with an absolute target was not refused")
		}
	}()
	fs.Link("trees/absolute", "/file")
}

// selftestAddresses proves addressProblem refuses a case whose base, redirect
// target or realm has a malformed host that the case does not expect to be
// refused, and one that expects the refusal of a well-formed address.
func selftestAddresses() {
	const bad = "https://a..test/r"
	c := newCase("planted", "t", "http")
	c.Request.Bases = []string{"{base}", bad}
	wantProblem("a malformed base in a case that succeeds", addressProblem(c, nil),
		`case planted: the address "https://a..test/r" is malformed, and the case does not expect its refusal`)
	c.refuses("CHTYPES_SOURCE_UNREACHABLE", "a..test")
	if addressProblem(c, nil) == "" {
		fatalf("selftest: a malformed base in a case that expects an unreachable one was not caught")
	}
	c.refuses(codeMalformedSource, textMalformed)
	wantProblem("a malformed base that is refused", addressProblem(c, nil), "")
	c.Request.Bases = []string{"{base}", "https://" + unresolvedHost + "/r"}
	if addressProblem(c, nil) == "" {
		fatalf("selftest: a case that expects a malformed address and names none was not caught")
	}

	c = newCase("planted", "t", "http")
	c.Request.Bases = []string{}
	c.Env = map[string]string{C.Registry.EnvBases: "{base}, " + bad}
	if addressProblem(c, nil) == "" {
		fatalf("selftest: a malformed base in %s was not caught", C.Registry.EnvBases)
	}

	c = newCase("planted", "t", "http")
	c.Request.Bases = []string{"{base}"}
	c.Request.Steps = []OpenStep{{Bases: []string{"{base}"}}, {Bases: []string{bad}}}
	wantProblem("a malformed base of a step", addressProblem(c, nil),
		`case planted step 1: the address "https://a..test/r" is malformed, and the case does not expect its refusal`)

	for header, value := range map[string]string{"Location": "http://a..test/x", "WWW-Authenticate": `Bearer realm="https://a..test/token"`} {
		c = newCase("planted", "t", "http")
		c.Request.Bases = []string{"{base}"}
		script := &HTTPScript{SecondOriginRoutes: []httpRoute{{Responses: []httpResponse{{Headers: map[string]string{header: value}}}}}}
		if addressProblem(c, script) == "" {
			fatalf("selftest: a %s with a malformed host in a case that succeeds was not caught", header)
		}
		code := map[string]string{"Location": codeRefusedTarget, "WWW-Authenticate": codeRefusedRealm}[header]
		c.refuses(code, "")
		wantProblem("a refused "+header, addressProblem(c, script), "")
	}
}
