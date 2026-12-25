package chtypes

// registry_revocation_test.go — an open checks the build for a revocation
// before it loads anything (docs/guides/fetch-v1.md, "Build-level revocation",
// check_installed), and the error a program gets carries the revocation.

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/wave-rf/chtypes/go/v2/internal/ocifetch"
)

// revokedBuild is a build installed for this host by hand, whose library is not
// one, and its revocation, both signed by the fixture test key.
type revokedBuild struct {
	cache    string
	entry    string // its directory in the cache
	manifest string // its digest
	trusted  string // the test key, for TrustedKeys
	bundle   []byte // the revocation
}

func installRevokedBuild(t *testing.T) revokedBuild {
	t.Helper()
	pemBytes, err := os.ReadFile(filepath.Join("..", "..", "tests", "fixtures", "fetch-v1", "test-key", "private.pem"))
	if err != nil {
		t.Skipf("SKIPPED: the fixture test key is not beside this checkout (%v)", err)
	}
	blk, _ := pem.Decode(pemBytes)
	k, err := x509.ParsePKCS8PrivateKey(blk.Bytes)
	if err != nil {
		t.Fatal(err)
	}
	priv := k.(ed25519.PrivateKey)
	pub := priv.Public().(ed25519.PublicKey)

	digest := func(s string) string { sum := sha256.Sum256([]byte(s)); return "sha256:" + hex.EncodeToString(sum[:]) }
	manifest, layer := digest("revoked manifest"), digest("revoked layer")
	keyID := sha256.Sum256(pub)
	lib := []byte("not a real library")
	libSum := sha256.Sum256(lib)
	pred := map[string]any{
		"abi": ocifetch.ProdV2ABIGeneration, "abi_fingerprint": digest("fingerprint"), "os": runtime.GOOS, "arch": runtime.GOARCH,
		"clickhouse_version": "26.13.2.1", "build": "20261013.000002", "channel": "lts",
		"library": "libchtypes.so", "library_sha256": hex.EncodeToString(libSum[:]), "library_bytes": len(lib),
	}
	record := map[string]any{
		"schema": ocifetch.ProdV2RecordSchema, "platform": runtime.GOOS + "-" + runtime.GOARCH, "version": "26.13.2.1", "channel": "lts",
		"build": "20261013.000002", "library": "libchtypes.so", "library_sha256": hex.EncodeToString(libSum[:]), "library_bytes": len(lib),
		"digests":   map[string]any{"index": nil, "manifest": manifest, "layer": layer, "bundle": nil, "bundle_manifest": nil},
		"signed_by": hex.EncodeToString(keyID[:8]), "predicate": pred,
	}
	statement := map[string]any{
		"_type": ocifetch.StatementType, "predicateType": ocifetch.PredicateTypeRevocation,
		"subject": []any{map[string]any{"name": "libchtypes.so", "digest": map[string]any{"sha256": layer[len("sha256:"):]}}},
		"predicate": map[string]any{
			"manifest": manifest, "abi": pred["abi"], "abi_fingerprint": pred["abi_fingerprint"], "os": pred["os"], "arch": pred["arch"],
			"clickhouse_version": pred["clickhouse_version"], "build": pred["build"],
			"advisory": map[string]any{"id": "GHSA-fx01-test-0900", "url": "https://github.com/Wave-RF/chtypes/security/advisories/GHSA-fx01-test-0900"},
			"class":    "crash", "summary": "a registry test's revocation", "superseded_by": "20261019.000002", "revoked_at": "2026-10-19T00:00:00Z",
		},
	}
	payload, _ := json.Marshal(statement)
	pae := fmt.Sprintf("DSSEv1 %d %s %d %s", len(ocifetch.DSSEPayloadType), ocifetch.DSSEPayloadType, len(payload), payload)
	bundle, _ := json.Marshal(map[string]any{
		"mediaType":            ocifetch.MediaTypeBundle,
		"verificationMaterial": map[string]any{"publicKey": map[string]any{"hint": "test"}},
		"dsseEnvelope": map[string]any{"payload": base64.StdEncoding.EncodeToString(payload), "payloadType": ocifetch.DSSEPayloadType,
			"signatures": []any{map[string]any{"sig": base64.StdEncoding.EncodeToString(ed25519.Sign(priv, []byte(pae)))}}},
	})

	cache := t.TempDir()
	entry := filepath.Join(cache, ocifetch.ProdV2CacheDir, ocifetch.UnpackedDirName(), manifest[len("sha256:"):])
	if err := os.MkdirAll(entry, 0o755); err != nil {
		t.Fatal(err)
	}
	recordBytes, _ := json.Marshal(record)
	for name, b := range map[string][]byte{"libchtypes.so": lib, ocifetch.CacheVerifiedRecord: recordBytes} {
		if err := os.WriteFile(filepath.Join(entry, name), b, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return revokedBuild{cache: cache, entry: entry, manifest: manifest, trusted: hex.EncodeToString(pub), bundle: bundle}
}

// registry is a registry over the build's cache whose one base is base.
func (b revokedBuild) registry(t *testing.T, base string) *Registry {
	t.Helper()
	reg, err := NewRegistry(WithFetchOptions(FetchOptions{CacheDir: b.cache, SystemDirs: []string{}, TrustedKeys: []string{b.trusted},
		Bases: []string{base}}), WithAutoFetch(false))
	if err != nil {
		t.Fatal(err)
	}
	return reg
}

// TestOpenRefusesAStoredRevocationBeforeLoad opens an installed build that holds
// a stored revocation, with no reachable base: the open must refuse it with
// CHTYPES_ARTIFACT_REVOKED, carrying the revocation, before the loader ever
// reads the (fake) library.
func TestOpenRefusesAStoredRevocationBeforeLoad(t *testing.T) {
	defer ocifetch.UseProdV2ForTests()()
	ocifetch.ResetRevocationMemoForTests()
	defer ocifetch.ResetRevocationMemoForTests()
	b := installRevokedBuild(t)
	if err := os.WriteFile(filepath.Join(b.entry, ocifetch.CacheRevocationRecord), b.bundle, 0o644); err != nil {
		t.Fatal(err)
	}
	// An open that reached the network, or the loader, would say so.
	reg := b.registry(t, "http://127.0.0.1:1/chtypes/v2")
	var err error
	_, err = reg.For("26.13.2.1")
	var ae *ArtifactError
	if !errors.As(err, &ae) || ae.Code != CodeArtifactRevoked || !errors.Is(err, ErrArtifactRevoked) {
		t.Fatalf("open = %v; want CHTYPES_ARTIFACT_REVOKED", err)
	}
	if ae.Revocation == nil || !ae.Revocation.Signed || len(ae.Revocation.Advisories) != 1 ||
		ae.Revocation.Advisories[0].ID != "GHSA-fx01-test-0900" || ae.Revocation.Advisories[0].RevokedAt != "2026-10-19T00:00:00Z" ||
		ae.Revocation.Advisories[0].SupersededBy != "20261019.000002" || ae.Revocation.Advisories[0].Class != "crash" {
		t.Fatalf("the error carries %+v; want the signed revocation's one advisory", ae.Revocation)
	}
}

// TestRegistryACanceledOpenLeavesTheCheckToTheOthers: several opens of one request
// share its installed-build check. When one of them is canceled, or reaches its
// deadline, before the check's request leaves, while the registry has it, or while
// it has the check's last one, that open alone ends: the others wait for the
// check, and refuse the build it finds revoked.
func TestRegistryACanceledOpenLeavesTheCheckToTheOthers(t *testing.T) {
	const opens = 4
	for _, moment := range []struct{ name, held string }{
		{"before the request", ""},
		{"while it runs", "referrers"},
		{"just before the answer", "blobs"},
	} {
		for _, end := range []struct {
			name string
			open int
			of   func() (context.Context, context.CancelFunc)
			want error
		}{
			{"the first is canceled", 0, func() (context.Context, context.CancelFunc) { return context.WithCancel(t.Context()) }, context.Canceled},
			{"a waiting one is canceled", 1, func() (context.Context, context.CancelFunc) { return context.WithCancel(t.Context()) }, context.Canceled},
			{"the first reaches its deadline", 0, func() (context.Context, context.CancelFunc) {
				return context.WithTimeout(t.Context(), 1500*time.Millisecond)
			}, context.DeadlineExceeded},
		} {
			t.Run(moment.name+"/"+end.name, func(t *testing.T) {
				defer ocifetch.UseProdV2ForTests()()
				ocifetch.ResetRevocationMemoForTests()
				defer ocifetch.ResetRevocationMemoForTests()
				b := installRevokedBuild(t)
				srv := newRevocationServer(t, b, moment.held)
				reg := b.registry(t, srv.base)
				// The registry tells the test of every open that has begun, and
				// the first one goes no further until it is let go.
				waiting, letGo := make(chan string, opens), make(chan struct{})
				var begun atomic.Int32
				reg.onWait = func(request string) {
					first := begun.Add(1) == 1
					waiting <- request
					if first && moment.held == "" {
						<-letGo
					}
				}
				ending, cancel := end.of()
				defer cancel()
				done := make([]chan error, opens)
				for i := range done {
					ctx := t.Context()
					if i == end.open {
						ctx = ending
					}
					done[i] = make(chan error, 1)
					go func() {
						_, err := reg.ForContext(ctx, "26.13.2.1")
						done[i] <- err
					}()
					receive(t, waiting, "an open")
					if i == 0 && moment.held != "" {
						receive(t, srv.asked, "the held request")
					}
				}
				if errors.Is(end.want, context.Canceled) {
					cancel()
				}
				<-ending.Done()
				if moment.held == "" {
					close(letGo)
				}
				if err := receive(t, done[end.open], "the open that ends"); !errors.Is(err, end.want) {
					t.Errorf("the open that ends = %v, want %v", err, end.want)
				}
				close(srv.release)
				for i := range done {
					if i == end.open {
						continue
					}
					err := receive(t, done[i], "an open that goes on")
					var ae *ArtifactError
					if !errors.As(err, &ae) || ae.Code != CodeArtifactRevoked {
						t.Errorf("open %d, which goes on = %v; want CHTYPES_ARTIFACT_REVOKED", i+1, err)
					}
				}
			})
		}
	}
}

// revocationServer lists a build's revocation, and holds every request of one
// kind (referrers or blobs) until release is closed.
type revocationServer struct {
	base    string
	asked   chan string
	release chan struct{}
}

func newRevocationServer(t *testing.T, b revokedBuild, held string) revocationServer {
	t.Helper()
	digest := func(b []byte) ocifetch.Digest {
		sum := sha256.Sum256(b)
		return ocifetch.Digest("sha256:" + hex.EncodeToString(sum[:]))
	}
	referrer := mustJSON(t, ocifetch.ImageManifest{
		SchemaVersion: 2, MediaType: ocifetch.MediaTypeManifest, ArtifactType: ocifetch.RevocationArtifactType,
		Config:  ocifetch.Descriptor{MediaType: ocifetch.MediaTypeEmptyConfig, Digest: digest([]byte("{}")), Size: 2},
		Layers:  []ocifetch.Descriptor{{MediaType: ocifetch.MediaTypeBundle, Digest: digest(b.bundle), Size: int64(len(b.bundle))}},
		Subject: &ocifetch.Descriptor{MediaType: ocifetch.MediaTypeManifest, Digest: ocifetch.Digest(b.manifest), Size: 2},
	})
	listed := func(artifactType string, body []byte) ocifetch.Descriptor {
		return ocifetch.Descriptor{MediaType: ocifetch.MediaTypeManifest, ArtifactType: artifactType, Digest: digest(body), Size: int64(len(body))}
	}
	listing := mustJSON(t, ocifetch.ImageIndex{SchemaVersion: 2, MediaType: ocifetch.MediaTypeIndex, Manifests: []ocifetch.Descriptor{
		listed(ocifetch.MediaTypeBundle, []byte("the build's signature, which this check does not read")),
		listed(ocifetch.RevocationArtifactType, referrer),
	}})
	s := revocationServer{asked: make(chan string, 8), release: make(chan struct{})}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		serve := func(mediaType string, body []byte) {
			w.Header().Set("Content-Type", mediaType)
			_, _ = w.Write(body)
		}
		path := strings.TrimPrefix(r.URL.Path, "/v2/chtypes/v2/")
		if held != "" && strings.HasPrefix(path, held+"/") {
			s.asked <- path
			select {
			case <-s.release:
			case <-r.Context().Done():
				return
			case <-time.After(flightBound):
				return
			}
		}
		switch path {
		case "referrers/" + b.manifest:
			serve(ocifetch.MediaTypeIndex, listing)
		case "manifests/" + string(digest(referrer)):
			serve(ocifetch.MediaTypeManifest, referrer)
		case "blobs/" + string(digest(b.bundle)):
			serve("application/octet-stream", b.bundle)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(srv.Close)
	s.base = srv.URL + "/chtypes/v2"
	return s
}
