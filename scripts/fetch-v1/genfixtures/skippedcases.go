package main

// skippedcases.go - a check whose first server cannot be asked for the listing, or
// whose answer cannot be read (docs/guides/fetch-v1.md, "Build-level revocation",
// "A server that was skipped"). The fetches are here, and the opens of an installed
// build, which also say what is kept, in keptcases.go.

// skippingAnswers are the answers to a request for the listing that make a check
// skip the server, and the code of each where the check is required.
var skippingAnswers = []struct {
	id     string
	answer httpResponse
	code   string
}{
	{"server-error", httpResponse{Status: intp(503)}, "CHTYPES_SOURCE_UNREACHABLE"},
	{"unauthorized", httpResponse{Status: intp(401)}, "CHTYPES_SOURCE_UNAUTHORIZED"},
	{"forbidden", httpResponse{Status: intp(403)}, "CHTYPES_SOURCE_FORBIDDEN"},
	{"listing-unreadable", httpResponse{Status: intp(200), Body: strp("not a listing\n")}, "CHTYPES_SOURCE_UNREACHABLE"},
}

// skippedText is what follows notCheckedWarning when the check skipped a server
// and took the listing of a later one, of the two that were configured.
func skippedText(skipped, decided string) string {
	return " (bases: " + skipped + ", " + decided + "): " + skipped + " gave no listing, and " + decided +
		", asked after it, shows no valid revocation; try again, take " + skipped + " out of the list, or put " + decided + " first: "
}

// pastSkipped has the warning of generation 2's check, last, in a case whose
// first server gives no listing and whose second one decides without showing a
// revocation, and counts it. Generation 1 has no such check.
func (c *Case) pastSkipped(art PlatformArtifact, skipped, decided string) {
	if !revocationCorpus() {
		return
	}
	others := len(c.Expect.Warnings)
	if c.Expect.WarningsMax != nil {
		others = *c.Expect.WarningsMax // one warning may be held by two texts
	}
	c.Expect.Warnings = append(c.Expect.Warnings, notCheckedWarning(art.ManifestDesc.Digest)+skippedText(skipped, decided))
	c.Expect.WarningsMax = intp(others + 1)
}

func buildSkippedCases(fs *FileSet) []Case {
	if !revocationCorpus() {
		return nil
	}
	tree := NewTree("revocation-skipped")
	const version = "26.18.1.1"
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", version, "20261018.000001", "lts", ArtifactOptions{LibraryContentSeed: "revocation-skipped"})
	adv := advisoryN(33, "over-accept", "20261019.000033")
	attachRevocation(tree, art, adv, revocationVariant{})
	tree.PutManifest(version, ociIndexMediaType, canonicalJSON(ImageIndex{
		SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{platformDescriptor(art.ManifestDesc, art.PlatformKey)},
	}))
	routed := func(path string, rs []httpResponse) httpRoute {
		return httpRoute{Method: "GET", Path: repositoryRoute + path, Responses: rs}
	}
	api := func(rs []httpResponse) []httpRoute { return []httpRoute{routed(listingAPI(art), rs)} }
	list := func(refs []Descriptor) []httpResponse {
		body := string(canonicalJSON(Referrers{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: refs}))
		return []httpResponse{{Status: intp(200), Body: &body}}
	}
	listed := tree.referrersOf[art.ManifestDesc.Digest]
	unrevoked, revoking := list(listed[:1]), list(listed)

	var cases []Case
	// add writes two cases, the second with the check required, over what each
	// server answers for the listing. With no second, there is one server.
	add := func(id string, first, second []httpRoute, sleeps []float64, want func(c *Case, strict bool)) {
		for _, strict := range []bool{false, true} {
			id := id
			if strict {
				id += "-check-required"
			}
			c := newCase(id, tree.Name, "http")
			c.HTTPScript = strp(id)
			bases := []string{"{base}", "{base2}"}
			if second == nil {
				bases = bases[:1]
			}
			fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: tree.Name, Routes: first, SecondOriginRoutes: append([]httpRoute{}, second...)}))
			c.Request.Spelling, c.Request.Bases, c.Request.RequireRevocationCheck = version, bases, strict
			if sleeps != nil {
				c.Expect.Sleeps = sleeps
			}
			c.Expect.WarningsMax = intp(0)
			want(&c, strict)
			cases = append(cases, c)
		}
	}
	served := func(c *Case) {
		c.Expect.OK = true
		c.Expect.Version, c.Expect.Build = strp(version), strp(art.Predicate.Build)
		c.Expect.Manifest, c.Expect.LibrarySHA256 = strp(art.ManifestDesc.Digest), strp(art.Predicate.LibrarySHA256)
		c.Expect.SignedBy = signedBy(testKey)
	}
	refused := func(c *Case, code, message string) {
		c.Expect.OK, c.Expect.Code, c.Expect.MessageContains = false, strp(code), strp(message)
		c.Expect.Requests.NoneMatching = append(c.Expect.Requests.NoneMatching, "GET .*/blobs/"+art.LayerDesc.Digest)
	}
	found := func(c *Case, _ bool) { refused(c, "CHTYPES_ARTIFACT_REVOKED", revokedMessage(art, adv)) }
	decided := func(c *Case, _ bool) { served(c) }

	unable := func(code, text string) func(c *Case, strict bool) {
		text = notCheckedWarning(art.ManifestDesc.Digest) + text
		return func(c *Case, strict bool) {
			if strict {
				refused(c, code, text)
				return
			}
			served(c)
			c.Expect.Warnings, c.Expect.WarningsMax = []string{text}, intp(1)
		}
	}
	for _, f := range skippingAnswers {
		var sleeps []float64
		if *f.answer.Status == 503 {
			sleeps = retries(1)
		}
		add("revocation-skipped-"+f.id, api([]httpResponse{f.answer}), api(unrevoked), sleeps, unable(f.code, skippedText("{base}", "{base2}")))
		// A revocation counts, whatever failed before it.
		add("revocation-skipped-"+f.id+"-revoked", api([]httpResponse{f.answer}), api(revoking), sleeps, found)
	}
	// The server itself, asked again by the fallback tag, lists the signature: what
	// its referrers API would have listed is as unknown.
	add("revocation-unread-api-then-own-tag", []httpRoute{
		routed(listingAPI(art), []httpResponse{{Status: intp(503)}}), routed(listingTag(art), unrevoked),
	}, nil, retries(1), unable("CHTYPES_SOURCE_UNREACHABLE", " (bases: {base}): "))
	// A server that has no such build, or no signature of it, has answered.
	add("revocation-not-skipped-404", api([]httpResponse{{Status: intp(404)}}), api(unrevoked), nil, decided)
	add("revocation-not-skipped-no-signature", api(list(nil)), api(unrevoked), nil, decided)
	// A server after the one that decides is not asked: not one that fails, and not
	// one that would show a revocation.
	add("revocation-not-skipped-after-the-deciding-server", api(unrevoked), api([]httpResponse{{Status: intp(401)}, {FromTree: true}}), nil, decided)
	add("revocation-first-server-decides", api(unrevoked), api(revoking), nil, decided)

	flushTrees(fs, tree)
	checkRevocationCases(cases)
	return cases
}
