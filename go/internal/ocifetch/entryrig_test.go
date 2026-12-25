package ocifetch

// entryrig_test.go — the registry, the cache and the hand-written entries the
// installed-entry trust tests share (entrytrust_test.go, installstep_test.go).
// Everything runs under the production generation-2 contract, the one with
// build-level revocation, against a server on loopback.

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	rigPlatform    = "linux-arm64"
	rigFingerprint = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
)

// entryRig is one registry, one cache and one system directory, and the two
// signers a test can use: the one its calls trust and one they do not.
type entryRig struct {
	t            *testing.T
	trusted      testSigner
	trustedHex   string
	trustedID    string
	stranger     testSigner
	strangerHex  string
	strangerID   string
	alsoTrusted  []string // more entries of every call's trust list
	cache, sys   string
	origin       string
	mu           sync.Mutex
	routes       map[string][]byte
	log          []string
	answer       func(repo, key string) int // a fixed status for one request, 0 for the route's own
	tagManifests map[string][]Descriptor
}

func newEntryRig(t *testing.T) *entryRig {
	t.Helper()
	prodV2ForTest(t)
	ResetRevocationMemoForTests()
	t.Cleanup(ResetRevocationMemoForTests)
	trusted := testSignerOf(t, active().algorithm, "test key")
	stranger := testSignerOf(t, active().algorithm, "other key")
	r := &entryRig{
		t: t, trusted: trusted, trustedHex: hexString(trusted.PublicKey()), trustedID: trusted.KeyID(),
		stranger: stranger, strangerHex: hexString(stranger.PublicKey()), strangerID: stranger.KeyID(),
		cache: t.TempDir(), sys: t.TempDir(),
		routes: map[string][]byte{}, tagManifests: map[string][]Descriptor{},
	}
	srv := httptest.NewServer(http.HandlerFunc(r.serve))
	t.Cleanup(srv.Close)
	r.origin = srv.URL
	return r
}

// serve answers /v2/<repo>/chtypes/<key>: every repository name serves the
// same routes, so a test can name two bases and fail one with answer. A route
// put under "<repo> <key>" is that repository's own, and wins.
func (r *entryRig) serve(w http.ResponseWriter, req *http.Request) {
	repo, key, _ := strings.Cut(strings.TrimPrefix(req.URL.Path, "/v2/"), "/chtypes/")
	r.mu.Lock()
	r.log = append(r.log, repo+" "+key)
	body, ok := r.routes[repo+" "+key]
	if !ok {
		body, ok = r.routes[key]
	}
	status := 0
	if r.answer != nil {
		status = r.answer(repo, key)
	}
	r.mu.Unlock()
	switch {
	case status != 0:
		w.WriteHeader(status)
	case !ok:
		w.WriteHeader(http.StatusNotFound)
	default:
		_, _ = w.Write(body)
	}
}

// requests is how many requests named key, in any repository.
func (r *entryRig) requests(key string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	n := 0
	for _, l := range r.log {
		if strings.HasSuffix(l, " "+key) {
			n++
		}
	}
	return n
}

func (r *entryRig) base(repo string) string { return r.origin + "/" + repo + "/chtypes" }

// opts are options over the rig: its registry, cache, system directory and
// trusted key, and a clock that never sleeps.
func (r *entryRig) opts(edit ...func(*Options)) *Options {
	clock := Clock{Now: time.Now, Sleep: func(context.Context, time.Duration) {}}
	o := &Options{
		Bases: []string{r.base("main")}, CacheDir: r.cache, SystemDirs: []string{r.sys},
		TrustedKeys: append([]string{r.trustedHex}, r.alsoTrusted...), Clock: &clock,
	}
	for _, e := range edit {
		e(o)
	}
	return o
}

func allowUnsigned(o *Options) { o.AllowUnsigned = true }
func offline(o *Options)       { o.Offline = true }

// rigBuild is a build to publish. The zero signer publishes it unsigned.
type rigBuild struct {
	version, build string
	platform       string // "" is rigPlatform
	fingerprint    string // "" is rigFingerprint
	signer         testSigner
	revoked        bool        // its listing holds a revocation, signed by the trusted key
	entries        *[]tarEntry // what its layer holds before the library
	bundleSize     int         // its signature's bundle is padded with spaces to this many bytes
}

// published is what publishing a build made: its parts, and the digests a
// record or a lock names.
type published struct {
	rigBuild
	lib                                     []byte
	predicate                               map[string]any
	manifest, layer, bundle, bundleManifest Digest
	config                                  Digest
	revocation                              []byte // a verifying revocation bundle of this build
	desc                                    Descriptor
}

func (p published) layerKey() string { return "blobs/" + string(p.layer) }

func (r *entryRig) put(kind string, body []byte) Digest {
	d := digestOf(body)
	r.mu.Lock()
	defer r.mu.Unlock()
	r.routes[kind+"/"+string(d)] = body
	return d
}

func (r *entryRig) route(key string, body []byte) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.routes[key] = body
}

func (r *entryRig) json(v any) []byte {
	r.t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		r.t.Fatal(err)
	}
	return b
}

// publish serves b under tag, beside what the tag already offers on other
// platforms. Its library bytes name the build, so a test can tell which
// build's bytes are on disk.
func (r *entryRig) publish(tag string, b rigBuild) published {
	r.t.Helper()
	if b.platform == "" {
		b.platform = rigPlatform
	}
	if b.fingerprint == "" {
		b.fingerprint = rigFingerprint
	}
	plat, ok := platformByKey(b.platform)
	if !ok {
		r.t.Fatalf("no platform %s", b.platform)
	}
	p := published{rigBuild: b, lib: []byte("library of " + b.platform + " " + b.version + " " + b.build)}
	entries := []tarEntry{{name: "libchtypes.so", body: p.lib}}
	if b.entries != nil {
		entries = append(slices.Clone(*b.entries), entries...)
	}
	layer := buildZstdTar(r.t, entries)
	p.layer = r.put("blobs", layer)
	p.predicate = map[string]any{
		"abi": float64(active().abi), "abi_fingerprint": b.fingerprint, "clickhouse_version": b.version, "channel": "lts",
		"os": plat.OS, "arch": plat.Architecture, "build": b.build,
		"library": "libchtypes.so", "library_sha256": digestOf(p.lib).Hex(), "library_bytes": float64(len(p.lib)),
	}
	config := r.json(p.predicate)
	p.config = r.put("blobs", config)
	manifest := r.json(ImageManifest{
		MediaType: MediaTypeManifest, ArtifactType: ArtifactType,
		Config: Descriptor{MediaType: MediaTypeConfig, Digest: p.config, Size: int64(len(config))},
		Layers: []Descriptor{{MediaType: MediaTypeLayer, Digest: p.layer, Size: int64(len(layer))}},
	})
	p.manifest = r.put("manifests", manifest)
	p.desc = Descriptor{MediaType: MediaTypeManifest, Digest: p.manifest, Size: int64(len(manifest)),
		Platform: &PlatformDescriptor{OS: plat.OS, Architecture: plat.Architecture}}

	p.revocation = r.revocationOf(p)
	var referrers []Descriptor
	if b.signer != nil {
		bundle := signBundle(r.t, b.signer, map[string]any{
			"_type": StatementType, "predicateType": PredicateTypeArtifact, "predicate": p.predicate,
			"subject": []map[string]any{{"name": "chtypes.tar.zst", "digest": map[string]string{"sha256": p.layer.Hex()}}},
		})
		bundle = append(bundle, bytes.Repeat([]byte(" "), max(0, b.bundleSize-len(bundle)))...)
		p.bundle = digestOf(bundle)
		d := r.referrer(p.desc, MediaTypeBundle, MediaTypeBundle, bundle)
		p.bundleManifest = d.Digest
		referrers = append(referrers, d)
	}
	if b.revoked {
		referrers = append(referrers, r.referrer(p.desc, RevocationArtifactType, MediaTypeBundle, p.revocation))
	}
	if referrers != nil {
		r.list(p.manifest, referrers)
	}

	r.tagManifests[tag] = append(slices.DeleteFunc(slices.Clone(r.tagManifests[tag]), func(d Descriptor) bool {
		return *d.Platform == *p.desc.Platform
	}), p.desc)
	r.route("manifests/"+tag, r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: r.tagManifests[tag]}))
	return p
}

// referrer serves body as a one-layer referrer manifest of subject.
func (r *entryRig) referrer(subject Descriptor, artifactType, layerType string, body []byte) Descriptor {
	r.t.Helper()
	r.put("blobs", []byte("{}"))
	m := r.json(ImageManifest{
		MediaType: MediaTypeManifest, ArtifactType: artifactType,
		Config:  Descriptor{MediaType: MediaTypeEmptyConfig, Digest: digestOf([]byte("{}")), Size: 2},
		Layers:  []Descriptor{{MediaType: layerType, Digest: r.put("blobs", body), Size: int64(len(body))}},
		Subject: &Descriptor{MediaType: subject.MediaType, Digest: subject.Digest, Size: subject.Size},
	})
	return Descriptor{MediaType: MediaTypeManifest, ArtifactType: artifactType, Digest: r.put("manifests", m), Size: int64(len(m))}
}

// list serves referrers as subject's listing.
func (r *entryRig) list(subject Digest, referrers []Descriptor) {
	r.route("referrers/"+string(subject), r.json(ImageIndex{MediaType: MediaTypeIndex, Manifests: referrers}))
}

// revocationOf is a revocation bundle of p that verifies: signed by the
// trusted key, naming p's layer, manifest and identity.
func (r *entryRig) revocationOf(p published) []byte {
	pred := map[string]any{
		"manifest": string(p.manifest), "class": "crash", "summary": "a test's revocation", "superseded_by": "", "revoked_at": "2026-10-19T00:00:00Z",
		"advisory": map[string]any{"id": "GHSA-fx01-test-0001", "url": "https://example.com/GHSA-fx01-test-0001"},
	}
	for _, f := range []string{"abi", "abi_fingerprint", "os", "arch", "clickhouse_version", "build"} {
		pred[f] = p.predicate[f]
	}
	return signBundle(r.t, r.trusted, map[string]any{
		"_type": StatementType, "predicateType": PredicateTypeRevocation, "predicate": pred,
		"subject": []map[string]any{{"name": "chtypes.tar.zst", "digest": map[string]string{"sha256": p.layer.Hex()}}},
	})
}

// rootOf is root as calls use it: the contract's own subroot of the cache, and
// a system directory as it is.
func (r *entryRig) rootOf(root string) string {
	if root == r.cache {
		return filepath.Join(root, ProdV2CacheDir)
	}
	return root
}

func (r *entryRig) entryDir(root string, p published) string {
	return filepath.Join(r.rootOf(root), UnpackedDirName(), p.manifest.Hex())
}

// otherBytes is the library planted entries hold, so it can be told from the
// library any published build holds.
const otherBytes = "some other bytes"

// plant writes p's entry under root by hand, its record naming signedBy (and a
// bundle, whoever signed), its library otherBytes. edit changes the record.
func (r *entryRig) plant(root string, p published, signedBy string, edit ...func(*verifiedRecord)) string {
	r.t.Helper()
	rec := verifiedRecord{
		Schema: active().recordSchema, Platform: p.platform, Version: p.version, Channel: "lts", Build: p.build,
		LibraryPath: "libchtypes.so", LibrarySHA256: digestOf([]byte(otherBytes)).Hex(), LibraryBytes: int64(len(otherBytes)),
		Digests:   Digests{Manifest: p.manifest, Layer: p.layer, Bundle: digestOf([]byte("bundle")), BundleManifest: digestOf([]byte("bundle manifest"))},
		Predicate: p.predicate, SignedBy: signedBy,
	}
	if signedBy == r.trustedID && p.bundle != "" {
		rec.Digests.Bundle, rec.Digests.BundleManifest = p.bundle, p.bundleManifest
	}
	for _, e := range edit {
		e(&rec)
	}
	b, err := encodeRecord(rec)
	if err != nil {
		r.t.Fatal(err)
	}
	dir := r.entryDir(root, p)
	r.write(filepath.Join(dir, "libchtypes.so"), []byte(otherBytes))
	r.write(filepath.Join(dir, CacheVerifiedRecord), b)
	return dir
}

func (r *entryRig) write(path string, b []byte) {
	r.t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		r.t.Fatal(err)
	}
	if err := os.WriteFile(path, b, 0o644); err != nil {
		r.t.Fatal(err)
	}
}

// preseed lays p out under root as blobs and an index entry, with its
// signature, and no unpacked directory.
func (r *entryRig) preseed(root string, p published) {
	r.t.Helper()
	dir := r.rootOf(root)
	r.mu.Lock()
	for key, body := range r.routes {
		if _, d, ok := strings.Cut(key, "/sha256:"); ok && !strings.HasPrefix(key, "referrers/") {
			r.write(filepath.Join(dir, "blobs", "sha256", d), body)
		}
	}
	r.mu.Unlock()
	r.write(filepath.Join(dir, "oci-layout"), []byte(`{"imageLayoutVersion":"1.0.0"}`))
	r.write(filepath.Join(dir, "index.json"), r.json(ImageIndex{SchemaVersion: 2, MediaType: MediaTypeIndex, Manifests: []Descriptor{p.desc}}))
}

// lock writes a lock that pins p for request, and returns its path.
func (r *entryRig) lock(request string, p published) string {
	r.t.Helper()
	path := filepath.Join(r.t.TempDir(), "chtypes.lock")
	if err := writeLock(path, &Lock{
		Schema: LockSchema, ABI: active().abi, Platforms: []string{p.platform},
		Requests: map[string]map[string]LockPin{request: {p.platform: {
			Version: p.version, Build: p.build, Manifest: p.manifest, Layer: p.layer, Bundle: p.bundle,
		}}},
	}); err != nil {
		r.t.Fatal(err)
	}
	return path
}

func frozen(path string) func(*Options) {
	return func(o *Options) { o.Frozen, o.LockPath = true, path }
}

func (r *entryRig) ensure(request string, edit ...func(*Options)) (*Resolved, error) {
	return Ensure(context.Background(), Request{Spelling: request, Platform: rigPlatform}, r.opts(edit...))
}

// wantLibrary checks the bytes on disk at res's library path, and that the
// record beside them is true of them.
func (r *entryRig) wantLibrary(res *Resolved, want []byte) {
	r.t.Helper()
	got, err := os.ReadFile(res.LibraryPath)
	if err != nil || string(got) != string(want) {
		r.t.Fatalf("the library at %s is %q, %v; want %q", res.LibraryPath, got, err, want)
	}
	rec, err := readVerifiedRecord(res.Dir)
	if err != nil || rec.LibrarySHA256 != digestOf(want).Hex() {
		r.t.Fatalf("the record at %s names library %+v, %v; want %s", res.Dir, rec, err, digestOf(want).Hex())
	}
}

// wantServedUntrusted checks what an untrusted entry is reported as: the
// unsigned warning once, no signer and no bundle.
func (r *entryRig) wantServedUntrusted(res *Resolved, dir string) {
	r.t.Helper()
	if res.Dir != dir || res.SignedBy != "" || res.Digests.Bundle != "" || res.Digests.BundleManifest != "" {
		r.t.Errorf("got %s signed by %q with bundle %q (%q); want %s, no signer and no bundle", res.Dir, res.SignedBy, res.Digests.Bundle, res.Digests.BundleManifest, dir)
	}
	r.wantUnsignedWarnings(res.Warnings, 1)
}

func (r *entryRig) wantUnsignedWarnings(warnings []string, want int) {
	r.t.Helper()
	n := 0
	for _, w := range warnings {
		if isUnsignedWarning(w) {
			n++
		}
	}
	if n != want {
		r.t.Errorf("the unsigned warning appears %d times in %q, want %d", n, warnings, want)
	}
}

// wantError checks err's code and, when text is given, its whole message.
func (r *entryRig) wantError(err error, code ErrorCode, text ...string) {
	r.t.Helper()
	got, msg := fetchErrorCode(err)
	if got != code {
		r.t.Fatalf("error = %v, want %s", err, code)
	}
	for _, want := range text {
		if whole := "chtypes: " + want + " [" + string(code) + "]"; msg != whole {
			r.t.Fatalf("message\n got %q\nwant %q", msg, whole)
		}
	}
}

// files is every file under dir, by path, with its bytes.
func (r *entryRig) files(dir string) map[string]string {
	r.t.Helper()
	out := map[string]string{}
	err := filepath.WalkDir(dir, func(path string, d os.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		b, rerr := os.ReadFile(path)
		out[path] = string(b)
		return rerr
	})
	if err != nil {
		r.t.Fatal(err)
	}
	return out
}
