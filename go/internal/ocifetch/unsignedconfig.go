package ocifetch

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strconv"
)

// what names the document a check reads, in every refusal text: "config blob"
// on every path that installs without a verified signature, "signed predicate"
// on the signed one.
const (
	whatConfigBlob      = "config blob"
	whatSignedPredicate = "signed predicate"
)

// textBareMax is the longest server value a refusal prints as itself.
const textBareMax = 64

var bareTextRegex = regexp.MustCompile(`^[A-Za-z0-9._+-]*$`)

// jsonIntegerRegex is a JSON number written as an integer: no fraction, no
// exponent, no leading zeros.
var jsonIntegerRegex = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// printableValue is how a refusal prints a value the registry or the lock file
// supplied: the text itself when it is at most 64 characters, all from
// [A-Za-z0-9._+-]; otherwise its length in UTF-8 bytes and the first 16
// lowercase hex digits of its sha256, so nothing hostile (a terminal escape,
// a very long line) reaches a log or a terminal.
func printableValue(text string) string {
	if len(text) <= textBareMax && bareTextRegex.MatchString(text) {
		return text
	}
	sum := sha256.Sum256([]byte(text))
	return fmt.Sprintf("(%d bytes, sha256 %s)", len(text), hex.EncodeToString(sum[:8]))
}

// printableJSON is printableValue of one decoded JSON value: a string's
// contents, the compact JSON of anything else, and "null" for an absent one.
// Numbers are json.Number, so they print as written.
func printableJSON(v any, present bool) string {
	if !present {
		return "null"
	}
	if s, ok := v.(string); ok {
		return printableValue(s)
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return "null"
	}
	return printableValue(string(bytes.TrimRight(buf.Bytes(), "\n")))
}

// numberDecode parses data (already known to hold no repeated key) keeping
// every number as written, so an integer is told from a float. Anything but
// whitespace after the one value is an error.
func numberDecode(data []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	if err := noTrailingData(dec); err != nil {
		return nil, err
	}
	return v, nil
}

// noTrailingData reports an error when dec has more input after its value.
func noTrailingData(dec *json.Decoder) error {
	if _, err := dec.Token(); err != io.EOF {
		return errors.New("unexpected data after the top-level value")
	}
	return nil
}

// integerValue reports the value of a JSON number written as an integer.
func integerValue(v any) (int64, bool) {
	n, ok := v.(json.Number)
	if !ok || !jsonIntegerRegex.MatchString(string(n)) {
		return 0, false
	}
	i, err := strconv.ParseInt(string(n), 10, 64)
	return i, err == nil
}

// checkDocumentAgainstRequest is the one rule a signed predicate and an
// unsigned config blob are both held to, in this order: abi, platform, the
// version against the request, the three string fields, then library_bytes.
// doc is the document decoded with numbers as written. Each failure is
// CHTYPES_ARTIFACT_CORRUPT.
func checkDocumentAgainstRequest(doc map[string]any, what, source string, platform Platform, request string) error {
	corrupt := func(format string, args ...any) error {
		return newError(CodeArtifactCorrupt, request, platform.Key, source, nil, format, args...)
	}
	n, isInt := integerValue(doc["abi"])
	if !isInt {
		return corrupt("%s abi is not an integer", what)
	}
	if n != int64(active().abi) {
		return corrupt("%s abi=%d, want %d", what, n, active().abi)
	}
	osVal, osPresent := doc["os"]
	archVal, archPresent := doc["arch"]
	if osVal != platform.OS || archVal != platform.Architecture {
		return corrupt("%s platform %s-%s disagreed with requested %s", what,
			printableJSON(osVal, osPresent), printableJSON(archVal, archPresent), platform.Key)
	}
	versionVal, versionPresent := doc["clickhouse_version"]
	version, isString := versionVal.(string)
	if !isString || (spellingRegex.MatchString(request) && !versionWithin(request, version)) {
		return corrupt("%s version %s does not lie within requested %s", what,
			printableJSON(versionVal, versionPresent), request)
	}
	for _, name := range [...]string{"build", "library", "library_sha256"} {
		if str, ok := doc[name].(string); !ok || str == "" {
			return corrupt("%s missing string field %s", what, name)
		}
	}
	if n, ok := integerValue(doc["library_bytes"]); !ok || n < 0 {
		return corrupt("%s missing integer field library_bytes", what)
	}
	return nil
}

// checkSignedPredicateFields is the part of that rule a signed predicate has
// not already passed: the three string fields and the integer library_bytes.
// pred is the predicate as decoded for the record (numbers are float64).
func checkSignedPredicateFields(pred map[string]any, request string, platform Platform, source string) error {
	corrupt := func(format string, args ...any) error {
		return newError(CodeArtifactCorrupt, request, platform.Key, source, nil, format, args...)
	}
	for _, name := range [...]string{"build", "library", "library_sha256"} {
		if str, ok := pred[name].(string); !ok || str == "" {
			return corrupt("%s missing string field %s", whatSignedPredicate, name)
		}
	}
	if f, ok := pred["library_bytes"].(float64); !ok || f < 0 || f != float64(int64(f)) {
		return corrupt("%s missing integer field library_bytes", whatSignedPredicate)
	}
	return nil
}

// unsignedConfig reads the manifest's config blob, which stands in for the
// signed predicate on every path that installs without a verified signature,
// and checks it against the request. A manifest with no config, or the empty
// one, names no library and is refused; a config the registry does not serve
// goes through the ordinary retries and then fails as unreachable (or retired,
// for a 410); there is no fallback. It returns the config as the record keeps
// it, and the library's path within the tarball.
func (s *session) unsignedConfig(ctx context.Context, bases []string, manifest *ImageManifest, platform Platform, request string) (cfg map[string]any, libraryPath string, err error) {
	if manifest.Config.Digest == "" || manifest.Config.MediaType == MediaTypeEmptyConfig {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, "", nil,
			"no trusted signature and no config blob to identify the library")
	}
	// The descriptor's own size is judged first, so an oversized blob is never
	// requested; the read below is capped whatever the descriptor says.
	if size := manifest.Config.Size; size > ManifestMaxBytes {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, "", nil,
			"config blob %s's descriptor names %d bytes, over the %d-byte cap", manifest.Config.Digest, size, int64(ManifestMaxBytes))
	}
	result, _, err := s.fetchAcrossBases(ctx, bases, "blobs/"+string(manifest.Config.Digest), notFoundRetryOnLast, requestOptions{maxBytes: ManifestMaxBytes})
	if err != nil {
		return nil, "", err
	}
	if verr := verifyDescriptor(result.body, manifest.Config); verr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, verr, "config blob: %v", verr)
	}
	// Trailing bytes are refused before any field or request check.
	exact, derr := numberDecode(result.body)
	if derr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, derr, "config blob is not valid JSON: %v", derr)
	}
	if derr := checkNoDuplicateKeys(result.body); derr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, derr, "config blob is not valid JSON: %v", derr)
	}
	doc, ok := exact.(map[string]any)
	if !ok {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, nil, "config blob is not a JSON object")
	}
	if cerr := checkDocumentAgainstRequest(doc, whatConfigBlob, result.url, platform, request); cerr != nil {
		return nil, "", cerr
	}
	if uerr := json.Unmarshal(result.body, &cfg); uerr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, uerr, "config blob is not valid JSON: %v", uerr)
	}
	return cfg, cfg["library"].(string), nil
}

// checkFrozenPin refuses a lock pin whose version or build is not the
// artifact's own, as the signed predicate or the config blob (what) names it.
func checkFrozenPin(pred map[string]any, what string, pin LockPin, request string, platform Platform) error {
	version, vok := pred["clickhouse_version"]
	build, bok := pred["build"]
	if version == pin.Version && build == pin.Build {
		return nil
	}
	return newError(CodeArtifactPinned, request, platform.Key, "", nil,
		"--frozen: the %s's version/build %s/%s disagreed with the lock's %s/%s", what,
		printableJSON(version, vok), printableJSON(build, bok),
		printableValue(pin.Version), printableValue(pin.Build))
}
