package main

import (
	"fmt"
	"strings"
)

// repeatedkeycases.go — a key given twice in one object of a JSON document
// (docs/guides/fetch-v1.md §4, "A repeated key"). Such a document is not
// valid: none of its values is used, neither the first nor the last. Each
// document is one a client that takes the last value (or, in the
// "other-order" cases, the first) accepts, so only a client that refuses the
// document gives the expected answer. The "unread" cases repeat a key in a
// member no binding reads.

// repeatedUnread is a member no reader knows, holding one key twice.
func repeatedUnread() string {
	return fmt.Sprintf(`"annotations":{%q:"1",%q:"2"},`, markerUnit, markerUnit)
}

func buildRepeatedKeyCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("repeated-key")
	otherDigest := "sha256:" + fakeHex("repeated-key-other", 64)
	n := 0
	artifact := func(opts ArtifactOptions) PlatformArtifact {
		n++
		v := fmt.Sprintf("26.19.1.%d", n)
		opts.LibraryContentSeed = tree.Name + "-" + v
		return buildPlatformArtifact(tree, testKey, "linux-arm64", v, fmt.Sprintf("20261901.%06d", n), "lts", opts)
	}
	add := func(id string, art PlatformArtifact, never string) *Case {
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = art.Predicate.ClickHouseVersion
		c.refuses("CHTYPES_ARTIFACT_CORRUPT", "")
		c.Expect.ContentExcludes = []string{markerUnit}
		if never != "" {
			c.Expect.Requests.NoneMatching = []string{"GET .*" + never}
		}
		cases = append(cases, c)
		return &cases[len(cases)-1]
	}

	// --- The index. No request follows it. ------------------------------------
	digestMember := func(art PlatformArtifact) string { return `"digest": "` + art.ManifestDesc.Digest + `"` }
	index := func(id string, edit func(art PlatformArtifact, doc []byte) []byte) {
		art := artifact(ArtifactOptions{})
		tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, edit(art, artifactIndexBytes(tree, art)))
		add(id, art, "/manifests/"+art.ManifestDesc.Digest)
	}
	top := func(_ PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, `"manifests": `, `"manifests":[],`)
	}
	index("index-repeated-key", top)
	index("index-repeated-key-nested", func(art PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, digestMember(art), `"digest":"`+otherDigest+`",`)
	})
	index("index-repeated-key-other-order", func(art PlatformArtifact, doc []byte) []byte {
		return replaceOnce(doc, digestMember(art), digestMember(art)+`,"digest":"`+otherDigest+`"`)
	})
	// One key in two spellings: the escape decodes to the same key.
	index("index-repeated-key-escaped", func(art PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, digestMember(art), `"\u0064igest":"`+otherDigest+`",`)
	})
	index("index-repeated-key-unread", func(_ PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, `"manifests": `, repeatedUnread())
	})
	index("resolve-build-index-repeated-key", top)

	// --- The platform manifest, signed as it stands. Its layer is not
	// requested. ---------------------------------------------------------------
	manifest := func(id string, edit func(art PlatformArtifact, doc []byte) []byte) (PlatformArtifact, *Case) {
		art := artifact(ArtifactOptions{SkipSigning: true})
		doc := edit(art, canonicalJSON(ImageManifest{SchemaVersion: 2, MediaType: ociManifestMediaType,
			ArtifactType: C.MediaTypes.ArtifactType, Config: art.ConfigDesc, Layers: []Descriptor{art.LayerDesc}}))
		art.ManifestDesc = tree.PutManifest("", ociManifestMediaType, doc)
		art.BundleDigest = attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private,
			buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst", digestHexPart(art.LayerDesc.Digest),
				C.PredicateTypes.Artifact, art.PredicateDoc)))
		tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
		return art, add(id, art, "/blobs/"+art.LayerDesc.Digest)
	}
	layers := func(_ PlatformArtifact, doc []byte) []byte { return spliceBefore(doc, `"layers": `, `"layers":[],`) }
	manifest("manifest-repeated-key", layers)
	manifest("manifest-repeated-key-nested", func(art PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, `"digest": "`+art.LayerDesc.Digest+`"`, `"digest":"`+otherDigest+`",`)
	})
	manifest("manifest-repeated-key-unread", func(_ PlatformArtifact, doc []byte) []byte {
		return spliceBefore(doc, `"layers": `, repeatedUnread())
	})
	manifest("resolve-build-manifest-repeated-key", layers)

	// --- The same manifest under a lock's pin, and a lock that repeats a key:
	// at its top, and in one pin. ----------------------------------------------
	lockOf := func(art PlatformArtifact) Lock3 {
		return Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"}, Requests: map[string]map[string]LockPin{
			art.Predicate.ClickHouseVersion: {"linux-arm64": pinFor(art, art.BundleDigest, "")}}}
	}
	frozen := func(c *Case, lock string) {
		c.Request.Frozen = true
		c.Setup.Lock = strp(lock)
	}
	art, c := manifest("frozen-manifest-repeated-key", layers)
	putInputLock(fs, "frozen-manifest-repeated-key", lockOf(art))
	frozen(c, "frozen-manifest-repeated-key")
	for _, l := range []struct {
		id     string
		member func(art PlatformArtifact) (before, member string)
	}{
		{"frozen-lock-repeated-key", func(PlatformArtifact) (string, string) { return `"requests": `, `"requests":{},` }},
		{"frozen-lock-repeated-key-nested", func(art PlatformArtifact) (string, string) {
			return `"manifest": "` + art.ManifestDesc.Digest, `"manifest":"` + otherDigest + `",`
		}},
	} {
		art := artifact(ArtifactOptions{})
		before, member := l.member(art)
		fs.Put("locks/inputs/invalid-"+l.id+".json", spliceBefore(canonicalJSON(lockOf(art)), before, member))
		frozen(add(l.id, art, "/manifests/"), "invalid-"+l.id)
	}

	// --- The config blob of an unsigned install, in a member nothing reads;
	// unsigned-config-duplicate-key repeats one that is read. -------------------
	art = artifact(ArtifactOptions{SkipSigning: true, ConfigRewrite: func(c []byte) []byte {
		return spliceBefore(c, `"build":`, repeatedUnread())
	}})
	tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
	c = add("unsigned-config-repeated-key-unread", art, "/blobs/"+art.LayerDesc.Digest)
	c.Request.AllowUnsigned = true
	c.Expect.MessageContains = strp(msgConfigNotJSON)

	// --- The signed statement, in a member nothing reads;
	// statement-duplicate-key and statement-repeated-key-after-valid-signature-first
	// repeat one that is read. ---------------------------------------------------
	statementOf := func(art PlatformArtifact) []byte {
		return buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst", digestHexPart(art.LayerDesc.Digest),
			C.PredicateTypes.Artifact, art.PredicateDoc)
	}
	art = artifact(ArtifactOptions{SkipSigning: true})
	attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private,
		spliceBefore(statementOf(art), `"os":`, repeatedUnread())))
	tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
	add("statement-repeated-key-unread", art, "/blobs/"+art.LayerDesc.Digest)

	// --- A goldens document's signed statement, and a signed fixture's
	// manifest. ------------------------------------------------------------------
	art = artifact(ArtifactOptions{})
	goldens := attachGoldensSpec(tree, art.ManifestDesc, GoldensSpec{Seed: tree.Name, PredicateType: C.PredicateTypes.Goldens, Unsigned: true})
	goldensLayer := goldensOnlyLayerDigest(tree, goldens)
	statement := buildStatement("goldens.json", digestHexPart(goldensLayer), C.PredicateTypes.Goldens, map[string]any{"revision": 1})
	attachSignatureReferrer(tree, goldens, signBundle(testKey.KeyID, testKey.Private, spliceBefore(statement, `"revision":`, `"revision":2,`)))
	add("goldens-statement-repeated-key", art, "").Request.Spelling = art.ManifestDesc.Digest

	fixtures := NewFixturesRepoTree("fixtures-repeated-key")
	content := fixtures.PutBlob(C.MediaTypes.Layer, []byte(`{"schema":1,"note":"repeated key"}`+"\n"))
	plain := canonicalJSON(ImageManifest{SchemaVersion: 2, MediaType: ociManifestMediaType, ArtifactType: C.MediaTypes.FixturesArtifactType,
		Config: fixtures.PutBlob(C.MediaTypes.EmptyConfig, emptyConfigBlob), Layers: []Descriptor{content}})
	desc := fixtures.PutManifest("", ociManifestMediaType, spliceBefore(plain, `"layers": `, `"layers":[],`))
	attachSignatureReferrer(fixtures, desc, signBundle(testKey.KeyID, testKey.Private,
		buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(content.Digest), C.PredicateTypes.Fixtures, map[string]any{"schema": 1})))
	flushTrees(fs, fixtures)
	c = add("fixtures-manifest-repeated-key", art, "/blobs/"+content.Digest)
	c.Tree, c.Request.Spelling = fixtures.Name, desc.Digest

	// --- What no trusted key has vouched for is unreadable instead: skipped,
	// and the lookup goes on. The three places of a bundle with the values the
	// other way round (the trust-repeated-key tree has them with the good value
	// last), alone and before the good bundle. ----------------------------------
	for _, place := range []struct{ name, key, other string }{
		{"bundle", "mediaType", "application/vnd.example.repeated+json"},
		{"envelope", "payloadType", "application/vnd.example.repeated+json"},
		{"signature", "sig", "AAAA"},
	} {
		for _, followed := range []bool{false, true} {
			art := artifact(ArtifactOptions{SkipSigning: true})
			good := signBundle(testKey.KeyID, testKey.Private, statementOf(art))
			attachSignatureReferrer(tree, art.ManifestDesc, repeatAfter(good, place.key, place.other))
			id := place.name + "-repeated-key-other-order-only"
			if followed {
				attachSignatureReferrer(tree, art.ManifestDesc, good)
				id = "multiple-referrers-one-" + place.name + "-repeated-key-other-order-first"
			}
			tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
			c := add(id, art, "")
			c.Expect.ContentExcludes = nil
			if followed {
				c.serves(art, signedBy(testKey))
			} else {
				c.refuses("CHTYPES_ARTIFACT_UNTRUSTED", skippedOne)
			}
		}
	}

	// --- A referrers listing: the first base's repeats `manifests`, once empty
	// and once naming a signature by a key the call does not trust. A client that
	// takes the value naming it stops there; the second base's listing is good. --
	for _, order := range []string{"", "-other-order"} {
		art := artifact(ArtifactOptions{})
		bad := tree.PutBlob(C.MediaTypes.Bundle, signBundle(otherKey.KeyID, otherKey.Private, statementOf(art)))
		named := buildReferrerManifest(tree, art.ManifestDesc, C.MediaTypes.Bundle, bad)
		tree.PutManifest(art.Predicate.ClickHouseVersion, ociIndexMediaType, artifactIndexBytes(tree, art))
		doc := canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{named}})
		if order == "" {
			doc = spliceBefore(doc, `"manifests": `, `"manifests":[],`)
		} else {
			doc = []byte(strings.TrimSuffix(string(doc), "\n}\n") + `,"manifests":[]` + "\n}\n")
		}
		id := "second-base-signed-listing-repeated-key" + order
		first := answers(listingAPI(art), 200, string(doc))
		first.Responses[0].Headers = map[string]string{"Content-Type": ociIndexMediaType}
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: tree.Name,
			Routes: []httpRoute{first, answers(listingTag(art), 404)},
			SecondOriginRoutes: []httpRoute{
				{Method: "GET", Path: repositoryRoute + listingAPI(art), Responses: []httpResponse{{FromTree: true}}},
				answers(listingTag(art), 404),
			}}))
		c := add(id, art, "")
		c.Transports = []string{"http"}
		c.HTTPScript = strp(id)
		c.Request.Bases = []string{"{base}", "{base2}"}
		c.Expect.ContentExcludes = nil
		c.serves(art, signedBy(testKey))
		c.pastSkipped(art, "{base}", "{base2}")
	}
	flushTrees(fs, tree)

	// --- The tags list. ---------------------------------------------------------
	for _, l := range []struct{ id, body string }{
		{"list-tags-repeated-key", `{"name":"chtypes/v1","tags":["26.5"],"tags":["26.19"]}`},
		{"list-tags-repeated-key-unread", `{"name":"chtypes/v1",` + repeatedUnread() + `"tags":["26.19"]}`},
	} {
		route := answers("tags/list", 200, l.body)
		route.Responses[0].Headers = map[string]string{"Content-Type": "application/json"}
		fs.Put("http/"+l.id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: l.id, Tree: tree.Name, Routes: []httpRoute{route}, SecondOriginRoutes: []httpRoute{}}))
		c := add(l.id, art, "")
		c.Transports = []string{"http"}
		c.HTTPScript = strp(l.id)
	}
	return cases
}

// repeatAfter returns doc with key's one member followed by the same key with
// the value other.
func repeatAfter(doc []byte, key, other string) []byte {
	s := string(doc)
	open := fmt.Sprintf("%q: ", key)
	if strings.Count(s, open) != 1 {
		panic(fmt.Sprintf("genfixtures: %q is in the document %d times, want 1", open, strings.Count(s, open)))
	}
	i := strings.Index(s, open) + len(open)
	end := i + 1 + strings.IndexByte(s[i+1:], '"') + 1
	return []byte(s[:end] + fmt.Sprintf(`,%q:%q`, key, other) + s[end:])
}
