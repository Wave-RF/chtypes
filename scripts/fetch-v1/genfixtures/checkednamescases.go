package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// checkednamescases.go: what may stand in a request or a path. Every version,
// name, platform, digest and registry address is checked, whole, by its own
// grammar, before anything is built from it (docs/guides/fetch-v1.md §3,
// "Checked names"). The names are tests/fixtures/checked-names/cases.json's.

// What a call that carries a malformed name answers, by where the name stood.
// One the caller asked for is a usage error, which has no code.
const (
	codeMalformedInLock     = "CHTYPES_ARTIFACT_PINNED"     // a name, a platform or a digest in a lock
	codeMalformedInRegistry = "CHTYPES_ARTIFACT_CORRUPT"    // a digest in an index or a manifest
	codeMalformedSource     = "CHTYPES_SOURCE_INCOMPATIBLE" // the registry's address, or a link that leads out of its folder
)

// checkedName is one row of the table: a text, and whether it may stand where
// its list says. An address that is allowed and Unreachable has a port that
// cannot be used.
type checkedName struct {
	ID          string `json:"id"`
	Text        string `json:"text"`
	Allowed     bool   `json:"allowed"`
	Unreachable bool   `json:"unreachable"`
}

type checkedNames struct {
	Tags      []checkedName `json:"tags"`
	Digests   []checkedName `json:"digests"`
	Platforms []checkedName `json:"platforms"`
	Addresses []checkedName `json:"addresses"`
}

func loadCheckedNames(root string) checkedNames {
	raw, err := os.ReadFile(filepath.Join(root, "tests", "fixtures", "checked-names", "cases.json"))
	if err != nil {
		panic(fmt.Sprintf("genfixtures: %v", err))
	}
	var names checkedNames
	if err := json.Unmarshal(raw, &names); err != nil {
		panic(fmt.Sprintf("genfixtures: tests/fixtures/checked-names/cases.json: %v", err))
	}
	return names
}

// refused is the text of the row id, which the table refuses.
func refused(rows []checkedName, id string) string {
	for _, r := range rows {
		if r.ID == id {
			if r.Allowed {
				panic("genfixtures: the checked-names row " + id + " is allowed")
			}
			return r.Text
		}
	}
	panic("genfixtures: no checked-names row " + id)
}

// beforeAnything says that the call ends before it makes a request or touches a
// file: with code, or as a usage error where code is "".
func (c *Case) beforeAnything(code string) {
	c.Expect.OK = false
	if code != "" {
		c.Expect.Code = strp(code)
	}
	c.Expect.Requests.Max = intp(0)
	c.Expect.Untouched = true
}

func buildCheckedNamesCases(fs *FileSet) []Case {
	names := loadCheckedNames(repoRoot())
	b := &checkedNamesCases{fs: fs, names: names, tree: NewTree("checked-names")}

	// The builds everything below asks for in some malformed way.
	const version, build = "26.30.1.1", "20263001.000001"
	freeTags := []string{"Nightly_x.1-a", "_nightly"}
	b.arts = buildFullIndex(b.tree, version, build, "lts", append([]string{"26.30", "26.30.1", version}, freeTags...))
	b.art = b.arts["linux-arm64"]
	b.layout = "checked-names"
	layout := NewLayout(b.layout)
	copyArtifactIntoLayout(layout, b.tree, b.art, version)
	layout.SetInstalled(b.art.ManifestDesc.Digest)
	layout.Flush(fs)

	b.requested(freeTags)
	b.locked()
	b.fromTheRegistry()
	b.refs()
	b.platforms()
	b.addresses()
	b.outsideTheLine()
	b.records()
	b.indexPlatforms()
	flushTrees(fs, b.tree)
	b.fileAddresses()
	b.files()
	b.listing()
	return b.cases
}

type checkedNamesCases struct {
	fs     *FileSet
	names  checkedNames
	tree   *Tree
	arts   map[string]PlatformArtifact
	art    PlatformArtifact // linux-arm64's, 26.30.1.1
	layout string           // a cache that holds art
	cases  []Case
}

func (b *checkedNamesCases) add(id, spelling string, edit func(c *Case)) {
	c := newCase(id, "checked-names", "file", "http")
	c.Request.Spelling = spelling
	edit(&c)
	b.cases = append(b.cases, c)
}

// requested: the version or tag the caller asks for, in every call that takes
// one. A usage error, whatever the cache or a lock holds.
func (b *checkedNamesCases) requested(freeTags []string) {
	usage := func(c *Case) { c.beforeAnything("") }
	n := 0
	for _, r := range b.names.Tags {
		if !r.Allowed {
			b.add("checked-tag-"+r.ID, r.Text, usage)
			n++
		}
	}
	if n == 0 {
		panic("genfixtures: the checked-names table refuses no tag")
	}

	// The longest tag is asked for, and a tag that is no version is served.
	b.add("checked-tag-characters-128", strings.Repeat("a", 128), func(c *Case) {
		c.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "")
	})
	for i, id := range []string{"no-version", "underscore-first"} {
		b.add("checked-tag-"+id, freeTags[i], func(c *Case) { c.serves(b.art, signedBy(testKey)) })
	}

	good := b.lock("good", func(l *Lock3) {})
	for _, id := range []string{"empty", "parent", "line-break-last"} {
		text := refused(b.names.Tags, id)
		b.add("resolve-build-checked-tag-"+id, text, usage)
		installed := func(edit func(c *Case)) func(c *Case) {
			return func(c *Case) {
				c.Setup.Cache = b.layout
				edit(c)
				usage(c)
			}
		}
		b.add("resolve-installed-checked-tag-"+id, text, installed(func(c *Case) {}))
		b.add("checked-tag-"+id+"-offline", text, installed(func(c *Case) { c.Request.Offline = true }))
		b.add("checked-tag-"+id+"-frozen", text, func(c *Case) {
			c.Request.Frozen = true
			c.Setup.Lock = strp(good)
			usage(c)
		})
		if revocationCorpus() {
			b.add("open-checked-tag-"+id, text, installed(func(c *Case) { c.Request.Opens = intp(1) }))
		}
	}
}

// lock writes an input lock that pins art under its version, after edit has had
// it, and returns the name a case gives it.
func (b *checkedNamesCases) lock(id string, edit func(l *Lock3)) string {
	version := b.art.Predicate.ClickHouseVersion
	l := Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{version: {"linux-arm64": pinFor(b.art, b.art.BundleDigest, "")}}}
	edit(&l)
	name := "invalid-checked-" + id
	if id == "good" {
		name = "checked-good"
	}
	putInputLock(b.fs, name, l)
	return name
}

// locked: a lock that holds a malformed name, platform or digest is refused in
// every mode that reads it, for the request it is asked about and for any other.
func (b *checkedNamesCases) locked() {
	version := b.art.Predicate.ClickHouseVersion
	pin := pinFor(b.art, b.art.BundleDigest, "")
	// The entry that the message names, where its name can be printed as it is.
	entries := map[string]string{
		"name-plus": "26.30+a", "name-percent": "26%2e30", "name-digest": b.art.ManifestDesc.Digest,
		"other-request-layer-parent": "26.31", "other-request-manifest-capitals": "26.31",
		"other-platform-manifest-short":   "darwin-arm64",
		"unknown-platform-manifest-short": unknownPlatform, "unknown-platform-layer-parent": unknownPlatform,
		"manifest-short": version,
	}
	cases := func(id, name string, modes []string) {
		for _, mode := range modes {
			b.add("checked-lock-"+id+"-"+mode, version, func(c *Case) {
				c.Setup.Lock = strp(name)
				switch mode {
				case "frozen":
					c.Request.Frozen = true
				case "offline":
					c.Request.Offline, c.Request.Frozen = true, true
				case "update":
					c.Request.Update = true
				case "write":
					c.Request.LockWrite = true
				}
				c.beforeAnything(codeMalformedInLock)
				if entry := entries[id]; entry != "" {
					c.Expect.MessageContains = strp(entry)
				}
			})
		}
	}
	add := func(id string, modes []string, edit func(l *Lock3)) { cases(id, b.lock(id, edit), modes) }
	frozen, every := []string{"frozen"}, []string{"frozen", "offline", "update", "write"}

	// Beside the good pin the request asks for.
	for _, id := range []string{"empty", "parent", "line-break-last"} {
		add("name-"+id, []string{"frozen", "update", "write"}, func(l *Lock3) {
			l.Requests[refused(b.names.Tags, id)] = map[string]LockPin{"linux-arm64": pin}
		})
	}
	for _, id := range []string{"parent", "line-break-last"} {
		text := refused(b.names.Platforms, id)
		add("platforms-"+id, []string{"frozen", "update"}, func(l *Lock3) { l.Platforms = append(l.Platforms, text) })
		add("pin-platform-"+id, []string{"frozen", "update"}, func(l *Lock3) { l.Requests[version][text] = pin })
	}

	for _, r := range []struct{ id, name string }{
		{"name-plus", refused(b.names.Tags, "plus")},
		{"name-percent", refused(b.names.Tags, "encoded-dot")},
		{"name-digest", b.art.ManifestDesc.Digest}, // a build is not asked for by its digest
	} {
		add(r.id, []string{"frozen", "update"}, func(l *Lock3) { l.Requests[r.name] = map[string]LockPin{"linux-arm64": pin} })
	}
	// A platform the SDK does not know, in the list and with a pin of its own, is
	// ignored; its pin still has the right form.
	unknown := []string{unknownPlatform, "linux-arm64-musl", "linux-x86_64-v3-musl"}
	for _, u := range []struct {
		id   string
		pins bool
	}{{"platforms-unknown", false}, {"pin-platform-unknown", true}} {
		l := Lock3{Schema: 3, ABI: fixtureABI, Platforms: append([]string{"linux-arm64"}, unknown...),
			Requests: map[string]map[string]LockPin{version: {"linux-arm64": pin}}}
		if u.pins {
			for i, p := range unknown {
				other := pin
				other.Manifest = "sha256:" + fakeHex(fmt.Sprintf("checked-unknown-platform-%d", i), 64)
				l.Requests[version][p] = other
			}
		}
		name := "checked-" + u.id
		putInputLock(b.fs, name, l)
		for _, mode := range []string{"frozen", "offline"} {
			b.add("checked-lock-"+u.id+"-"+mode, version, func(c *Case) {
				c.Setup.Lock = strp(name)
				c.Request.Frozen = true
				if mode == "offline" {
					c.Request.Offline = true
					c.Setup.Cache = b.layout
					c.Expect.Requests.Max = intp(0)
				}
				c.serves(b.art, signedBy(testKey))
			})
		}
		// Asked for, it is a usage error here too, not a missing pin.
		b.add("checked-lock-"+u.id+"-asked", version, func(c *Case) {
			c.Setup.Lock = strp(name)
			c.Request.Frozen = true
			c.Request.Platform = unknownPlatform
			c.beforeAnything("")
		})
	}
	for _, d := range []struct {
		id  string
		set func(p *LockPin)
	}{
		{"manifest-short", func(p *LockPin) { p.Manifest = malformedDigest(p.Manifest, "short") }},
		{"layer-parent", func(p *LockPin) { p.Layer = malformedDigest(p.Layer, "parent") }},
	} {
		add("unknown-platform-"+d.id, []string{"frozen", "update"}, func(l *Lock3) {
			p := pin
			d.set(&p)
			l.Platforms = append(l.Platforms, unknownPlatform)
			l.Requests[version][unknownPlatform] = p
		})
	}
	for _, id := range []string{"five-parts", "characters-65"} {
		text := refused(b.names.Platforms, id)
		add("platforms-"+id, frozen, func(l *Lock3) { l.Platforms = append(l.Platforms, text) })
		add("pin-platform-"+id, frozen, func(l *Lock3) {
			l.Platforms = append(l.Platforms, text)
			l.Requests[version][text] = pin
		})
	}
	add("platforms-empty", []string{"frozen", "update"}, func(l *Lock3) {
		l.Platforms = append(l.Platforms, refused(b.names.Platforms, "empty"))
	})

	// In a pin the request does not ask for: another request's, or another
	// platform's.
	other := []string{"frozen", "offline", "update"}
	add("other-request-layer-parent", other, func(l *Lock3) {
		p := pin
		p.Layer = malformedDigest(pin.Layer, "parent")
		l.Requests["26.31"] = map[string]LockPin{"linux-arm64": p}
	})
	add("other-request-manifest-capitals", other, func(l *Lock3) {
		p := pin
		p.Manifest = malformedDigest(pin.Manifest, "capitals")
		l.Requests["26.31"] = map[string]LockPin{"linux-arm64": p}
	})
	add("other-platform-manifest-short", other, func(l *Lock3) {
		p := pin
		p.Manifest = malformedDigest(pin.Manifest, "short")
		l.Platforms = append(l.Platforms, "darwin-arm64")
		l.Requests[version]["darwin-arm64"] = p
	})

	// An index that is there and empty is no digest. LockPin leaves an empty one
	// out, so the text is written here.
	placeholder := "sha256:" + strings.Repeat("0", 64)
	raw := string(canonicalJSON(Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{version: {"linux-arm64": pinFor(b.art, b.art.BundleDigest, placeholder)}}}))
	if strings.Count(raw, placeholder) != 1 {
		panic("genfixtures: the lock does not hold its index once")
	}
	const emptyIndex = "invalid-checked-index-empty"
	b.fs.Put("locks/inputs/"+emptyIndex+".json", []byte(strings.Replace(raw, placeholder, "", 1)))
	cases("index-empty", emptyIndex, []string{"frozen", "update"})

	// In the pin the request asks for. The digest is the build's own with one
	// thing wrong, so that nothing but its form is.
	for _, d := range []struct {
		member string
		set    func(p *LockPin, digest string)
		own    string
		forms  []string
	}{
		{"manifest", func(p *LockPin, s string) { p.Manifest = s }, pin.Manifest,
			[]string{"parent", "line-break", "suffix", "capitals", "short", "long", "sha512"}},
		{"layer", func(p *LockPin, s string) { p.Layer = s }, pin.Layer, []string{"parent", "line-break"}},
		{"bundle", func(p *LockPin, s string) { p.Bundle = s }, pin.Bundle, []string{"parent", "line-break"}},
		{"index", func(p *LockPin, s string) { p.Index = s }, pin.Manifest, []string{"parent", "line-break"}},
	} {
		for _, form := range d.forms {
			modes := frozen
			if d.member == "manifest" && (form == "parent" || form == "line-break") {
				modes = every
			}
			add(d.member+"-"+form, modes, func(l *Lock3) {
				p := pin
				d.set(&p, malformedDigest(d.own, form))
				l.Requests[version]["linux-arm64"] = p
			})
		}
	}
}

// malformedDigest is digest with one thing wrong.
func malformedDigest(digest, form string) string {
	hex := digestHexPart(digest)
	switch form {
	case "parent":
		return "sha256:../../../../" + outsideName
	case "line-break":
		return digest + "\n"
	case "suffix":
		return digest + "/../" + outsideName
	case "capitals":
		return "sha256:" + strings.ToUpper(hex)
	case "short":
		return "sha256:" + hex[:63]
	case "long":
		return digest + "0"
	case "sha512":
		return "sha512:" + hex + hex
	}
	panic("genfixtures: no malformed digest " + form)
}

// outsideName is where a malformed name would lead, a name nothing else has.
const outsideName = "checked-names-outside"

// fromTheRegistry: a digest in an index, or in a manifest it leads to, is
// refused before anything is asked for under it.
func (b *checkedNamesCases) fromTheRegistry() {
	neverAsked := func(c *Case, digest string) {
		c.refuses(codeMalformedInRegistry, "")
		c.Expect.Requests.NoneMatching = append(c.Expect.Requests.NoneMatching, "GET .*"+outsideName)
		if strings.HasSuffix(digest, "\n") {
			c.Expect.Requests.NoneMatching = append(c.Expect.Requests.NoneMatching, "GET .*/"+strings.TrimSpace(digest))
		}
	}
	for _, form := range []string{"parent", "line-break", "suffix", "capitals", "short", "long", "sha512"} {
		tag := "index-digest-" + form
		desc := platformDescriptor(b.art.ManifestDesc, "linux-arm64")
		desc.Digest = malformedDigest(desc.Digest, form)
		b.tree.PutManifest(tag, ociIndexMediaType, canonicalJSON(ImageIndex{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{desc}}))
		for _, prefix := range []string{"", "resolve-build-"} {
			b.add(prefix+"checked-index-digest-"+form, tag, func(c *Case) {
				neverAsked(c, desc.Digest)
				c.Expect.Requests.Max = intp(1)
			})
		}
	}

	// The two digests of an unsigned manifest, in a call that allows one: no
	// signed layer digest answers for them.
	for _, member := range []string{"layer", "config"} {
		for n, form := range []string{"parent", "line-break"} {
			tag := "manifest-" + member + "-digest-" + form
			art := buildPlatformArtifact(b.tree, testKey, "linux-arm64", "26.30.1.1", fmt.Sprintf("20263001.0001%02d", n), "lts",
				ArtifactOptions{SkipSigning: true, LibraryContentSeed: tag})
			var manifest ImageManifest
			if err := unmarshalJSON(mustGetManifest(b.tree, art.ManifestDesc.Digest), &manifest); err != nil {
				panic(err)
			}
			d := &manifest.Layers[0].Digest
			if member == "config" {
				d = &manifest.Config.Digest
			}
			*d = malformedDigest(*d, form)
			art.ManifestDesc = b.tree.PutManifest("", ociManifestMediaType, canonicalJSON(manifest))
			b.tree.PutManifest(tag, ociIndexMediaType, artifactIndexBytes(b.tree, art))
			b.add("checked-"+tag+"-allow-unsigned", tag, func(c *Case) {
				c.Request.AllowUnsigned = true
				neverAsked(c, *d)
			})
		}
	}
}

// refs: the digest a signed fetch is given is the caller's own.
func (b *checkedNamesCases) refs() {
	for _, id := range []string{"empty", "parent", "suffix-path", "capitals", "line-break-last"} {
		for _, kind := range []string{"goldens", "fixtures"} {
			b.add(kind+"-checked-ref-"+id, refused(b.names.Digests, id), func(c *Case) { c.beforeAnything("") })
		}
	}
	for _, kind := range []string{"goldens", "fixtures"} { // a tag is no digest
		b.add(kind+"-checked-ref-tag", "26.30", func(c *Case) { c.beforeAnything("") })
	}
}

// platforms: the platform a call asks for is well formed and one the SDK knows.
func (b *checkedNamesCases) platforms() {
	asked := map[string]string{"unknown": unknownPlatform}
	ids := []string{"unknown"}
	for _, id := range []string{"parent", "line-break-last", "capitals"} {
		asked[id] = refused(b.names.Platforms, id)
		ids = append(ids, id)
	}
	for _, id := range ids {
		usage := func(c *Case) {
			c.Request.Platform = asked[id]
			c.beforeAnything("")
		}
		b.add("checked-platform-"+id, "26.30", usage)
		b.add("resolve-installed-checked-platform-"+id, "26.30", usage)
		b.add("checked-platform-"+id+"-offline", "26.30", func(c *Case) {
			c.Request.Offline = true
			usage(c)
		})
	}
}

// unknownPlatform is well formed, and no build of this generation is for it.
const unknownPlatform = "linux-riscv64"

// addresses: a registry's address is refused as it stands, and never read as
// the one a parser would make of it. The checked-address- cases are the
// malformed ones of the table; the others build on the case's own registry,
// which would serve the build.
func (b *checkedNamesCases) addresses() {
	malformed := func(c *Case) {
		c.beforeAnything(codeMalformedSource)
		bases := c.Request.Bases
		if value, ok := c.Env["CHTYPES_ARTIFACTS_URL"]; ok {
			bases = strings.Split(value, ",")
		}
		c.saysNothingOf(bases)
	}
	served := func(c *Case) { c.serves(b.art, signedBy(testKey)) }
	add := func(id string, transports []string, expect func(c *Case), bases ...string) {
		c := newCase(id, "checked-names", transports...)
		c.Request.Spelling = "26.30"
		c.Request.Bases = append([]string{}, bases...)
		expect(&c)
		b.cases = append(b.cases, c)
	}
	both, http := []string{"file", "http"}, []string{"http"}

	n := 0
	for _, r := range b.names.Addresses {
		if r.Allowed {
			continue
		}
		transport := http
		if strings.HasPrefix(r.ID, "file") {
			transport = []string{"file"}
		}
		add("checked-address-"+r.ID, transport, malformed, r.Text)
		n++
	}
	if n == 0 {
		panic("genfixtures: the checked-names table refuses no address")
	}

	for _, a := range []struct {
		id, base   string
		transports []string
	}{
		{"dot-dot", "{base}/../v1", both},
		{"dot-last", "{base}/.", both},
		{"encoded-dot-dot", "{base}/%2e%2e/v1", both},
		{"encoded-dot-dot-capitals", "{base}/%2E%2E/v1", both},
		{"encoded-dot-half", "{base}/.%2e/v1", both},
		{"encoded-slash", "{base}/..%2fv1", both},
		{"encoded-nul", "{base}%00", both},
		{"backslash", "{base}/..\\v1", both},
		{"line-break-last", "{base}\n", both},
		{"nul-last", "{base}\x00", both},
		{"space-first", " {base}", both},
		{"space-last", "{base} ", http}, // in a file:// address, another folder's name
		{"query", "{base}?a=b", both},
		{"query-empty", "{base}?", both},
		{"fragment", "{base}#a", both},
	} {
		add("checked-base-"+a.id, a.transports, malformed, a.base)
	}
	add("checked-base-slash-last", both, served, "{base}/")
	add("checked-base-slashes-last", both, served, "{base}//")
	add("checked-base-scheme-capitals", both, served, "{BASE}")
	add("checked-base-scheme-capitals-printed", both, func(c *Case) {
		c.Request.Spelling = "26.39"
		c.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "")
		c.Expect.MessageExcludes = []string{"HTTP:", "FILE:"}
	}, "{BASE}")

	// A port that cannot be used is no malformed address but one that cannot be
	// reached: the next one is asked, with no wait.
	for _, p := range []struct{ id, base, unusable string }{
		{"port-too-high", "http://127.0.0.1:99999/chtypes/v1", "99999"},
		{"port-not-digits", "http://127.0.0.1:80a/chtypes/v1", "80a"},
		{"port-empty", "http://127.0.0.1:/chtypes/v1", ""},
		{"port-zero", "http://127.0.0.1:0/chtypes/v1", ""},
		{"port-six-digits", "http://127.0.0.1:000080/chtypes/v1", "000080"},
		{"port-too-high-path-capitals", "http://127.0.0.1:99999/R", "99999"},
		{"port-too-high-no-repository", "http://127.0.0.1:99999", "99999"},
	} {
		add("checked-base-"+p.id, http, func(c *Case) {
			c.refuses("CHTYPES_SOURCE_UNREACHABLE", "http://"+unreadableHost)
			c.Expect.MessageExcludes = addressParts(p.base, *c.Expect.MessageContains)
		}, p.base)
		add("checked-base-"+p.id+"-then-good", http, func(c *Case) {
			served(c)
			c.pastSkipped(b.art, "http://"+unreadableHost, "{base}")
			if revocationCorpus() && p.unusable != "" { // what the warning ends with is free, but for the port
				c.Expect.ContentExcludes = []string{p.unusable}
			}
		}, p.base, "{base}")
	}

	// The first / ends the host, so this password is a port that cannot be used,
	// and no text shows any of it.
	const password = "https://" + markerUnit + ":" + markerUnit + "/x@127.0.0.1/chtypes/v1"
	add("checked-base-port-password", http, func(c *Case) {
		c.refuses("CHTYPES_SOURCE_UNREACHABLE", "https://"+unreadableHost)
		c.Expect.MessageExcludes = addressParts(password, *c.Expect.MessageContains)
		c.Expect.ContentExcludes = []string{markerUnit}
	}, password)
	add("checked-base-port-password-then-good", http, func(c *Case) {
		served(c)
		c.pastSkipped(b.art, "https://"+unreadableHost, "{base}")
		c.Expect.ContentExcludes = []string{markerUnit}
	}, password, "{base}")

	// Every address is checked, before any is asked, in every call that reads
	// one, and also where the cache would answer.
	const query = "{base}?a=b"
	add("checked-base-good-then-malformed", both, malformed, "{base}", query)
	// A malformed host refuses the call as any other malformed address does: the
	// good one after it is not asked.
	for _, h := range []struct{ id, base string }{
		{"host-malformed", "http://a..test/chtypes/v1"},
		{"host-dot-last", "http://127.0.0.1./chtypes/v1"},
		{"host-two-numbers", "http://127.1/chtypes/v1"},
	} {
		add("checked-base-"+h.id+"-then-good", http, malformed, h.base, "{base}")
	}
	add("checked-base-port-too-high-then-malformed", http, malformed, "http://127.0.0.1:99999/chtypes/v1", query)
	malformedInstalled := func(c *Case) {
		c.Setup.Cache = b.layout
		malformed(c)
	}
	for _, bases := range []struct {
		id   string
		list []string
	}{{"query", []string{query}}, {"good-then-malformed", []string{"{base}", query}}} {
		add("checked-base-"+bases.id+"-offline", both, func(c *Case) {
			c.Request.Offline = true
			malformedInstalled(c)
		}, bases.list...)
		add("resolve-installed-checked-base-"+bases.id, both, malformedInstalled, bases.list...)
		add("resolve-build-checked-base-"+bases.id, both, malformed, bases.list...)
		add("list-tags-checked-base-"+bases.id, both, malformed, bases.list...)
		add("fixtures-checked-base-"+bases.id, both, func(c *Case) {
			c.Request.Spelling = b.art.ManifestDesc.Digest
			malformed(c)
		}, bases.list...)
		if revocationCorpus() {
			add("open-checked-base-"+bases.id, both, func(c *Case) {
				c.Request.Opens = intp(1)
				malformedInstalled(c)
			}, bases.list...)
		}
	}
	add("goldens-checked-base-query", both, func(c *Case) {
		c.Request.Spelling = b.art.ManifestDesc.Digest
		malformed(c)
	}, query)

	// The variable: parted at each comma, with the space, tab, CR and LF around
	// a part dropped, and an empty part dropped. No other character is.
	for _, s := range []struct {
		id, value string
		expect    func(c *Case)
	}{
		{"spaces-around", "  {base}  ", served},
		{"tab-and-line-break-around", "\t{base}\r\n", served},
		{"empty-parts", ", ,{base},\t,", served},
		{"space-after-comma", "{base}, {base}", served},
		{"second-malformed", "{base},{base}?a=b", malformed},
		{"no-break-space-around", "\u00a0{base}", malformed},
		{"form-feed-around", "\f{base}", malformed},
	} {
		add("checked-base-setting-"+s.id, both, func(c *Case) {
			c.Env = map[string]string{"CHTYPES_ARTIFACTS_URL": s.value}
			s.expect(c)
		})
	}
}

// fileAddresses: the path of a file:// address is decoded once, and what it
// says is a folder's name as it stands. Each address names the one registry,
// through a link of that name.
func (b *checkedNamesCases) fileAddresses() {
	const treeName = "checked-folders"
	tree := NewTree(treeName)
	served := buildFullIndex(tree, "26.32.1.1", "20263201.000001", "lts", []string{"26.32"})["linux-arm64"]
	flushTrees(b.fs, tree)
	folder := "trees/" + treeName + "/" + tree.RepoPath
	for _, suffix := range []string{" space", "-\u00e9", "%2Dencoded", "-dash", "-CAPITALS", "+plus", "@at", "_a..b"} {
		b.fs.Link(folder+suffix, filepath.Base(folder))
	}
	for _, a := range []struct {
		id, base string
		found    bool
	}{
		{"space", "{base} space", true},
		{"space-encoded", "{base}%20space", true},
		{"letter-outside-ascii", "{base}-\u00e9", true},
		{"letter-outside-ascii-encoded", "{base}-%C3%A9", true},
		{"letter-outside-ascii-encoded-lower", "{base}-%c3%a9", true},
		{"dash-encoded", "{base}%2Ddash", true},
		{"percent-encoded", "{base}%252Dencoded", true},
		{"encoded-once-only", "{base}%2Dencoded", false},
		{"capitals", "{base}-CAPITALS", true},
		{"plus", "{base}+plus", true},
		{"at-sign", "{base}@at", true},
		{"dots-inside", "{base}_a..b", true},
	} {
		c := newCase("checked-folder-"+a.id, treeName, "file")
		c.Request.Spelling = "26.32"
		c.Request.Bases = []string{a.base}
		if a.found {
			c.serves(served, signedBy(testKey))
		} else {
			c.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "")
		}
		b.cases = append(b.cases, c)
	}
}

// records: a record of the cache that holds a malformed digest is absent, so
// offline the build it would name is not installed.
func (b *checkedNamesCases) records() {
	absent := func(layout *Layout) {
		layout.Flush(b.fs)
		for _, id := range []string{layout.Name + "-offline", "resolve-installed-" + layout.Name} {
			b.add(id, "26.30", func(c *Case) {
				c.Setup.Cache = layout.Name
				c.Request.Offline = true
				c.beforeAnything("CHTYPES_ARTIFACT_MISSING")
			})
		}
	}
	// index.json, over the build's own blobs.
	for _, form := range []string{"parent", "line-break"} {
		layout := NewLayout("checked-cache-index-digest-" + form)
		copyArtifactIntoLayout(layout, b.tree, b.art, b.art.Predicate.ClickHouseVersion)
		if len(layout.roots) != 1 {
			panic("genfixtures: the layout has not one entry")
		}
		layout.roots[0].Digest = malformedDigest(layout.roots[0].Digest, form)
		absent(layout)
	}
	library := fakeLibraryContent("linux-arm64-" + b.art.Predicate.ClickHouseVersion + "-" + b.art.Predicate.Build)
	if sha256Hex(library) != b.art.Predicate.LibrarySHA256 {
		panic("genfixtures: the library of a checked-cache-record layout is not the build's")
	}
	// verified.json, beside the library and with no blobs to verify it from.
	for _, r := range []struct {
		id   string
		edit func(d *recordDigestsDoc)
	}{
		{"manifest-parent", func(d *recordDigestsDoc) { d.Manifest = malformedDigest(d.Manifest, "parent") }},
		{"layer-capitals", func(d *recordDigestsDoc) { d.Layer = malformedDigest(d.Layer, "capitals") }},
		{"bundle-long", func(d *recordDigestsDoc) { d.Bundle = strp(malformedDigest(*d.Bundle, "long")) }},
	} {
		layout := NewLayout("checked-cache-record-" + r.id)
		record := canonicalRecordFor(b.tree, b.art)
		r.edit(&record.Digests)
		layout.AddFile(unpackedPath(b.art, b.art.Predicate.Library), library)
		layout.AddFile(unpackedPath(b.art, "verified.json"), canonicalJSON(record))
		absent(layout)
	}
}

// indexPlatforms: the platform of an index's entry, its os and architecture
// joined by a dash, is held to the same grammar. One the SDK does not know is
// passed over; a malformed one refuses the index, wherever in it it stands.
func (b *checkedNamesCases) indexPlatforms() {
	entry := func(os, architecture string) Descriptor {
		d := b.art.ManifestDesc
		d.Digest = "sha256:" + fakeHex("checked-index-"+os+"-"+architecture, 64)
		d.Platform = &Platform{OS: os, Architecture: architecture}
		return d
	}
	own := platformDescriptor(b.art.ManifestDesc, "linux-arm64")
	put := func(id string, entries ...Descriptor) string {
		tag := "index-platform-" + id
		b.tree.PutManifest(tag, ociIndexMediaType, canonicalJSON(ImageIndex{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: entries}))
		return tag
	}
	each := func(id, tag string, expect func(c *Case, resolve bool)) {
		b.add("checked-index-platform-"+id, tag, func(c *Case) { expect(c, false) })
		b.add("resolve-build-checked-index-platform-"+id, tag, func(c *Case) { expect(c, true) })
	}

	each("unknown", put("unknown", entry("linux", "riscv64"), entry("linux", "x86_64-v3-musl"), own, entry("linux", "arm64-musl")),
		func(c *Case, resolve bool) {
			if resolve {
				c.Expect.Resolutions = []Resolution{resolutionOf(b.art)}
				return
			}
			c.serves(b.art, signedBy(testKey))
		})
	each("unknown-alone", put("unknown-alone", entry("linux", "riscv64")), func(c *Case, resolve bool) {
		c.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "")
		c.Expect.Requests.Max = intp(1)
	})
	for _, m := range []struct{ id, os, architecture string }{
		{"capitals", "linux", "ARM64"},
		{"parent", "..", "arm64"},
		{"slash", "linux", "arm64/v8"},
		{"empty-architecture", "linux", ""},
		{"five-parts", "linux", "arm64-v9-musl-x"},
		{"characters-65", "linux", strings.Repeat("a", 59)},
	} {
		malformed := func(c *Case, resolve bool) {
			c.refuses(codeMalformedInRegistry, "")
			c.Expect.Requests.Max = intp(1)
		}
		each(m.id+"-first", put(m.id+"-first", entry(m.os, m.architecture), own), malformed)
		each(m.id+"-last", put(m.id+"-last", own, entry(m.os, m.architecture)), malformed)
	}
}

// outsideTheLine: a signed build is served only where its signed version lies in
// the version or line asked for, part by part: 26.4 is not a line of 26.40.
func (b *checkedNamesCases) outsideTheLine() {
	for _, l := range []struct{ id, tag, version string }{
		{"two-part", "26.4", "26.40.1.1"},
		{"three-part", "26.40.1", "26.40.10.1"},
	} {
		art := buildFullIndex(b.tree, l.version, "20264001.000001", "lts", []string{l.tag})["linux-arm64"]
		b.add("checked-line-"+l.id+"-wrong-version", l.tag, func(c *Case) {
			c.refuses(codeMalformedInRegistry, "")
			c.noLayer(art)
		})
	}
}

// files: what a file:// registry reads lies in its own folder, wherever a link
// leads. The builds are good ones, so that only where a file lies is wrong.
func (b *checkedNamesCases) files() {
	const treeName = "checked-links"
	tree := NewTree(treeName)
	served := buildFullIndex(tree, "26.31.1.1", "20263101.000001", "lts", []string{"26.31"})["linux-arm64"]
	blobOut := buildFullIndex(tree, "26.31.2.1", "20263102.000001", "lts", []string{"26.31.2"})["linux-arm64"]
	own := NewFileSet()
	tree.Flush(own)

	folder := "trees/" + treeName + "/" + tree.RepoPath
	outside := "trees/" + treeName + "/" + outsideName
	index, _ := own.Get(folder + "/manifests/26.31")
	up := strings.Repeat("../", 1+strings.Count(tree.RepoPath, "/")+1) // from manifests/ or blobs/ to the tree's own folder
	blob := folder + "/blobs/" + blobOut.LayerDesc.Digest
	for _, p := range own.Paths() {
		content, _ := own.Get(p)
		if p == blob {
			b.fs.Put(outside+"/layer", content)
			b.fs.Link(p, up+outsideName+"/layer")
			continue
		}
		b.fs.Put(p, content)
	}
	b.fs.Put(outside+"/index", index)
	b.fs.Link(folder+"/manifests/link-out", up+outsideName+"/index")
	b.fs.Link(folder+"/manifests/link-out-twice", "link-out")
	b.fs.Link(folder+"/manifests/link-inside", "26.31")
	b.fs.Link(folder+"-linked", strings.TrimPrefix(folder, filepath.Dir(folder)+"/"))
	b.fs.Link(folder+"/manifests/link-to-nothing", up+outsideName+"/nothing")
	// A folder whose name begins with the registry's.
	b.fs.Put(folder+"-beside/index", index)
	b.fs.Link(folder+"/manifests/link-out-beside", "../../"+filepath.Base(folder)+"-beside/index")
	// A registry whose own folders are links to a whole registry elsewhere.
	folders := map[string]bool{}
	for _, p := range own.Paths() {
		rel, ok := strings.CutPrefix(p, folder+"/")
		if !ok || p == blob {
			continue
		}
		content, _ := own.Get(p)
		b.fs.Put(outside+"/registry/"+rel, content)
		if sub, _, _ := strings.Cut(rel, "/"); !folders[sub] {
			folders[sub] = true
			b.fs.Link(folder+"-folders/"+sub, strings.TrimPrefix(up, "../")+outsideName+"/registry/"+sub)
		}
	}

	add := func(id, spelling string, edit func(c *Case)) {
		c := newCase("checked-file-"+id, treeName, "file")
		c.Request.Spelling = spelling
		edit(&c)
		b.cases = append(b.cases, c)
	}
	out := func(c *Case) { c.refuses(codeMalformedSource, "") }
	inside := func(c *Case) { c.serves(served, signedBy(testKey)) }
	add("link-out-manifest", "link-out", out)
	add("link-out-through-a-link", "link-out-twice", out)
	add("link-out-blob", "26.31.2", out)
	add("link-out-beside", "link-out-beside", out)
	add("link-out-folder", "26.31", func(c *Case) {
		c.Request.Bases = []string{"{base}-folders"}
		out(c)
	})
	add("link-out-folder-then-good", "26.31", func(c *Case) {
		c.Request.Bases = []string{"{base}-folders", "{base}"}
		out(c)
	})
	add("link-to-nothing", "link-to-nothing", func(c *Case) { c.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "") })
	add("link-inside", "link-inside", inside)
	add("registry-behind-a-link", "26.31", func(c *Case) {
		c.Request.Bases = []string{"{base}-linked"}
		inside(c)
	})
}

// listing: a registry's list of tags is checked tag by tag, and one that is
// malformed is not a line.
func (b *checkedNamesCases) listing() {
	const treeName = "checked-listing"
	tree := NewTree(treeName)
	tree.NoTagsList = true
	flushTrees(b.fs, tree)
	tags := []string{"26.30", "26.31\n", "\uff12\uff16.\uff13\uff12", "\u0662\u0666.\u0663\u0663", " 26.34", "../26.35", "26.36"}
	b.fs.Put("trees/"+treeName+"/"+tree.RepoPath+"/tags/list", canonicalJSON(TagsList{Name: repoName(tree.RepoPath), Tags: tags}))
	c := newCase("list-tags-checked", treeName, "file", "http")
	c.Expect.Tags = []string{"26.30", "26.36"}
	b.cases = append(b.cases, c)
}
