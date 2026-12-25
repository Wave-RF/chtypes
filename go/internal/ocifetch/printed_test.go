package ocifetch

import (
	"context"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// printedMarker stands for text a server sent: no error may hold it.
const printedMarker = "Zq7Marker"

// wantNotHeld fails when err, or an error it wraps, holds printedMarker in its
// text or in any field.
func wantNotHeld(t *testing.T, name string, err error) {
	t.Helper()
	if err == nil {
		t.Errorf("%s: no error", name)
		return
	}
	for e := err; e != nil; e = errors.Unwrap(e) {
		for _, dump := range []string{e.Error(), fmt.Sprintf("%#v", e), fmt.Sprintf("%+v", e)} {
			if strings.Contains(dump, printedMarker) {
				t.Errorf("%s: the error holds what was sent: %s", name, dump)
			}
		}
	}
}

// What a document fails on is a class and an offset, never a key or a value of
// it, and a repeated key is told from the rest whichever way it is spelled.
func TestJSONFailuresAreAClass(t *testing.T) {
	for _, tc := range []struct{ doc, class string }{
		{printedMarker, jsonSyntax},
		{`{"a":"` + printedMarker, jsonSyntax},
		{`{"mediaType":1,"x":"` + printedMarker + `"} x`, jsonSyntax},
		{``, jsonSyntax},
		{`{"` + printedMarker + `":1,"` + printedMarker + `":2}`, jsonRepeatedKey},
		{`{"a":[{"b":{"` + printedMarker + `":1,"Zq\u0037Marker":2}}]}`, jsonRepeatedKey},
		{`{"mediaType":{"` + printedMarker + `":1}}`, jsonShape},
		{`{"mediaType":["` + printedMarker + `"]}`, jsonShape},
		{strings.Repeat("[", 20000) + strings.Repeat("]", 20000), jsonSyntax},
	} {
		var idx ImageIndex
		err := strictUnmarshal([]byte(tc.doc), &idx)
		name := tc.doc[:min(len(tc.doc), 60)]
		wantNotHeld(t, name, err)
		var je *jsonError
		if !errors.As(err, &je) || je.class != tc.class || repeatsKey(err) != (tc.class == jsonRepeatedKey) {
			t.Errorf("%s: %v, want the class %q", name, err, tc.class)
		}
		if errors.Unwrap(err) != nil {
			t.Errorf("%s: the error wraps %v", name, errors.Unwrap(err))
		}
	}
	var idx ImageIndex
	if err := strictUnmarshal([]byte(`{"mediaType":"a","unread":{"a":1,"A":2}}`), &idx); err != nil {
		t.Errorf("two keys that differ in case: %v, want them read", err)
	}
}

// A signed value is printed when it has its field's form, else its kind is.
func TestPrintableSigned(t *testing.T) {
	hex64 := strings.Repeat("0a", 32)
	for _, tc := range []struct {
		field string
		value any
		want  string
	}{
		{"_type", StatementType, StatementType},
		{"_type", printedMarker, kindString},
		{"predicateType", PredicateTypeRevocation, PredicateTypeRevocation},
		{"manifest", "sha256:" + hex64, "sha256:" + hex64},
		{"manifest", hex64, kindString},
		{"library_sha256", hex64, hex64},
		{"library_sha256", strings.ToUpper(hex64), kindString},
		{"abi_fingerprint", "sha256:" + hex64, "sha256:" + hex64},
		{"abi_fingerprint", hex64[:63], kindString},
		{"clickhouse_version", "26.8.15.10", "26.8.15.10"},
		{"clickhouse_version", "26.8.15.10\n", kindString},
		{"clickhouse_version", "26.8", kindString},
		{"build", "20261001.183455", "20261001.183455"},
		{"build", "20261001.183455 " + printedMarker, kindString},
		{"os", "linux", "linux"},
		{"os", "arm64", kindString},
		{"arch", "arm64", "arm64"},
		{"abi", float64(3), "3"},
		{"abi", 3.5, kindNumber},
		{"abi", "3", kindString},
		{"build", float64(3), kindNumber},
		{"abi", nil, "absent or null"},
		{"abi", true, kindBool},
		{"abi", []any{printedMarker}, kindArray},
		{"abi", map[string]any{printedMarker: printedMarker}, kindObject},
		{"summary", "anything", kindString},
	} {
		if got := printableSigned(tc.field, tc.value); got != tc.want {
			t.Errorf("%s %v: %q, want %q", tc.field, tc.value, got, tc.want)
		}
	}
	for raw, want := range map[string]string{
		"": "absent", "null": "null", `"x"`: kindString, "true": kindBool, "false": kindBool,
		"[1]": kindArray, "{}": kindObject, "-1": kindNumber, "1.0": kindNumber,
	} {
		if got := jsonKind(json.RawMessage(raw)); got != want {
			t.Errorf("jsonKind(%q) = %q, want %q", raw, got, want)
		}
	}
	if got := jsonKind(json.RawMessage(` "x"`)); got != kindString {
		t.Errorf("jsonKind behind a space = %q, want %q", got, kindString)
	}
}

// No error of a check over what was sent holds any of it.
func TestChecksDoNotRepeatWhatWasSent(t *testing.T) {
	plat, _ := platformByKey("linux-arm64")
	layer := digestOf([]byte("a layer"))
	statement := func(edit func(*Statement)) error {
		st := Statement{
			Type: StatementType, PredicateType: PredicateTypeArtifact,
			Subject: []StatementSubject{{Digest: map[string]string{"sha256": layer.Hex()}}},
			Predicate: map[string]any{
				"abi": float64(active().abi), "os": plat.OS, "arch": plat.Architecture, "clickhouse_version": "26.8.15.10",
			},
		}
		if edit(&st); st.Predicate == nil {
			t.Fatal("no predicate")
		}
		return validateStatement(&st, PredicateTypeArtifact, layer, &plat, "26.8")
	}
	if err := statement(func(*Statement) {}); err != nil {
		t.Fatalf("the control: %v", err)
	}
	wantNotHeld(t, "_type", statement(func(st *Statement) { st.Type = printedMarker }))
	wantNotHeld(t, "predicateType", statement(func(st *Statement) { st.PredicateType = printedMarker }))
	wantNotHeld(t, "subject", statement(func(st *Statement) { st.Subject[0].Digest["sha256"] = printedMarker }))
	for _, field := range []string{"abi", "os", "arch", "clickhouse_version"} {
		for _, v := range []any{printedMarker, []any{printedMarker}, map[string]any{printedMarker: 1.0}} {
			wantNotHeld(t, field, statement(func(st *Statement) { st.Predicate[field] = v }))
		}
	}

	for _, revision := range []string{`"` + printedMarker + `"`, `["` + printedMarker + `"]`, `{"` + printedMarker + `":1}`, "1.5", "-1", "99999999999999999999"} {
		_, err := statementRevision([]byte(`{"predicate":{"revision":` + revision + `}}`))
		wantNotHeld(t, "revision "+revision, err)
	}
	_, err := statementRevision([]byte(printedMarker))
	wantNotHeld(t, "statement not JSON", err)

	wantNotHeld(t, "descriptor digest", verifyDescriptor([]byte("x"), Descriptor{Digest: printedMarker, Size: 1}))
	_, err = selectPlatformDescriptor(&ImageIndex{Manifests: []Descriptor{
		{Platform: &PlatformDescriptor{OS: printedMarker, Architecture: printedMarker}},
		{Platform: &PlatformDescriptor{OS: "linux", Architecture: "amd64"}},
	}}, "linux-arm64")
	wantNotHeld(t, "platform", err)
	if want := "it offers: linux-amd64, 1 this SDK does not know"; err != nil && !strings.Contains(err.Error(), want) {
		t.Errorf("platforms: %v, want it to contain %q", err, want)
	}

	entry := func(name string) error {
		_, err := unpackLibrary(buildZstdTar(t, []tarEntry{{name: name, body: []byte("a")}, {name: name, body: []byte("b")}}), t.TempDir(), "libchtypes.so")
		return err
	}
	wantNotHeld(t, "an absolute entry", entry("/"+printedMarker))
	wantNotHeld(t, "an entry with ..", entry("../"+printedMarker))
	wantNotHeld(t, "a duplicate entry", entry(printedMarker))
	_, err = unpackLibrary([]byte(printedMarker), t.TempDir(), "libchtypes.so")
	wantNotHeld(t, "not an archive", err)
	_, err = unpackLibrary(buildZstdTar(t, []tarEntry{{name: "x", body: []byte("a")}}), t.TempDir(), printedMarker)
	wantNotHeld(t, "a library path", err)
	whole := buildZstdTar(t, []tarEntry{{name: "x", body: []byte(strings.Repeat(printedMarker, 1000))}})
	_, err = unpackLibrary(whole[:len(whole)/2], t.TempDir(), "libchtypes.so")
	wantNotHeld(t, "an archive cut off", err)
	if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt {
		t.Errorf("an archive cut off: %v, want CHTYPES_ARTIFACT_CORRUPT", err)
	}

	for _, pred := range []map[string]any{
		{"abi_fingerprint": printedMarker, "build": printedMarker},
		{"abi_fingerprint": []any{printedMarker}, "build": []any{printedMarker}},
	} {
		if text := aheadMessage("own", pred) + cachedOwnSuffix(printedMarker); strings.Contains(text, printedMarker) {
			t.Errorf("a build of another fingerprint: %s", text)
		}
	}
	existing := &installedEntry{rec: verifiedRecord{Version: "26.8.15.10", Build: printedMarker, SignedBy: "k"}}
	if text := monotonicWarning(existing, "k", printedMarker, printedMarker); strings.Contains(text, printedMarker) {
		t.Errorf("the newer install's warning: %s", text)
	}
}

// signedPayload is a bundle over payload, signed by key.
func signedPayload(t *testing.T, key ed25519.PrivateKey, payload string) []byte {
	t.Helper()
	var bundle sigstoreBundle
	bundle.MediaType = MediaTypeBundle
	bundle.DSSEEnvelope.PayloadType = DSSEPayloadType
	bundle.DSSEEnvelope.Payload = base64.StdEncoding.EncodeToString([]byte(payload))
	bundle.DSSEEnvelope.Signatures = append(bundle.DSSEEnvelope.Signatures, struct {
		Sig   string `json:"sig"`
		KeyID string `json:"keyid,omitempty"`
	}{Sig: base64.StdEncoding.EncodeToString(ed25519.Sign(key, pae(DSSEPayloadType, []byte(payload))))})
	b, err := json.Marshal(bundle)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// A revocation that cannot be used is ignored for a reason that holds none of
// it, unless a trusted key signed a statement that repeats a key: that one is
// an error, for a listed revocation and for a stored one.
func TestARevocationsReasonsAndRepeatedKeys(t *testing.T) {
	pub, key, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	_, stranger, err := ed25519.GenerateKey(nil)
	if err != nil {
		t.Fatal(err)
	}
	keys := []ed25519.PublicKey{pub}
	manifest, layer := digestOf([]byte("a manifest")), digestOf([]byte("a layer"))
	predicate := map[string]any{
		"abi": 2.0, "abi_fingerprint": "sha256:" + strings.Repeat("0a", 32), "os": "linux", "arch": "arm64",
		"clickhouse_version": "26.8.15.10", "build": "20261001.183455",
	}
	sub := revocationSubject{manifest: manifest, layer: layer, predicate: predicate, platform: "linux-arm64", request: "26.8"}
	payload := func(edit func(st, pred map[string]any)) string {
		pred := map[string]any{
			"manifest": string(manifest), "advisory": map[string]any{"id": "GHSA-x", "url": "https://github.com/x"},
			"class": "crash", "summary": "s", "superseded_by": "", "revoked_at": "2026-10-01T00:00:00Z",
		}
		for k, v := range predicate {
			pred[k] = v
		}
		st := map[string]any{
			"_type": StatementType, "predicateType": PredicateTypeRevocation, "predicate": pred,
			"subject": []any{map[string]any{"digest": map[string]any{"sha256": layer.Hex()}}},
		}
		edit(st, pred)
		b, err := json.Marshal(st)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	good := payload(func(_, _ map[string]any) {})
	if f, reason, err := verifyRevocation(signedPayload(t, key, good), keys, sub); f == nil || err != nil {
		t.Fatalf("the control: %q, %v", reason, err)
	}

	for _, field := range []string{"manifest", "abi", "abi_fingerprint", "os", "arch", "clickhouse_version", "build", "advisory", "class"} {
		for _, v := range []any{printedMarker, []any{printedMarker}} {
			if field == "class" && v == any(printedMarker) {
				continue // any string is a class
			}
			f, reason, err := verifyRevocation(signedPayload(t, key, payload(func(_, pred map[string]any) { pred[field] = v })), keys, sub)
			if f != nil || err != nil || reason == "" || strings.Contains(reason, printedMarker) {
				t.Errorf("predicate %s %v: %+v, %q, %v; want it ignored for a reason that does not hold it", field, v, f, reason, err)
			}
		}
	}
	for _, field := range []string{"_type", "predicateType"} {
		f, reason, err := verifyRevocation(signedPayload(t, key, payload(func(st, _ map[string]any) { st[field] = printedMarker })), keys, sub)
		if f != nil || err != nil || reason == "" || strings.Contains(reason, printedMarker) {
			t.Errorf("%s: %+v, %q, %v; want it ignored for a reason that does not hold it", field, f, reason, err)
		}
	}

	repeated := strings.Replace(good, `"class":`, `"class":"`+printedMarker+`","class":`, 1)
	bundle := string(signedPayload(t, key, good))
	for _, tc := range []struct {
		name   string
		body   []byte
		reason string // "" for an error
	}{
		{"a statement that repeats a key", signedPayload(t, key, repeated), ""},
		{"one another key signed", signedPayload(t, stranger, repeated), "no signature verifies under a trusted key"},
		{"a statement that is not JSON", signedPayload(t, key, printedMarker), "signed statement payload is not valid JSON: syntax error"},
		{"a bundle that repeats a key", []byte(strings.Replace(bundle, `{`, `{"mediaType":"`+printedMarker+`",`, 1)), "its bundle could not be read"},
		{"a bundle that is not JSON", []byte(printedMarker), "its bundle could not be read"},
	} {
		f, reason, err := verifyRevocation(tc.body, keys, sub)
		if f != nil || (err != nil) != (tc.reason == "") || !strings.HasPrefix(reason, tc.reason) || strings.Contains(reason, printedMarker) {
			t.Errorf("%s: %+v, %q, %v; want the reason %q", tc.name, f, reason, err, tc.reason)
		}

		cache := t.TempDir()
		dir := newLayout(cache, true).unpackedDir(manifest)
		if err := os.MkdirAll(dir, dirMode); err != nil {
			t.Fatal(err)
		}
		path := filepath.Join(dir, CacheRevocationRecord)
		if err := os.WriteFile(path, tc.body, fileMode); err != nil {
			t.Fatal(err)
		}
		warnings, decided, err := resolvedOptions{cacheDir: cache, trustedKeys: keys, ch: active()}.checkStored(sub)
		if tc.reason != "" {
			want := "chtypes: revocation record " + path + " for manifest " + string(manifest) + " does not verify and is ignored: " + tc.reason
			if err != nil || decided || len(warnings) != 1 || !strings.HasPrefix(warnings[0], want) {
				t.Errorf("%s, stored: %q, %v, %v; want the warning %q", tc.name, warnings, decided, err, want)
			}
			continue
		}
		wantNotHeld(t, tc.name+", stored", err)
		if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt || !decided {
			t.Errorf("%s, stored: %v, decided %v; want CHTYPES_ARTIFACT_CORRUPT", tc.name, err, decided)
		}
	}
}

// A lock that repeats a key is corrupt, wherever the key is and however it is
// spelled; one that is not JSON is a lock to write again.
func TestALockThatRepeatsAKeyIsCorrupt(t *testing.T) {
	path := filepath.Join(t.TempDir(), "chtypes.lock")
	for _, tc := range []struct {
		doc  string
		code ErrorCode
	}{
		{`{"schema":3,"schema":3}`, CodeArtifactCorrupt},
		{`{"schema":3,"abi":2,"requests":{"26.8":{"` + printedMarker + `":{},"Zq7Marke\u0072":{}}}}`, CodeArtifactCorrupt},
		{`{"schema":2,"unread":{"` + printedMarker + `":1,"` + printedMarker + `":1}}`, CodeArtifactCorrupt},
		{printedMarker, CodeArtifactPinned},
		{`{"schema":3,"abi":"` + printedMarker + `"}`, CodeArtifactPinned},
	} {
		if err := os.WriteFile(path, []byte(tc.doc), fileMode); err != nil {
			t.Fatal(err)
		}
		_, err := readLock(path)
		wantNotHeld(t, tc.doc, err)
		if code, _ := fetchErrorCode(err); code != tc.code {
			t.Errorf("%s: %v, want %s", tc.doc, err, tc.code)
		}
	}
}

// A document a server names by something other than a digest is not asked for.
func TestADocumentNamedByNoDigestIsNotRequested(t *testing.T) {
	c, _ := newTestClient()
	var requests []string
	c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		requests = append(requests, r.URL.String())
		return respond(r, http.StatusOK, nil, ""), nil
	})
	s := &session{client: c}
	hex64 := strings.Repeat("0a", 32)
	for _, name := range []string{printedMarker, "", "sha256:" + hex64 + "?" + printedMarker, "../" + hex64, "sha512:" + hex64, "sha256:" + strings.ToUpper(hex64)} {
		_, _, err := s.fetchAcrossBases(context.Background(), []string{"https://registry.example/chtypes/v2"}, "blobs/"+name, notFoundRetryOnLast, requestOptions{maxBytes: 1})
		wantNotHeld(t, name, err)
		if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt {
			t.Errorf("%q: %v, want CHTYPES_ARTIFACT_CORRUPT", name, err)
		}
	}
	if len(requests) != 0 {
		t.Errorf("requested %q, want nothing", requests)
	}
	if _, _, err := s.fetchAcrossBases(context.Background(), []string{"https://registry.example/chtypes/v2"}, "blobs/sha256:"+hex64, notFoundRetryOnLast, requestOptions{maxBytes: 1}); err != nil || len(requests) != 1 {
		t.Errorf("the control: %v, %q", err, requests)
	}
}

// The two lists the constants publish are the retry table's.
func TestTheRetryTableIsThePublishedOne(t *testing.T) {
	var retried, not []string
	for class, rule := range transportClasses {
		if rule.retry == retryNever {
			not = append(not, string(class))
		} else {
			retried = append(retried, string(class))
		}
	}
	slices.Sort(retried)
	slices.Sort(not)
	if want := slices.Sorted(slices.Values(RetriedTransportClasses)); !slices.Equal(retried, want) {
		t.Errorf("retried: %q, want %q", retried, want)
	}
	if want := slices.Sorted(slices.Values(NotRetriedTransportClasses)); !slices.Equal(not, want) {
		t.Errorf("not retried: %q, want %q", not, want)
	}
}
