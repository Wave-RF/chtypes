package ocifetch

import (
	"context"
	"encoding/json"
	"regexp"
	"strconv"
	"unicode/utf8"
)

// what names the document a check reads, in every refusal text: "config blob"
// on every path that installs without a verified signature, "signed predicate"
// on the signed one.
const (
	whatConfigBlob      = "config blob"
	whatSignedPredicate = "signed predicate"
)

// jsonIntegerRegex is a JSON number written as an integer: no fraction, no
// exponent, no leading zeros.
var jsonIntegerRegex = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// configMembers reads the config blob as its members, each as the server sent
// it, so that a refusal prints the same bytes in every binding. nil is JSON that
// is not an object.
func configMembers(body []byte) (map[string]json.RawMessage, error) {
	// encoding/json reads bytes that are not UTF-8, and an escape that is half a
	// surrogate pair, as U+FFFD; such a string has no text to compare or print.
	if !utf8.Valid(body) {
		return nil, &jsonError{class: jsonNotUTF8}
	}
	if err := checkNoDuplicateKeys(body); err != nil {
		return nil, err
	}
	if hasLoneSurrogateEscape(body) {
		return nil, &jsonError{class: jsonLoneSurrogate}
	}
	var doc map[string]json.RawMessage
	if json.Unmarshal(body, &doc) != nil {
		return nil, nil
	}
	return doc, nil
}

// checkDocumentAgainstRequest is the one rule a signed predicate and an
// unsigned config blob are both held to, in this order: abi, platform, the
// version against the request, the three string fields, then library_bytes.
// doc is the document's members as received. Each failure is
// CHTYPES_ARTIFACT_CORRUPT.
func checkDocumentAgainstRequest(doc map[string]json.RawMessage, what, source string, platform Platform, request string) error {
	corrupt := func(format string, args ...any) error {
		return newError(CodeArtifactCorrupt, request, platform.Key, source, nil, format, args...)
	}
	// An integer of any size, compared as it is written.
	abi := string(doc["abi"])
	if !jsonIntegerRegex.MatchString(abi) {
		return corrupt("%s abi is not an integer", what)
	}
	if want := strconv.Itoa(active().abi); abi != want {
		return corrupt("%s abi=%s, want %s", what, printableValue(abi), want)
	}
	osText, _ := jsonText(doc["os"])
	archText, _ := jsonText(doc["arch"])
	if osText != platform.OS || archText != platform.Architecture {
		return corrupt("%s platform %s-%s disagreed with requested %s", what,
			printableJSON(doc["os"]), printableJSON(doc["arch"]), platform.Key)
	}
	version, isString := jsonText(doc["clickhouse_version"])
	if !isString || (spellingRegex.MatchString(request) && !versionWithin(request, version)) {
		return corrupt("%s version %s does not lie within requested %s", what,
			printableJSON(doc["clickhouse_version"]), request)
	}
	for _, name := range [...]string{"build", "library", "library_sha256"} {
		if text, _ := jsonText(doc[name]); text == "" {
			return corrupt("%s missing string field %s", what, name)
		}
	}
	size := string(doc["library_bytes"])
	if n, err := strconv.ParseInt(size, 10, 64); err != nil || n < 0 || !jsonIntegerRegex.MatchString(size) {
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
			"config blob %s's descriptor names %d bytes, over the %d-byte cap", printableDigest(manifest.Config.Digest), size, int64(ManifestMaxBytes))
	}
	result, _, err := s.fetchAcrossBases(ctx, bases, "blobs/"+string(manifest.Config.Digest), notFoundRetryOnLast, requestOptions{maxBytes: ManifestMaxBytes})
	if err != nil {
		return nil, "", err
	}
	if verr := verifyDescriptor(result.body, manifest.Config); verr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, verr, "config blob: %v", verr)
	}
	doc, derr := configMembers(result.body)
	if derr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, derr, "config blob is not valid JSON: %v", derr)
	}
	if doc == nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, nil, "config blob is not a JSON object")
	}
	if cerr := checkDocumentAgainstRequest(doc, whatConfigBlob, result.url, platform, request); cerr != nil {
		return nil, "", cerr
	}
	if uerr := jsonFailure(json.Unmarshal(result.body, &cfg)); uerr != nil {
		return nil, "", newError(CodeArtifactCorrupt, request, platform.Key, result.url, uerr, "config blob is not valid JSON: %v", uerr)
	}
	return cfg, cfg["library"].(string), nil
}

// checkFrozenPin refuses a lock pin whose version or build is not the
// artifact's own, as the signed predicate or the config blob (what) names it.
func checkFrozenPin(pred map[string]any, what string, pin LockPin, request string, platform Platform) error {
	version, build := stringPredicate(pred, "clickhouse_version"), stringPredicate(pred, "build")
	if version == pin.Version && build == pin.Build {
		return nil
	}
	return newError(CodeArtifactPinned, request, platform.Key, "", nil,
		"--frozen: the %s's version/build %s/%s disagreed with the lock's %s/%s", what,
		printableValue(version), printableValue(build),
		printableValue(pin.Version), printableValue(pin.Build))
}
