package main

import (
	"encoding/base64"
)

// artifact.go — the "happy path" recipe every platform manifest in these
// fixtures follows: a predicate, a config blob that mirrors it, a one-layer
// library tarball, an OCI image manifest, and a Sigstore bundle referrer.
// Each trust/bytes-negative case calls the smaller pieces directly with one
// deliberate deviation, rather than duplicating the whole recipe.

// C holds the frozen spec/fetch-v1/constants.json this run was invoked
// against. Set once by main() before any tree is built.
var C constantsFile

// Predicate is layout-v2 spec §4.1's in-toto predicate, byte-identical
// (field-for-field) to the OCI config blob every tarball's manifest.json
// also is ("This is core's firm predicate ... carries the same fields,
// value-equal"). GlibcFloor is omitted on darwin (omitempty), matching
// "absent on darwin" in §4.1.
type Predicate struct {
	ABI               int    `json:"abi"`
	ABIFingerprint    string `json:"abi_fingerprint"`
	ClickHouseVersion string `json:"clickhouse_version"`
	Channel           string `json:"channel"`
	ClickHouseMinor   string `json:"clickhouse_minor"`
	ClickHouseCommit  string `json:"clickhouse_commit"`
	OS                string `json:"os"`
	Arch              string `json:"arch"`
	Build             string `json:"build"`
	CoreCommit        string `json:"core_commit"`
	InputsSHA256      string `json:"inputs_sha256"`
	Library           string `json:"library"`
	LibrarySHA256     string `json:"library_sha256"`
	LibraryBytes      int64  `json:"library_bytes"`
	GlibcFloor        string `json:"glibc_floor,omitempty"`
}

func libraryNameFor(platformKey string) string {
	if platformKey == "darwin-arm64" {
		return "libchtypes.dylib"
	}
	return "libchtypes.so"
}

// fakeHex derives a deterministic hex string of length n from seed — never
// a real commit or build hash, just something digest-shaped and stable
// across regenerations.
func fakeHex(seed string, n int) string {
	h := sha256Hex([]byte(seed))
	for len(h) < n {
		h += sha256Hex([]byte(h))
	}
	return h[:n]
}

// PlatformArtifact is the result of building one platform's manifest:
// everything a case or an index builder needs to reference it.
type PlatformArtifact struct {
	PlatformKey  string
	ManifestDesc Descriptor
	LayerDesc    Descriptor
	ConfigDesc   Descriptor
	Predicate    Predicate
	// PredicateDoc is the predicate as the config blob and the signed
	// statement carry it: Predicate itself, or Predicate with
	// ArtifactOptions.ExtraPredicateMembers added.
	PredicateDoc any
	BundleDigest string // the signature bundle's own blob digest (for lock fixtures)
}

// ArtifactOptions deviates the happy-path recipe for one platform manifest.
// The zero value is the happy path.
type ArtifactOptions struct {
	TarMode            string // "" (plain) | "multiframe" | "oversizewindow" | "bomb" | bad tar kinds below
	BadTarKind         *badTarKind
	EntryNames         []string // more regular entries of these names, beside the library
	LibraryContentSeed string   // defaults to platform+version+build when empty
	// LibraryBytesOverride forces the PREDICATE's library_sha256/library_bytes
	// to those of a DIFFERENT (unused) content, while the tarball still
	// carries the real library — library-hash-mismatch's whole point.
	LibraryContentForPredicateOnly []byte
	// SkipSigning leaves the manifest with no referrer at all (no-bundle).
	SkipSigning bool
	// ABIFingerprint, when set, is the predicate's abi_fingerprint
	// ("sha256:<hex>") in place of the per-platform fake: the dev-alias
	// cases (aliascases.go) build each build under the fingerprint its
	// alias tag names. The fetch layer passes the field through opaque.
	ABIFingerprint string
	// ExtraPredicateMembers adds members no binding reads to the predicate,
	// in the config blob and the signed statement alike, as the artifact
	// producer may add one: every reader ignores a member it does not know
	// (docs/guides/fetch-v1.md §4.1, "core's firm predicate"). The typed
	// Predicate, which the expectations read, stays without them.
	ExtraPredicateMembers map[string]any
	// The options below change the config blob a manifest names, and are
	// allowed only with SkipSigning: a signed artifact's config mirrors its
	// statement, and the unsigned-config cases (trust.go) are the ones that
	// need it to differ.
	//
	// EmptyConfig names the OCI empty descriptor in place of a config blob.
	EmptyConfig bool
	// ConfigBytes replaces the config blob's bytes outright.
	ConfigBytes []byte
	// ConfigRewrite maps the config blob's canonical bytes to the bytes to
	// serve, for a change a decoded map cannot carry (a repeated key, a
	// number spelled 2.0, a document that is not an object).
	ConfigRewrite func(canonical []byte) []byte
	// ConfigEdit changes the config blob's decoded members before it is
	// encoded again.
	ConfigEdit func(doc map[string]any)
	// TamperConfig serves bytes other than the ones the config descriptor
	// digests, as a registry that returns a blob that does not match its name.
	TamperConfig bool
	// ConfigDeclaredSize, when set, is the size the config descriptor names,
	// whatever the blob holds.
	ConfigDeclaredSize int64
}

// buildPlatformArtifact builds one platform's manifest, layer and config,
// signs it with key (the normal, happy-path signature), and registers the
// referrer on tree. Returns everything a caller needs to reference it from
// an index or a lock fixture.
func buildPlatformArtifact(tree *Tree, key SigningKey, platformKey, version, build, channel string, opts ArtifactOptions) PlatformArtifact {
	plat := C.platform(platformKey)
	libName := libraryNameFor(platformKey)
	seed := opts.LibraryContentSeed
	if seed == "" {
		seed = platformKey + "-" + version + "-" + build
	}
	libContent := fakeLibraryContent(seed)

	var tarBytes []byte
	switch {
	case opts.BadTarKind != nil:
		tarBytes = buildBadTar(libName, libContent, *opts.BadTarKind)
	case len(opts.EntryNames) > 0:
		tarBytes = buildTarWithEntries(libName, libContent, opts.EntryNames...)
	default:
		tarBytes = buildPlainTar(libName, libContent)
	}

	var layerBytes []byte
	switch opts.TarMode {
	case "multiframe":
		layerBytes = buildMultiFrameZstd(tarBytes)
	case "oversizewindow":
		layerBytes = buildOversizeWindowZstd(tarBytes)
	case "bomb":
		layerBytes = buildZipBombTarZstd(libName, C.Limits.MaxUnpackedBytes+1)
	default:
		layerBytes = zstdEncode(tarBytes)
	}
	layerDesc := tree.PutBlob(C.MediaTypes.Layer, layerBytes)

	predLibContent := libContent
	if opts.LibraryContentForPredicateOnly != nil {
		predLibContent = opts.LibraryContentForPredicateOnly
	}
	predicate := Predicate{
		ABI:               fixtureABI,
		ABIFingerprint:    "sha256:" + fakeHex("abi-fingerprint-"+platformKey, 64),
		ClickHouseVersion: version,
		Channel:           channel,
		ClickHouseMinor:   minorOf(version),
		ClickHouseCommit:  fakeHex("clickhouse-commit-"+version, 40),
		OS:                plat.OS,
		Arch:              plat.Architecture,
		Build:             build,
		CoreCommit:        fakeHex("core-commit-"+version+"-"+build, 40),
		InputsSHA256:      fakeHex("inputs-"+version+"-"+build+"-"+platformKey, 64),
		Library:           libName,
		LibrarySHA256:     sha256Hex(predLibContent),
		LibraryBytes:      int64(len(predLibContent)),
	}
	if plat.OS != "darwin" {
		predicate.GlibcFloor = "2.17"
	}
	if opts.ABIFingerprint != "" {
		predicate.ABIFingerprint = opts.ABIFingerprint
	}

	var predicateDoc any = predicate
	if len(opts.ExtraPredicateMembers) > 0 {
		doc := predicateAsMap(predicate)
		for name, value := range opts.ExtraPredicateMembers {
			if _, named := doc[name]; named {
				panic("genfixtures: ExtraPredicateMembers names " + name + ", which the predicate already has")
			}
			doc[name] = value
		}
		predicateDoc = doc
	}

	if !opts.SkipSigning && (opts.EmptyConfig || opts.ConfigBytes != nil || opts.ConfigRewrite != nil || opts.ConfigEdit != nil || opts.TamperConfig || opts.ConfigDeclaredSize != 0) {
		panic("genfixtures: a config option is allowed only with SkipSigning")
	}
	configBytes := canonicalJSON(predicateDoc)
	if opts.ConfigEdit != nil {
		doc := map[string]any{}
		if err := unmarshalJSON(configBytes, &doc); err != nil {
			panic(err)
		}
		opts.ConfigEdit(doc)
		configBytes = canonicalJSON(doc)
	}
	if opts.ConfigRewrite != nil {
		configBytes = opts.ConfigRewrite(configBytes)
	}
	if opts.ConfigBytes != nil {
		configBytes = opts.ConfigBytes
	}
	var configDesc Descriptor
	if opts.EmptyConfig {
		tree.PutBlob(C.MediaTypes.EmptyConfig, emptyConfigBlob)
		configDesc = Descriptor{
			MediaType: C.MediaTypes.EmptyConfig,
			Digest:    digestOf(emptyConfigBlob),
			Size:      int64(len(emptyConfigBlob)),
			Data:      base64.StdEncoding.EncodeToString(emptyConfigBlob),
		}
	} else {
		configDesc = tree.PutBlob(C.MediaTypes.Config, configBytes)
	}
	if opts.ConfigDeclaredSize != 0 {
		configDesc.Size = opts.ConfigDeclaredSize
	}
	if opts.TamperConfig {
		tree.PutTamperedBlobByDigest(configDesc.Digest, append(append([]byte(nil), configBytes...), []byte("\n")...))
	}

	manifest := ImageManifest{
		SchemaVersion: 2,
		MediaType:     ociManifestMediaType,
		ArtifactType:  C.MediaTypes.ArtifactType,
		Config:        configDesc,
		Layers:        []Descriptor{layerDesc},
	}
	manifestBytes := canonicalJSON(manifest)
	manifestDesc := tree.PutManifest("", ociManifestMediaType, manifestBytes)
	manifestDesc.ArtifactType = C.MediaTypes.ArtifactType

	result := PlatformArtifact{
		PlatformKey:  platformKey,
		ManifestDesc: manifestDesc,
		LayerDesc:    layerDesc,
		ConfigDesc:   configDesc,
		Predicate:    predicate,
		PredicateDoc: predicateDoc,
	}

	if !opts.SkipSigning {
		subjectName := libName + "-" + platformKey + ".tar.zst"
		statement := buildStatement(subjectName, digestHexPart(layerDesc.Digest), C.PredicateTypes.Artifact, predicateDoc)
		bundle := signBundle(key.KeyID, key.Private, statement)
		result.BundleDigest = attachSignatureReferrer(tree, manifestDesc, bundle)
	}

	return result
}

// attachSignatureReferrer stores bundleJSON as a blob, wraps it in a
// referrer manifest whose subject is subjectDesc, and registers it on
// tree. Returns the bundle blob's own digest.
func attachSignatureReferrer(tree *Tree, subjectDesc Descriptor, bundleJSON []byte) string {
	bundleDesc := tree.PutBlob(C.MediaTypes.Bundle, bundleJSON)
	referrerDesc := buildReferrerManifest(tree, subjectDesc, C.MediaTypes.Bundle, bundleDesc)
	tree.AddReferrer(subjectDesc.Digest, referrerDesc)
	return bundleDesc.Digest
}

// buildReferrerManifest wraps layerDesc (the bundle, or the goldens
// content) as an OCI referrer manifest of subjectDesc, with the empty
// config OCI's referrers convention expects, and stores it by digest
// (never by tag — a referrer is found only by being listed for its
// subject, exactly like the real API).
func buildReferrerManifest(tree *Tree, subjectDesc Descriptor, artifactType string, layerDesc Descriptor) Descriptor {
	// The embedded `data` field is a convenience some clients use to skip a
	// GET; it does NOT excuse the blob from existing in the tree. Measured
	// against a real registry host (the artifact producer's push, 2026-10-02):
	// a manifest PUT whose config digest has no backing blob is refused
	// 400 BLOB_UNKNOWN, `data` field or not. PutBlob is idempotent on
	// identical content, so calling it once per referrer manifest is fine.
	tree.PutBlob(C.MediaTypes.EmptyConfig, emptyConfigBlob)
	emptyConfigDesc := Descriptor{
		MediaType: C.MediaTypes.EmptyConfig,
		Digest:    digestOf(emptyConfigBlob),
		Size:      int64(len(emptyConfigBlob)),
		Data:      base64.StdEncoding.EncodeToString(emptyConfigBlob),
	}
	manifest := ImageManifest{
		SchemaVersion: 2,
		MediaType:     ociManifestMediaType,
		ArtifactType:  artifactType,
		Config:        emptyConfigDesc,
		Layers:        []Descriptor{layerDesc},
		Subject:       &Descriptor{MediaType: subjectDesc.MediaType, Digest: subjectDesc.Digest, Size: subjectDesc.Size},
	}
	manifestBytes := canonicalJSON(manifest)
	desc := tree.PutManifest("", ociManifestMediaType, manifestBytes)
	desc.ArtifactType = artifactType
	return desc
}

// minorOf returns the first two dot-separated components of a four-part
// version ("26.8.15.10" -> "26.8").
func minorOf(version string) string {
	dots := 0
	for i, r := range version {
		if r == '.' {
			dots++
			if dots == 2 {
				return version[:i]
			}
		}
	}
	return version
}
