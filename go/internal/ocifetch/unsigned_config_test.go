package ocifetch

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// unsignedRegistry serves one linux-arm64 artifact with no signature, whose
// config blob is the bytes the test gives it, and counts the layer requests.
type unsignedRegistry struct {
	routes  map[string][]byte
	layer   string
	mu      sync.Mutex
	layerGE int
	// override answers one blob path with a fixed status instead of its bytes.
	override map[string]int
}

func (u *unsignedRegistry) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		const prefix = "/v2/chtypes/v1/"
		key := strings.TrimPrefix(r.URL.Path, prefix)
		if key == u.layer {
			u.mu.Lock()
			u.layerGE++
			u.mu.Unlock()
		}
		if status, ok := u.override[key]; ok {
			w.WriteHeader(status)
			return
		}
		body, ok := u.routes[key]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = w.Write(body)
	})
}

func (u *unsignedRegistry) layerRequests() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.layerGE
}

const (
	unsignedLibraryName = "libchtypes.so"
	unsignedLibraryText = "library bytes for the unsigned config checks"
)

// buildUnsignedRegistry builds an artifact for "26.9.1.7" whose config blob is
// configBytes(goodConfig) and whose manifest names it with configMedia. A nil
// configBytes function leaves the manifest with no config member.
func buildUnsignedRegistry(t *testing.T, edit func(cfg map[string]any) []byte, noConfig bool) (*unsignedRegistry, map[string]any) {
	t.Helper()
	libBody := []byte(unsignedLibraryText)
	layerBytes := buildZstdTar(t, []tarEntry{
		{name: unsignedLibraryName, body: libBody},
	})
	layerDigest := digestOf(layerBytes)
	cfg := map[string]any{
		"abi": active().abi, "clickhouse_version": "26.9.1.7", "channel": "stable",
		"os": "linux", "arch": "arm64", "build": "20260901.000007",
		"library": unsignedLibraryName, "library_sha256": digestOf(libBody).Hex(), "library_bytes": len(libBody),
	}
	var configBytes []byte
	if edit != nil {
		configBytes = edit(cfg)
	} else {
		var err error
		if configBytes, err = json.Marshal(cfg); err != nil {
			t.Fatal(err)
		}
	}
	manifest := ImageManifest{
		MediaType: MediaTypeManifest,
		Config:    Descriptor{MediaType: "application/vnd.chtypes.config.v1+json", Digest: digestOf(configBytes), Size: int64(len(configBytes))},
		Layers:    []Descriptor{{MediaType: MediaTypeLayer, Digest: layerDigest, Size: int64(len(layerBytes))}},
	}
	if noConfig {
		manifest.Config = Descriptor{MediaType: MediaTypeEmptyConfig, Digest: digestOf([]byte("{}")), Size: 2}
	}
	manifestBytes, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	manifestDigest := digestOf(manifestBytes)
	idxBytes, err := json.Marshal(ImageIndex{
		MediaType: MediaTypeIndex,
		Manifests: []Descriptor{{
			MediaType: MediaTypeManifest, Digest: manifestDigest, Size: int64(len(manifestBytes)),
			Platform: &PlatformDescriptor{OS: "linux", Architecture: "arm64"},
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return &unsignedRegistry{
		layer: "blobs/" + string(layerDigest),
		routes: map[string][]byte{
			"manifests/26.9.1":                        idxBytes,
			"manifests/" + string(manifestDigest):     manifestBytes,
			"blobs/" + string(layerDigest):            layerBytes,
			"blobs/" + string(manifest.Config.Digest): configBytes,
		},
	}, cfg
}

func unsignedEnsure(t *testing.T, reg *unsignedRegistry) (*Resolved, error) {
	t.Helper()
	srv := httptest.NewServer(reg.handler())
	t.Cleanup(srv.Close)
	clock := Clock{Now: time.Now, Sleep: func(context.Context, time.Duration) {}}
	opts := &Options{
		Bases:         []string{srv.URL + "/chtypes/v1"},
		CacheDir:      t.TempDir(),
		AllowUnsigned: true,
		Clock:         &clock,
	}
	if ro, err := resolveOptions(opts); err != nil || !ro.allowUnsigned {
		t.Skip("this channel ignores AllowUnsigned")
	}
	return Ensure(context.Background(), Request{Spelling: "26.9.1", Platform: "linux-arm64"}, opts)
}

func marshalEdited(t *testing.T, cfg map[string]any, edit func(map[string]any)) []byte {
	t.Helper()
	edit(cfg)
	b, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func fetchErrorCode(err error) (ErrorCode, string) {
	var fe *FetchError
	if errors.As(err, &fe) {
		return fe.Code, fe.Msg
	}
	return "", ""
}

// The shared refusal texts, character for character. They are the same in the
// other three bindings, and the conformance corpus matches only a substring.
func TestUnsignedConfigTexts(t *testing.T) {
	const other = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
	tests := []struct {
		name string
		edit func(cfg map[string]any) []byte
		none bool
		want string
	}{
		{name: "missing", none: true, want: "chtypes: no trusted signature and no config blob to identify the library"},
		{name: "not json", edit: func(map[string]any) []byte { return []byte("not json\n") },
			want: "chtypes: config blob is not valid JSON: syntax error at byte 2"},
		{name: "array", edit: func(cfg map[string]any) []byte { b, _ := json.Marshal([]any{cfg}); return b },
			want: "chtypes: config blob is not a JSON object"},
		{name: "duplicate key", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return []byte(strings.Replace(string(b), `"build":`, `"build":"20260901.999999","build":`, 1))
		}, want: "chtypes: config blob is not valid JSON: duplicate key at byte "},
		{name: "duplicate key, two spellings", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return []byte(strings.Replace(string(b), `"build":`, `"\u0062uild":"20260901.999999","build":`, 1))
		}, want: "chtypes: config blob is not valid JSON: duplicate key at byte "},
		{name: "a lone surrogate escape", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return []byte(strings.Replace(string(b), `"build":`, `"unread":["\ud800"],"build":`, 1))
		}, want: "chtypes: config blob is not valid JSON: a lone surrogate escape"},
		{name: "not UTF-8", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return []byte(strings.Replace(string(b), `"build":`, "\"unread\":\"\xff\",\"build\":", 1))
		}, want: "chtypes: config blob is not valid JSON: not UTF-8"},
		{name: "abi", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["abi"] = 99 })
		},
			want: "chtypes: config blob abi=99, want " + itoa(active().abi)},
		{name: "abi string", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["abi"] = "2" })
		}, want: "chtypes: config blob abi is not an integer"},
		{name: "abi bool", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["abi"] = true })
		},
			want: "chtypes: config blob abi is not an integer"},
		{name: "abi float", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return []byte(strings.Replace(string(b), `"abi":`+itoa(active().abi), `"abi":`+itoa(active().abi)+`.0`, 1))
		}, want: "chtypes: config blob abi is not an integer"},
		{name: "os", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["os"] = "darwin" })
		},
			want: "chtypes: config blob platform darwin-arm64 disagreed with requested linux-arm64"},
		{name: "version", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["clickhouse_version"] = "26.7.1.1" })
		}, want: "chtypes: config blob version 26.7.1.1 does not lie within requested 26.9.1"},
		{name: "no build", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { delete(c, "build") })
		},
			want: "chtypes: config blob missing string field build"},
		{name: "no library", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { delete(c, "library") })
		},
			want: "chtypes: config blob missing string field library"},
		{name: "empty config object", edit: func(map[string]any) []byte { return []byte("{}") },
			want: "chtypes: config blob abi is not an integer"},
		{name: "library_bytes negative", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library_bytes"] = -1 })
		}, want: "chtypes: config blob missing integer field library_bytes"},
		{name: "library_bytes bool", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library_bytes"] = true })
		}, want: "chtypes: config blob missing integer field library_bytes"},
		{name: "library_sha256 mismatch", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library_sha256"] = other })
		}, want: "disagreed with the config blob's " + other},
		{name: "library_sha256 empty", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library_sha256"] = "" })
		}, want: "config blob missing string field library_sha256"},
		{name: "library empty", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library"] = "" })
		}, want: "chtypes: config blob missing string field library"},
		{name: "build empty", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["build"] = "" })
		}, want: "chtypes: config blob missing string field build"},
		{name: "trailing bytes", edit: func(cfg map[string]any) []byte {
			b, _ := json.Marshal(cfg)
			return append(b, []byte(" {}")...)
		}, want: "chtypes: config blob is not valid JSON: "},
		{name: "trailing bytes before a field refusal", edit: func(cfg map[string]any) []byte {
			cfg["abi"] = 99
			b, _ := json.Marshal(cfg)
			return append(b, 'x')
		}, want: "chtypes: config blob is not valid JSON: "},
		{name: "library_sha256 and library_bytes both mismatch", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) {
				c["library_sha256"] = other
				c["library_bytes"] = c["library_bytes"].(int) + 1
			})
		}, want: "library sha256 " + digestOf([]byte(unsignedLibraryText)).Hex() + " disagreed with the config blob's " + other},
		{name: "library_bytes mismatch", edit: func(cfg map[string]any) []byte {
			return marshalEdited(t, cfg, func(c map[string]any) { c["library_bytes"] = c["library_bytes"].(int) + 1 })
		}, want: "disagreed with the config blob's " + itoa(len(unsignedLibraryText)+1)},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			reg, _ := buildUnsignedRegistry(t, tc.edit, tc.none)
			_, err := unsignedEnsure(t, reg)
			code, msg := fetchErrorCode(err)
			if code != CodeArtifactCorrupt {
				t.Fatalf("error = %v, want %s", err, CodeArtifactCorrupt)
			}
			if !strings.Contains(msg, tc.want) {
				t.Fatalf("message = %q\nwant it to contain %q", msg, tc.want)
			}
		})
	}
}

func itoa(n int) string { b, _ := json.Marshal(n); return string(b) }

// A refusal from the config is reached before the layer is requested; the
// library check refuses after it, as it needs the bytes.
func TestUnsignedConfigReadBeforeLayer(t *testing.T) {
	reg, _ := buildUnsignedRegistry(t, func(cfg map[string]any) []byte {
		return marshalEdited(t, cfg, func(c map[string]any) { c["os"] = "darwin" })
	}, false)
	if _, err := unsignedEnsure(t, reg); err == nil {
		t.Fatal("a config for another platform installed")
	}
	if n := reg.layerRequests(); n != 0 {
		t.Fatalf("layer requested %d times before the config was refused, want 0", n)
	}
}

func TestUnsignedInstallChecksLibraryAgainstConfig(t *testing.T) {
	reg, _ := buildUnsignedRegistry(t, nil, false)
	res, err := unsignedEnsure(t, reg)
	if err != nil {
		t.Fatalf("a matching unsigned artifact refused: %v", err)
	}
	if res.Version != "26.9.1.7" || res.Build != "20260901.000007" || res.SignedBy != "" {
		t.Fatalf("resolved = %+v", res)
	}
	if res.Digests.Bundle != "" {
		t.Fatalf("an unsigned install recorded a bundle digest %q", res.Digests.Bundle)
	}
	// The mismatch and empty-digest cases are in TestUnsignedConfigTexts.
}

// Q2: a config the registry does not serve is a source failure after the
// ordinary retries, never a fallback.
func TestUnservedConfigIsASourceFailure(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   ErrorCode
	}{
		{http.StatusServiceUnavailable, CodeSourceUnreachable},
		{http.StatusGone, CodeSourceRetired},
	} {
		reg, _ := buildUnsignedRegistry(t, nil, false)
		var cfgKey string
		for k := range reg.routes {
			if strings.HasPrefix(k, "blobs/") && "blobs/"+k[len("blobs/"):] != reg.layer {
				cfgKey = k
			}
		}
		reg.override = map[string]int{cfgKey: tc.status}
		_, err := unsignedEnsure(t, reg)
		if code, _ := fetchErrorCode(err); code != tc.code {
			t.Fatalf("status %d: error = %v, want %s", tc.status, err, tc.code)
		}
		if n := reg.layerRequests(); n != 0 {
			t.Fatalf("status %d: layer requested %d times", tc.status, n)
		}
	}
}

// A tampered config blob (its bytes not its descriptor's digest) is corrupt.
func TestUnsignedConfigDigestMismatchIsCorrupt(t *testing.T) {
	reg, _ := buildUnsignedRegistry(t, nil, false)
	for k, v := range reg.routes {
		if strings.HasPrefix(k, "blobs/") && k != reg.layer {
			reg.routes[k] = append([]byte(" "), v...)
		}
	}
	_, err := unsignedEnsure(t, reg)
	if code, msg := fetchErrorCode(err); code != CodeArtifactCorrupt || !strings.Contains(msg, "config blob: ") {
		t.Fatalf("error = %v, want a corrupt config blob", err)
	}
}

func TestPrintableValue(t *testing.T) {
	bare64 := strings.Repeat("a", 64)
	long65 := strings.Repeat("a", 65)
	tests := []struct{ in, want string }{
		{"20260901.000007", "20260901.000007"},
		{"a+b-c.D", "a+b-c.D"},
		{"a_b", "a_b"},
		{"a b", "(3 bytes, sha256 " + sumOf("a b") + ")"},
		{bare64, bare64},
		{long65, "(65 bytes, sha256 " + sumOf(long65) + ")"},
		{"20260902.000021\x1b[31m", "(20 bytes, sha256 " + sumOf("20260902.000021\x1b[31m") + ")"},
		{"é", "(2 bytes, sha256 " + sumOf("é") + ")"},
	}
	for _, tc := range tests {
		if got := printableValue(tc.in); got != tc.want {
			t.Errorf("printableValue(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
	for _, tc := range []struct{ raw, want string }{
		{"", "null"},
		{"null", "null"},
		{"true", "true"},
		{"2.0", "2.0"},
		{"-0", "-0"},
		{"1e400", "1e400"},
		{`"26\u002e8"`, "26.8"},
		{`"a b"`, "(3 bytes, sha256 " + sumOf("a b") + ")"},
		{`[ 1 ]`, "(5 bytes, sha256 " + sumOf("[ 1 ]") + ")"},
		{`{"b":1, "a":2}`, "(14 bytes, sha256 " + sumOf(`{"b":1, "a":2}`) + ")"},
	} {
		var raw json.RawMessage
		if tc.raw != "" {
			raw = json.RawMessage(tc.raw)
		}
		if got := printableJSON(raw); got != tc.want {
			t.Errorf("printableJSON(%s) = %q, want %q", tc.raw, got, tc.want)
		}
	}
}

func sumOf(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:8])
}

func TestFrozenPinRefusalText(t *testing.T) {
	plat, _ := platformByKey("linux-arm64")
	pred := map[string]any{"clickhouse_version": "26.9.2.20", "build": "20260902.000020"}
	pin := LockPin{Version: "26.9.2.19", Build: "20260902.000019"}
	err := checkFrozenPin(pred, whatConfigBlob, pin, "26.9.2", plat)
	code, msg := fetchErrorCode(err)
	want := "chtypes: --frozen: the config blob's version/build 26.9.2.20/20260902.000020 disagreed with the lock's 26.9.2.19/20260902.000019"
	if code != CodeArtifactPinned || !strings.HasPrefix(msg, want) {
		t.Fatalf("error = %v, want %s starting %q", err, CodeArtifactPinned, want)
	}
	err = checkFrozenPin(pred, whatSignedPredicate, pin, "26.9.2", plat)
	if _, msg := fetchErrorCode(err); !strings.Contains(msg, "the signed predicate's version/build ") {
		t.Fatalf("signed text = %q", msg)
	}
	hostile := map[string]any{"clickhouse_version": "26.9.2.20", "build": "20260902.000021\x1b[31m"}
	_, msg = fetchErrorCode(checkFrozenPin(hostile, whatConfigBlob, pin, "26.9.2", plat))
	if strings.Contains(msg, "\x1b") || !strings.Contains(msg, "(20 bytes, sha256 "+sumOf("20260902.000021\x1b[31m")+")") {
		t.Fatalf("a build carrying an escape printed as %q", msg)
	}
	if err := checkFrozenPin(pred, whatConfigBlob, LockPin{Version: "26.9.2.20", Build: "20260902.000020"}, "26.9.2", plat); err != nil {
		t.Fatalf("a matching pin refused: %v", err)
	}
}

// (a): a signed predicate that omits library_sha256 or library_bytes is
// refused instead of installing its library unchecked.
func TestSignedPredicateMissingLibraryFieldsIsRefused(t *testing.T) {
	plat, _ := platformByKey("linux-arm64")
	full := func() map[string]any {
		return map[string]any{"build": "b", "library": "l", "library_sha256": "s", "library_bytes": float64(3)}
	}
	if err := checkSignedPredicateFields(full(), "26.8", plat, ""); err != nil {
		t.Fatalf("a complete predicate refused: %v", err)
	}
	tests := []struct {
		drop string
		want string
	}{
		{"build", "chtypes: signed predicate missing string field build"},
		{"library", "chtypes: signed predicate missing string field library"},
		{"library_sha256", "chtypes: signed predicate missing string field library_sha256"},
		{"library_bytes", "chtypes: signed predicate missing integer field library_bytes"},
	}
	for _, tc := range tests {
		p := full()
		delete(p, tc.drop)
		code, msg := fetchErrorCode(checkSignedPredicateFields(p, "26.8", plat, ""))
		if code != CodeArtifactCorrupt || !strings.HasPrefix(msg, tc.want) {
			t.Errorf("without %s: %q (%s), want %q", tc.drop, msg, code, tc.want)
		}
	}
	for _, name := range []string{"build", "library", "library_sha256"} {
		p := full()
		p[name] = ""
		want := "chtypes: signed predicate missing string field " + name
		code, msg := fetchErrorCode(checkSignedPredicateFields(p, "26.8", plat, ""))
		if code != CodeArtifactCorrupt || !strings.HasPrefix(msg, want) {
			t.Errorf("empty %s: %q (%s), want %q", name, msg, code, want)
		}
	}
	for _, bad := range []any{float64(-1), true, 1.5, "3"} {
		p := full()
		p["library_bytes"] = bad
		if err := checkSignedPredicateFields(p, "26.8", plat, ""); err == nil {
			t.Errorf("library_bytes %v accepted", bad)
		}
	}
}

// The end to end path of the same plant: a signed artifact whose predicate
// carries no library_sha256 does not install.
func TestSignedPredicateWithoutLibrarySHA256DoesNotInstall(t *testing.T) {
	reg, _ := buildSignedRegistryEdit(t, func(pred map[string]any) { delete(pred, "library_sha256") })
	srv := httptest.NewServer(reg.handler())
	defer srv.Close()
	_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: "linux-arm64"}, testOptions(t, srv.URL))
	code, msg := fetchErrorCode(err)
	if code != CodeArtifactCorrupt || !strings.Contains(msg, "signed predicate missing string field library_sha256") {
		t.Fatalf("error = %v, want a corrupt signed predicate", err)
	}
}

// buildSignedRegistryEdit is buildFakeRegistry with the predicate edited
// before it is signed.
func buildSignedRegistryEdit(t *testing.T, edit func(pred map[string]any)) (*fakeRegistry, []byte) {
	t.Helper()
	priv, _ := loadTestKey(t)
	libBody := []byte("pretend shared library bytes for the signed predicate check")
	layerBytes := buildZstdTar(t, []tarEntry{{name: "libchtypes.so", body: libBody}})
	layerDigest := digestOf(layerBytes)
	empty := Descriptor{MediaType: MediaTypeEmptyConfig, Digest: digestOf([]byte("{}")), Size: 2}
	manifestBytes, err := json.Marshal(ImageManifest{
		MediaType: MediaTypeManifest, Config: empty,
		Layers: []Descriptor{{MediaType: MediaTypeLayer, Digest: layerDigest, Size: int64(len(layerBytes))}},
	})
	if err != nil {
		t.Fatal(err)
	}
	manifestDigest := digestOf(manifestBytes)
	indexBytes, err := json.Marshal(ImageIndex{
		MediaType: MediaTypeIndex,
		Manifests: []Descriptor{{
			MediaType: MediaTypeManifest, Digest: manifestDigest, Size: int64(len(manifestBytes)),
			Platform: &PlatformDescriptor{OS: "linux", Architecture: "arm64"},
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	pred := map[string]any{
		"abi": active().abi, "clickhouse_version": "26.8.15.10", "channel": "lts",
		"os": "linux", "arch": "arm64", "build": "20261001.183455",
		"library": "libchtypes.so", "library_sha256": digestOf(libBody).Hex(), "library_bytes": len(libBody),
	}
	edit(pred)
	bundleBytes := signBundle(t, priv, map[string]any{
		"_type": StatementType,
		"subject": []map[string]any{
			{"name": "chtypes-26.8.15.10-linux-arm64.tar.zst", "digest": map[string]string{"sha256": layerDigest.Hex()}},
		},
		"predicateType": PredicateTypeArtifact,
		"predicate":     pred,
	})
	bundleDigest := digestOf(bundleBytes)
	wrapperBytes, err := json.Marshal(ImageManifest{
		MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle, Config: empty,
		Layers: []Descriptor{{MediaType: MediaTypeBundle, Digest: bundleDigest, Size: int64(len(bundleBytes))}},
	})
	if err != nil {
		t.Fatal(err)
	}
	wrapperDigest := digestOf(wrapperBytes)
	referrersBytes, err := json.Marshal(ImageIndex{
		MediaType: MediaTypeIndex,
		Manifests: []Descriptor{{
			MediaType: MediaTypeManifest, ArtifactType: MediaTypeBundle,
			Digest: wrapperDigest, Size: int64(len(wrapperBytes)),
		}},
	})
	if err != nil {
		t.Fatal(err)
	}
	return &fakeRegistry{routes: map[string][]byte{
		"manifests/26.8":                      indexBytes,
		"manifests/" + string(manifestDigest): manifestBytes,
		"manifests/" + string(wrapperDigest):  wrapperBytes,
		"referrers/" + string(manifestDigest): referrersBytes,
		"blobs/" + string(layerDigest):        layerBytes,
		"blobs/" + string(bundleDigest):       bundleBytes,
	}}, libBody
}

// The config is read with the manifest size cap: a config over it is refused
// before the layer is requested.
func TestUnsignedConfigOverTheManifestCapIsRefused(t *testing.T) {
	reg, _ := buildUnsignedRegistry(t, func(cfg map[string]any) []byte {
		b, _ := json.Marshal(cfg)
		return append(b, []byte(strings.Repeat(" ", ManifestMaxBytes))...)
	}, false)
	if _, err := unsignedEnsure(t, reg); err == nil {
		t.Fatal("a config over the manifest size cap installed")
	}
	if n := reg.layerRequests(); n != 0 {
		t.Fatalf("layer requested %d times, want 0", n)
	}
}

// A tarball without the config's library path names the config blob.
func TestUnsignedTarballWithoutLibraryNamesTheConfigBlob(t *testing.T) {
	reg, _ := buildUnsignedRegistry(t, func(cfg map[string]any) []byte {
		return marshalEdited(t, cfg, func(c map[string]any) { c["library"] = "elsewhere.so" })
	}, false)
	_, err := unsignedEnsure(t, reg)
	code, msg := fetchErrorCode(err)
	if code != CodeArtifactCorrupt || !strings.Contains(msg, `tarball contains no file at the config blob's library path`) {
		t.Fatalf("error = %v, want a corrupt tarball naming the config blob", err)
	}
}

// Resolve runs the same field check on a signed predicate as a fetch does.
func TestResolveSignedPredicateFieldsAreChecked(t *testing.T) {
	for _, drop := range []string{"build", "library_sha256"} {
		reg, _ := buildSignedRegistryEdit(t, func(pred map[string]any) { delete(pred, drop) })
		srv := httptest.NewServer(reg.handler())
		_, _, err := Resolve(context.Background(), "26.8", testOptions(t, srv.URL))
		srv.Close()
		code, msg := fetchErrorCode(err)
		if code != CodeArtifactCorrupt || !strings.Contains(msg, "signed predicate missing string field "+drop) {
			t.Fatalf("without %s: error = %v, want a corrupt signed predicate", drop, err)
		}
	}
}
