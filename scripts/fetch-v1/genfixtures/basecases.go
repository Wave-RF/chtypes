package main

// basecases.go — which base answers for a request (docs/guides/fetch-v1.md §2):
// a base that refuses a build's index or manifest ends the call, and a revocation
// check that needs an answer reports the first failure that is not temporary.

func buildBaseCases(fs *FileSet) []Case {
	var cases []Case
	const treeName = "base-order"
	const tag, version = "26.16", "26.16.1.1"
	tree := NewTree(treeName)
	art := buildFullIndex(tree, version, "20261601.000001", "lts", []string{tag, version})["linux-arm64"]
	flushTrees(fs, tree)

	const manifests = "/v2/chtypes/v1/manifests/"
	answer := func(path string, r httpResponse) httpRoute {
		return httpRoute{Method: "GET", Path: path, Responses: []httpResponse{r}}
	}
	status := func(path string, code int) httpRoute { return answer(path, httpResponse{Status: intp(code)}) }
	served := func(path string) httpRoute { return answer(path, httpResponse{FromTree: true}) }
	scripted := func(id, treeName string, primary, second []httpRoute) Case {
		validateLocationHeaders(id, primary)
		validateLocationHeaders(id, second)
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: treeName, Routes: primary, SecondOriginRoutes: second}))
		c := newCase(id, treeName, "http")
		c.HTTPScript = strp(id)
		return c
	}
	fails := func(c *Case, code string) {
		c.Expect.OK = false
		c.Expect.Code = strp(code)
	}

	// A 401 or a 403 is not temporary: the call ends there, though the second
	// base would serve the build, for the index and for the manifest it names.
	manifest := manifests + art.ManifestDesc.Digest
	for _, r := range []struct {
		id     string
		routes []httpRoute
		code   string
		max    int
	}{
		{"base-refuses-index-401", []httpRoute{status(manifests+tag, 401)}, "CHTYPES_SOURCE_UNAUTHORIZED", 1},
		{"base-refuses-index-403", []httpRoute{status(manifests+tag, 403)}, "CHTYPES_SOURCE_FORBIDDEN", 1},
		{"base-refuses-manifest-403", []httpRoute{served(manifests + tag), status(manifest, 403)}, "CHTYPES_SOURCE_FORBIDDEN", 2},
	} {
		c := scripted(r.id, treeName, r.routes, []httpRoute{served(manifests + tag), served(manifest)})
		c.Request.Spelling = tag
		c.Request.Bases = []string{"{base}", "{base2}"}
		fails(&c, r.code)
		c.Expect.Requests.Max = intp(r.max)
		cases = append(cases, c)
	}

	if !revocationCorpus() {
		return cases
	}

	// A check the call requires, which no base answers: the code is the first
	// base's failure that is not temporary, in either order of the bases.
	const checked, layoutName = "base-order-check", "base-order-check-installed"
	const installedVersion = "26.16.2.1"
	checkTree := NewTree(checked)
	inst := buildPlatformArtifact(checkTree, testKey, "linux-arm64", installedVersion, "20261602.000001", "lts",
		ArtifactOptions{LibraryContentSeed: checked + "-" + installedVersion})
	flushTrees(fs, checkTree)
	layout := NewLayout(layoutName)
	copyArtifactIntoLayout(layout, checkTree, inst, installedVersion)
	layout.SetInstalled(inst.ManifestDesc.Digest)
	layout.Flush(fs)
	listing := func(code int) []httpRoute {
		return []httpRoute{
			status("/v2/chtypes/v1/referrers/"+inst.ManifestDesc.Digest, code),
			status(manifests+"sha256-"+digestHexPart(inst.ManifestDesc.Digest), code),
		}
	}
	for _, o := range []struct {
		id            string
		first, second int
	}{
		{"open-strict-check-403-then-503", 403, 503},
		{"open-strict-check-503-then-403", 503, 403},
	} {
		// The second base has the build's manifest, though nothing asks for it.
		c := scripted(o.id, checked, listing(o.first), append(listing(o.second), served(manifests+inst.ManifestDesc.Digest)))
		c.Request.Spelling = installedVersion
		c.Request.Bases = []string{"{base}", "{base2}"}
		c.Request.RequireRevocationCheck = true
		c.Request.Opens = intp(1)
		c.Setup.Cache = layoutName
		fails(&c, "CHTYPES_SOURCE_FORBIDDEN")
		c.Expect.MessageContains = strp(notCheckedWarning(inst.ManifestDesc.Digest))
		c.Expect.Requests.Max = intp(4)
		cases = append(cases, c)
	}
	return cases
}
