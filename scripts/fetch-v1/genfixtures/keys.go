package main

import (
	"encoding/hex"
	"fmt"
	"os"
	"path/filepath"
)

// keys.go — the two fixture signing keys. The Ed25519 pair was generated once
// (tests/fixtures/fetch-v1/{test-key,other-key}/private.pem): this generator
// only reads it. The composite pair is derived (composite.go).

// keySourceRelPath is where the two static keys live. The ABI 2 corpus reads
// them from there too and carries byte-identical copies (copyStaticKeys), so a
// runner finds test-key/public.hex beside its own cases.json.
const keySourceRelPath = "tests/fixtures/fetch-v1"

var (
	testKey  SigningKey
	otherKey SigningKey
	// ed25519TestKey is the v1 corpus's test key, whatever this corpus signs with.
	ed25519TestKey SigningKey
)

func loadKeys(root string) {
	ed25519TestKey = loadSigningKey(filepath.Join(root, keySourceRelPath, "test-key", "private.pem"))
	switch corpusAlgorithm() {
	case algorithmEd25519:
		testKey = ed25519TestKey
		otherKey = loadSigningKey(filepath.Join(root, keySourceRelPath, "other-key", "private.pem"))
	case algorithmComposite:
		testKey, otherKey = compositeKey("test key"), compositeKey("other key")
	default:
		fatalf("spec/fetch-v1/constants.json's prod_v2.signature_algorithm is %q, which this generator cannot sign with",
			corpusAlgorithm())
	}
	if problem := listedTestKeyProblem(corpusAlgorithm(), testKey); problem != "" {
		fatalf("%s", problem)
	}
}

// listedTestKeyProblem says why constants.json's test_keys do not list key as
// their one test key of algorithm, or why one of them is not safe to list, or
// "". The bindings' tests read their test key there.
func listedTestKeyProblem(algorithm string, key SigningKey) string {
	want := hex.EncodeToString(key.Public)
	listed := 0
	for _, k := range C.TestKeys {
		if k.TrustedByDefault {
			return fmt.Sprintf("spec/fetch-v1/constants.json's test key %s says trusted_by_default", k.KeyID)
		}
		if k.algorithm() != algorithm {
			continue
		}
		listed++
		if k.KeyID != key.KeyID || k.publicKeyHex() != want {
			return fmt.Sprintf("spec/fetch-v1/constants.json's %s test key is %s, but this corpus signs with %s — "+
				"change one to match the other", algorithm, k.KeyID, key.KeyID)
		}
	}
	if listed != 1 {
		return fmt.Sprintf("spec/fetch-v1/constants.json lists %d test keys of %s, not one: this corpus signs with %s",
			listed, algorithm, key.KeyID)
	}
	return ""
}

// copyStaticKeys puts the two key directories into fs, for a corpus (the ABI 2
// one) that is not the static keys' home: byte-identical copies of the v1
// corpus's, or the composite pair's own files.
func copyStaticKeys(fs *FileSet, root string) {
	if corpusAlgorithm() == algorithmComposite {
		for _, files := range []map[string][]byte{
			compositeKeyFiles("test-key", "test key",
				"It signs this corpus's bundles, and a case trusts it only when its `request.trust` is `\"test\"`: the runner then hands `public.hex` over in the trusted-keys option.", testKey),
			compositeKeyFiles("other-key", "other key",
				"It signs the bundles of a signer the call does not trust; the two `*-other-signer-*trusted` cases trust it, alone.", otherKey),
		} {
			for path, content := range files {
				fs.Put(path, content)
			}
		}
		return
	}
	for _, dir := range []string{"test-key", "other-key"} {
		for _, name := range []string{"private.pem", "public.hex", "README.md"} {
			b, err := os.ReadFile(filepath.Join(root, keySourceRelPath, dir, name))
			if err != nil {
				panic("genfixtures: reading a static key file: " + err.Error())
			}
			fs.Put(dir+"/"+name, b)
		}
	}
}
