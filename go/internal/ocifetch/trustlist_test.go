package ocifetch

// trustlist_test.go: the keys a call trusts, from the option, from the file
// --trusted-keys names and from the channel; what is refused, in which words; and
// what a call says of them.

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The lengths and names the texts are to give, written out here.
var trustAlgorithms = map[string]int{"Ed25519": 32, "MLDSA65-Ed25519-SHA512": 1984}

// smallOrderOf is a key of algorithm whose Ed25519 part anyone can sign for: the
// identity point.
func smallOrderOf(algorithm string) string {
	return strings.Repeat("5a", trustAlgorithms[algorithm]-32) + "01" + strings.Repeat("00", 31)
}

func otherAlgorithm(algorithm string) string {
	if algorithm == "Ed25519" {
		return "MLDSA65-Ed25519-SHA512"
	}
	return "Ed25519"
}

// repeatsGiven reports whether text repeats a part of what the caller gave.
func repeatsGiven(text string, given ...string) bool {
	for _, g := range given {
		for i := 0; i+12 <= len(g); i++ {
			if strings.Contains(text, g[i:i+12]) {
				return true
			}
		}
	}
	return false
}

// Every entry of the option is read whole, and the first that cannot be used ends
// the call: in the caller's words for where, never with what was given.
func TestTrustedKeysOption(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		prodV2ForTest(t)
		size, other := trustAlgorithms[algorithm], otherAlgorithm(algorithm)
		good := hexString(testSignerOf(t, algorithm, "other key").PublicKey())
		otherGood := hexString(testSignerOf(t, other, "other key").PublicKey())
		notOne := "names an algorithm that is not one of Ed25519, MLDSA65-Ed25519-SHA512"
		length := func(n int) string { return fmt.Sprintf("is %d bytes; an %s public key is %d", n, algorithm, size) }
		wrong := "is of algorithm " + other + "; this channel requires " + algorithm
		const smallOrder = "holds an Ed25519 public key of small order: anyone can sign for it"
		for _, tc := range []struct {
			name  string
			entry string
			want  string // "" is one key
		}{
			{"no tag", good, ""},
			{"the channel's tag", algorithm + ":" + good, ""},
			{"upper case hex", strings.ToUpper(good), ""},
			{"the other algorithm's tag and key", other + ":" + otherGood, wrong},
			{"the other algorithm's tag, this one's key", other + ":" + good, wrong},
			{"the other algorithm's key, no tag", otherGood, length(trustAlgorithms[other])},
			{"the other algorithm's key, this one's tag", algorithm + ":" + otherGood, length(trustAlgorithms[other])},
			{"an algorithm in another case", strings.ToLower(algorithm) + ":" + good, notOne},
			{"an unknown algorithm", "RSA-" + good[:20] + ":" + good, notOne},
			{"an empty tag", ":" + good, notOne},
			{"a space before the tag", " " + algorithm + ":" + good, notOne},
			{"a second colon", algorithm + ":" + algorithm + ":" + good, "is not hex"},
			{"a space before", " " + good, "is not hex"},
			{"a newline after", good + "\n", "is not hex"},
			{"an odd digit", good + "a", "is not hex"},
			{"0x", "0x" + good, "is not hex"},
			{"empty", "", length(0)},
			{"a tag alone", algorithm + ":", length(0)},
			{"a byte short", good[2:], length(size - 1)},
			{"a byte long", good + "00", length(size + 1)},
			{"small order", smallOrderOf(algorithm), smallOrder},
			{"small order, tagged", algorithm + ":" + smallOrderOf(algorithm), smallOrder},
			{"the unknown algorithm before the hex", "x:zz", notOne},
			{"the other algorithm before the hex", other + ":zz", wrong},
			{"the hex before the length", "zz", "is not hex"},
		} {
			for at, entries := range [][]string{{tc.entry}, {good, tc.entry}} {
				ro, err := resolveOptions(&Options{CacheDir: t.TempDir(), TrustedKeys: entries})
				if tc.want == "" {
					if err != nil || len(ro.trustedKeys) != at+1 || hexString(ro.trustedKeys[at].raw) != good || ro.trustedKeys[at].algorithm != algorithm {
						t.Errorf("%s at %d: %d keys, %v", tc.name, at+1, len(ro.trustedKeys), err)
					}
					continue
				}
				want := fmt.Sprintf("chtypes: the trusted-keys option: entry %d %s", at+1, tc.want)
				if err == nil || err.Error() != want || fetchErrorOf(err) != "" {
					t.Errorf("%s at %d: %v; want %s", tc.name, at+1, err, want)
				} else if repeatsGiven(err.Error(), good, otherGood, smallOrderOf(algorithm)[size*2-64:]) {
					t.Errorf("%s: the message repeats the entry: %v", tc.name, err)
				}
			}
		}
		// The list replaces the channel's: its default key is not beside it.
		r := newEntryRig(t)
		r.publish("26.8", olderBuild.signedBy(r))
		if _, err := r.ensure("26.8", func(o *Options) { o.TrustedKeys = []string{good} }); fetchErrorOf(err) != CodeArtifactUntrusted {
			t.Errorf("a build by the default key, another trusted: %v", err)
		}
	})
}

// A malformed entry ends every call that takes the option, also one that judges
// nothing, before a request.
func TestAMalformedTrustedKeyEndsEveryCall(t *testing.T) {
	prodV2ForTest(t)
	const want = "chtypes: the trusted-keys option: entry 1 is not hex"
	for name, call := range callsWithOptions {
		sent := 0
		o := &Options{CacheDir: t.TempDir(), Bases: []string{"http://127.0.0.1:1/r"}, TrustedKeys: []string{"zz"}, AllowUnsigned: true,
			OnRequest: func(*http.Request) { sent++ }}
		if err := call(o); err == nil || err.Error() != want || sent != 0 {
			t.Errorf("%s: %v after %d requests; want %s", name, err, sent, want)
		}
	}
}

// trustFile writes body to a file and returns the options that trust it.
func trustFile(t *testing.T, body string) *Options {
	t.Helper()
	path := filepath.Join(t.TempDir(), "keys.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	o := &Options{CacheDir: t.TempDir(), Operation: new(Operation)}
	o.Operation.TrustFile(path)
	return o
}

// The --trusted-keys file is one JSON object of exactly the shape its schema has,
// each entry a key of the channel's algorithm under its own id.
func TestTrustedKeysFile(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		prodV2ForTest(t)
		key, second := testSignerOf(t, algorithm, "other key"), testSignerOf(t, algorithm, "test key")
		other := testSignerOf(t, otherAlgorithm(algorithm), "other key")
		size := trustAlgorithms[algorithm]
		type members = map[string]any
		entry := func(edit members) members {
			e := members{"keyid": key.KeyID(), "algorithm": algorithm, "public_key_hex": hexString(key.PublicKey())}
			for k, v := range edit {
				if e[k] = v; v == nil {
					delete(e, k)
				}
			}
			return e
		}
		text := func(v any) string {
			b, err := json.Marshal(v)
			if err != nil {
				t.Fatal(err)
			}
			return string(b)
		}
		file := func(entries ...any) string { return text(members{"schema": 1, "keys": append([]any{}, entries...)}) }
		withSchema := func(schema string) string { return `{"schema": ` + schema + `, "keys": [` + text(entry(nil)) + `]}` }
		one := text(entry(nil))
		const (
			malformed = "it is not one JSON document in UTF-8 that names each member once"
			shape     = "it does not hold exactly schema (the integer, written 1) and keys, a list whose entries hold exactly keyid, algorithm and public_key_hex, in lowercase hex"
			unknown   = "entry 1 names an algorithm that is not one of Ed25519, MLDSA65-Ed25519-SHA512"
			keyid     = "entry 1 has a keyid that is not the id of its key"
			small     = "entry 1 holds an Ed25519 public key of small order: anyone can sign for it"
		)
		good := entry(nil)
		for _, tc := range []struct {
			name, body string
			want       string // "" is as many keys as n
			n          int
		}{
			{"one key", file(good), "", 1},
			{"two keys", file(good, members{"keyid": second.KeyID(), "algorithm": algorithm, "public_key_hex": hexString(second.PublicKey())}), "", 2},
			{"spaces around", " \n" + file(good) + "\n", "", 1},
			{"empty", "", malformed, 0},
			{"no JSON", "keys: " + one, malformed, 0},
			{"two documents", file(good) + file(good), malformed, 0},
			{"not UTF-8", strings.Replace(file(good), `"keys"`, "\"keys\xff\"", 1), malformed, 0},
			{"a member twice", `{"schema": 1, "schema": 1, "keys": [` + one + `]}`, malformed, 0},
			{"an entry's member twice", `{"schema": 1, "keys": [{"keyid": "` + key.KeyID() + `", ` + one[1:] + `]}`, malformed, 0},
			{"a list", `[` + one + `]`, shape, 0},
			{"null", `null`, shape, 0},
			{"no schema", `{"keys": [` + one + `]}`, shape, 0},
			{"schema 2", withSchema("2"), shape, 0},
			{"schema 1.0", withSchema("1.0"), shape, 0},
			{"schema 1e0", withSchema("1e0"), shape, 0},
			{"schema true", withSchema("true"), shape, 0},
			{"schema a string", withSchema(`"1"`), shape, 0},
			{"schema with a capital", strings.Replace(file(good), `"schema"`, `"Schema"`, 1), shape, 0},
			{"another member", `{"schema": 1, "comment": "", "keys": [` + one + `]}`, shape, 0},
			{"no keys", `{"schema": 1}`, shape, 0},
			{"keys null", `{"schema": 1, "keys": null}`, shape, 0},
			{"keys an object", `{"schema": 1, "keys": ` + one + `}`, shape, 0},
			{"an entry null", `{"schema": 1, "keys": [null]}`, shape, 0},
			{"an entry a string", file(hexString(key.PublicKey())), shape, 0},
			{"an entry with another member", file(entry(members{"comment": "x"})), shape, 0},
			{"an entry with no keyid", file(entry(members{"keyid": nil})), shape, 0},
			{"an entry with no algorithm", file(entry(members{"algorithm": nil})), shape, 0},
			{"an algorithm that is null", strings.Replace(file(good), `"algorithm":"`+algorithm+`"`, `"algorithm":null`, 1), shape, 0},
			{"a member with a capital", file(entry(members{"keyid": nil, "keyId": key.KeyID()})), shape, 0},
			{"a keyid in upper case", file(entry(members{"keyid": strings.ToUpper(strings.Repeat("ab", 8))})), shape, 0},
			{"a short keyid", file(entry(members{"keyid": key.KeyID()[2:]})), shape, 0},
			{"a keyid and a line break", file(entry(members{"keyid": key.KeyID() + "\n"})), shape, 0},
			{"hex in upper case", file(entry(members{"public_key_hex": strings.ToUpper(hexString(key.PublicKey()))})), shape, 0},
			{"no hex", file(entry(members{"public_key_hex": "zz"})), shape, 0},
			{"an empty key", file(entry(members{"public_key_hex": ""})), shape, 0},
			{"a tag before the hex", file(entry(members{"public_key_hex": algorithm + ":" + hexString(key.PublicKey())})), shape, 0},
			{"the shape of a later entry first", file(entry(members{"algorithm": "x"}), "x"), shape, 0},
			{"no entries", `{"schema": 1, "keys": []}`, "it lists no key", 0},
			{"an unknown algorithm", file(entry(members{"algorithm": "RSA"})), unknown, 0},
			{"the other algorithm", file(members{"keyid": other.KeyID(), "algorithm": otherAlgorithm(algorithm), "public_key_hex": hexString(other.PublicKey())}),
				"entry 1 is of algorithm " + otherAlgorithm(algorithm) + "; this channel requires " + algorithm, 0},
			{"a byte short", file(entry(members{"public_key_hex": hexString(key.PublicKey())[2:]})),
				fmt.Sprintf("entry 1 is %d bytes; an %s public key is %d", size-1, algorithm, size), 0},
			{"small order, and another keyid", file(entry(members{"public_key_hex": smallOrderOf(algorithm)})), small, 0},
			{"another key's id", file(entry(members{"keyid": second.KeyID()})), keyid, 0},
			{"another key's id in the second", file(good, entry(members{"keyid": second.KeyID()})), "entry 2" + keyid[len("entry 1"):], 0},
			{"over the size limit", file(good) + strings.Repeat(" ", 65536), "it is over 65536 bytes", 0},
		} {
			ro, err := resolveOptions(trustFile(t, tc.body))
			if tc.want == "" {
				if err != nil || len(ro.trustedKeys) != tc.n || ro.trustedKeys[0].id != key.KeyID() {
					t.Errorf("%s: %d keys, %v; want %d", tc.name, len(ro.trustedKeys), err, tc.n)
				}
				continue
			}
			want := "chtypes: the --trusted-keys file: " + tc.want
			if err == nil || err.Error() != want || fetchErrorOf(err) != "" {
				t.Errorf("%s: %v; want %s", tc.name, err, want)
			} else if repeatsGiven(err.Error(), hexString(key.PublicKey()), key.KeyID(), second.KeyID()) {
				t.Errorf("%s: the message repeats the file: %v", tc.name, err)
			}
		}
		// Exactly the limit is read; a file that cannot be is not named by its path.
		body := file(good)
		if _, err := resolveOptions(trustFile(t, body+strings.Repeat(" ", 65536-len(body)))); err != nil {
			t.Errorf("a file of the size limit: %v", err)
		}
		for name, path := range map[string]string{"no file": filepath.Join(t.TempDir(), "s3cr3t-name"), "a directory": t.TempDir(), "no name": ""} {
			o := &Options{CacheDir: t.TempDir(), Operation: new(Operation)}
			o.Operation.TrustFile(path)
			if _, err := resolveOptions(o); err == nil || err.Error() != "chtypes: the --trusted-keys file: it cannot be read" {
				t.Errorf("%s: %v", name, err)
			}
		}
	})
}

// A file's keys are what a call's signatures are judged by, and it is read once for
// all calls of one operation.
func TestAFilesKeysAreTheTrustList(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		r := newEntryRig(t)
		r.publish("26.8", olderBuild.signedBy(r))
		r.strangers("26.8.2", newerBuild)
		op := trustFile(t, `{"schema": 1, "keys": [{"keyid": "`+r.strangerID+`", "algorithm": "`+algorithm+`", "public_key_hex": "`+r.strangerHex+`"}]}`).Operation
		with := func(o *Options) { o.TrustedKeys, o.Operation = nil, op }
		out := captureIgnored(t)
		if _, err := r.ensure("26.8", with); fetchErrorOf(err) != CodeArtifactUntrusted {
			t.Errorf("a build by the default key: %v; the file replaces it", err)
		}
		if err := os.Remove(*op.trustFile); err != nil {
			t.Fatal(err)
		}
		if res, err := Ensure(context.Background(), Request{Spelling: "26.8.2", Platform: rigPlatform}, r.opts(with)); err != nil || res.SignedBy != r.strangerID {
			t.Errorf("a build by the file's key: %+v, %v", res, err)
		}
		if want := "chtypes: WARNING: trusting 1 key(s) from the --trusted-keys file instead of the default trust list: " + r.strangerID + "\n"; out.String() != want {
			t.Errorf("printed %q, want once %q", out, want)
		}
	})
}

// The notice of another trust list is one line for each operation, and none when
// the list holds the default keys.
func TestTheNoticeOfAnotherTrustList(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		r := newEntryRig(t)
		r.publish("26.8", olderBuild.signedBy(r))
		notice := func(n int, ids string) string {
			return fmt.Sprintf("chtypes: WARNING: trusting %d key(s) from the trusted-keys option instead of the default trust list: %s\n", n, ids)
		}
		for _, tc := range []struct {
			name string
			keys []string
			want string
		}{
			{"no option", nil, ""},
			{"the default", []string{r.trustedHex}, ""},
			{"the default, tagged, in upper case and twice", []string{algorithm + ":" + r.trustedHex, strings.ToUpper(r.trustedHex)}, ""},
			{"the default and another", []string{r.trustedHex, r.strangerHex}, notice(2, r.trustedID+", "+r.strangerID)},
			{"another, twice", []string{r.strangerHex, r.strangerHex}, notice(2, r.strangerID+", "+r.strangerID)},
		} {
			out := captureIgnored(t)
			o := r.opts(func(o *Options) { o.TrustedKeys, o.Operation = tc.keys, new(Operation) })
			for range 3 {
				if err := CheckTrust(o); err != nil {
					t.Fatal(err)
				}
			}
			if out.String() != tc.want {
				t.Errorf("%s: one operation printed %q, want %q", tc.name, out, tc.want)
			}
			o.Operation = new(Operation)
			if err := CheckTrust(o); err != nil || out.String() != tc.want+tc.want {
				t.Errorf("%s: a second operation: %v, printed %q in all", tc.name, err, out)
			}
		}
		// A call that ends before it could judge anything says nothing of its keys.
		out := captureIgnored(t)
		if err := CheckTrust(r.opts(func(o *Options) { o.TrustedKeys = []string{r.strangerHex, "zz"} })); err == nil || out.Len() != 0 {
			t.Errorf("a malformed list: %v, printed %q", err, out)
		}
	})
}

// The production channel does not read CHTYPES_TRUSTED_KEYS, whatever it holds, and
// says so once per process. Its default list is what counts.
func TestTheProductionChannelDoesNotReadTheTrustVariable(t *testing.T) {
	r := newEntryRig(t)
	r.strangers("26.8", olderBuild)
	r.publish("26.8.2", newerBuild.signedBy(r))
	out := captureIgnored(t)
	for _, value := range []string{r.strangerHex, "not hex", " "} {
		t.Setenv(EnvTrustedKeysName, value)
		def := func(o *Options) { o.TrustedKeys = nil }
		if _, err := r.ensure("26.8", def); fetchErrorOf(err) != CodeArtifactUntrusted {
			t.Errorf("%q: a build by the variable's key: %v", value, err)
		}
		if _, err := Ensure(context.Background(), Request{Spelling: "26.8.2", Platform: rigPlatform}, r.opts(def)); err != nil {
			t.Errorf("%q: a build by the default key: %v", value, err)
		}
	}
	if want := "chtypes: WARNING: CHTYPES_TRUSTED_KEYS is set, and this channel does not read it; it is ignored\n"; out.String() != want {
		t.Errorf("printed %q, want %q", out, want)
	}
}

// The v1 contract reads the variable as it does the option, and prints nothing.
func TestTheV1ContractReadsTheTrustVariable(t *testing.T) {
	t.Cleanup(UseFetchV1ForTests())
	out := captureIgnored(t)
	key := hexString(testSignerOf(t, SignatureAlgorithmEd25519, "other key").PublicKey())
	t.Setenv(EnvTrustedKeysName, " , "+key+" ,")
	ro, err := resolveOptions(&Options{CacheDir: t.TempDir()})
	if err != nil || len(ro.trustedKeys) != 1 || hexString(ro.trustedKeys[0].raw) != key {
		t.Errorf("%d keys, %v; want the variable's one", len(ro.trustedKeys), err)
	}
	t.Setenv(EnvTrustedKeysName, "zz")
	if _, err := resolveOptions(&Options{CacheDir: t.TempDir()}); err == nil || err.Error() != "chtypes: the trusted-keys option: entry 1 is not hex" {
		t.Errorf("a malformed variable: %v", err)
	}
	if out.Len() != 0 {
		t.Errorf("printed %q", out)
	}
}

// The dev channel never opens the file, and names the setting it ignores.
func TestTheDevChannelIgnoresTheTrustedKeysFile(t *testing.T) {
	devChannelForTest(t)
	out := captureIgnored(t)
	o := &Options{CacheDir: t.TempDir(), Operation: new(Operation)}
	o.Operation.TrustFile(filepath.Join(t.TempDir(), "none"))
	for range 2 {
		ro, err := resolveOptions(o)
		if err != nil || len(ro.trustedKeys) != 1 || ro.trustedKeys[0].id != stagingKeyID {
			t.Fatalf("%d keys, %v; want the staging key", len(ro.trustedKeys), err)
		}
	}
	if got := out.String(); !strings.HasPrefix(got, "chtypes: WARNING: the TrustedKeys option is set and IGNORED: ") || strings.Count(got, "\n") != 1 {
		t.Errorf("printed %q, want one line that the setting is ignored", got)
	}
}

// A default list that is damaged is a refusal, not a shorter list.
func TestADamagedDefaultListIsRefused(t *testing.T) {
	overBothAlgorithms(t, func(t *testing.T, algorithm string) {
		prodV2ForTest(t)
		good := active().keys[0]
		for name, edit := range map[string]func(e *TrustEntry){
			"another id":        func(e *TrustEntry) { e.KeyID = "0123456789abcdef" },
			"another algorithm": func(e *TrustEntry) { e.Algorithm = otherAlgorithm(algorithm) },
			"no hex":            func(e *TrustEntry) { e.PublicKeyHex = "zz" },
			"small order":       func(e *TrustEntry) { e.PublicKeyHex = smallOrderOf(algorithm) },
		} {
			bad := good
			edit(&bad)
			c := *active()
			c.keys = []TrustEntry{good, bad}
			restore := use(&c)
			if _, err := resolveOptions(&Options{CacheDir: t.TempDir()}); err == nil || !strings.HasPrefix(err.Error(), "chtypes: the default trust list: entry 2 ") {
				t.Errorf("%s: %v", name, err)
			}
			restore()
		}
	})
}
