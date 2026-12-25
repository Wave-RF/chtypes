package main

import "strings"

// dnscases.go — a base whose host does not resolve (docs/guides/fetch-v1.md
// §7). The host is one character longer than a DNS name may be, so every
// platform's lookup refuses it by itself and no resolver is asked: the suite
// stays on loopback, and is the same offline and behind a resolver that answers
// every name. Each label is within its own limit of 63. A host that resolves
// after some tries needs a resolver the test controls: that is each binding's
// own unit test.

var unresolvedHost = "registry." + strings.Repeat(strings.Repeat("a", 60)+".", 3) + strings.Repeat("a", 54) + ".invalid"

func buildDNSCases(fs *FileSet) []Case {
	tree := NewTree("dns")
	const version = "26.19.3.1"
	art := buildPlatformArtifact(tree, testKey, "linux-arm64", version, "20261903.000001", "lts", ArtifactOptions{LibraryContentSeed: tree.Name})
	tree.PutManifest(version, ociIndexMediaType, artifactIndexBytes(tree, art))
	flushTrees(fs, tree)

	first, second := "https://"+unresolvedHost+"/chtypes/v1", "https://"+unresolvedHost+"/mirror/chtypes/v1"
	waits := []float64{}
	for w := C.Retry.DNSWaitS; w <= C.Retry.DNSTotalS; w += C.Retry.DNSWaitS {
		waits = append(waits, C.Retry.DNSWaitS)
	}
	mk := func(id string, bases ...string) Case {
		c := newCase(id, tree.Name, "http")
		c.Request.Spelling = version
		c.Request.Bases = bases
		return c
	}
	never := mk("dns-never-resolves", first)
	neither := mk("dns-neither-base-resolves", first, second)
	for _, c := range []*Case{&never, &neither} {
		c.refuses("CHTYPES_SOURCE_UNREACHABLE", unresolvedHost)
		c.Expect.Sleeps = waits
	}
	next := mk("dns-unresolved-then-next-base", first, "{base}")
	next.serves(art, signedBy(testKey))
	next.pastSkipped(art, first, "{base}")
	next.Expect.Sleeps = retries(0)
	// An HTTP status is an answer, a 404 included: nothing waits for the name.
	answered := mk("dns-unresolved-then-404", first, "{base}")
	answered.Request.Spelling = "26.19.9.9"
	answered.refuses("CHTYPES_ARTIFACT_UNPUBLISHED", "")
	answered.Expect.Sleeps = retries(0)
	// Another transport failure is not: the name alone is tried again.
	refused := mk("dns-unresolved-then-refused", first, "http://127.0.0.1:1/chtypes/v1")
	refused.refuses("CHTYPES_SOURCE_UNREACHABLE", unresolvedHost)
	refused.Expect.Sleeps = waits
	return []Case{never, neither, next, answered, refused}
}
