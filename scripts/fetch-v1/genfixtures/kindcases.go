package main

import "strings"

// kindcases.go — every kind of request follows the rules of guide §2,
// "Redirects and credentials": a platform's manifest, the referrers listing, a
// signature's manifest and bundle, the layer, and in generation 2 a
// revocation's manifest and bundle. redirectcases.go holds the rules for the
// index. The two answers that repeat a key and that no key has vouched for, a
// realm's and a referrer's own manifest, are here too.

const (
	// tokenServer and tokenUnread are the start and the end of the warning a call
	// gives once, and tokenUnreadError is what the standing 401 says.
	tokenServer      = "chtypes: the token server at http://127.0.0.1:"
	tokenUnread      = "sent an answer that could not be read; the request goes on without a token"
	tokenUnreadError = "the token server's answer could not be read"
	challengeUnread  = "the login challenge could not be read"
	// unreadableManifest is the reason an ignored revocation's warning gives
	// when its own manifest cannot be read.
	unreadableManifest = ": its manifest could not be read"
)

func buildKindCases(fs *FileSet) []Case {
	var cases []Case
	const at = repositoryRoute
	const tokenPath = at + "token"
	from := func(id, path string) string { return "/v2/s-" + id + path[len("/v2"):] }
	redirect := func(location string) httpResponse {
		return httpResponse{Status: intp(302), Headers: map[string]string{"Location": location}}
	}
	route := func(path string, responses ...httpResponse) httpRoute {
		return httpRoute{Method: "GET", Path: path, Responses: responses}
	}
	ask := func(id string) httpResponse {
		return httpResponse{Status: intp(401), Headers: map[string]string{
			"WWW-Authenticate": `Bearer realm="{origin}` + from(id, tokenPath) + `?service=` + markerUnit + `"`}}
	}
	answer := func(body string) httpRoute {
		return route(tokenPath, httpResponse{Status: intp(200), Headers: map[string]string{"Content-Type": "application/json"}, Body: strp(body)})
	}
	issue := answer(`{"token":"` + anonToken + `"}`)
	served := httpResponse{FromTree: true}
	followed := func(c *Case, origin, path string) {
		c.Expect.Requests.RedirectsFollowed = append(c.Expect.Requests.RedirectsFollowed, RedirectTarget{Origin: origin, Path: from(c.ID, path)})
	}
	auth := func(c *Case, origin, path string, value *string) {
		c.Expect.Requests.Authorization = append(c.Expect.Requests.Authorization, AuthorizationExpect{Origin: origin, Path: from(c.ID, path), Value: value})
	}
	// add makes the case and its script.
	add := func(tree *Tree, id, transport, spelling string, primary, second, secure []httpRoute) *Case {
		for _, routes := range [][]httpRoute{primary, second, secure} {
			validateLocationHeaders(id, routes)
		}
		if primary == nil {
			primary = []httpRoute{}
		}
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: tree.Name, Routes: primary,
			SecondOriginRoutes: secondOriginRoutesOrEmpty(second), SecureOriginRoutes: secure}))
		c := newCase(id, tree.Name, transport)
		c.HTTPScript = strp(id)
		c.Request.Spelling = spelling
		cases = append(cases, c)
		return &cases[len(cases)-1]
	}
	type kind struct{ name, path string }
	const unreachable, unauthorized = "CHTYPES_SOURCE_UNREACHABLE", "CHTYPES_SOURCE_UNAUTHORIZED"

	// refusals are the two refused hops for each kind: a scheme that is not http
	// or https, and http after https. A good hop comes first.
	refusals := func(tree *Tree, spelling string, kinds []kind, edit func(c *Case), extra ...httpRoute) {
		for _, k := range kinds {
			hop := k.path[:strings.LastIndex(k.path, "/")+1] + "hop1"
			never := strings.TrimSuffix(hop, "1") + "2"
			file, down := "redirect-"+k.name+"-scheme-file", "redirect-"+k.name+"-https-to-http"
			if k.name != "layer" { // redirectcases.go has the layer's
				c := add(tree, file, "http", spelling, append([]httpRoute{
					route(k.path, redirect("{origin}"+from(file, hop))),
					route(hop, redirect("file://"+localFile)),
				}, extra...), nil, nil)
				c.refuses(unreachable, "")
				followed(c, "primary", hop)
				c.Expect.Requests.NoneMatching = []string{localFile}
				edit(c)
			}
			c := add(tree, down, "https", spelling, []httpRoute{route(never, httpResponse{Status: intp(400)})}, nil, append([]httpRoute{
				route(k.path, redirect("{secure-origin}"+from(down, hop))),
				route(hop, redirect("{origin}"+from(down, never))),
			}, extra...))
			c.refuses(unreachable, "")
			followed(c, "secure", hop)
			c.Expect.Requests.NoneMatching = []string{"GET .*/hop2$"}
			edit(c)
		}
	}
	// leaves sends every path to the second origin, once with the download token
	// and once with a realm's: neither is sent there.
	leaves := func(tree *Tree, id, spelling string, paths []string, static bool, edit func(c *Case)) {
		var there []httpRoute
		for _, p := range paths {
			there = append(there, route(p, served))
		}
		var here, asked []httpRoute
		for _, p := range paths {
			here = append(here, route(p, redirect("{second-origin}"+from(id, p))))
		}
		anon := id + "-anonymous-token"
		for _, p := range paths {
			asked = append(asked, route(p, ask(anon), redirect("{second-origin}"+from(anon, p))))
		}
		if static {
			c := add(tree, id, "http", spelling, here, there, nil)
			c.Env = map[string]string{"CHTYPES_DOWNLOAD_TOKEN": staticToken}
			for _, p := range paths {
				followed(c, "second", p)
				auth(c, "primary", p, bearer(staticToken))
				auth(c, "second", p, nil)
			}
			edit(c)
		}
		c := add(tree, anon, "http", spelling, append(asked, issue), there, nil)
		auth(c, "primary", tokenPath, nil)
		for _, p := range paths {
			followed(c, "second", p)
			auth(c, "second", p, nil)
		}
		edit(c)
	}

	tree := NewTree("redirect-kinds")
	const version = "26.21.1.1"
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", version, "20262101.000001", "lts",
		ArtifactOptions{LibraryContentSeed: tree.Name + "-" + version})
	tree.PutManifest(version, ociIndexMediaType, artifactIndexBytes(tree, art))
	index := at + "manifests/" + version
	platform := at + "manifests/" + art.ManifestDesc.Digest
	listing := at + listingAPI(art)
	signature := at + "manifests/" + tree.referrersOf[art.ManifestDesc.Digest][0].Digest
	bundle, layer := at+"blobs/"+art.BundleDigest, at+"blobs/"+art.LayerDesc.Digest
	noFallback := answers(listingTag(art), 404)

	refusals(tree, version, []kind{{"manifest", platform}, {"layer", layer}}, func(*Case) {})
	// A signature that could not be read is not "no signature" (guide §4).
	refusals(tree, version, []kind{{"listing", listing}, {"signature-manifest", signature}, {"signature-bundle", bundle}},
		func(c *Case) { c.Request.AllowUnsigned = true; c.noLayer(art) }, noFallback)
	all := []string{index, platform, listing, signature, bundle, layer}
	leaves(tree, "redirect-every-request-leaves-origin", version, all, false, func(c *Case) { c.serves(art, signedBy(testKey)) })

	// An anonymous token is the first base's alone: the second base's request
	// starts without one.
	const nextBase = "realm-token-not-sent-to-next-base"
	hop := at + "manifests/hop1"
	c := add(tree, nextBase, "http", version, []httpRoute{
		route(index, ask(nextBase), redirect("{origin}"+from(nextBase, hop))),
		route(hop, redirect("file://"+localFile)), issue,
	}, []httpRoute{route(index, served)}, nil)
	c.Request.Bases = []string{"{base}", "{base2}"}
	c.serves(art, signedBy(testKey))
	followed(c, "primary", hop)
	auth(c, "primary", hop, bearer(anonToken))
	auth(c, "second", index, nil)
	c.Expect.Requests.NoneMatching = []string{localFile}

	// A realm's answer that gives no usable token: it repeats a key, with two
	// values or with one, or is not a JSON object (redirectcases.go has a token of
	// another form, one too long and one under another key). The 401 stands and
	// says so.
	const twice = "realm-token-repeated-key"
	for _, v := range []struct{ id, body string }{
		{twice, `{"token":"` + markerUnit + `","token":"` + anonToken + `"}`},
		{twice + "-same-value", `{"token":"` + anonToken + `","token":"` + anonToken + `"}`},
		{twice + "-unread", `{` + repeatedUnread() + `"token":"` + anonToken + `"}`},
		{"realm-answer-not-json", markerUnit},
		{"realm-answer-not-an-object", `["` + markerUnit + `"]`},
		{"realm-token-not-a-string", `{"token":7}`},
		{"realm-token-null-beside-access-token", `{"token":null,"access_token":"` + anonToken + `"}`},
		{"realm-token-number-beside-access-token", `{"token":7,"access_token":"` + anonToken + `"}`},
		{"realm-token-empty-beside-access-token", `{"token":"","access_token":"` + anonToken + `"}`},
	} {
		c := add(tree, v.id, "http", version, []httpRoute{route(index, ask(v.id), served), answer(v.body)}, nil, nil)
		c.refuses(unauthorized, tokenUnreadError)
		c.Expect.ContentExcludes = []string{markerUnit}
		c.Expect.Requests.Max = intp(2)
	}
	// An answer that goes on past its limit is unread too. The realm is a path the
	// tree serves, so that the server can send those bytes and then zeros.
	const over = "realm-answer-over-limit"
	list := at + "tags/list"
	challenge := ask(over)
	challenge.Headers = map[string]string{"WWW-Authenticate": `Bearer realm="{origin}` + from(over, list) + `"`}
	c = add(tree, over, "http", version, []httpRoute{route(index, challenge, served),
		route(list, httpResponse{FromTree: true, Overrun: intp(int(C.Limits.BundleBytes) + 1)})}, nil, nil)
	c.refuses(unauthorized, tokenUnreadError)
	c.Expect.Requests.Max = intp(2)

	// A connection closed before any answer, every time: an HTTP client may itself
	// send a GET once more on a new connection. The exchange is not retried by the
	// table, and there was nothing to read; the index is.
	const closed, closedRealm = "connection-closed-before-answer", "realm-closed-before-answer"
	c = add(tree, closedRealm, "http", version, []httpRoute{route(index, ask(closedRealm), served),
		route(tokenPath, httpResponse{Close: true})}, nil, nil)
	c.refuses(unauthorized, "")
	c.Expect.MessageExcludes = []string{tokenUnreadError}
	c.Expect.Sleeps = retries(0)
	c = add(tree, closed, "http", version, []httpRoute{route(index, httpResponse{Close: true})}, nil, nil)
	c.refuses(unreachable, "")
	c.Expect.Sleeps = retries(1)

	// A signature lookup goes on to the next base after a 401 (guide §4), so the
	// call succeeds: with one warning of the token server, however many of its
	// requests asked, and in generation 2 that of the listing it did not get.
	const goesOn = twice + "-second-base"
	var asked, there []httpRoute
	for _, p := range []string{listing, signature, bundle} {
		asked = append(asked, route(p, ask(goesOn)))
		there = append(there, route(p, served))
	}
	c = add(tree, goesOn, "http", version, append(asked, answer(`{"token":"`+markerUnit+`","token":"`+anonToken+`"}`)), there, nil)
	c.Request.Bases = []string{"{base}", "{base2}"}
	// The address is an origin: the realm's path and query are not in it.
	c.serves(art, signedBy(testKey), tokenServer, tokenUnread)
	c.Expect.WarningsMax = intp(1)
	c.pastSkipped(art, "{base}", "{base2}")
	c.Expect.ContentExcludes = []string{markerUnit, from(goesOn, tokenPath)}

	// The other calls that make requests: a tags list, a goldens document's
	// layer, and in generation 2 the check an open makes of an installed build.
	// The download token stays with the first origin in each.
	leavesOnce := func(id, spelling, path string, there httpResponse) *Case {
		c := add(tree, id, "http", spelling, []httpRoute{route(path, redirect("{second-origin}"+from(id, path)))},
			[]httpRoute{route(path, there)}, nil)
		c.Env = map[string]string{"CHTYPES_DOWNLOAD_TOKEN": staticToken}
		followed(c, "second", path)
		auth(c, "primary", path, bearer(staticToken))
		auth(c, "second", path, nil)
		return c
	}
	c = leavesOnce("list-tags-leaves-origin", "", at+"tags/list", httpResponse{Status: intp(200),
		Headers: map[string]string{"Content-Type": "application/json"}, Body: strp(`{"name":"chtypes/v1","tags":["26.21"]}`)})
	c.Expect.OK = true
	c.Expect.Tags = []string{"26.21"}

	subject := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.21.1.2", "20262101.000002", "lts",
		ArtifactOptions{LibraryContentSeed: tree.Name + "-goldens"})
	goldens := attachGoldens(tree, subject.ManifestDesc, tree.Name, C.PredicateTypes.Goldens)
	document := goldensOnlyLayerDigest(tree, goldens)
	c = leavesOnce("goldens-layer-leaves-origin", subject.ManifestDesc.Digest, at+"blobs/"+document, served)
	c.Expect.OK = true
	c.Expect.Manifest = strp(goldens.Digest)
	c.Expect.LibrarySHA256 = strp(digestHexPart(document))

	// Nor is a scheme that is not http or https followed there.
	for _, k := range []struct{ id, spelling, path string }{
		{"list-tags-redirect-scheme-file", "", at + "tags/list"},
		{"goldens-layer-redirect-scheme-file", subject.ManifestDesc.Digest, at + "blobs/" + document},
	} {
		hop := k.path[:strings.LastIndex(k.path, "/")+1] + "hop1"
		c := add(tree, k.id, "http", k.spelling, []httpRoute{
			route(k.path, redirect("{origin}"+from(k.id, hop))), route(hop, redirect("file://"+localFile))}, nil, nil)
		followed(c, "primary", hop)
		c.refuses(unreachable, "")
		c.Expect.Sleeps = []float64{}
		c.Expect.Requests.NoneMatching = []string{localFile}
	}

	if revocationCorpus() {
		const installed = "redirect-kinds-installed"
		layout := NewLayout(installed)
		copyArtifactIntoLayout(layout, tree, art, version)
		layout.SetInstalled(art.ManifestDesc.Digest)
		layout.Flush(fs)
		c = leavesOnce("open-revocation-listing-leaves-origin", version, listing, served)
		c.Setup.Cache = installed
		c.Request.Opens = intp(1)
		c.serves(art, signedBy(testKey))

		// A listing that is refused is a check that could not be made: a
		// warning, or in strict mode the call's error.
		for _, strict := range []bool{false, true} {
			id := "open-check-listing-unauthorized"
			if strict {
				id = "open-strict-check-listing-unauthorized"
			}
			c = add(tree, id, "http", version, []httpRoute{answers(listingAPI(art), 401), answers(listingTag(art), 401)}, nil, nil)
			c.Setup.Cache = installed
			c.Request.Opens = intp(1)
			c.Request.RequireRevocationCheck = strict
			if strict {
				c.refuses(unauthorized, notCheckedWarning(art.ManifestDesc.Digest))
			} else {
				c.serves(art, signedBy(testKey), notCheckedWarning(art.ManifestDesc.Digest))
			}
		}
	}
	flushTrees(fs, tree)

	cases = append(cases, buildReferrerManifestKeyCases(fs)...)
	if !revocationCorpus() {
		return cases
	}

	// --- Generation 2: a revocation's manifest and bundle. In strict mode one
	// that could not be read is an error, so a refused hop is the call's.
	const revokedVersion = "26.21.2.1"
	revoked := NewTree("redirect-revocation")
	art = buildPlatformArtifact(revoked, testKey, "linux-arm64", revokedVersion, "20262102.000001", "lts",
		ArtifactOptions{LibraryContentSeed: revoked.Name + "-" + revokedVersion})
	adv := advisoryN(21, "other", "20261019.000021")
	ref, held := attachRevocation(revoked, art, adv, revocationVariant{})
	revoked.PutManifest(revokedVersion, ociIndexMediaType, artifactIndexBytes(revoked, art))
	flushTrees(fs, revoked)
	manifest, blob := at+"manifests/"+ref, at+"blobs/"+held
	refusals(revoked, revokedVersion, []kind{{"revocation-manifest", manifest}, {"revocation-bundle", blob}},
		func(c *Case) { c.Request.RequireRevocationCheck = true; c.noLayer(art) })
	leaves(revoked, "redirect-revocation-leaves-origin", revokedVersion, []string{manifest, blob}, true, func(c *Case) {
		c.refuses("CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv))
		c.noLayer(art)
	})
	return cases
}

// unreadSignature is the warning for a listed signature whose own manifest
// cannot be read.
func unreadSignature(referrer, manifest string) string {
	return "chtypes: signature " + referrer + " for manifest " + manifest + " could not be read and is ignored"
}

// buildReferrerManifestKeyCases: a referrer's own manifest that repeats a key
// is unreadable, as its bundle is (guide §4). Each is one that a client taking
// the last value, or in the "other-order" cases the first, would accept.
func buildReferrerManifestKeyCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("referrer-manifest-repeated-key")
	n := 0
	artifact := func(signed bool) PlatformArtifact {
		n++
		v := "26.21.3." + itoa(n)
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", v, "20262103.00000"+itoa(n), "lts",
			ArtifactOptions{LibraryContentSeed: tree.Name + "-" + v, SkipSigning: !signed})
		tree.PutManifest(v, ociIndexMediaType, artifactIndexBytes(tree, art))
		return art
	}
	// twice lists a referrer of art whose manifest gives layers twice.
	twice := func(art PlatformArtifact, artifactType string, bundle []byte, otherOrder bool) string {
		plain := buildReferrerManifest(tree, art.ManifestDesc, artifactType, tree.PutBlob(C.MediaTypes.Bundle, bundle))
		doc := tree.manifestByDigest[plain.Digest]
		if otherOrder {
			doc = []byte(strings.TrimSuffix(string(doc), "\n}\n") + `,"layers":[]` + "\n}\n")
		} else {
			doc = spliceBefore(doc, `"layers": `, `"layers":[],`)
		}
		desc := tree.PutManifest("", ociManifestMediaType, doc)
		desc.ArtifactType = artifactType
		tree.AddReferrer(art.ManifestDesc.Digest, desc)
		return desc.Digest
	}
	good := func(art PlatformArtifact) []byte {
		return signBundle(testKey.KeyID, testKey.Private, buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst",
			digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.PredicateDoc))
	}
	add := func(id string, art PlatformArtifact) *Case {
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = art.Predicate.ClickHouseVersion
		cases = append(cases, c)
		return &cases[len(cases)-1]
	}
	for _, order := range []string{"", "-other-order"} {
		art := artifact(false)
		twice(art, C.MediaTypes.Bundle, good(art), order != "")
		add("signature-manifest-repeated-key"+order+"-only", art).refuses("CHTYPES_ARTIFACT_UNTRUSTED", skippedOne)

		art = artifact(false)
		unread := twice(art, C.MediaTypes.Bundle, good(art), order != "")
		attachSignatureReferrer(tree, art.ManifestDesc, good(art))
		add("multiple-referrers-one-manifest-repeated-key"+order+"-first", art).
			serves(art, signedBy(testKey), unreadSignature(unread, art.ManifestDesc.Digest))

		if !revocationCorpus() {
			continue
		}
		art = artifact(true)
		adv := advisoryN(22, "other", "20261019.000022")
		ref := twice(art, C.MediaTypes.RevocationArtifactType, signBundle(testKey.KeyID, testKey.Private,
			buildStatement(libraryNameFor(art.PlatformKey)+"-"+art.PlatformKey+".tar.zst", digestHexPart(art.LayerDesc.Digest),
				C.PredicateTypes.Revocation, revocationPredicateFor(art, adv))), order != "")
		add("install-revocation-manifest-repeated-key"+order+"-ignored", art).
			serves(art, signedBy(testKey), ignoredWarning(ref, art.ManifestDesc.Digest)+unreadableManifest)
	}

	// One warning for each that cannot be read: one that repeats a key and one
	// that is not JSON, before the good one. Nothing of either is printed.
	art := artifact(false)
	first := twice(art, C.MediaTypes.Bundle, good(art), false)
	desc := tree.PutManifest("", ociManifestMediaType, []byte(markerUnit))
	desc.ArtifactType = C.MediaTypes.Bundle
	tree.AddReferrer(art.ManifestDesc.Digest, desc)
	attachSignatureReferrer(tree, art.ManifestDesc, good(art))
	c := add("multiple-referrers-two-manifests-unreadable-first", art)
	c.serves(art, signedBy(testKey), unreadSignature(first, art.ManifestDesc.Digest), unreadSignature(desc.Digest, art.ManifestDesc.Digest))
	c.Expect.ContentExcludes = []string{markerUnit}

	// JSON that is not an object is unreadable too.
	art = artifact(false)
	desc = tree.PutManifest("", ociManifestMediaType, []byte(`["`+markerUnit+`"]`))
	desc.ArtifactType = C.MediaTypes.Bundle
	tree.AddReferrer(art.ManifestDesc.Digest, desc)
	attachSignatureReferrer(tree, art.ManifestDesc, good(art))
	c = add("multiple-referrers-one-manifest-not-an-object-first", art)
	c.serves(art, signedBy(testKey), unreadSignature(desc.Digest, art.ManifestDesc.Digest))
	c.Expect.ContentExcludes = []string{markerUnit}

	// A resolve reads the same signatures.
	art = artifact(false)
	first = twice(art, C.MediaTypes.Bundle, good(art), false)
	attachSignatureReferrer(tree, art.ManifestDesc, good(art))
	c = add("resolve-build-signature-manifest-repeated-key", art)
	c.Expect.OK = true
	c.Expect.Resolutions = []Resolution{resolutionOf(art)}
	c.Expect.Warnings = []string{unreadSignature(first, art.ManifestDesc.Digest)}
	c.Expect.WarningsMax = intp(1)

	// With every signature unreadable, only a call that allows it goes on
	// unsigned, and both warnings are there.
	art = artifact(false)
	first = twice(art, C.MediaTypes.Bundle, good(art), false)
	c = add("signature-manifest-repeated-key-only-allow-unsigned", art)
	c.Request.AllowUnsigned = true
	c.serves(art, noSigner(), unreadSignature(first, art.ManifestDesc.Digest), C.Texts.WarningUnsigned)
	flushTrees(fs, tree)
	return cases
}
