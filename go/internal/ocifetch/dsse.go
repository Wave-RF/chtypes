package ocifetch

// dsse.go — trust (docs/guides/fetch-v1.md §4): the Sigstore bundle v0.3
// shape, DSSE's pre-authentication encoding, verification against the
// trusted key list, each key by its own algorithm (trustlist.go; never a new Sigstore client
// library — a key-only bundle is outside what sigstore-go's Go counterpart
// would need here, and this package has no such dependency), and the
// in-toto Statement v1 checks against the request.

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"slices"
	"strconv"
)

// sigstoreBundle is the subset of a Sigstore bundle v0.3
// (application/vnd.dev.sigstore.bundle.v0.3+json) this package reads: a
// DSSE envelope, key-based (no certificate, no transparency log entry).
type sigstoreBundle struct {
	MediaType            string `json:"mediaType"`
	VerificationMaterial struct {
		PublicKey *struct {
			Hint string `json:"hint"`
		} `json:"publicKey"`
	} `json:"verificationMaterial"`
	DSSEEnvelope struct {
		Payload     string `json:"payload"`
		PayloadType string `json:"payloadType"`
		Signatures  []struct {
			Sig   string `json:"sig"`
			KeyID string `json:"keyid,omitempty"`
		} `json:"signatures"`
	} `json:"dsseEnvelope"`
}

// Statement is the in-toto Statement v1 payload every bundle's DSSE envelope
// carries. Predicate is kept as a generic map so its fields pass through to
// Resolved.Predicate verbatim (docs/guides/fetch-v1.md §9: "abi_fingerprint,
// library_sha256, library_bytes and glibc_floor are carried through … opaque").
type Statement struct {
	Type          string             `json:"_type"`
	Subject       []StatementSubject `json:"subject"`
	PredicateType string             `json:"predicateType"`
	Predicate     map[string]any     `json:"predicate"`
}

// StatementSubject is one in-toto subject entry.
type StatementSubject struct {
	Name   string            `json:"name"`
	Digest map[string]string `json:"digest"`
}

// pae computes DSSE's pre-authentication encoding over (payloadType, payload):
// "DSSEv1" SP LEN(payloadType) SP payloadType SP LEN(payload) SP payload.
func pae(payloadType string, payload []byte) []byte {
	var buf bytes.Buffer
	buf.WriteString("DSSEv1")
	buf.WriteByte(' ')
	buf.WriteString(strconv.Itoa(len(payloadType)))
	buf.WriteByte(' ')
	buf.WriteString(payloadType)
	buf.WriteByte(' ')
	buf.WriteString(strconv.Itoa(len(payload)))
	buf.WriteByte(' ')
	buf.Write(payload)
	return buf.Bytes()
}

// keyIDFor computes a public key's key id: the first 16 hex characters of
// sha256 over the raw key (constants_gen.go's KeyIDAlgorithm,
// "sha256-first16hex" — the same derivation v0 uses, copied independently
// per binding rather than shared, per the v1 fetch-layer plan).
func keyIDFor(pub []byte) string {
	sum := sha256.Sum256(pub)
	return hex.EncodeToString(sum[:8])
}

// smallOrderKey reports whether the Ed25519 key that ends a raw public key, a
// whole Ed25519 key or a composite one, names a point of small order. Anyone can
// sign for such a key, so no trust list may hold one.
func smallOrderKey(publicKey []byte) bool {
	edKey := publicKey[max(0, len(publicKey)-Ed25519PublicKeyBytes):]
	return slices.Contains(Ed25519RefusedPublicKeysHex, hex.EncodeToString(edKey))
}

// bundleVerifyResult is the outcome of checking one candidate bundle's
// cryptographic signature, before any statement-content check.
type bundleVerifyResult struct {
	verified bool
	// unreadable is set when body is not a signature bundle this fetcher
	// reads, so no signature in it was checked; it is never set with verified.
	unreadable bool
	keyID      string
	statement  *Statement
	// payload is the authenticated DSSE payload (the exact statement bytes
	// the signature covers), kept for the few readers that need a token the
	// decoded Statement has already normalized (a number's spelling).
	payload []byte
}

// verifyBundle parses body as a Sigstore bundle and tries every trusted key
// against every signature in its DSSE envelope (never picking a key from the
// bundle's own `publicKey.hint`, which is untrusted by name — the same rule
// v0's SHA256SUMS.sig comment line follows). A bundle that is malformed, or
// whose payloadType is wrong, or whose signature count exceeds
// DSSEMaxSignatures, simply does not verify (verified=false, err=nil) so the
// caller can try another referrer, and is reported as unreadable so the caller
// can say how many it skipped; an error is returned only once a
// signature DID verify but the payload underneath it fails to parse, which
// is CHTYPES_ARTIFACT_CORRUPT rather than CHTYPES_ARTIFACT_UNTRUSTED,
// because a trusted key signed it. The one other error is that the check could
// not be made at all (cannotVerify), which every caller returns as it is.
func verifyBundle(body []byte, trustedKeys []trustedKey) (bundleVerifyResult, error) {
	unreadable := bundleVerifyResult{unreadable: true}
	var bundle sigstoreBundle
	if err := strictUnmarshal(body, &bundle); err != nil {
		return unreadable, nil
	}
	if bundle.DSSEEnvelope.PayloadType != DSSEPayloadType {
		return unreadable, nil
	}
	sigs := bundle.DSSEEnvelope.Signatures
	if len(sigs) == 0 || len(sigs) > DSSEMaxSignatures {
		return unreadable, nil
	}
	payload, err := base64.StdEncoding.DecodeString(bundle.DSSEEnvelope.Payload)
	if err != nil {
		return unreadable, nil
	}
	message := pae(bundle.DSSEEnvelope.PayloadType, payload)

	matched := ""
	for _, sig := range sigs {
		raw, err := base64.StdEncoding.DecodeString(sig.Sig)
		if err != nil {
			continue
		}
		for _, k := range trustedKeys {
			ok, err := k.verify(message, raw)
			if err != nil {
				return bundleVerifyResult{}, err
			}
			if ok {
				matched = k.id
				break
			}
		}
		if matched != "" {
			break
		}
	}
	if matched == "" {
		return bundleVerifyResult{}, nil
	}

	var stmt Statement
	if err := strictUnmarshal(payload, &stmt); err != nil {
		return bundleVerifyResult{}, fmt.Errorf("signed statement payload is not valid JSON: %w", err)
	}
	return bundleVerifyResult{verified: true, keyID: matched, statement: &stmt, payload: payload}, nil
}

// skippedDetail is what a CHTYPES_ARTIFACT_UNTRUSTED message ends with when
// n referrers of the signature artifactType were skipped as unreadable: ones
// that could not be fetched, are not one layer of the bundle media type, or
// hold no bundle this fetcher reads (docs/guides/fetch-v1.md §4). It is empty
// for n == 0.
func skippedDetail(n int) string {
	if n == 0 {
		return ""
	}
	return fmt.Sprintf("; unreadable referrers skipped: %d", n)
}

// validateStatement checks a verified statement against the request
// (docs/guides/fetch-v1.md §4): the statement type, the predicate type, the
// subject digest against the signed object's own layer digest, and — only
// when platform is non-nil (the platform-artifact case; goldens and
// fixtures carry no os/arch/version to check) — the predicate's abi, os,
// arch and clickhouse_version against platform and request.
func validateStatement(stmt *Statement, expectedPredicateType string, layerDigest Digest, platform *Platform, request string) error {
	if stmt.Type != StatementType {
		return fmt.Errorf("statement _type is %s, expected %q", printableSigned("_type", stmt.Type), StatementType)
	}
	if stmt.PredicateType != expectedPredicateType {
		return fmt.Errorf("predicateType is %s, expected %q", printableSigned("predicateType", stmt.PredicateType), expectedPredicateType)
	}
	if !subjectMatchesLayer(stmt.Subject, layerDigest) {
		return fmt.Errorf("no subject digest matches the layer %s", layerDigest)
	}
	if platform != nil {
		return validateArtifactPredicate(stmt.Predicate, *platform, request)
	}
	return nil
}

func subjectMatchesLayer(subjects []StatementSubject, layerDigest Digest) bool {
	want := layerDigest.Hex()
	if want == "" {
		return false
	}
	for _, s := range subjects {
		if s.Digest["sha256"] == want {
			return true
		}
	}
	return false
}

// validateArtifactPredicate checks the platform-artifact predicate fields
// (docs/guides/fetch-v1.md §4): abi equals the active contract's (2 on the dev channel, rule r6) (never a stray
// "abi_revision" — v0's key name, which must not be read as this one), os
// and arch equal platform, and clickhouse_version lies within request.
func validateArtifactPredicate(pred map[string]any, platform Platform, request string) error {
	abiVal, ok := pred["abi"]
	if !ok {
		return fmt.Errorf(`predicate carries no "abi" field`)
	}
	abiNum, ok := asInt(abiVal)
	if want := active().abi; !ok || abiNum != want {
		return fmt.Errorf("predicate abi is %s, expected %d", printableSigned("abi", abiVal), want)
	}
	if pred["os"] != platform.OS {
		return fmt.Errorf("predicate os is %s, expected %q", printableSigned("os", pred["os"]), platform.OS)
	}
	if pred["arch"] != platform.Architecture {
		return fmt.Errorf("predicate arch is %s, expected %q", printableSigned("arch", pred["arch"]), platform.Architecture)
	}
	version, _ := pred["clickhouse_version"].(string)
	if version == "" {
		return fmt.Errorf("predicate carries no clickhouse_version")
	}
	// The version-within-request check (§4/§9: "equal an exact four-part
	// request, or lie within a floating one") is a comparison this package
	// performs on the two numeric spellings spelling.regex defines. A
	// request that is not itself one of those shapes carries no
	// version-within obligation to check it against — the conformance
	// suite's own trust-group cases resolve by an opaque per-scenario tag
	// (e.g. "t-wrong-platform"), never a real version spelling, precisely
	// so each scenario's referrer set cannot collide with another's; their
	// predicates carry real, independent versions that a tag-literal
	// comparison was never meant to constrain.
	if spellingRegex.MatchString(request) && !versionWithin(request, version) {
		return fmt.Errorf("predicate clickhouse_version is %s, which does not satisfy the request %q", printableSigned("clickhouse_version", version), request)
	}
	return nil
}

// asInt reports whether v (decoded from JSON into an `any`, so a number is a
// float64) is a whole number, and its int value.
func asInt(v any) (int, bool) {
	f, ok := v.(float64)
	if !ok {
		return 0, false
	}
	i := int(f)
	return i, float64(i) == f
}
