package main

import (
	"encoding/binary"
	"fmt"
	"hash/crc32"
	"strings"
)

// bytelimitcases.go — a body that goes on past its limit (docs/guides/
// fetch-v1.md §7, "No body is read past its limit"): the layer of a build, of
// a build under a lock's pin and of a signed fixture, and a goldens document.
// The server sends the true bytes and then more, and closes the connection
// without ending the body. A client that stops at the limit answers CORRUPT
// at once; one that reads on finds a body cut off, which is retried.

// withoutEnd is how far a body "without an end" goes on: far past what any of
// these documents holds, and little enough for a client that reads it all.
const withoutEnd = 16 << 20

func buildByteLimitCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree("byte-limits")
	fixtures := NewFixturesRepoTree("fixtures-byte-limits")

	overrun := func(id string, t *Tree, spelling, blobPath string, extra int, edit func(c *Case)) {
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: t.Name,
			Routes: []httpRoute{{Method: "GET", Path: repositoryRoute + blobPath,
				Responses: []httpResponse{{FromTree: true, Overrun: intp(extra)}}}},
			SecondOriginRoutes: []httpRoute{}}))
		c := newCase(id, t.Name, "http")
		c.HTTPScript = strp(id)
		c.Request.Spelling = spelling
		c.refuses("CHTYPES_ARTIFACT_CORRUPT", "")
		c.Expect.Sleeps = retries(0)
		if edit != nil {
			edit(&c)
		}
		cases = append(cases, c)
	}

	const version = "26.19.2.1"
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", version, "20261902.000001", "lts", ArtifactOptions{LibraryContentSeed: tree.Name})
	tree.PutManifest(version, ociIndexMediaType, artifactIndexBytes(tree, art))
	putInputLock(fs, "frozen-layer-body-without-end", Lock3{Schema: 3, ABI: fixtureABI, Platforms: []string{"linux-arm64"},
		Requests: map[string]map[string]LockPin{version: {"linux-arm64": pinFor(art, art.BundleDigest, "")}}})
	goldens := attachGoldens(tree, art.ManifestDesc, tree.Name, C.PredicateTypes.Goldens)
	goldensLayer := goldensOnlyLayerDigest(tree, goldens)

	content := fixtures.PutBlob(C.MediaTypes.Layer, []byte(`{"schema":1,"note":"byte limits"}`+"\n"))
	fixture := buildReferrerManifestStandalone(fixtures, C.MediaTypes.FixturesArtifactType, content)
	attachSignatureReferrer(fixtures, fixture, signBundle(testKey.KeyID, testKey.Private,
		buildStatement("sdk-fetch-fixtures.tar.zst", digestHexPart(content.Digest), C.PredicateTypes.Fixtures, map[string]any{"schema": 1})))
	inFixtures := strings.TrimPrefix(C.Registry.FixturesRepositorySuffix, "/") + "/"

	for _, o := range []struct {
		name  string
		extra int
	}{{"one-byte-over", 1}, {"without-end", withoutEnd}} {
		overrun("layer-body-"+o.name, tree, version, "blobs/"+art.LayerDesc.Digest, o.extra, nil)
		overrun("fixtures-body-"+o.name, fixtures, fixture.Digest, inFixtures+"blobs/"+content.Digest, o.extra, nil)
		overrun("goldens-body-"+o.name, tree, art.ManifestDesc.Digest, "blobs/"+goldensLayer, o.extra, nil)
	}
	overrun("frozen-layer-body-without-end", tree, version, "blobs/"+art.LayerDesc.Digest, withoutEnd, func(c *Case) {
		c.Request.Frozen = true
		c.Setup.Lock = strp("frozen-layer-body-without-end")
	})

	// A goldens descriptor that states one byte more than the limit: the
	// document is never asked for.
	big := buildPlatformArtifact(tree, testKey, "linux-arm64", "26.19.2.2", "20261902.000002", "lts", ArtifactOptions{LibraryContentSeed: tree.Name + "-2"})
	desc := tree.PutBlob("application/json", []byte(fmt.Sprintf(`{"schema":1,"cases":[],"seed":%q}`+"\n", tree.Name+"-2")))
	desc.Size = C.Limits.GoldensBytes + 1
	manifest := buildReferrerManifest(tree, big.ManifestDesc, C.MediaTypes.GoldensArtifactType, desc)
	tree.AddReferrer(big.ManifestDesc.Digest, manifest)
	attachSignatureReferrer(tree, manifest, signBundle(testKey.KeyID, testKey.Private,
		buildStatement("goldens.json", digestHexPart(desc.Digest), C.PredicateTypes.Goldens, map[string]any{"schema": 1, "revision": 1})))
	c := newCase("goldens-declared-size-over-limit", tree.Name, "file", "http")
	c.Request.Spelling = big.ManifestDesc.Digest
	c.refuses("CHTYPES_ARTIFACT_CORRUPT", "")
	c.Expect.Requests.NoneMatching = []string{"GET .*/blobs/" + desc.Digest}
	cases = append(cases, c)

	// The bytes that count are the ones sent (guide §7): a layer that is served
	// with a content coding is not the layer, though its decoded bytes would be.
	const coded, codedVersion = "layer-content-encoding", "26.19.2.3"
	packed := buildPlatformArtifact(tree, testKey, "linux-arm64", codedVersion, "20261902.000003", "lts", ArtifactOptions{LibraryContentSeed: tree.Name + "-3"})
	tree.PutManifest(codedVersion, ociIndexMediaType, artifactIndexBytes(tree, packed))
	tree.PutTamperedBlobByDigest(packed.LayerDesc.Digest, storedGzip(mustGetBlob(tree, packed.LayerDesc.Digest)))
	fs.Put("http/"+coded+".json", canonicalJSON(HTTPScript{Schema: 1, ID: coded, Tree: tree.Name,
		Routes: []httpRoute{{Method: "GET", Path: repositoryRoute + "blobs/" + packed.LayerDesc.Digest, Responses: []httpResponse{{
			Status: intp(200), Headers: map[string]string{"Content-Encoding": "gzip"}, BodyFromTree: true}}}},
		SecondOriginRoutes: []httpRoute{}}))
	c = newCase(coded, tree.Name, "http")
	c.HTTPScript = strp(coded)
	c.Request.Spelling = codedVersion
	c.refuses("CHTYPES_ARTIFACT_CORRUPT", "")
	c.Expect.Sleeps = retries(0)
	cases = append(cases, c)

	flushTrees(fs, tree, fixtures)
	return cases
}

// storedGzip is content as a gzip file of stored blocks, so that its bytes do
// not depend on a compressor's version.
func storedGzip(content []byte) []byte {
	out := []byte{0x1f, 0x8b, 8, 0, 0, 0, 0, 0, 0, 255}
	for rest := content; ; {
		n := min(len(rest), 0xffff)
		last := byte(0)
		if n == len(rest) {
			last = 1
		}
		out = append(out, last, byte(n), byte(n>>8), ^byte(n), ^byte(n>>8))
		out = append(out, rest[:n]...)
		if rest = rest[n:]; last == 1 {
			break
		}
	}
	out = binary.LittleEndian.AppendUint32(out, crc32.ChecksumIEEE(content))
	return binary.LittleEndian.AppendUint32(out, uint32(len(content)))
}
