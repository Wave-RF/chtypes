package main

import (
	"encoding/json"
	"os"
	"path/filepath"
)

// constants.go — genfixtures reads spec/fetch-v1/constants.json directly
// (the one frozen source, lane 0A's contract) instead of hand-copying its
// media types, predicate types, platform set and limits into Go literals.
// This is the one dependency this generator has on anything outside its
// own directory, and it is read-only: genfixtures never writes to spec/.

type constantsFile struct {
	Platforms []struct {
		Key          string `json:"key"`
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
	} `json:"platforms"`
	MediaTypes struct {
		Index                string `json:"index"`
		Manifest             string `json:"manifest"`
		EmptyConfig          string `json:"empty_config"`
		Config               string `json:"config"`
		Layer                string `json:"layer"`
		Bundle               string `json:"bundle"`
		ArtifactType         string `json:"artifact_type"`
		GoldensArtifactType  string `json:"goldens_artifact_type"`
		FixturesArtifactType string `json:"fixtures_artifact_type"`
		ChannelArtifactType  string `json:"channel_artifact_type"`
		// RevocationArtifactType is a revocation referrer's artifactType
		// (revocationcases.go).
		RevocationArtifactType string `json:"revocation_artifact_type"`
	} `json:"media_types"`
	PredicateTypes struct {
		Artifact string `json:"artifact"`
		Goldens  string `json:"goldens"`
		Fixtures string `json:"fixtures"`
		Channel  string `json:"channel"`
		// Revocation is a revocation statement's predicateType.
		Revocation string `json:"revocation"`
	} `json:"predicate_types"`
	Trust struct {
		ReleaseKeys []struct {
			KeyID      string `json:"keyid"`
			Ed25519Hex string `json:"ed25519_hex"`
		} `json:"release_keys"`
	} `json:"trust"`
	// SignatureAlgorithms are the algorithms a channel may name, by name.
	SignatureAlgorithms map[string]struct {
		PublicKeyBytes      int    `json:"public_key_bytes"`
		SignatureBytes      int    `json:"signature_bytes"`
		Prefix              string `json:"prefix"`
		Label               string `json:"label"`
		Prehash             string `json:"prehash"`
		ContextHex          string `json:"context_hex"`
		MLDSAPublicKeyBytes int    `json:"mldsa_public_key_bytes"`
		MLDSASignatureBytes int    `json:"mldsa_signature_bytes"`
		KnownAnswer         struct {
			PublicKeyHex string `json:"public_key_hex"`
			MessageHex   string `json:"message_hex"`
			SignatureHex string `json:"signature_hex"`
		} `json:"known_answer"`
	} `json:"signature_algorithms"`
	ProdV2 struct {
		// SignatureAlgorithm is what the production channel verifies, and so
		// what the generation-2 corpus is signed with (corpusAlgorithm).
		SignatureAlgorithm string `json:"signature_algorithm"`
	} `json:"prod_v2"`
	TestKeys []testKeyEntry `json:"test_keys"`
	DSSE     struct {
		// MaxSignatures is the most signatures an envelope may carry.
		MaxSignatures int `json:"max_signatures"`
	} `json:"dsse"`
	Limits struct {
		ManifestBytes    int64 `json:"manifest_bytes"`
		BundleBytes      int64 `json:"bundle_bytes"`
		MaxUnpackedBytes int64 `json:"max_unpacked_bytes"`
		ZstdWindowLogMax int   `json:"zstd_window_log_max"`
		MaxRedirects     int   `json:"max_redirects"`
	} `json:"limits"`
	Registry struct {
		FixturesRepositorySuffix string `json:"fixtures_repository_suffix"`
	} `json:"registry"`
	Cache struct {
		// RevocationRecord is the stored revocation's file name in an
		// installed build's entry (revocationcases.go).
		RevocationRecord string `json:"revocation_record"`
	} `json:"cache"`
}

// testKeyEntry is one test_keys entry: {keyid, algorithm, public_key_hex}, or
// {keyid, ed25519_hex}, whose algorithm is Ed25519.
type testKeyEntry struct {
	KeyID            string `json:"keyid"`
	Algorithm        string `json:"algorithm"`
	PublicKeyHex     string `json:"public_key_hex"`
	Ed25519Hex       string `json:"ed25519_hex"`
	TrustedByDefault bool   `json:"trusted_by_default"`
}

func (k testKeyEntry) algorithm() string {
	if k.Algorithm == "" {
		return algorithmEd25519
	}
	return k.Algorithm
}

func (k testKeyEntry) publicKeyHex() string {
	if k.PublicKeyHex == "" {
		return k.Ed25519Hex
	}
	return k.PublicKeyHex
}

func loadConstants(repoRoot string) constantsFile {
	path := filepath.Join(repoRoot, "spec", "fetch-v1", "constants.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		panic("genfixtures: reading " + path + ": " + err.Error())
	}
	var c constantsFile
	if err := json.Unmarshal(raw, &c); err != nil {
		panic("genfixtures: parsing " + path + ": " + err.Error())
	}
	return c
}

// platformKeys returns the platform keys in constants.json's own order
// (linux-amd64, linux-arm64, darwin-arm64) — the order every per-platform
// descriptor list in this generator's output follows.
func (c constantsFile) platformKeys() []string {
	out := make([]string, 0, len(c.Platforms))
	for _, p := range c.Platforms {
		out = append(out, p.Key)
	}
	return out
}

func (c constantsFile) platform(key string) Platform {
	for _, p := range c.Platforms {
		if p.Key == key {
			return Platform{OS: p.OS, Architecture: p.Architecture}
		}
	}
	panic("genfixtures: unknown platform " + key)
}
