package main

import (
	"fmt"
	"maps"
	"math"
	"slices"
	"strings"
)

// keptcases.go — what a process may keep of the installed-build revocation
// check (docs/guides/fetch-v1.md, "What a process keeps of a check"), as cases
// that open several times in one process, each open with servers, trusted keys
// and a cache of its own (request.steps).
//
// The rule is written down once, as keepRule, and every open's expectation is
// derived from it: a case says only what the servers would answer each open if
// it asked. runSelftest breaks the rule in one way at a time and requires a case
// whose expectations change, so no part of it is without one.

// ---- the rule --------------------------------------------------------------

type answer int

const (
	notRevoked answer = iota // a listing was read, and nothing in it refuses the build
	isRevoked                // a verified revocation
	unread                   // the check could not be completed
)

// past is what became of the listing at the servers a check asked before the one
// whose listing it took.
type past int

const (
	noOther     past = iota // there was none
	allAnswered             // each answered: with a 404, or a listing that names no signature
	oneFailed               // one gave no answer
)

// checked is what one check finds: how many requests it makes, its answer, and
// the text that goes with it (a revocation's message, the warning about one that
// does not verify, or the rest of the warning that the check could not be made),
// or the code.
type checked struct {
	requests int
	answer   answer
	text     string
	code     string // of an unread check, where the check is required
	past     past   // what the servers asked before the one that answered made of the listing
	late     bool   // the check ran into its deadline
	beside   bool   // another revocation the listing names could not be read
}

// The deadline the cases that wait for it run under, the most one such open may
// take, and how long that is remembered in the case that waits for its end, all in
// seconds.
const checkS, limitS, retryS = 1, 3, 5

// keptOpen is one open: what it is called with, and what its check would find if
// it made one now.
type keptOpen struct {
	art          PlatformArtifact
	fact         string // the one of recordFacts its cache's record states otherwise than art, if any
	cache        string // the cache its check finds
	lookedUp     string // the cache its lookup found, where another process replaced that one before the check
	gone         bool   // the check finds no record of the build its lookup answered with
	bases        []string
	trust        string
	token        string
	unsigned     bool // the call takes the build unsigned
	strict       bool
	allowRevoked bool
	finds        checked
	stored       bool    // its cache holds the revocation it finds, so it asks no server
	wait         float64 // after the open before it, in seconds
	secondsMax   float64 // 0 is no limit of its own
}

// keepRule is what one open leaves for the next in the same process.
type keepRule struct {
	// key names the calls one check answers for.
	key func(o keptOpen, i int) string
	// keeps is whether an answer is kept.
	keeps func(found checked) bool
	late  lateRule
}

// lateRule is what a check that ran into its deadline leaves for the next checks
// of the same servers, for a time.
type lateRule struct {
	// list names the servers it stands for.
	list func(o keptOpen) string
	// starts is whether a check that found this is remembered, and ends whether it
	// ends what an earlier one left.
	starts, ends func(found checked) bool
	// asks is whether an open asks all the same.
	asks  func(o keptOpen) bool
	lasts float64 // in seconds
	// Ways to get it wrong, false in theRule: it answers before what is kept or
	// stored, each use of it makes it last longer, an open it answers leaves "not
	// revoked" behind, and it answers an open whose record is gone.
	first, extended, kept, beforeRecord bool
}

func keyOf(parts ...string) string { return strings.Join(parts, "|") }

// keyParts is what the rule's key is made of. The two digests stand for all that
// the case's own record says, and fact for what another record says otherwise.
func (o keptOpen) keyParts() (build, bases, trust, judged string) {
	judged = "signed"
	if o.unsigned {
		judged = "unsigned"
	}
	return strings.Join([]string{o.art.ManifestDesc.Digest, o.art.LayerDesc.Digest, o.fact}, " "), strings.Join(o.bases, " "), o.trust, judged
}

// recordFacts is what a record says of a build that a revocation is compared
// with, beside the manifest's digest, and another value for each.
var recordFacts = []struct {
	name  string
	alter func(record *recordDoc)
}{
	{"layer", func(record *recordDoc) { record.Digests.Layer = "sha256:" + fakeHex("another layer", 64) }},
	{"abi", func(record *recordDoc) { record.Predicate.ABI++ }},
	{"abi_fingerprint", func(record *recordDoc) { record.Predicate.ABIFingerprint = "sha256:" + fakeHex("another ABI", 64) }},
	{"os", func(record *recordDoc) { record.Predicate.OS = "darwin" }},
	{"arch", func(record *recordDoc) { record.Predicate.Arch = "amd64" }},
	{"clickhouse_version", func(record *recordDoc) { record.Predicate.ClickHouseVersion = "26.17.2.9" }},
	{"build", func(record *recordDoc) { record.Predicate.Build = "20261017.000099" }},
}

// theRule: a completed check, for the same build as its cache's record describes
// it (a revocation is compared with that), the same servers and repositories in
// the same order, the same trusted keys, and the same judgment of the build as
// signed or not, and the same token, by which a server may answer. A base names
// both a server and a repository.
var theRule = keepRule{
	key: func(o keptOpen, _ int) string {
		build, bases, trust, judged := o.keyParts()
		return keyOf(build, bases, trust, judged, o.token)
	},
	keeps: func(found checked) bool { return found.answer != unread },
	late: lateRule{
		list:   func(o keptOpen) string { return keyOf(append(slices.Clone(o.bases), o.token)...) },
		starts: func(found checked) bool { return found.late },
		ends:   func(found checked) bool { return !found.late },
		asks:   func(o keptOpen) bool { return o.strict },
		lasts:  retryS,
	},
}

// steps is what each open must do under r, in order.
func (r keepRule) steps(opens []keptOpen) []OpenStep {
	kept := map[string]checked{}
	now, until := 0.0, map[string]float64{} // the time, and until when a list of servers is not asked
	var out []OpenStep
	for i, o := range opens {
		now += o.wait
		if o.gone && !(r.late.beforeRecord && now < until[r.late.list(o)] && !r.late.asks(o)) {
			// No build to check, whatever is kept of it, and so none to load.
			out = append(out, OpenStep{
				Spelling: o.art.Predicate.ClickHouseVersion, Cache: o.lookedUp, CacheAtCheck: strp(o.cache), Bases: o.bases, Trust: o.trust,
				AllowUnsigned: o.unsigned, AllowRevoked: o.allowRevoked, RequireRevocationCheck: o.strict, Token: o.token,
				Expect: StepExpect{Code: strp("CHTYPES_ARTIFACT_MISSING"), MessageContains: strp(o.art.Predicate.ClickHouseVersion), Warnings: []string{}},
			})
			continue
		}
		found, have := kept[r.key(o, i)]
		list := r.late.list(o)
		if now < until[list] && !r.late.asks(o) && (r.late.first || !have && !o.stored) {
			have, found = false, checked{answer: unread}
			if r.late.extended {
				until[list] = now + r.late.lasts
			}
			if r.late.kept {
				kept[r.key(o, i)] = checked{answer: notRevoked}
			}
		} else if have {
			// Kept: no request, and nothing said again about a revocation that
			// did not verify.
			found.requests = 0
			if found.answer != isRevoked {
				found.text = ""
			}
		} else {
			found = o.finds
			if found.late {
				now += checkS
			}
			if r.late.starts(found) {
				until[list] = now + r.late.lasts
			} else if !o.stored && r.late.ends(found) {
				delete(until, list)
			}
			if r.keeps(found) {
				kept[r.key(o, i)] = found
			}
		}
		s := OpenStep{
			Spelling: o.art.Predicate.ClickHouseVersion, Cache: o.cache, Bases: o.bases, Trust: o.trust,
			AllowUnsigned: o.unsigned, AllowRevoked: o.allowRevoked, RequireRevocationCheck: o.strict, Token: o.token, WaitS: o.wait,
			Expect: StepExpect{OK: true, Warnings: []string{}, Requests: found.requests},
		}
		if o.secondsMax > 0 {
			limit := o.secondsMax
			s.Expect.SecondsMax = &limit
		}
		if o.lookedUp != "" {
			s.Cache, s.CacheAtCheck = o.lookedUp, strp(o.cache)
		} else if o.unsigned {
			s.Expect.Warnings = append(s.Expect.Warnings, C.Texts.WarningUnsigned)
		}
		refuse := func(code, message string) {
			s.Expect.OK, s.Expect.Code, s.Expect.MessageContains = false, strp(code), strp(message)
		}
		switch {
		case found.answer == isRevoked && o.allowRevoked:
			s.Expect.Warnings = append(s.Expect.Warnings, allowingWarning+found.text)
		case found.answer == isRevoked:
			refuse("CHTYPES_ARTIFACT_REVOKED", found.text)
		case found.answer == unread && have:
			// Only a broken rule keeps this, and then says nothing.
		case found.answer == unread && o.strict:
			refuse(found.code, notCheckedWarning(o.art.ManifestDesc.Digest)+found.text)
		case found.answer == unread:
			s.Expect.Warnings = append(s.Expect.Warnings, notCheckedWarning(o.art.ManifestDesc.Digest)+found.text)
		case found.text != "":
			s.Expect.Warnings = append(s.Expect.Warnings, found.text)
		}
		if s.Expect.OK {
			s.Expect.Manifest = strp(o.art.ManifestDesc.Digest)
		}
		out = append(out, s)
	}
	return out
}

// brokenRules is theRule with one part taken away or added, by name.
func brokenRules() map[string]keepRule {
	with := func(key func(o keptOpen, i int) string) keepRule {
		return keepRule{key: func(o keptOpen, i int) string { return keyOf(key(o, i), o.token) }, keeps: theRule.keeps, late: theRule.late}
	}
	keeping := func(keeps func(found checked) bool) keepRule {
		return keepRule{key: theRule.key, keeps: keeps, late: theRule.late}
	}
	late := func(change func(r *lateRule)) keepRule {
		r := theRule
		change(&r.late)
		return r
	}
	servers := func(list func(o keptOpen) string) keepRule {
		return late(func(r *lateRule) { r.list = list })
	}
	// part is the server ("{base", "{base2") or the repository of each base.
	part := func(bases []string, repository bool) string {
		var out []string
		for _, b := range bases {
			server, path, _ := strings.Cut(b, "}")
			if repository {
				out = append(out, path)
			} else {
				out = append(out, server)
			}
		}
		return strings.Join(out, " ")
	}
	broken := map[string]keepRule{
		"the key has no build": with(func(o keptOpen, _ int) string {
			_, bases, trust, judged := o.keyParts()
			return keyOf(bases, trust, judged)
		}),
		"the key has the build's digest alone": with(func(o keptOpen, _ int) string {
			_, bases, trust, judged := o.keyParts()
			return keyOf(o.art.ManifestDesc.Digest, bases, trust, judged)
		}),
		"the key does not have the manifest's digest": with(func(o keptOpen, i int) string {
			o.art.ManifestDesc.Digest = ""
			return theRule.key(o, i)
		}),
		"the key has no server": with(func(o keptOpen, _ int) string {
			build, _, trust, judged := o.keyParts()
			return keyOf(build, part(o.bases, true), trust, judged)
		}),
		"the key has no repository": with(func(o keptOpen, _ int) string {
			build, _, trust, judged := o.keyParts()
			return keyOf(build, part(o.bases, false), trust, judged)
		}),
		"the key ignores the servers' order": with(func(o keptOpen, _ int) string {
			build, _, trust, judged := o.keyParts()
			return keyOf(build, strings.Join(slices.Sorted(slices.Values(o.bases)), " "), trust, judged)
		}),
		"the key has no trusted keys": with(func(o keptOpen, _ int) string {
			build, bases, _, judged := o.keyParts()
			return keyOf(build, bases, judged)
		}),
		"the key does not say signed or unsigned": with(func(o keptOpen, _ int) string {
			build, bases, trust, _ := o.keyParts()
			return keyOf(build, bases, trust)
		}),
		"the key has no token": {key: func(o keptOpen, i int) string {
			o.token = ""
			return theRule.key(o, i)
		}, keeps: theRule.keeps, late: theRule.late},
		"the key has strict mode": with(func(o keptOpen, i int) string {
			return keyOf(theRule.key(o, i), fmt.Sprint(o.strict))
		}),
		"the key has the override": with(func(o keptOpen, i int) string {
			return keyOf(theRule.key(o, i), fmt.Sprint(o.allowRevoked))
		}),
		"the key has the cache directory": with(func(o keptOpen, i int) string {
			return keyOf(theRule.key(o, i), fmt.Sprint(i))
		}),
		"a check not completed is kept":                              keeping(func(checked) bool { return true }),
		"a revocation is not kept":                                   keeping(func(found checked) bool { return found.answer != isRevoked && theRule.keeps(found) }),
		"a revocation is not kept beside one that could not be read": keeping(func(found checked) bool { return theRule.keeps(found) && !found.beside }),
		"not revoked is not kept":                                    keeping(func(found checked) bool { return found.answer == isRevoked }),
		"not revoked is kept past a server that failed":              keeping(func(found checked) bool { return theRule.keeps(found) || found.past == oneFailed }),
		"not revoked is not kept past a server that answered": keeping(func(found checked) bool {
			return theRule.keeps(found) && (found.answer == isRevoked || found.past == noOther)
		}),
		"a revocation is not kept past a server that failed": keeping(func(found checked) bool { return theRule.keeps(found) && found.past != oneFailed }),
	}
	maps.Copy(broken, map[string]keepRule{
		"a deadline is not remembered": late(func(r *lateRule) { r.starts = func(checked) bool { return false } }),
		"every check not completed is remembered": late(func(r *lateRule) {
			r.starts = func(found checked) bool { return found.answer == unread }
		}),
		"a deadline is remembered for the build": servers(func(o keptOpen) string { return keyOf(theRule.late.list(o), o.art.ManifestDesc.Digest) }),
		"a deadline is remembered for the keys":  servers(func(o keptOpen) string { return keyOf(theRule.late.list(o), o.trust) }),
		"a deadline is remembered for signed or unsigned": servers(func(o keptOpen) string {
			return keyOf(theRule.late.list(o), fmt.Sprint(o.unsigned))
		}),
		"a deadline is remembered for the servers in any order": servers(func(o keptOpen) string {
			return keyOf(append(slices.Sorted(slices.Values(o.bases)), o.token)...)
		}),
		"a deadline is remembered for the first server": servers(func(o keptOpen) string { return keyOf(o.bases[0], o.token) }),
		"a deadline is remembered for the last server":  servers(func(o keptOpen) string { return keyOf(o.bases[len(o.bases)-1], o.token) }),
		"a deadline is remembered for every token":      servers(func(o keptOpen) string { return keyOf(o.bases...) }),
		"a deadline answers a strict open":              late(func(r *lateRule) { r.asks = func(keptOpen) bool { return false } }),
		"a deadline outlives a check that ends in time": late(func(r *lateRule) { r.ends = func(checked) bool { return false } }),
		"a deadline answers before what is kept":        late(func(r *lateRule) { r.first = true }),
		"a deadline lasts longer each time it answers":  late(func(r *lateRule) { r.extended = true }),
		"a deadline is remembered for good":             late(func(r *lateRule) { r.lasts = math.Inf(1) }),
		"a deadline is forgotten too soon":              late(func(r *lateRule) { r.lasts = 1 }),
		"a deadline leaves not revoked behind":          late(func(r *lateRule) { r.kept = true }),
		"a deadline answers before the record is read":  late(func(r *lateRule) { r.beforeRecord = true }),
		"a deadline outlives a check in time that could not be completed": late(func(r *lateRule) {
			r.ends = func(found checked) bool { return found.answer != unread }
		}),
	})
	for _, f := range recordFacts {
		broken["the key does not have the record's "+f.name] = with(func(o keptOpen, i int) string {
			if o.fact == f.name {
				o.fact = ""
			}
			return theRule.key(o, i)
		})
	}
	return broken
}

// keptOpens is every case's opens, by case id, for the selftest.
var keptOpens = map[string][]keptOpen{}

// ---- the cases -------------------------------------------------------------

// secondRepository is another repository on the case's server, beside the
// primary one, that serves the same build.
const secondRepository = "/second-repository"

func buildKeptCases(fs *FileSet) []Case {
	if !revocationCorpus() {
		return nil
	}
	keptOpens = map[string][]keptOpen{}
	tree := NewTree("revocation-kept")
	var cases []Case
	var layouts []*Layout

	seed := func(version, buildID string) string { return "revocation-kept-" + version + "-" + buildID }
	build := func(version, buildID string) PlatformArtifact {
		return buildPlatformArtifact(tree, testKey, "linux-arm64", version, buildID, "lts", ArtifactOptions{LibraryContentSeed: seed(version, buildID)})
	}
	// entry is a layout with each build installed, its record naming signer.
	entry := func(name string, signer SigningKey, arts ...PlatformArtifact) string {
		l := NewLayout("revocation-kept-" + name)
		for _, a := range arts {
			installedEntry(l, a, fakeLibraryContent(seed(a.Predicate.ClickHouseVersion, a.Predicate.Build)), canonicalJSON(signedRecord(tree, a, signer)))
		}
		layouts = append(layouts, l)
		return l.Name
	}
	listing := func(refs []Descriptor) string {
		return string(canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: refs}))
	}
	listed := func(art PlatformArtifact) []Descriptor { return tree.referrersOf[art.ManifestDesc.Digest] }

	one := []string{"{base}"}
	// add writes one case: the opens, what the rule makes of them, and what the
	// whole case comes to. With no script, the tree alone serves it.
	add := func(id string, script, second []httpRoute, deadline float64, opens ...keptOpen) {
		transports := []string{"file", "http"}
		if script != nil || second != nil {
			transports = []string{"http"}
		}
		c := newCase(id, tree.Name, transports...)
		if len(transports) == 1 {
			c.HTTPScript = strp(id)
			if script == nil {
				script = []httpRoute{}
			}
			if second == nil {
				second = []httpRoute{}
			}
			fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: tree.Name, Routes: script, SecondOriginRoutes: second}))
		}
		if deadline > 0 {
			c.Request.RevocationCheckS = &deadline
		}
		if slices.ContainsFunc(opens, func(o keptOpen) bool { return o.wait > 0 }) {
			retry := float64(retryS)
			c.Request.RevocationRetryS = &retry
		}
		c.setSteps(theRule.steps(opens), opens[len(opens)-1].art)
		// The token goes to every base, so where a case has one the second server
		// sees it too.
		c.Expect.Requests.AuthOnSecondOrigin = slices.ContainsFunc(opens, func(o keptOpen) bool {
			return o.token != "" && slices.Contains(o.bases, "{base2}")
		})
		keptOpens[id] = opens
		cases = append(cases, c)
	}

	// What a check finds: one request for a listing with nothing more to read,
	// and two more for a revocation, its manifest and its bundle.
	clean := checked{requests: 1, answer: notRevoked}
	refusedBy := func(art PlatformArtifact, adv fixtureAdvisory) checked {
		return checked{requests: 3, answer: isRevoked, text: revokedMessage(art, adv)}
	}
	ignoring := func(art PlatformArtifact, referrer string) checked {
		return checked{requests: 3, answer: notRevoked, text: ignoredWarning(referrer, art.ManifestDesc.Digest)}
	}
	// bothOrders writes two cases over two calls that differ in one part of the
	// key: each call, then each again. The first two each make their own check,
	// and the last two are answered by it.
	bothOrders := func(id string, second []httpRoute, served, refused keptOpen) {
		add(id+"-not-revoked-first", nil, second, 0, served, refused, served, refused)
		add(id+"-revoked-first", nil, second, 0, refused, served, refused, served)
	}

	// --- The same call again: one check, and no request after it, whatever the
	// open does with the answer (strict mode, the override) and wherever its
	// cache is.
	quiet := build("26.17.1.1", "20261017.000001")
	calm := keptOpen{art: quiet, cache: entry("not-revoked", testKey, quiet), bases: one, trust: "test", finds: clean}
	calmStrict := calm
	calmStrict.strict = true
	add("open-kept-same-call", nil, nil, 0, calm, calm, calmStrict)

	revoked := build("26.17.2.1", "20261017.000002")
	advRevoked := advisoryN(30, "over-accept", "20261019.000030")
	revokedReferrer, revokedBundle := attachRevocation(tree, revoked, advRevoked, revocationVariant{})
	refusal := keptOpen{art: revoked, cache: entry("revoked", testKey, revoked), bases: one, trust: "test", finds: refusedBy(revoked, advRevoked)}
	overridden := refusal
	overridden.allowRevoked = true
	add("open-kept-same-call-revoked", nil, nil, 0, refusal, refusal, overridden, refusal)
	add("open-kept-same-call-revoked-allowed-first", nil, nil, 0, overridden, refusal, overridden)

	// --- One part of the key at a time, in both orders. Each call has the answer
	// of its own servers and keys, in either order.
	bothCache := entry("two-builds", testKey, quiet, revoked)
	inBoth := func(o keptOpen) keptOpen { o.cache = bothCache; return o }
	bothOrders("open-kept-by-build", nil, inBoth(calm), inBoth(refusal))

	// The same version, build and layer under a second manifest, which nothing
	// revokes: a revocation names its manifest too.
	again := sameBuildAgain(tree, revoked)
	unrevoked := keptOpen{art: again, cache: entry("second-manifest", testKey, again), bases: one, trust: "test", finds: clean}
	bothOrders("open-kept-by-manifest", nil, unrevoked, refusal)

	// A second repository of the same server lists the build's signature and no
	// revocation.
	elsewhere := func(o keptOpen, finds checked, bases ...string) keptOpen {
		o.bases, o.finds = bases, finds
		return o
	}
	unrevokedListing := listing(listed(revoked)[:1])
	fs.Put("trees/"+tree.Name+"/"+defaultRepoPath+secondRepository+"/referrers/"+revoked.ManifestDesc.Digest, []byte(unrevokedListing))
	bothOrders("open-kept-by-repository", nil, elsewhere(refusal, clean, "{base}"+secondRepository), refusal)

	// A second server does the same; and then both servers, where the first one
	// asked is the one that answers.
	second := []httpRoute{answers(listingAPI(revoked), 200, unrevokedListing)}
	bothOrders("open-kept-by-server", second, elsewhere(refusal, clean, "{base2}"), refusal)
	bothOrders("open-kept-by-server-order", second,
		elsewhere(refusal, clean, "{base2}", "{base}"), elsewhere(refusal, refusal.finds, "{base}", "{base2}"))

	// The first server does not know a guest: it answers 404 to that token. The
	// second one's listing names no revocation.
	guest, member := elsewhere(refusal, checked{requests: 2, answer: notRevoked, past: allAnswered}, "{base}", "{base2}"), refusal
	member.bases = guest.bases
	guest.token, member.token = "token-of-a-guest", "token-of-a-member"
	hidden := answers(listingAPI(revoked), 404)
	hidden.Authorization = "Bearer " + guest.token
	toGuests := []httpRoute{hidden}
	add("open-kept-by-token-not-revoked-first", toGuests, second, 0, guest, member, guest, member)
	add("open-kept-by-token-revoked-first", toGuests, second, 0, member, guest, member, guest)

	// A revocation signed by a key only one of the two calls trusts.
	otherKeys := build("26.17.3.1", "20261017.000003")
	advOther := advisoryN(31, "crash", "20261019.000031")
	otherReferrer, _ := attachRevocation(tree, otherKeys, advOther, revocationVariant{key: &otherKey})
	untrusting := keptOpen{art: otherKeys, cache: entry("other-key", testKey, otherKeys), bases: one, trust: "test", finds: ignoring(otherKeys, otherReferrer)}
	trusting := untrusting
	trusting.trust, trusting.finds = "test-and-other", refusedBy(otherKeys, advOther)
	bothOrders("open-kept-by-trusted-keys", nil, untrusting, trusting)

	// A revocation that names another version and build: ignored for the build a
	// trusted signature covers, and the refusal of the same build taken unsigned.
	judged := build("26.17.4.1", "20261017.000004")
	named := judged
	named.Predicate.ClickHouseVersion, named.Predicate.Build = "26.17.4.7", "20261017.000007"
	advJudged := advisoryN(32, "over-accept", "20261019.000032")
	judgedReferrer, _ := attachRevocation(tree, judged, advJudged, revocationVariant{mutate: func(p map[string]any) {
		p["clickhouse_version"], p["build"] = named.Predicate.ClickHouseVersion, named.Predicate.Build
	}})
	signedOpen := keptOpen{art: judged, cache: entry("signed", testKey, judged), bases: one, trust: "test", finds: ignoring(judged, judgedReferrer)}
	unsignedOpen := signedOpen
	unsignedOpen.cache, unsignedOpen.unsigned, unsignedOpen.finds = entry("signed-by-another", otherKey, judged), true, refusedBy(named, advJudged)
	bothOrders("open-kept-by-signed-or-not", nil, signedOpen, unsignedOpen)

	// A record that states one of the facts a revocation is compared with
	// otherwise, for the same manifest: the revocation does not name the build that
	// entry describes, and names the one a right record does.
	var misdescribed []keptOpen
	for _, f := range recordFacts {
		wrong := signedRecord(tree, revoked, testKey)
		f.alter(&wrong)
		l := NewLayout("revocation-kept-other-" + strings.ReplaceAll(f.name, "_", "-"))
		installedEntry(l, revoked, fakeLibraryContent(seed("26.17.2.1", "20261017.000002")), canonicalJSON(wrong))
		layouts = append(layouts, l)
		o := refusal
		o.cache, o.fact, o.finds = l.Name, f.name, ignoring(revoked, listed(revoked)[1].Digest)
		misdescribed = append(misdescribed, o)
	}
	servedFirst := append(slices.Clone(misdescribed), refusal)
	add("open-kept-by-record-not-revoked-first", nil, nil, 0, slices.Concat(servedFirst, servedFirst)...)
	refusedFirst := append([]keptOpen{refusal}, misdescribed...)
	add("open-kept-by-record-revoked-first", nil, nil, 0, slices.Concat(refusedFirst, refusedFirst)...)

	// --- Another process replaces the entry between an open's lookup and its
	// check: the check judges the build as the record it finds describes it, and
	// what it keeps answers the next open of that record.
	replaced := func(lookedUp, o keptOpen) keptOpen { o.lookedUp = lookedUp.cache; return o }
	add("open-record-replaced-signer", nil, nil, 0, replaced(signedOpen, unsignedOpen), unsignedOpen)
	add("open-record-replaced-build", nil, nil, 0, replaced(misdescribed[len(misdescribed)-1], refusal), refusal)

	// --- When the check looks for the record, there is none, or one that cannot
	// be parsed, or one of another manifest. The build counts as not installed, as
	// it does for a lookup: the open does not go on with what its lookup read, asks
	// no server about the other build, and takes no kept answer either.
	revokedLibrary := fakeLibraryContent(seed("26.17.2.1", "20261017.000002"))
	noRecord, unreadable, another := NewLayout("revocation-kept-no-record"), NewLayout("revocation-kept-unreadable-record"), NewLayout("revocation-kept-record-of-another")
	noRecord.AddFile(unpackedPath(revoked, revoked.Predicate.Library), revokedLibrary)
	installedEntry(unreadable, revoked, revokedLibrary, []byte("not a record\n"))
	installedEntry(another, revoked, revokedLibrary, canonicalJSON(signedRecord(tree, quiet, testKey)))
	layouts = append(layouts, noRecord, unreadable, another)
	gone := func(o keptOpen, cache string) keptOpen { o.lookedUp, o.cache, o.gone = o.cache, cache, true; return o }
	refusalStrict, refusalAnyway := refusal, refusal
	refusalStrict.strict = true
	refusalAnyway.unsigned, refusalAnyway.allowRevoked = true, true
	for _, g := range []struct{ id, cache string }{
		{"open-record-gone", noRecord.Name},
		{"open-record-gone-with-its-entry", calm.cache}, // which holds another build alone
		{"open-record-unreadable", unreadable.Name},
		{"open-record-names-another-manifest", another.Name},
	} {
		add(g.id, nil, nil, 0, gone(refusal, g.cache), gone(refusalStrict, g.cache), gone(refusalAnyway, g.cache), refusal, gone(refusalAnyway, g.cache), refusal)
	}

	// --- A check that could not be completed leaves nothing: the next open
	// checks again and warns again, and refuses the build once its revocation can
	// be read. In strict mode the same, with the refusal in place of the warning.
	const unreachable = "CHTYPES_SOURCE_UNREACHABLE"
	api, fallback := listingAPI(revoked), listingTag(revoked)
	revocation := "manifests/" + listed(revoked)[1].Digest
	fails := func(path string, failure httpResponse, times int, then ...httpResponse) httpRoute {
		var rs []httpResponse
		for range times {
			rs = append(rs, failure)
		}
		return httpRoute{Method: "GET", Path: repositoryRoute + path, Responses: append(rs, then...)}
	}
	fromTree := httpResponse{FromTree: true}
	status := func(code int, body ...string) httpResponse { return answers("", code, body...).Responses[0] }
	namesNone := namesNothing(api).Responses[0]
	// An entry of the signature type that cannot be read as one: its digest is of
	// another algorithm than sha256, or it has none.
	signatureEntry := func(digest string) httpResponse {
		return status(200, `{"schemaVersion":2,"mediaType":"`+ociIndexMediaType+`","manifests":[{"mediaType":"application/vnd.oci.image.manifest.v1+json",`+
			digest+`"size":512,"artifactType":"`+C.MediaTypes.Bundle+`"}]}`+"\n")
	}
	for _, u := range []struct {
		id       string
		requests int // of one open that cannot complete its check
		code     string
		routes   func(times int) []httpRoute
	}{
		{"server-error", 2, unreachable, func(n int) []httpRoute {
			return []httpRoute{fails(api, status(503), n, fromTree), fails(fallback, status(503), n)}
		}},
		{"token-refused", 2, "CHTYPES_SOURCE_UNAUTHORIZED", func(n int) []httpRoute {
			return []httpRoute{fails(api, status(401), n, fromTree), fails(fallback, status(401), n)}
		}},
		{"listing-unreadable", 2, unreachable, func(n int) []httpRoute {
			return []httpRoute{fails(api, status(200, "not a listing\n"), n, fromTree), fails(fallback, status(404), n)}
		}},
		{"not-http", 2, unreachable, func(n int) []httpRoute {
			return []httpRoute{fails(api, httpResponse{NotHTTP: true}, n, fromTree), fails(fallback, httpResponse{NotHTTP: true}, n)}
		}},
		{"no-signature-listed", 2, unreachable, func(n int) []httpRoute {
			return []httpRoute{fails(api, namesNone, n, fromTree), fails(fallback, status(404), n)}
		}},
		{"signature-entry-unreadable", 2, unreachable, func(n int) []httpRoute {
			listing := fails(api, signatureEntry(`"digest":"sha512:`+strings.Repeat("5a", 64)+`",`), n, fromTree)
			listing.Responses[1] = signatureEntry("")
			return []httpRoute{listing, fails(fallback, status(404), n)}
		}},
		{"revocation-unreadable", 2, unreachable, func(n int) []httpRoute {
			return []httpRoute{fails(revocation, status(503), n, fromTree)}
		}},
	} {
		unable := refusal
		unable.finds = checked{requests: u.requests, answer: unread, code: u.code}
		readable := refusal
		if u.id == "token-refused" {
			unable.token, readable.token = "token-of-a-member", "token-of-a-member"
		}
		unableStrict, readableStrict := unable, readable
		unableStrict.strict, readableStrict.strict = true, true
		add("open-unread-"+u.id, u.routes(2), nil, 0, unable, unable, readable, readable)
		add("open-unread-"+u.id+"-check-required", u.routes(3), nil, 0, unable, unableStrict, unable, readableStrict)
	}

	// --- A check that runs into its deadline: for a time, an open that does not
	// require the check goes on without asking the same servers again, and warns.
	// late is an open whose check does, over a route that stalls.
	stall := httpResponse{Stall: true}
	late := func(o keptOpen) keptOpen {
		o.finds, o.secondsMax = checked{requests: 1, answer: unread, code: unreachable, late: true}, limitS
		return o
	}
	strictly := func(o keptOpen) keptOpen { o.strict = true; return o }
	add("open-unread-timeout", []httpRoute{fails(api, stall, 1, fromTree)}, nil, checkS,
		late(refusal), refusal, refusalStrict, refusal)
	add("open-unread-timeout-check-required", []httpRoute{fails(api, stall, 2, fromTree)}, nil, checkS,
		late(refusalStrict), late(refusalStrict), refusal, refusalStrict, refusal)

	// A listing sent one byte at a time, its body and then its head too: each
	// byte is there soon, and the deadline is the whole check's.
	add("open-unread-slow-answer", []httpRoute{
		fails(api, httpResponse{Slow: "body", FromTree: true}, 1, httpResponse{Slow: "head", FromTree: true}, fromTree),
	}, nil, checkS, late(refusal), late(refusalStrict), refusalStrict, refusal)

	// It is remembered for those servers in that order, and for that token, and for
	// no other list one of them is in.
	add("open-timeout-by-servers", []httpRoute{fails(api, stall, 2, fromTree)}, second, checkS,
		late(elsewhere(refusal, clean, "{base}", "{base2}")),
		elsewhere(refusal, clean, "{base2}", "{base}"), elsewhere(refusal, clean, "{base2}"), late(refusal),
		elsewhere(refusal, clean, "{base}", "{base2}"), refusal)
	stalled := fails(api, stall, 1, fromTree)
	stalled.Authorization = hidden.Authorization
	guest, member = refusal, refusal
	guest.token, member.token = "token-of-a-guest", "token-of-a-member"
	add("open-timeout-by-token", []httpRoute{stalled}, nil, checkS, late(guest), member, refusal, guest, strictly(guest))

	// The deadline ends the check while the login server has not answered, and the
	// call says so. It is remembered.
	exchanging := func(id string, opens ...keptOpen) {
		tokenRoute := httpRoute{Method: "GET", Path: "/v2/chtypes/v1/token", Responses: []httpResponse{stall}}
		asks := httpResponse{Status: intp(401), Headers: map[string]string{
			"WWW-Authenticate": `Bearer realm="{origin}/v2/s-` + id + `/chtypes/v1/token"`}}
		add(id, []httpRoute{fails(api, asks, 1, fromTree), tokenRoute}, nil, checkS, opens...)
	}
	asking := func(o keptOpen) keptOpen {
		o = late(o)
		o.finds.requests = 2 // the listing, and the token
		return o
	}
	exchanging("open-timeout-in-token-exchange", asking(refusal), refusal, refusalStrict, refusal)
	exchanging("open-timeout-in-token-exchange-check-required", asking(refusalStrict), refusal, refusalStrict, refusal)

	// It stands for every build and every trusted key, until a check of those
	// servers ends in time: then each open asks again.
	otherTrust := refusal
	otherTrust.trust = "test-and-other"
	add("open-timeout-for-every-build", []httpRoute{fails(listingAPI(quiet), stall, 1, fromTree)}, nil, checkS,
		late(calm), refusal, otherTrust, unsignedOpen, refusalStrict, calm, otherTrust, refusal)

	// What is kept or stored comes first: a revoked build is refused, and one that
	// is not revoked opens with no warning.
	remembered := build("26.17.5.1", "20261017.000005")
	advRemembered := advisoryN(34, "crash", "20261019.000034")
	_, rememberedBundle := attachRevocation(tree, remembered, advRemembered, revocationVariant{})
	storing := NewLayout("revocation-kept-stored")
	installedEntry(storing, remembered, fakeLibraryContent(seed("26.17.5.1", "20261017.000005")), canonicalJSON(signedRecord(tree, remembered, testKey)))
	storing.AddFile(unpackedPath(remembered, C.Cache.RevocationRecord), mustGetBlob(tree, rememberedBundle))
	layouts = append(layouts, storing)
	stored := keptOpen{art: remembered, cache: storing.Name, bases: one, trust: "test", stored: true, finds: checked{answer: isRevoked, text: revokedMessage(remembered, advRemembered)}}
	add("open-timeout-kept-and-stored", []httpRoute{fails(listingAPI(again), stall, 1, fromTree)}, nil, checkS,
		refusal, calm, late(unrevoked), refusal, calm, stored, unrevoked)

	// It ends on time, counted from the check that ran into its deadline: an open
	// that it answers does not make it last longer.
	after := func(wait float64, o keptOpen) keptOpen { o.wait = wait; return o }
	add("open-timeout-forgotten", []httpRoute{fails(api, stall, 1, fromTree)}, nil, checkS,
		late(refusal), after(2, refusal), after(4, refusal))

	// The record is read all the same: with none of the build there is none to
	// open, in either mode. The last open shows that the time is not over.
	add("open-timeout-record-missing", []httpRoute{fails(api, stall, 1, fromTree)}, nil, checkS,
		late(refusal), gone(refusal, noRecord.Name), gone(refusal, unreadable.Name), gone(refusal, another.Name),
		gone(refusalStrict, noRecord.Name), refusal)

	// A check that ends in time ends it, though no server gave it a listing: the
	// next open asks.
	inTime := refusalStrict
	inTime.finds = checked{requests: 2, answer: unread, code: unreachable}
	add("open-timeout-ended-by-a-failed-check", []httpRoute{
		{Method: "GET", Path: repositoryRoute + api, Responses: []httpResponse{stall, status(503), fromTree}}, fails(fallback, status(503), 1),
	}, nil, checkS, late(refusal), refusal, inTime, refusal, refusal)

	// The revocation's manifest, and then its bundle, arrive as other bytes than
	// the digest names: it could not be read, and nothing is kept.
	otherManifest, otherBundle := refusal, refusal
	otherManifest.finds = checked{requests: 2, answer: unread, code: unreachable}
	otherBundle.finds = checked{requests: 3, answer: unread, code: unreachable}
	add("open-unread-revocation-wrong-bytes", []httpRoute{
		fails("manifests/"+revokedReferrer, status(200, "{}\n"), 1, fromTree), fails("blobs/"+revokedBundle, status(200, "{}\n"), 1, fromTree),
	}, nil, 0, otherManifest, otherBundle, refusal, refusal)

	// Two revocations are listed, and the first cannot be read: it arrives as other
	// bytes, or the server fails. The second verifies, so the build is revoked, and
	// that is kept: no server lists anything for the opens after it.
	twice := build("26.17.6.1", "20261017.000006")
	unreadReferrer, _ := attachRevocation(tree, twice, advisoryN(35, "crash", "20261019.000035"), revocationVariant{})
	advTwice := advisoryN(36, "over-accept", "20261019.000036")
	attachRevocation(tree, twice, advTwice, revocationVariant{})
	refusedTwice := keptOpen{art: twice, cache: entry("two-revocations", testKey, twice), bases: one, trust: "test", finds: refusedBy(twice, advTwice)}
	refusedTwice.finds.requests, refusedTwice.finds.beside = refusal.finds.requests+1, true
	for _, u := range []struct {
		id     string
		answer httpResponse
	}{{"wrong-bytes", status(200, "{}\n")}, {"server-error", status(503)}} {
		add("open-kept-revoked-beside-"+u.id, []httpRoute{
			{Method: "GET", Path: repositoryRoute + listingAPI(twice), Responses: []httpResponse{fromTree, status(503)}},
			fails("manifests/"+unreadReferrer, u.answer, 1), fails(listingTag(twice), status(503), 1),
		}, nil, 0, refusedTwice, refusedTwice, strictly(refusedTwice))
	}

	// The first server that lists the build's signature decides. While the
	// revocation it lists cannot be read the check is not completed, and the
	// second server, whose listing names none, is not asked instead.
	toBoth := func(o keptOpen) keptOpen { o.bases = []string{"{base}", "{base2}"}; return o }
	unable := toBoth(refusal)
	unable.finds = checked{requests: 3, answer: unread, code: unreachable}
	unableStrict := unable
	unableStrict.strict = true
	add("open-first-server-decides", []httpRoute{fails(revocation, status(503), 2, fromTree)},
		[]httpRoute{second[0], fails(revocation, status(404), 1)}, 0,
		unable, unableStrict, toBoth(refusal), toBoth(refusal), elsewhere(refusal, clean, "{base2}", "{base}"))

	// The first server cannot be asked, or its answer cannot be read, and the
	// second one's listing names no revocation: the check could not be made. The
	// open warns, or is refused in strict mode, and names both servers. Nothing is
	// kept: the next one asks the first server again.
	for _, f := range skippingAnswers {
		skipped := toBoth(refusal)
		skipped.finds = checked{requests: 2, answer: unread, past: oneFailed, code: f.code, text: skippedText("{base}", "{base2}")}
		readable := toBoth(refusal)
		if f.id == "unauthorized" {
			skipped.token, readable.token = "token-of-a-member", "token-of-a-member"
		}
		skippedStrict, readableStrict := skipped, readable
		skippedStrict.strict, readableStrict.strict = true, true
		add("open-skipped-"+f.id, []httpRoute{fails(api, f.answer, 2, fromTree)}, second, 0, skipped, skipped, readable, readable)
		add("open-skipped-"+f.id+"-check-required", []httpRoute{fails(api, f.answer, 3, fromTree)}, second, 0,
			skippedStrict, skipped, skippedStrict, readableStrict)
	}
	// A server is skipped by its referrers API, though it answers the fallback tag:
	// with a 404, where the second server's tag names the signature, and with a
	// listing of its own that names no revocation. No order of the servers helps
	// there, so the warning gives the failure alone.
	untagged := toBoth(refusal)
	untagged.finds = checked{requests: 4, answer: unread, past: oneFailed, code: unreachable, text: skippedText("{base}", "{base2}")}
	ownTag := refusal
	ownTag.finds = checked{requests: 2, answer: unread, past: oneFailed, code: unreachable, text: " (bases: {base}): "}
	tagged := answers(fallback, 200, unrevokedListing)
	for _, t := range []struct {
		id               string
		tag              httpRoute
		second           []httpRoute
		unable, readable keptOpen
	}{
		{"open-skipped-api-then-tag", answers(fallback, 404), []httpRoute{answers(api, 404), tagged}, untagged, toBoth(refusal)},
		{"open-unread-api-then-own-tag", tagged, nil, ownTag, refusal},
	} {
		strict, readableStrict := t.unable, t.readable
		strict.strict, readableStrict.strict = true, true
		add(t.id, []httpRoute{fails(api, status(503), 2, fromTree), t.tag}, t.second, 0, t.unable, t.unable, t.readable, t.readable)
		add(t.id+"-check-required", []httpRoute{fails(api, status(503), 3, fromTree), t.tag}, t.second, 0, strict, t.unable, strict, readableStrict)
	}
	// An address that cannot be used is a server that cannot be asked: no port is
	// that high. Its text is not printed (guide §8).
	const unusable, printed = "http://127.0.0.1:99999/chtypes/v1", "http://(unreadable host)"
	mistyped := elsewhere(calm, checked{requests: 1, answer: unread, past: oneFailed, code: unreachable, text: skippedText(printed, "{base}")}, unusable, "{base}")
	mistypedStrict := mistyped
	mistypedStrict.strict = true
	add("open-skipped-unusable-address", []httpRoute{}, nil, 0, mistyped, mistyped, elsewhere(calm, clean, "{base}", unusable))
	add("open-skipped-unusable-address-check-required", []httpRoute{}, nil, 0, mistypedStrict, mistyped, mistypedStrict)
	// A revocation counts, and is kept, whatever failed before it.
	foundPast := toBoth(refusal)
	foundPast.finds.requests, foundPast.finds.past = refusal.finds.requests+1, oneFailed
	foundPastStrict := foundPast
	foundPastStrict.strict = true
	failedOnce, revoking := []httpRoute{fails(api, status(503), 1, fromTree)}, []httpRoute{answers(api, 200, listing(listed(revoked)))}
	add("open-skipped-server-error-revoked", failedOnce, revoking, 0, foundPast, foundPast)
	add("open-skipped-server-error-revoked-check-required", failedOnce, revoking, 0, foundPastStrict, foundPast)
	// A server that answers that it has no such build, or no signature of it, is
	// not skipped: the next one decides, in both modes, and its answer is kept. An
	// entry that cannot be read as a signature is none.
	pastAnswer := toBoth(calm)
	pastAnswer.finds = checked{requests: 2, answer: notRevoked, past: allAnswered}
	pastAnswerStrict := pastAnswer
	pastAnswerStrict.strict = true
	secondCalm := []httpRoute{answers(listingAPI(quiet), 200, listing(listed(quiet)))}
	for _, a := range []struct {
		id     string
		answer httpResponse
	}{
		{"404", status(404)}, {"no-signature", namesNone},
		{"signature-entry-unreadable", signatureEntry(`"digest":"sha512:` + strings.Repeat("5a", 64) + `",`)},
	} {
		add("open-not-skipped-"+a.id, []httpRoute{fails(listingAPI(quiet), a.answer, 2)}, secondCalm, 0, pastAnswer, pastAnswerStrict)
		add("open-not-skipped-"+a.id+"-check-required", []httpRoute{fails(listingAPI(quiet), a.answer, 2)}, secondCalm, 0, pastAnswerStrict, pastAnswer)
	}
	// Nor is one that comes after the server that decides: it is not asked.
	before := elsewhere(refusal, clean, "{base2}", "{base}")
	beforeStrict := before
	beforeStrict.strict = true
	add("open-not-skipped-after-the-deciding-server", []httpRoute{fails(api, status(503), 1)}, second, 0, before, beforeStrict)
	add("open-not-skipped-after-the-deciding-server-check-required", []httpRoute{fails(api, status(503), 1)}, second, 0, beforeStrict, before)

	// The build turns out not to be revoked: that answer is kept.
	unableQuiet := calm
	unableQuiet.finds = checked{requests: 2, answer: unread}
	add("open-unread-then-not-revoked", []httpRoute{
		fails(listingAPI(quiet), status(503), 1, fromTree), fails(listingTag(quiet), status(503), 1),
	}, nil, 0, unableQuiet, calm, calm, calmStrict)

	// Four repositories that never answer: the deadline is the whole check's, so
	// an open takes it once and not once for each request.
	dead := elsewhere(calm, clean, "{base}", "{base}/second", "{base}/third", "{base}/fourth")
	var stalls []httpRoute
	for _, repository := range []string{"", "second/", "third/", "fourth/"} {
		stalls = append(stalls, fails(repository+listingAPI(quiet), stall, 1), fails(repository+listingTag(quiet), stall, 1))
	}
	add("open-unread-dead-servers", stalls, nil, checkS, late(dead), late(strictly(dead)), dead)

	flushTrees(fs, tree)
	for _, l := range layouts {
		l.Flush(fs)
	}
	checkRevocationCases(cases)
	return cases
}

// sameBuildAgain is art under a second manifest: its own config and layer, its
// statement signed again, and an annotation the first does not have.
func sameBuildAgain(tree *Tree, art PlatformArtifact) PlatformArtifact {
	doc := map[string]any{}
	if err := unmarshalJSON(canonicalJSON(ImageManifest{
		SchemaVersion: 2, MediaType: ociManifestMediaType, ArtifactType: C.MediaTypes.ArtifactType,
		Config: art.ConfigDesc, Layers: []Descriptor{art.LayerDesc},
	}), &doc); err != nil {
		panic(err)
	}
	doc["annotations"] = map[string]any{"org.opencontainers.image.title": "the same build again"}
	art.ManifestDesc = tree.PutManifest("", ociManifestMediaType, canonicalJSON(doc))
	art.ManifestDesc.ArtifactType = C.MediaTypes.ArtifactType
	subject := art.Predicate.Library + "-" + art.PlatformKey + ".tar.zst"
	statement := buildStatement(subject, digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.PredicateDoc)
	art.BundleDigest = attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement))
	return art
}

// setSteps gives c its opens, and derives from them what the case says as a
// whole: the request is the last open's, whose outcome the case's expect holds,
// and the warnings are those of all of them.
func (c *Case) setSteps(steps []OpenStep, last PlatformArtifact) {
	c.Request.Opens, c.Request.Steps = intp(len(steps)), steps
	s := steps[len(steps)-1]
	c.Setup.Cache = s.Cache
	c.Request.Spelling, c.Request.Bases, c.Request.Trust = s.Spelling, s.Bases, s.Trust
	c.Request.AllowUnsigned, c.Request.AllowRevoked, c.Request.RequireRevocationCheck = s.AllowUnsigned, s.AllowRevoked, s.RequireRevocationCheck
	warnings := 0
	for _, step := range steps {
		warnings += len(step.Expect.Warnings)
		for _, w := range step.Expect.Warnings {
			if !slices.Contains(c.Expect.Warnings, w) {
				c.Expect.Warnings = append(c.Expect.Warnings, w)
			}
		}
	}
	c.Expect.WarningsMax = intp(warnings)
	c.Expect.OK, c.Expect.Code, c.Expect.MessageContains = s.Expect.OK, s.Expect.Code, s.Expect.MessageContains
	if s.Expect.OK {
		c.Expect.Version, c.Expect.Build = strp(last.Predicate.ClickHouseVersion), strp(last.Predicate.Build)
		c.Expect.Manifest, c.Expect.LibrarySHA256 = s.Expect.Manifest, strp(last.Predicate.LibrarySHA256)
		c.Expect.SignedBy = signedBy(testKey)
	}
}
