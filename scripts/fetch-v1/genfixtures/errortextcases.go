package main

import (
	"archive/tar"
	"bytes"
	"fmt"
	"strconv"
	"strings"
)

// errortextcases.go — what an error or a warning may say about what a server
// sent (docs/guides/fetch-v1.md §8, "What an error may print"): its length and
// sha256, never the content. One case per class of site. Each plants the
// marker in one place a binding reads, and expect.content_excludes holds that
// the marker is nowhere in the message, the warnings or a dump of the error
// object. The value-as-received cases pin the one place a value is printed at
// all, the config blob of an unsigned install.

// markerUnit is letters and digits, so that no escaping (JSON, a URL, a
// debugging form) hides it; the planted value repeats it past every cap.
const markerUnit = "Zq7Marker"

var marker = strings.TrimSuffix(strings.Repeat(markerUnit+"/", 50), "/")

func buildErrorTextCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("error-text")
	n := 0
	version := func() string { n++; return fmt.Sprintf("26.14.1.%d", n) }
	build := func() string { return fmt.Sprintf("20261401.%06d", n) }
	artifact := func(opts ArtifactOptions) PlatformArtifact {
		v := version()
		opts.LibraryContentSeed = "error-text-" + v
		return buildPlatformArtifact(tree, testKey, "linux-arm64", v, build(), "lts", opts)
	}
	index := func(tag string, body []byte) { tree.PutManifest(tag, ociIndexMediaType, body) }
	add := func(id, spelling, code string, edit func(c *Case)) {
		c := newCase(id, tree.Name, "file", "http")
		c.Request.Spelling = spelling
		c.Expect.OK = false
		c.Expect.Code = strp(code)
		c.Expect.ContentExcludes = []string{markerUnit}
		if edit != nil {
			edit(&c)
		}
		cases = append(cases, c)
	}
	const corrupt, incompatible, untrusted = "CHTYPES_ARTIFACT_CORRUPT", "CHTYPES_SOURCE_INCOMPATIBLE", "CHTYPES_ARTIFACT_UNTRUSTED"

	// --- The index: unsigned, and the first thing read. ----------------------
	indexCase := func(name, code string, body []byte) {
		v := version()
		index(v, body)
		add("error-text-index-"+name, v, code, nil)
	}
	indexCase("not-json", corrupt, []byte(marker))
	indexCase("media-type", incompatible, []byte(fmt.Sprintf(`{"schemaVersion":2,"mediaType":%q,"manifests":[]}`, marker)))
	good := artifact(ArtifactOptions{})
	descriptor := func(digest, os string) []byte {
		return []byte(fmt.Sprintf(`{"schemaVersion":2,"mediaType":%q,"manifests":[{"mediaType":%q,"digest":%q,"size":%d,"platform":{"os":%q,"architecture":"arm64"}}]}`,
			ociIndexMediaType, ociManifestMediaType, digest, good.ManifestDesc.Size, os))
	}
	indexCase("platform", corrupt, descriptor(good.ManifestDesc.Digest, marker))
	cases[len(cases)-1].Expect.Requests.Max = intp(1) // nothing is asked for after an index with a malformed platform
	indexCase("digest", corrupt, descriptor("sha256:"+marker, "linux"))
	cases[len(cases)-1].Expect.Requests.Max = intp(1) // a name that is no digest is never asked for
	indexCase("field-type", corrupt, []byte(fmt.Sprintf(`{"schemaVersion":2,"mediaType":%q,"manifests":[{"mediaType":%q,"digest":%q,"size":%q,"platform":{"os":"linux","architecture":"arm64"}}]}`,
		ociIndexMediaType, ociManifestMediaType, good.ManifestDesc.Digest, marker)))

	// --- The platform manifest: its layer's media type. ----------------------
	// Signed, so that a binding reaches the manifest's own check whether it
	// reads the signature first or last.
	manifestOf := func(name, code string, body []byte) {
		v := version()
		desc := tree.PutManifest("", ociManifestMediaType, body)
		p := predicateAsMap(good.Predicate)
		p["clickhouse_version"] = v
		attachSignatureReferrer(tree, desc, signBundle(testKey.KeyID, testKey.Private,
			buildStatement("libchtypes.so-linux-arm64.tar.zst", digestHexPart(good.LayerDesc.Digest), C.PredicateTypes.Artifact, p)))
		index(v, canonicalJSON(ImageIndex{SchemaVersion: 2, MediaType: ociIndexMediaType, Manifests: []Descriptor{platformDescriptor(desc, "linux-arm64")}}))
		add("error-text-manifest-"+name, v, code, nil)
	}
	layerTyped := ImageManifest{SchemaVersion: 2, MediaType: ociManifestMediaType, ArtifactType: C.MediaTypes.ArtifactType, Config: good.ConfigDesc,
		Layers: []Descriptor{{MediaType: marker, Digest: good.LayerDesc.Digest, Size: good.LayerDesc.Size}}}
	manifestOf("layer-type", incompatible, canonicalJSON(layerTyped))
	manifestOf("not-json", corrupt, []byte(marker))

	// --- The signature bundle, read before its signature is checked: what
	// cannot be read is skipped, and the refusal counts it. -------------------
	bundleCase := func(name string, bundle func(statement []byte) []byte) {
		art := artifact(ArtifactOptions{SkipSigning: true})
		statement := buildStatement("libchtypes.so-linux-arm64.tar.zst", digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, art.PredicateDoc)
		attachSignatureReferrer(tree, art.ManifestDesc, bundle(statement))
		index(art.Predicate.ClickHouseVersion, artifactIndexBytes(tree, art))
		add("error-text-bundle-"+name, art.Predicate.ClickHouseVersion, untrusted, nil)
	}
	bundleCase("payload-type", func(st []byte) []byte { return signBundleAs(testKey.KeyID, testKey.Private, marker, st) })
	bundleCase("repeated-key", func(st []byte) []byte {
		b := string(signBundle(testKey.KeyID, testKey.Private, st))
		at := strings.IndexByte(b, '{') + 1
		return []byte(b[:at] + fmt.Sprintf(`%q:1,%q:2,`, marker, marker) + b[at:])
	})

	// --- The signed statement: a value is printed only when it has the form
	// its field has, and its JSON kind otherwise. ------------------------------
	statementCase := func(name string, statement func(art PlatformArtifact) []byte) {
		art := artifact(ArtifactOptions{SkipSigning: true})
		attachSignatureReferrer(tree, art.ManifestDesc, signBundle(testKey.KeyID, testKey.Private, statement(art)))
		index(art.Predicate.ClickHouseVersion, artifactIndexBytes(tree, art))
		add("error-text-statement-"+name, art.Predicate.ClickHouseVersion, corrupt, nil)
	}
	withMember := func(name string, value any) func(PlatformArtifact) []byte {
		return func(art PlatformArtifact) []byte {
			p := predicateAsMap(art.Predicate)
			p[name] = value
			return buildStatement("libchtypes.so-linux-arm64.tar.zst", digestHexPart(art.LayerDesc.Digest), C.PredicateTypes.Artifact, p)
		}
	}
	statementCase("abi", withMember("abi", marker))
	statementCase("os", withMember("os", marker))
	statementCase("version", withMember("clickhouse_version", marker))
	statementCase("predicate-type", func(art PlatformArtifact) []byte {
		return buildStatement("libchtypes.so-linux-arm64.tar.zst", digestHexPart(art.LayerDesc.Digest), marker, art.PredicateDoc)
	})

	// --- The layer: a tar entry's name. ---------------------------------------
	tarArt := artifact(ArtifactOptions{EntryNames: []string{"../" + marker}})
	index(tarArt.Predicate.ClickHouseVersion, artifactIndexBytes(tree, tarArt))
	add("error-text-tar-entry", tarArt.Predicate.ClickHouseVersion, corrupt, nil)

	// --- The goldens predicate's revision. -------------------------------------
	golden := artifact(ArtifactOptions{})
	attachGoldensSpec(tree, golden.ManifestDesc, GoldensSpec{Seed: "error-text", PredicateType: C.PredicateTypes.Goldens, Revision: marker})
	add("goldens-error-text-revision", golden.ManifestDesc.Digest, corrupt, nil)

	// --- A warning: a revocation that does not verify is ignored, and the
	// warning says why without quoting it. Generation 2 alone has revocations. --
	if revocationCorpus() {
		art := artifact(ArtifactOptions{})
		referrer, _ := attachRevocation(tree, art, advisoryN(90, "over-accept", ""), revocationVariant{
			mutate: func(p map[string]any) { p["clickhouse_version"] = marker }})
		index(art.Predicate.ClickHouseVersion, artifactIndexBytes(tree, art))
		add("error-text-revocation-warning", art.Predicate.ClickHouseVersion, "", func(c *Case) {
			c.Expect.OK = true
			c.Expect.Code = nil
			c.Expect.Version = strp(art.Predicate.ClickHouseVersion)
			c.Expect.Build = strp(art.Predicate.Build)
			c.Expect.Manifest = strp(art.ManifestDesc.Digest)
			c.Expect.LibrarySHA256 = strp(art.Predicate.LibrarySHA256)
			c.Expect.SignedBy = signedBy(testKey)
			c.Expect.Warnings = []string{ignoredWarning(referrer, art.ManifestDesc.Digest)}
			c.Expect.WarningsMax = intp(1)
		})
	}

	// --- The layer: an entry below another that is a file. The archive cannot
	// be unpacked anywhere, so the fault is its own and not the cache's. --------
	for _, e := range []struct{ id, name string }{
		{"error-text-tar-entry-below-a-file", markerUnit},
		{"error-text-tar-entry-below-a-file-control-byte", markerUnit + "\x1b[2J" + markerUnit},
	} {
		art := artifact(ArtifactOptions{EntryNames: []string{e.name, e.name + "/b"}})
		index(art.Predicate.ClickHouseVersion, artifactIndexBytes(tree, art))
		add(e.id, art.Predicate.ClickHouseVersion, corrupt, nil)
	}
	// A platform that is well formed and that no SDK knows is not named either.
	indexCase("platform-unknown", "CHTYPES_ARTIFACT_UNPUBLISHED", descriptor(good.ManifestDesc.Digest, "plan9"))
	unknown := &cases[len(cases)-1].Expect
	unknown.ContentExcludes, unknown.Requests.Max = []string{"plan9"}, intp(1)
	flushTrees(fs, tree)

	cases = append(cases, buildErrorTextHTTPCases(fs)...)
	return append(cases, buildPrintedValueCases(fs)...)
}

// classOnly is what a message about a realm, its answer or a redirect's query
// leaves out besides the content: its length and its hash.
func classOnly() []string { return []string{"sha256", " bytes"} }

// buildErrorTextHTTPCases are the classes only a server can plant: a header, a
// URL a redirect gave, a token answer, a listing, an answer that is not HTTP.
func buildErrorTextHTTPCases(fs *FileSet) []Case {
	var cases []Case
	const unreachable = "CHTYPES_SOURCE_UNREACHABLE"
	const manifestPath = "/v2/chtypes/v1/manifests/26.12"
	ok := func(body string) httpResponse {
		return httpResponse{Status: intp(200), Headers: map[string]string{"Content-Type": "application/json"}, Body: strp(body)}
	}
	add := func(id, code string, sleeps []float64, routes ...httpRoute) *Case {
		validateLocationHeaders(id, routes)
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: redirectTree, Routes: routes, SecondOriginRoutes: []httpRoute{}}))
		c := newCase(id, redirectTree, "http")
		c.HTTPScript = strp(id)
		c.Request.Spelling = "26.12"
		c.Expect.OK = false
		c.Expect.Code = strp(code)
		c.Expect.Sleeps = sleeps
		c.Expect.ContentExcludes = []string{markerUnit}
		cases = append(cases, c)
		return &cases[len(cases)-1]
	}
	get := func(path string, responses ...httpResponse) httpRoute {
		return httpRoute{Method: "GET", Path: path, Responses: responses}
	}
	redirect := func(location string) httpResponse {
		return httpResponse{Status: intp(302), Headers: map[string]string{"Location": location}}
	}

	hopTo := func(c *Case, id string) {
		c.Expect.Requests.RedirectsFollowed = []RedirectTarget{{Origin: "primary", Path: "/v2/s-" + id + "/chtypes/v1/manifests/26.12-hop1"}}
	}
	const location = "error-text-location"
	hopTo(add(location, unreachable, []float64{},
		get(manifestPath, redirect("{origin}/v2/s-"+location+"/chtypes/v1/manifests/26.12-hop1")),
		get(manifestPath+"-hop1", redirect("http://127.0.0.1:99999999/"+marker))), location)
	// The query of a redirect's target is where a storage host puts its
	// signature.
	const query = "error-text-redirect-query"
	c := add(query, unreachable, []float64{},
		get(manifestPath, redirect("{origin}/v2/s-"+query+"/chtypes/v1/manifests/26.12-hop1?signature="+marker)),
		get(manifestPath+"-hop1", httpResponse{Status: intp(400)}))
	hopTo(c, query)
	c.Expect.MessageExcludes = append(classOnly(), "26.12-hop1")

	// The same where the target does not answer: its path and query are the
	// server's text.
	const deadTarget = "error-text-redirect-target-fails"
	c = add(deadTarget, unreachable, []float64{},
		get(manifestPath, redirect("{origin}/v2/s-"+deadTarget+"/chtypes/v1/manifests/26.12-hop1")),
		get(manifestPath+"-hop1", redirect("http://127.0.0.1:1/"+marker+"/x?sig="+marker)))
	hopTo(c, deadTarget)
	c.Expect.MessageExcludes = append(classOnly(), "26.12-hop1")

	c = add("error-text-realm", "CHTYPES_SOURCE_UNAUTHORIZED", []float64{},
		get(manifestPath, httpResponse{Status: intp(401), Headers: map[string]string{"WWW-Authenticate": `Bearer realm="http://127.0.0.1:99999999/` + marker + `"`}}))
	c.Expect.MessageExcludes = classOnly()
	const tokenAnswer = "error-text-token-answer"
	c = add(tokenAnswer, "CHTYPES_SOURCE_UNAUTHORIZED", []float64{},
		get(manifestPath, httpResponse{Status: intp(401), Headers: map[string]string{"WWW-Authenticate": `Bearer realm="{origin}/v2/s-` + tokenAnswer + `/chtypes/v1/token"`}}),
		get("/v2/chtypes/v1/token", ok(marker)))
	c.Expect.MessageExcludes = classOnly()

	// Neither the status line nor a header of an answer that is not HTTP, and
	// it is not asked for again.
	add("error-text-status-line", unreachable, []float64{}, get(manifestPath, httpResponse{RawHead: strp(marker + "\r\n\r\n")}))

	const tags = "list-tags-error-text"
	add(tags, "CHTYPES_ARTIFACT_CORRUPT", []float64{}, get("/v2/chtypes/v1/tags/list", ok(marker)))
	return cases
}

// buildPrintedValueCases pin how a refusal prints a value of an unsigned
// install's config blob (guide §4): the checksum and the length are over the
// value's bytes as the blob has them, and a string's over the text it decodes
// to. Each row is one edge where a parser that prints its own form of a value
// gives another answer.
func buildPrintedValueCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("printed-values")
	// asReceived is printedServerValue of a value's bytes in the blob.
	for i, v := range []struct {
		name, member, raw, printed string
	}{
		{"number-exponent", "clickhouse_version", "1e2", "1e2"},
		{"number-trailing-zero", "clickhouse_version", "1.50", "1.50"},
		{"number-negative-zero", "clickhouse_version", "-0", "-0"},
		{"number-past-u64", "clickhouse_version", "18446744073709551616", "18446744073709551616"},
		{"object-key-order", "clickhouse_version", `{"b": 1,"a":2}`, printedServerValue(`{"b": 1,"a":2}`)},
		{"array-spaces", "clickhouse_version", `[ 1 ,2]`, printedServerValue(`[ 1 ,2]`)},
		{"string-escape", "clickhouse_version", `"\u0032\u0036"`, "26"},
		{"string-unprintable", "clickhouse_version", `"26\u002f8"`, printedServerValue("26/8")},
		{"abi-negative-zero", "abi", "-0", "-0"},
		{"abi-past-i64", "abi", "9223372036854775808", "9223372036854775808"},
		{"abi-past-u64", "abi", "18446744073709551616", "18446744073709551616"},
	} {
		ver := fmt.Sprintf("26.15.1.%d", i+1)
		art := buildPlatformArtifact(tree, testKey, "linux-arm64", ver, fmt.Sprintf("20261501.%06d", i+1), "lts", ArtifactOptions{
			SkipSigning: true, LibraryContentSeed: "printed-values-" + ver,
			ConfigRewrite: func(c []byte) []byte {
				if v.member == "abi" {
					return replaceOnce(c, `"abi": `+strconv.Itoa(fixtureABI)+`,`, `"abi": `+v.raw+`,`)
				}
				return replaceOnce(c, `"clickhouse_version": "`+ver+`"`, `"clickhouse_version": `+v.raw)
			}})
		tree.PutManifest(ver, ociManifestMediaType, artifactIndexBytes(tree, art))
		c := newCase("printed-value-"+v.name, tree.Name, "file", "http")
		c.Request.Spelling = ver
		c.Request.AllowUnsigned = true
		c.Expect.OK = false
		c.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
		if v.member == "abi" {
			c.Expect.MessageContains = strp(fmt.Sprintf("config blob abi=%s, want %d", v.printed, fixtureABI))
		} else {
			c.Expect.MessageContains = strp(fmt.Sprintf("config blob version %s does not lie within requested %s", v.printed, ver))
		}
		c.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + art.LayerDesc.Digest}
		cases = append(cases, c)
	}
	// Half of a surrogate pair is no character: the blob is not valid JSON.
	const ver = "26.15.2.1"
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", ver, "20261502.000001", "lts", ArtifactOptions{
		SkipSigning: true, LibraryContentSeed: "printed-values-" + ver,
		ConfigRewrite: func(c []byte) []byte {
			return replaceOnce(c, `"clickhouse_version": "`+ver+`"`, `"clickhouse_version": "26.8\ud800"`)
		}})
	tree.PutManifest(ver, ociManifestMediaType, artifactIndexBytes(tree, art))
	c := newCase("printed-value-string-lone-surrogate", tree.Name, "file", "http")
	c.Request.Spelling = ver
	c.Request.AllowUnsigned = true
	c.Expect.OK = false
	c.Expect.Code = strp("CHTYPES_ARTIFACT_CORRUPT")
	c.Expect.MessageContains = strp(msgConfigNotJSON)
	cases = append(cases, c)
	flushTrees(fs, tree)
	return cases
}

// buildTarWithEntries is a valid library entry and a regular one of each name.
func buildTarWithEntries(libName string, libContent []byte, names ...string) []byte {
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	for i, name := range append([]string{libName}, names...) {
		body := []byte("entry")
		if i == 0 {
			body = libContent
		}
		mustWriteHeader(tw, &tar.Header{Name: name, Typeflag: tar.TypeReg, Mode: 0o644, Size: int64(len(body))})
		if _, err := tw.Write(body); err != nil {
			panic(err)
		}
	}
	if err := tw.Close(); err != nil {
		panic(err)
	}
	return buf.Bytes()
}
