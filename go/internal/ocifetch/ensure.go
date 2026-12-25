package ocifetch

// ensure.go — the seam (docs/guides/fetch-v1.md §9, the v1 fetch-layer
// plan's §1.3): the package's four entry points (Ensure, ResolveInstalled,
// ListInstalled, VerifyInstalled, FetchSigned) and the Request/Options/
// Resolved types every caller uses. Everything else in this package is
// implementation detail reached only from here.

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"time"
)

// Request is what a caller wants resolved: a version spelling (one to four
// dot-separated components) and a platform key. An empty Platform defaults
// to the running GOOS/GOARCH.
type Request struct {
	Spelling string
	Platform string
}

// Options configures one call. Every field's zero value falls back to the
// matching environment variable, then the active contract's default
// (channel.go): under the dev channel, the base, trust and unsigned fields
// and their variables are ignored with one warning each, and the four pinning
// fields are refused (spec/abi-v2/docs.md, rule r6).
type Options struct {
	Bases                  []string // CHTYPES_ARTIFACTS_URL, comma-separated; ignored by the dev channel
	CacheDir               string   // CHTYPES_CACHE; the dev channel uses <dir>/v2-dev (rule r5)
	SystemDirs             []string // defaults to the contract's system dirs
	TrustedKeys            []string // the whole trust list, each [<algorithm>:]<hex>; ignored by the dev channel
	Token                  string   // CHTYPES_DOWNLOAD_TOKEN
	AllowUnsigned          bool     // per call, never an environment variable; ignored by the dev channel, and for a lock's pin
	Offline                bool
	Frozen                 bool                // refused by the dev channel
	LockPath               string              // defaults to LockDefaultFile; refused by the dev channel
	LockWrite              bool                // refused by the dev channel
	Update                 bool                // refused by the dev channel
	StrictCache            *bool               // nil means CHTYPES_CACHE_STRICT ("1" is on); see probeRoots
	AllowRevoked           bool                // per call, never an environment variable; ignored with LockWrite or Update (revocation.go)
	RequireRevocationCheck bool                // a revocation status that cannot be read is the transport's error, not a warning
	Clock                  *Clock              // nil means DefaultClock()
	ConnectTimeout         time.Duration       // 0 means ConnectTimeoutSeconds
	IdleReadTimeout        time.Duration       // 0 means IdleReadTimeoutSeconds
	HookBeforeIndexRename  func()              // test-only: simulates a concurrent cache writer
	OnRequest              func(*http.Request) // test-only: observes every outgoing request
	Operation              *Operation          // what the calls of one public operation share; nil for a call of its own
}

// Resolved is what every successful resolution returns (§1.3).
type Resolved struct {
	ABIGeneration int
	Platform      string
	Request       string
	Version       string
	Channel       string
	Build         string
	LibraryPath   string
	Dir           string
	Digests       Digests
	Predicate     map[string]any
	SignedBy      string
	Source        string
	// AlreadyInstalled is true when the call downloaded no layer, because the
	// build was already on this machine, installed or pre-seeded. It is false when
	// the call downloaded the layer, even if its install then ended on the entry
	// another process put in place.
	AlreadyInstalled bool
	Warnings         []string
}

// SignedArtifact is fetch_signed's result: the verified content bytes, the
// predicate verbatim, and its digests.
type SignedArtifact struct {
	Bytes     []byte
	Statement map[string]any
	Digests   Digests
	SignedBy  string
	Warnings  []string
}

// VerifyResult is one installed entry's re-verification outcome. Revocation
// is set, and Detail is its message, when the entry holds a stored revocation
// that verifies (docs/guides/fetch-v1.md, "Build-level revocation"):
// `chtypes verify` reports the build as revoked and exits 11.
type VerifyResult struct {
	Platform   string
	Version    string
	Dir        string
	OK         bool
	Detail     string
	Revocation *Revocation
}

type resolvedOptions struct {
	ch                     *channel
	bases                  []string
	cacheDir               string
	systemDirs             []string
	trustedKeys            []trustedKey
	trustSource            string // the text that names where trustedKeys came from, "" for the default list
	op                     *Operation
	token                  string
	allowUnsigned          bool
	offline                bool
	frozen                 bool
	lockPath               string
	lockWrite              bool
	update                 bool
	strict                 bool
	allowRevoked           bool
	requireRevocationCheck bool
	clock                  Clock
	connectTimeout         time.Duration
	idleReadTimeout        time.Duration
	hookBeforeIndexRename  func()
	onRequest              func(*http.Request)
}

// settingsBases is the bases a value of EnvBasesName gives, in order; none means
// that it counts as not set. A part loses the spaces, tabs, carriage returns and
// line feeds at its ends, and no other character: any other belongs to the base
// (docs/guides/fetch-v1.md §2).
func settingsBases(setting string) []string {
	var bases []string
	for _, b := range strings.Split(setting, BaseSeparator) {
		if b = strings.Trim(b, " \t\r\n"); b != "" {
			bases = append(bases, b)
		}
	}
	return bases
}

// resolveOptions is what every call that judges a signature or a stored record
// works from: the settings, then requireTrust.
func resolveOptions(o *Options) (resolvedOptions, error) {
	ro, err := resolveSettings(o)
	if err != nil {
		return ro, err
	}
	return ro, ro.requireTrust()
}

// resolveSettings is the call's options, each of them checked. Alone, it is for a
// call that judges nothing: where the caches are, what they hold, and the names a
// registry lists.
func resolveSettings(o *Options) (ro resolvedOptions, err error) {
	if o == nil {
		o = &Options{}
	}
	ch := active()
	ro.ch = ch

	// The dev channel refuses every pinning request before anything else,
	// the network above all (rule r6).
	if !ch.pinnable {
		if set := pinningRequested(o); len(set) > 0 {
			return ro, &PinningError{Requested: set}
		}
	}

	if ch.overridable && os.Getenv(EnvAllowUnsignedName) != "" {
		warnNotRead(EnvAllowUnsignedName)
	}
	if ch.overridable && !ch.readsTrustVariable && os.Getenv(EnvTrustedKeysName) != "" {
		warnNotRead(EnvTrustedKeysName)
	}
	if !ch.overridable {
		// No override (rule r6): each one set is named once, loudly, and
		// ignored.
		if len(o.Bases) > 0 {
			warnIgnored("the Bases option")
		}
		if len(settingsBases(os.Getenv(EnvBasesName))) > 0 {
			warnIgnored(EnvBasesName)
		}
		if len(o.TrustedKeys) > 0 || o.Operation != nil && o.Operation.trustFile != nil {
			warnIgnored("the TrustedKeys option")
		}
		if strings.TrimSpace(os.Getenv(EnvTrustedKeysName)) != "" {
			warnIgnored(EnvTrustedKeysName)
		}
		if o.AllowUnsigned {
			warnIgnored("the AllowUnsigned option")
		}
		if os.Getenv(EnvAllowUnsignedName) != "" {
			warnIgnored(EnvAllowUnsignedName)
		}
	}

	if ch.overridable {
		if ro.bases = o.Bases; len(ro.bases) == 0 {
			ro.bases = settingsBases(os.Getenv(EnvBasesName))
		}
	}
	if len(ro.bases) == 0 {
		ro.bases = slices.Clone(ch.bases)
	}
	setting := "the Token option"
	if ro.token = o.Token; ro.token == "" {
		ro.token, setting = os.Getenv(EnvTokenName), EnvTokenName
	}
	if err := checkToken(ro.token, setting); err != nil {
		return ro, err
	}
	// Every base, before anything is sent to any of them (§2, "Redirects and
	// credentials"), and from here on only as checkAddress gives it. What each of
	// them is comes before where the token may go: in a list that is cut at a
	// password's comma, a part that looks like a base is not named, because the
	// part after it is refused first.
	bases, err := checkAddresses(ro.bases)
	if err != nil {
		return ro, err
	}
	ro.bases = bases
	if ro.token != "" {
		for _, b := range ro.bases {
			if err := checkTokenAddress(b); err != nil {
				return ro, err
			}
		}
	}

	// An explicit cache is used through the contract's subroot: under the
	// dev channel <cache>/v2-dev, never <cache> itself, which a 1.x binding
	// uses as its whole layout (rule r5, a MUST).
	ro.cacheDir = o.CacheDir
	if ro.cacheDir == "" {
		ro.cacheDir = os.Getenv(EnvCacheName)
	}
	if ro.cacheDir != "" {
		if ch.subroot != "" {
			ro.cacheDir = filepath.Join(ro.cacheDir, ch.subroot)
		}
	} else {
		dir, err := expandCacheRoot(ch.rootLeaf)
		if err != nil {
			return ro, err
		}
		ro.cacheDir = dir
	}

	// A relative cache directory is the process cwd's at this call, resolved
	// here once so every path derived from it is absolute, as
	// docs/guides/fetch-v1.md section 9 says (public issue #541).
	abs, err := filepath.Abs(ro.cacheDir)
	if err != nil {
		return ro, fmt.Errorf("chtypes: resolving the cache directory %q: %w", ro.cacheDir, err)
	}
	ro.cacheDir = abs

	ro.systemDirs = o.SystemDirs
	if ro.systemDirs == nil {
		ro.systemDirs = append([]string(nil), ch.systemDirs...)
	}

	if err := ro.resolveTrust(o); err != nil {
		return ro, err
	}

	// The option alone: no environment variable allows an unsigned artifact.
	ro.allowUnsigned = ch.overridable && o.AllowUnsigned
	// CHTYPES_OFFLINE=1 is the environment twin of the Offline option (rule
	// r5/r6 prose, public issue #528): read once here, with the other
	// environment variables; the option, when set, is the same answer.
	ro.offline = o.Offline || os.Getenv(EnvOfflineName) == "1"
	ro.frozen = o.Frozen
	ro.lockWrite = o.LockWrite
	ro.update = o.Update
	if o.StrictCache != nil {
		ro.strict = *o.StrictCache
	} else {
		ro.strict = os.Getenv(EnvCacheStrictName) == "1"
	}
	ro.lockPath = o.LockPath
	if ro.lockPath == "" {
		ro.lockPath = LockDefaultFile
	}
	// The override is per call and forensic: it never lets a lock or an
	// update pin a revoked build (docs/guides/fetch-v1.md, "Build-level
	// revocation").
	ro.allowRevoked = o.AllowRevoked && !o.LockWrite && !o.Update
	ro.requireRevocationCheck = o.RequireRevocationCheck

	if o.Clock != nil {
		ro.clock = *o.Clock
	} else {
		ro.clock = DefaultClock()
	}
	ro.connectTimeout = time.Duration(ConnectTimeoutSeconds * float64(time.Second))
	ro.idleReadTimeout = time.Duration(IdleReadTimeoutSeconds * float64(time.Second))
	if o.ConnectTimeout > 0 {
		ro.connectTimeout = o.ConnectTimeout
	}
	if o.IdleReadTimeout > 0 {
		ro.idleReadTimeout = o.IdleReadTimeout
	}
	ro.hookBeforeIndexRename = o.HookBeforeIndexRename
	ro.onRequest = o.OnRequest
	return ro, nil
}

// searchDirs is the one root order (docs/guides/fetch-v1.md section 1): the
// user cache first, then each read-only system directory in order. Every
// lookup walks it, and the public CacheRoot and SearchDirs report it.
func (ro resolvedOptions) searchDirs() []string {
	return append([]string{ro.cacheDir}, ro.systemDirs...)
}

func expandCacheRoot(leaf string) (string, error) {
	base := os.Getenv("XDG_CACHE_HOME")
	if base == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", fmt.Errorf("chtypes: resolving the default cache directory: %w", err)
		}
		base = filepath.Join(home, ".cache")
	}
	return filepath.Join(base, "chtypes", leaf), nil
}

// hostPlatformKey maps runtime.GOOS/GOARCH onto a Platforms[] key.
func hostPlatformKey() (string, bool) {
	for _, p := range Platforms {
		if p.OS == runtime.GOOS && p.Architecture == runtime.GOARCH {
			return p.Key, true
		}
	}
	return "", false
}

// session is one call's shared state: the HTTP client and clock every
// network-touching helper in this package uses.
type session struct {
	client *client
	// ch is the contract this call resolved its options under: its alias
	// fingerprint decides whether a version request tries an alias first.
	ch *channel
	// hookBeforeIndexRename is test-only: it lets a conformance case
	// (index-race-reapply) simulate a concurrent cache writer completing
	// between this call's index.json read and its rename.
	hookBeforeIndexRename func()
	// dnsFailed is when a host first did not resolve in this call, and dnsWaits
	// how often the call has waited to try one again (overBases).
	dnsFailed time.Time
	dnsWaits  int
}

func newSession(ro resolvedOptions) *session {
	c := newClient(ro.clock, ro.connectTimeout, ro.idleReadTimeout, ro.token, ro.bases, ro.onRequest)
	c.revocation = ro.ch.revocation
	return &session{
		client:                c,
		ch:                    ro.ch,
		hookBeforeIndexRename: ro.hookBeforeIndexRename,
	}
}

// Ensure resolves req against the registry (unless offline), verifies its
// signature, unpacks and installs it, and returns a Resolved (§1.3). It may
// use the network unless opts.Offline.
//
// What was asked for is checked first, then every address, then the lock, and
// only then is the cache touched (§3, "Checked names").
func Ensure(ctx context.Context, req Request, opts *Options) (*Resolved, error) {
	platform, err := checkAsked(req.Spelling, req.Platform)
	if err != nil {
		return nil, err
	}
	ro, err := resolveOptions(opts)
	if err != nil {
		return nil, err
	}
	res, err := ensure(ctx, ro, req, platform)
	return res, cacheIOError(err, ro.cacheDir)
}

// checkAsked is the platform a call is for, "" being the host's own, once what the
// caller asked for is checked.
func checkAsked(spelling, platform string) (Platform, error) {
	if err := CheckSpelling(spelling); err != nil {
		return Platform{}, err
	}
	if platform == "" {
		var ok bool
		if platform, ok = hostPlatformKey(); !ok {
			return Platform{}, fmt.Errorf("chtypes: this host's platform is not one of v1's: %v", Platforms)
		}
	}
	return CheckPlatform(platform)
}

func ensure(ctx context.Context, ro resolvedOptions, req Request, platform Platform) (*Resolved, error) {
	if ro.offline {
		if ro.frozen {
			return resolveFrozenOffline(ro, req, platform)
		}
		return resolveOffline(ro, req, platform)
	}
	if ro.frozen || ro.update || ro.lockWrite {
		// A lock that cannot be used is refused before anything is asked for or
		// written. One that is not there yet is no fault of a call that writes it.
		if _, err := readLock(ro.lockPath); err != nil && (ro.frozen || !ro.lockWrite || !errors.Is(err, fs.ErrNotExist)) {
			return nil, err
		}
	}
	if ro.strict {
		// Strict: the cache is checked before anything is fetched into it.
		if _, err := probeRoots(ro); err != nil {
			return nil, err
		}
	}

	s := newSession(ro)
	l := newLayout(ro.cacheDir, false)
	if err := l.ensureSkeleton(); err != nil {
		return nil, err
	}

	if ro.frozen {
		resolved, err := s.ensureFrozen(ctx, ro, l, req, platform)
		if errors.Is(err, ErrArtifactMissing) {
			// Lost before its check, as in ensureOnline: once more, from the pin.
			resolved, err = s.ensureFrozen(ctx, ro, l, req, platform)
		}
		if err != nil {
			return nil, err
		}
		resolved.addWarnings(s.client.warnings)
		return resolved, nil
	}
	resolved, err := s.ensureOnline(ctx, ro, l, req, platform)
	if err != nil {
		return nil, err
	}
	if ro.update {
		// `update` re-resolves every locked request and rewrites the lock
		// from scratch — "it never merges a stale entry with a fresh one"
		// (§6) — in addition to resolving the current request above.
		w, err := s.updateLock(ctx, ro)
		if err != nil {
			return nil, err
		}
		resolved.Warnings = append(resolved.Warnings, w...)
	}
	resolved.addWarnings(s.client.warnings)
	return resolved, nil
}

// resolveOffline implements the offline branch of Ensure: --offline reads
// the cache only (§6), consulting unpacked/*/verified.json records first and
// falling back to verifying-and-unpacking a pre-seeded index.json entry that
// has none yet.
func resolveOffline(ro resolvedOptions, req Request, platform Platform) (*Resolved, error) {
	res, err := resolveInstalledInternal(ro, req, platform.Key)
	if err != nil {
		return nil, err
	}
	if res != nil {
		// Offline makes no request, so only a stored revocation can refuse it
		// (docs/guides/fetch-v1.md, "Build-level revocation").
		if err := checkInstalledStored(ro, res); err != nil {
			return nil, err
		}
		return res, nil
	}
	return nil, newError(CodeArtifactMissing, req.Spelling, platform.Key, "", nil,
		"%s", WithNotes(fmt.Sprintf("no installed artifact for %s/%s, and --offline forbids a network fetch", req.Spelling, platform.Key), missingNotes(ro)))
}

// pinLookup is what lookupByPin found under a lock pin's manifest digest.
type pinLookup struct {
	res      *Resolved  // the installed build the pin names, nil when none answers
	mismatch bool       // a trusted record there disagrees with the pin
	over     passedOver // the untrusted entries there, never used
}

// lookupByPin finds the installed build a lock pin names: an unpacked
// directory named by the pinned manifest digest, in the cache or a system
// directory, whose verified.json is for the requested platform and records
// exactly the pinned manifest, layer and bundle digests. One whose record names
// another manifest does not hold the pinned build. It touches no network and
// creates nothing.
//
// Trust is asked before the pin is compared, in every root searched: an entry
// this call does not trust is passed over whether or not it agrees with the pin,
// and whether or not the call allows unsigned artifacts. The first trusted entry
// that agrees with the pin answers.
func lookupByPin(ro resolvedOptions, req Request, platform Platform, pin LockPin) (pinLookup, error) {
	var found pinLookup
	warnings, err := probeRoots(ro)
	if err != nil {
		return found, err
	}
	for i, dir := range ro.searchDirs() {
		rec, udir, ok := readInstalledRecord(newLayout(dir, true), pin.Manifest)
		if !ok {
			continue
		}
		if !ro.trusts(rec.SignedBy) {
			found.over.note(rec.SignedBy)
			continue
		}
		if rec.Platform != platform.Key || rec.Digests.Layer != pin.Layer || rec.Digests.Bundle != pin.Bundle {
			found.mismatch = true
			continue
		}
		found.res = ro.serve(rec, udir, platform.Key, req.Spelling, "", true, rootSource(i, dir), warnings)
		break
	}
	return found, nil
}

// resolveFrozenOffline implements --frozen --offline: verify the installed
// build against the lock with zero network. A lock with no entry for the
// request, or a trusted installed record that does not match the pin, is
// CHTYPES_ARTIFACT_PINNED; an entry this call does not trust is
// CHTYPES_ARTIFACT_UNTRUSTED; a pinned build that is not installed is
// CHTYPES_ARTIFACT_MISSING.
func resolveFrozenOffline(ro resolvedOptions, req Request, platform Platform) (*Resolved, error) {
	ro = ro.pinned()
	lock, err := readLock(ro.lockPath)
	if err != nil {
		return nil, err
	}
	pin, ok := lock.Pin(req.Spelling, platform.Key)
	if !ok {
		return nil, newError(CodeArtifactPinned, req.Spelling, platform.Key, "", nil,
			"lock file %s names no entry for %s/%s; re-lock with `fetch --lock`", ro.lockPath, req.Spelling, platform.Key)
	}
	found, err := lookupByPin(ro, req, platform, pin)
	if err != nil {
		return nil, err
	}
	switch {
	case found.res != nil:
	case found.mismatch:
		return nil, newError(CodeArtifactPinned, req.Spelling, platform.Key, "", nil,
			"the installed build for %s/%s does not match the lock's pin %s (platform, manifest, layer or bundle digest differs)", req.Spelling, platform.Key, printableDigest(pin.Manifest))
	case found.over.any():
		return nil, found.over.refusal(req.Spelling, platform.Key)
	default:
		return nil, newError(CodeArtifactMissing, req.Spelling, platform.Key, "", nil,
			"%s", WithNotes(fmt.Sprintf("the build the lock pins (%s) is not installed for %s/%s, and --frozen --offline forbids a network fetch", printableDigest(pin.Manifest), req.Spelling, platform.Key), missingNotes(ro)))
	}
	if err := checkInstalledStored(ro, found.res); err != nil {
		return nil, err
	}
	return found.res, nil
}

// MissingNotes is what a CHTYPES_ARTIFACT_MISSING answer from the cache opts
// names adds to its message, each a complete sentence: the default mode's
// warning for every unusable root or unreadable entry, then the 0.x hint when
// the cache is a 0.x registry directory (docs/guides/fetch-v1.md §1 and
// "Upgrading from 0.x"; public issue #486). The registry's own MISSING adds
// the same notes as the offline fetch's, and the CLI's list and verify print
// them.
func MissingNotes(opts *Options) []string {
	ro, err := resolveSettings(opts)
	if err != nil {
		return nil
	}
	return missingNotes(ro)
}

func missingNotes(ro resolvedOptions) []string {
	ro.strict = false
	notes, _ := probeRoots(ro)
	if hint := zeroXHint(ro.cacheDir); hint != "" {
		notes = append(notes, hint)
	}
	return notes
}

// WithNotes appends notes, each a complete sentence, to a message.
func WithNotes(msg string, notes []string) string {
	if len(notes) == 0 {
		return msg
	}
	return msg + ". " + strings.Join(notes, " ")
}

// ensureOnline is Ensure's normal (non-frozen, non-offline) path: resolve
// the index, select the platform manifest, verify trust, unpack, install.
func (s *session) ensureOnline(ctx context.Context, ro resolvedOptions, l *layout, req Request, platform Platform) (*Resolved, error) {
	resolved, idx, err := s.resolveAndInstall(ctx, ro, l, req, platform)
	if errors.Is(err, ErrArtifactMissing) {
		// The installed-build check's: another process took away or replaced the
		// entry that was to answer. A fetch installs what is not installed, so it
		// starts over from the tag, once, with nothing of the lost entry: a second
		// loss is the call's error.
		resolved, idx, err = s.resolveAndInstall(ctx, ro, l, req, platform)
	}
	if err != nil {
		return nil, err
	}
	// The lock is written on every successful resolution, including one that
	// found the build already installed: `fetch --lock` records what the
	// registry resolves the request to, not whether this call downloaded it.
	if ro.lockWrite {
		// Asked again of the build in place: the install step reports the entry
		// it left on disk, which may be another installer's.
		if err := ro.checkLockable(resolved.SignedBy, req, platform); err != nil {
			return nil, err
		}
		w, err := s.writeLockForRequest(ctx, ro, l, idx, req, platform, resolved)
		if err != nil {
			return nil, err
		}
		resolved.Warnings = append(resolved.Warnings, w...)
	}
	return resolved, nil
}

func (s *session) resolveAndInstall(ctx context.Context, ro resolvedOptions, l *layout, req Request, platform Platform) (*Resolved, *ImageIndex, error) {
	idx, indexDigest, base, aliasAbsent, err := s.resolveIndex(ctx, ro.bases, req.Spelling)
	if err != nil {
		return nil, nil, err
	}
	desc, err := selectPlatformDescriptor(idx, platform.Key)
	if err != nil {
		return nil, nil, err
	}
	manifest, manifestBody, base2, err := s.fetchManifestByDigest(ctx, ro.bases, *desc)
	if err != nil {
		return nil, nil, err
	}
	if base2 != "" {
		base = base2
	}
	manifestDigest := digestOf(manifestBody)
	layerDesc := manifest.Layers[0]

	// Already installed under a signer this call trusts: a fetch landed on
	// this exact manifest digest before. Content at a given digest never
	// changes, so nothing further needs checking — this also satisfies "zero
	// layer requests" for the existing-install-noop case, since nothing past
	// this point runs. An install of another fingerprint's build, reached
	// through the tag because the registry has none at this SDK's own, is
	// never reported installed: it is refused before the cache is touched
	// (aheadOfRegistry; public issue #578). An untrusted entry is no install
	// yet: its signature is looked for below, as on a first install.
	if rec, dir, ok := readInstalledRecord(l, manifestDigest); ok && ro.trusts(rec.SignedBy) {
		if err := ro.ch.aheadOfRegistry(l, aliasAbsent, rec.Predicate, req.Spelling, platform.Key, ro.admits); err != nil {
			return nil, nil, err
		}
		res, err := s.answerInstalled(ctx, ro, l, req, platform, *desc, manifestBody, indexDigest, base, rec, dir, nil)
		return res, idx, err
	}

	stmt, listing, warnings, err := s.verifyManifestTrustListing(ctx, ro.bases, manifestDigest, layerDesc.Digest, platform, req.Spelling, ro.trustedKeys, ro.allowUnsigned, ro.unsignedHint())
	if err != nil {
		untrusted := subjectOfStatement(nil, manifestDigest, layerDesc.Digest, platform.Key, req.Spelling)
		if revoked := s.revokedUntrusted(ctx, ro, listing, untrusted, base); revoked != nil {
			return nil, nil, revoked
		}
		return nil, nil, err
	}

	// An SDK ahead of the registry (public issue #578): the alias for its own
	// fingerprint answered 404 on every base, and the tag's build is signed
	// for another. Refused from the signed statement, before the layer is
	// requested, so nothing is downloaded or installed.
	if stmt != nil {
		if err := checkSignedPredicateFields(stmt.Statement.Predicate, req.Spelling, platform, base); err != nil {
			return nil, nil, err
		}
		if err := ro.ch.aheadOfRegistry(l, aliasAbsent, stmt.Statement.Predicate, req.Spelling, platform.Key, ro.admits); err != nil {
			return nil, nil, err
		}
	}

	// No signature verified, the call allows unsigned artifacts, and the build
	// is installed already: the entry answers.
	if stmt == nil {
		if rec, dir, ok := readInstalledRecord(l, manifestDigest); ok {
			res, err := s.answerInstalled(ctx, ro, l, req, platform, *desc, manifestBody, indexDigest, base, rec, dir, warnings)
			return res, idx, err
		}
	}

	// A revocation of the candidate, signed or not, stored in a searched
	// directory or, with none there, from the trust listing just read (no extra
	// listing request), refuses it before the monotonic rule and before its
	// layer is requested: a revoked build is never downloaded. With the
	// override, it is installed, and a listed revocation stored beside it.
	var pending *found
	if ro.ch.revocation {
		sub := subjectOfStatement(stmt, manifestDigest, layerDesc.Digest, platform.Key, req.Spelling)
		var w []string
		var err error
		pending, w, err = ro.checkInstall(sub, base, func() (revocationOutcome, error) {
			return s.checkReadListing(ctx, ro, listing, sub, false)
		})
		if err != nil {
			return nil, nil, err
		}
		warnings = append(warnings, w...)
	}

	// The library's path, and the candidate's version and build, come from the
	// signed predicate or, with no verified signature, from the config blob,
	// which is read and checked against the request before the layer is
	// requested.
	libraryRelPath, unsignedConfig, lerr := s.libraryPathFor(ctx, ro.bases, manifest, stmt, platform, req.Spelling)
	if lerr != nil {
		return nil, nil, lerr
	}
	candidate, candidateSigner := unsignedConfig, ""
	if stmt != nil {
		candidate, candidateSigner = stmt.Statement.Predicate, stmt.KeyID
	}

	// Monotonicity (§6, "monotonic-warning"): "a HIGHER build is already
	// installed than what the live registry now offers; the existing
	// (newer) install is kept, with a warning." Only an install WITHIN the
	// request counts (§9; public issue #481), and only one at least as trusted
	// as the candidate. Checked as soon as the candidate's own version/build
	// are known, and before the layer is ever fetched — there is no point
	// downloading and unpacking bytes this call is about to discard.
	if res := keptNewer(l, ro, req, platform, manifestDigest, candidate, candidateSigner, indexDigest, base, warnings); res != nil {
		if err := ro.checkLockable(res.SignedBy, req, platform); err != nil {
			return nil, nil, err
		}
		// The candidate manifest is discarded, never installed, so no
		// blob and no index entry is written for it — only the
		// already-installed (newer) entry's own index entry, which is
		// already there, stays.
		if err := s.checkUsedInstalled(ctx, ro, res); err != nil {
			return nil, nil, err
		}
		return res, idx, nil
	}
	if err := ro.checkLockable(candidateSigner, req, platform); err != nil {
		return nil, nil, err
	}

	layerResult, layerBase, err := s.fetchAcrossBases(ctx, ro.bases, "blobs/"+string(layerDesc.Digest), notFoundRetryOnLast, requestOptions{maxBytes: MaxUnpackedBytes}.describedBy(layerDesc))
	if err != nil {
		return nil, nil, err
	}
	base = layerBase
	if verr := verifyDescriptor(layerResult.body, layerDesc); verr != nil {
		return nil, nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, layerResult.url, verr, "layer: %v", verr)
	}
	resolved, another, err := s.installManifest(ro, l, req, platform, manifestDigest, *desc, manifestBody, layerDesc, layerResult.body, stmt, libraryRelPath, unsignedConfig, indexDigest, base, warnings)
	if err != nil {
		return nil, nil, err
	}
	storePending(ro, resolved, pending)
	if another {
		// A build used without a download of this call's is checked as one.
		if err := s.checkUsedInstalled(ctx, ro, resolved); err != nil {
			return nil, nil, err
		}
	}
	return resolved, idx, nil
}

// answerInstalled answers with the build the registry resolves the request to,
// when it is installed already: the entry at dir, recorded by rec. A NEWER
// build within the request, installed beside it, is still the answer (the
// monotonic rule, §9).
func (s *session) answerInstalled(ctx context.Context, ro resolvedOptions, l *layout, req Request, platform Platform, desc Descriptor, manifestBody []byte, indexDigest Digest, base string, rec *verifiedRecord, dir string, warnings []string) (*Resolved, error) {
	candidate := map[string]any{"clickhouse_version": rec.Version, "build": rec.Build}
	res := keptNewer(l, ro, req, platform, desc.Digest, candidate, rec.SignedBy, indexDigest, base, warnings)
	if res == nil {
		res = ro.serve(rec, dir, platform.Key, req.Spelling, indexDigest, true, base, warnings)
	}
	if err := ro.checkLockable(res.SignedBy, req, platform); err != nil {
		return nil, err
	}
	if err := l.writeBlob(desc.Digest, manifestBody); err != nil {
		return nil, err
	}
	if err := l.addIndexEntry(desc, s.hookBeforeIndexRename); err != nil {
		return nil, err
	}
	// A build used without a download is checked for a revocation, or its kept
	// answer is taken (docs/guides/fetch-v1.md, "Build-level revocation").
	if err := s.checkUsedInstalled(ctx, ro, res); err != nil {
		return nil, err
	}
	return res, nil
}

// checkUsedInstalled is the installed-build check of a build an ensure answers
// with no download; its warnings join res's.
func (s *session) checkUsedInstalled(ctx context.Context, ro resolvedOptions, res *Resolved) error {
	w, err := s.checkInstalled(ctx, ro, res)
	res.addWarnings(w)
	var fe *FetchError
	if err != nil && !errors.As(err, &fe) {
		// The check's own error is ctx's, bare; a fetch's has the shape of every
		// other canceled one.
		if ended := revocationUnread(ctx, subjectOf(ro, res)); ended != nil {
			return ended
		}
	}
	return err
}

// addWarnings appends those of warnings r does not carry yet: a call that
// judged its own candidate and then the entry it found in place may have the
// same to say of both.
func (r *Resolved) addWarnings(warnings []string) {
	for _, w := range warnings {
		if !slices.Contains(r.Warnings, w) {
			r.Warnings = append(r.Warnings, w)
		}
	}
}

// storePending stores the revocation an override let a call install past, in
// the entry it installed.
func storePending(ro resolvedOptions, res *Resolved, pending *found) {
	if pending != nil && res != nil && underDir(ro.cacheDir, res.Dir) {
		_ = writeRevocationRecord(res.Dir, pending.bundle)
	}
}

// installManifest unpacks layerBody and installs it under l, returning the
// Resolved value (§1.3's guarantees) of the entry that is in place afterwards.
// another reports that this entry is not the one written here but another
// installer's, kept by the install step or put there since: what this call
// learned of its own candidate says nothing of that one, so the caller makes
// the installed-build revocation check of it.
func (s *session) installManifest(ro resolvedOptions, l *layout, req Request, platform Platform, manifestDigest Digest, desc Descriptor, manifestBody []byte, layerDesc Descriptor, layerBody []byte, stmt *verifiedStatement, libraryRelPath string, unsignedConfig map[string]any, indexDigest Digest, base string, warnings []string) (res *Resolved, another bool, err error) {
	if err := l.writeBlob(desc.Digest, manifestBody); err != nil {
		return nil, false, err
	}
	if err := l.writeBlob(layerDesc.Digest, layerBody); err != nil {
		return nil, false, err
	}
	if err := l.addIndexEntry(desc, s.hookBeforeIndexRename); err != nil {
		return nil, false, err
	}

	unpackParent := filepath.Join(l.dir, UnpackedDirName())
	if err := os.MkdirAll(unpackParent, dirMode); err != nil {
		return nil, false, err
	}
	unpackWhat := whatSignedPredicate
	if stmt == nil {
		unpackWhat = whatConfigBlob
	}
	up, err := unpackLibraryFor(layerBody, unpackParent, libraryRelPath, unpackWhat)
	if err != nil {
		return nil, false, err
	}

	var predicate map[string]any
	var signedBy string
	var version, channel, build string
	switch {
	case stmt != nil:
		predicate = stmt.Statement.Predicate
		signedBy = stmt.KeyID
	case unsignedConfig != nil:
		// The call allows unsigned artifacts: no predicate was ever verified, so the
		// only source of these fields is the manifest's own config blob
		// (layout-v2 spec §4.1, value-equal to the predicate by
		// definition — there is nothing to cross-check it against here).
		predicate = unsignedConfig
	}
	if predicate != nil {
		version, _ = predicate["clickhouse_version"].(string)
		channel, _ = predicate["channel"].(string)
		build, _ = predicate["build"].(string)
	}
	what := whatConfigBlob
	if stmt != nil {
		what = whatSignedPredicate
	}
	if got, want := up.librarySHA256, stringPredicate(predicate, "library_sha256"); got != want {
		_ = os.RemoveAll(up.dir)
		return nil, false, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, base, nil,
			"library sha256 %s disagreed with the %s's %s", got, what, printableOf(what, "library_sha256", want))
	}
	if got, want := up.librarySize, intPredicate(predicate, "library_bytes"); got != want {
		_ = os.RemoveAll(up.dir)
		return nil, false, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, base, nil,
			"library size %d disagreed with the %s's %d", got, what, want)
	}

	rec := verifiedRecord{
		Schema:        active().recordSchema,
		Platform:      platform.Key,
		Version:       version,
		Channel:       channel,
		Build:         build,
		LibraryPath:   up.libraryPath,
		LibrarySHA256: up.librarySHA256,
		LibraryBytes:  up.librarySize,
		SignedBy:      signedBy,
		Predicate:     predicate,
	}
	var bundleDigest, bundleManifestDigest Digest
	if stmt != nil {
		bundleDigest = stmt.BundleDigest
		bundleManifestDigest = stmt.BundleManifestDigest
	}
	rec.Digests = Digests{Index: indexDigest, Manifest: desc.Digest, Layer: layerDesc.Digest, Bundle: bundleDigest, BundleManifest: bundleManifestDigest}

	// Another installer, with a trust list of its own, may have put its entry
	// there since: this call answers with what is on disk, under its own.
	onDisk, kept, err := l.installUntilUsable(manifestDigest, up.dir, rec, ro.atLeastAsTrusted, ro.admits, func() (*unpackResult, error) {
		return unpackLibraryFor(layerBody, unpackParent, libraryRelPath, unpackWhat)
	})
	if err != nil {
		return nil, false, err
	}
	another = kept || !sameRecord(onDisk.rec, rec)
	return ro.serve(&onDisk.rec, onDisk.dir, platform.Key, req.Spelling, indexDigest, false, base, warnings), another, nil
}

func recordToResolved(rec *verifiedRecord, dir, platform, request string, indexDigest Digest, already bool, source string, warnings []string) *Resolved {
	digests := rec.Digests
	if indexDigest != "" {
		digests.Index = indexDigest
	}
	return &Resolved{
		ABIGeneration:    active().abi,
		Platform:         platform,
		Request:          request,
		Version:          rec.Version,
		Channel:          rec.Channel,
		Build:            rec.Build,
		LibraryPath:      filepath.Join(dir, filepath.FromSlash(rec.LibraryPath)),
		Dir:              dir,
		Digests:          digests,
		Predicate:        rec.Predicate,
		SignedBy:         rec.SignedBy,
		Source:           source,
		AlreadyInstalled: already,
		Warnings:         warnings,
	}
}

func stringPredicate(p map[string]any, key string) string {
	v, _ := p[key].(string)
	return v
}

func intPredicate(p map[string]any, key string) int64 {
	v, ok := p[key].(float64)
	if !ok {
		return 0
	}
	return int64(v)
}

func predicateLibraryPath(stmt *verifiedStatement) (string, bool) {
	if stmt == nil {
		return "", false
	}
	v, ok := stmt.Statement.Predicate["library"].(string)
	return v, ok
}

// libraryPathFor returns the library's path within the tarball: the signed
// predicate's own "library" field, or, when no signature was verified, the
// config blob's, read and checked against the request (unsignedConfig). The
// second result is the config blob as the record keeps it, nil when signed.
func (s *session) libraryPathFor(ctx context.Context, bases []string, manifest *ImageManifest, stmt *verifiedStatement, platform Platform, request string) (path string, unsignedCfg map[string]any, err error) {
	if stmt != nil {
		p, _ := predicateLibraryPath(stmt)
		return p, nil, nil
	}
	cfg, p, err := s.unsignedConfig(ctx, bases, manifest, platform, request)
	if err != nil {
		return "", nil, err
	}
	return p, cfg, nil
}

// keptNewer is the monotonic rule's answer: the newer install kept over the
// candidate the registry resolved to (newerAlreadyInstalled), with the
// monotonic warning, or nil when the candidate stands. candidate holds the
// candidate's clickhouse_version and build, candidateSigner the key it is
// signed by, "" when no signature verified.
func keptNewer(l *layout, ro resolvedOptions, req Request, platform Platform, manifest Digest, candidate map[string]any, candidateSigner string, indexDigest Digest, base string, warnings []string) *Resolved {
	version, build := stringPredicate(candidate, "clickhouse_version"), stringPredicate(candidate, "build")
	existing, found := newerAlreadyInstalled(l, ro, platform.Key, req.Spelling, manifest, version, build, candidateSigner)
	if !found {
		return nil
	}
	return ro.serve(&existing.rec, existing.dir, platform.Key, req.Spelling, indexDigest, true, base,
		append(slices.Clone(warnings), monotonicWarning(existing, candidateSigner, version, build)))
}

// newerAlreadyInstalled returns an installed entry in l, other than
// excludeManifest, for platformKey that lies WITHIN request, whose
// (version, build) is strictly newer than (version, build), and which is at
// least as trusted as a candidate signed by candidateSigner — the
// monotonic-warning check (§6, §9): "a HIGHER build is already installed than
// what the live registry now offers; the existing (newer) install is kept,
// with a warning." Of several it is the newest trusted one, else the newest
// untrusted one. The returned entry is the existing (newer) install itself, so
// the caller can return it in place of whatever the registry just resolved.
//
// An install says which version and build it is, and only a trusted signature
// vouches for that: so over a trusted candidate only trusted installs count,
// whatever the call allows. Over an unsigned candidate, which only a call that
// allows unsigned artifacts has, every install counts; allowing an unsigned
// build never prefers one.
//
// The check is scoped to the request (public issue #481): an install of
// another line never answers a line request, and an exact request is
// answered only by that exact version, so for it only a newer BUILD of the
// same version counts. A request that is not a version spelling (an
// arbitrary tag) names no range, so nothing is kept for it.
//
// Under the dev channel only an install of its own fingerprint counts
// (channel.visible): a newer build of another fingerprint, installed by
// another dev SDK, is never kept over this one's own.
func newerAlreadyInstalled(l *layout, ro resolvedOptions, platformKey, request string, excludeManifest Digest, version, build, candidateSigner string) (*installedEntry, bool) {
	if !spellingRegex.MatchString(request) {
		return nil, false
	}
	entries, err := listUnpacked(l.dir)
	if err != nil {
		return nil, false
	}
	newer := slices.DeleteFunc(matching(entries, platformKey, request, ro.ch), func(e installedEntry) bool {
		return e.rec.Digests.Manifest == excludeManifest || !newerThan(e.rec.Version, e.rec.Build, version, build) ||
			!ro.atLeastAsTrusted(e.rec.SignedBy, candidateSigner)
	})
	trusted, untrusted := ro.splitByTrust(newer)
	if best, ok := newestMatching(trusted, platformKey, request, ro.ch); ok {
		return best, true
	}
	return newestMatching(untrusted, platformKey, request, ro.ch)
}

// monotonicWarning is the warning a kept newer install carries. offeredBy is
// the key the offered build is signed by, "" when no signature verified.
func monotonicWarning(existing *installedEntry, offeredBy, offeredVersion, offeredBuild string) string {
	what := func(signer string) string {
		if signer == "" {
			return whatConfigBlob
		}
		return whatSignedPredicate
	}
	return fmt.Sprintf(
		"chtypes: a newer build is already installed locally (%s build %s, monotonic check) than the registry just resolved (%s build %s) — keeping the existing install",
		existing.rec.Version, printableOf(what(existing.rec.SignedBy), "build", existing.rec.Build),
		printableOf(what(offeredBy), "clickhouse_version", offeredVersion), printableOf(what(offeredBy), "build", offeredBuild))
}

// newerThan reports whether (version, build) a is strictly newer than b:
// a higher version, or the same version with a higher build (builds compare
// as the fixed-width strings they are).
func newerThan(aVersion, aBuild, bVersion, bBuild string) bool {
	if aVersion == bVersion {
		return aBuild > bBuild
	}
	return versionLess(bVersion, aVersion)
}

// SatisfiesRequest reports whether a library whose own clickhouse_version is
// version answers request: equal to an exact (four-part) request, or within
// a floating one. A request that is not a version spelling (an arbitrary tag)
// names no version, so it constrains nothing and this returns true. The
// loader's caller uses it to refuse a library outside its request, whatever
// the cache did (public issue #481).
func SatisfiesRequest(request, version string) bool {
	if !spellingRegex.MatchString(request) {
		return true
	}
	return versionWithin(request, version)
}

// readInstalledRecord reads the verified.json record for manifestDigest from
// l, if present. A record that names another manifest is that build's, not this
// one's, and does not count as present.
func readInstalledRecord(l *layout, manifestDigest Digest) (*verifiedRecord, string, bool) {
	dir := l.unpackedDir(manifestDigest)
	rec, err := readVerifiedRecord(dir)
	if err != nil || rec.Digests.Manifest != manifestDigest {
		return nil, "", false
	}
	return rec, dir, true
}

// rootSource is Resolved.Source for a record read from the i-th search root:
// the user cache first, then each read-only system directory.
func rootSource(i int, dir string) string {
	if i == 0 {
		return "cache"
	}
	return "system:" + dir
}

// resolveInstalledInternal implements both ResolveInstalled and the offline
// branch of Ensure, never touching the network. It reads the records of the
// user cache, then of each read-only system directory in order, and answers
// with the newest (version, build) among every trusted record that satisfies
// the request; a tie goes to the earlier root (docs/guides/fetch-v1.md §1, one
// root order; public issue #486). Only when no root holds such a record does
// it install a pre-seeded index.json entry, whose signature it verifies, from
// local blobs, trying the roots in the same order. Only when there is none
// either does a call that allows unsigned artifacts get the newest untrusted
// record, with the unsigned warning; any other call, when that is all there
// is, gets CHTYPES_ARTIFACT_UNTRUSTED. Nothing is created unless a pre-seeded
// install begins.
func resolveInstalledInternal(ro resolvedOptions, req Request, platformKey string) (*Resolved, error) {
	warnings, err := probeRoots(ro)
	if err != nil {
		return nil, err
	}
	cacheLayout := newLayout(ro.cacheDir, false)
	dirs := ro.searchDirs()
	var bestTrusted, bestUntrusted newestAcrossRoots
	var over passedOver
	for i, dir := range dirs {
		entries, err := listUnpacked(dir)
		if err != nil {
			continue
		}
		trusted, untrusted := ro.splitByTrust(entries)
		if cand, ok := newestMatching(trusted, platformKey, req.Spelling, ro.ch); ok {
			bestTrusted.offer(cand, rootSource(i, dir))
		}
		if cand, ok := newestMatching(untrusted, platformKey, req.Spelling, ro.ch); ok {
			bestUntrusted.offer(cand, rootSource(i, dir))
		}
		for _, e := range matching(untrusted, platformKey, req.Spelling, ro.ch) {
			over.note(e.rec.SignedBy)
		}
	}
	if best := bestTrusted.entry; best != nil {
		return ro.serve(&best.rec, best.dir, platformKey, req.Spelling, "", true, bestTrusted.source, warnings), nil
	}
	for i, dir := range dirs {
		// A pre-seeded index.json entry with no trusted verified.json yet:
		// verify and unpack it now, entirely from local blobs (§1). A
		// read-only system directory is only ever read here — the result
		// lands in the user's own (writable) cache, never back into the
		// system dir.
		readOnly := i > 0
		l := newLayout(dir, readOnly)
		dst := l
		source := "cache (pre-seeded)"
		if readOnly {
			dst = cacheLayout
			source = "system:" + dir + " (pre-seeded, installed into the cache)"
		}
		if res, err := verifyPreseededEntry(l, dst, ro, req, platformKey, source); cannotVerify(err) {
			return nil, err
		} else if err == nil && res != nil {
			res.Warnings = append(warnings, res.Warnings...)
			return res, nil
		}
	}
	if best := bestUntrusted.entry; best != nil && ro.allowUnsigned {
		return ro.serve(&best.rec, best.dir, platformKey, req.Spelling, "", true, bestUntrusted.source, warnings), nil
	}
	if over.any() {
		return nil, over.refusal(req.Spelling, platformKey)
	}
	return nil, nil
}

// newestAcrossRoots keeps the newest entry offered to it; a tie stays with the
// one offered first.
type newestAcrossRoots struct {
	entry  *installedEntry
	source string
}

func (n *newestAcrossRoots) offer(e *installedEntry, source string) {
	if n.entry == nil || newerThan(e.rec.Version, e.rec.Build, n.entry.rec.Version, n.entry.rec.Build) {
		n.entry, n.source = e, source
	}
}

// ResolveInstalled implements the seam's resolve_installed: never touches
// the network.
func ResolveInstalled(req Request, platform string, opts *Options) (*Resolved, error) {
	plat, err := checkAsked(req.Spelling, platform)
	if err != nil {
		return nil, err
	}
	ro, err := resolveOptions(opts)
	if err != nil {
		return nil, err
	}
	return resolveInstalledInternal(ro, req, plat.Key)
}

// NothingInstalled is what `fetch --all --offline` answers for a platform the
// cache opts name holds no readable record for: CHTYPES_ARTIFACT_MISSING, with
// the notes every such answer carries (MissingNotes), so a cache that cannot
// be read does not look like an empty one.
func NothingInstalled(opts *Options, platform string) error {
	return newError(CodeArtifactMissing, "", platform, "", nil,
		"%s", WithNotes(fmt.Sprintf("no build is installed for %s; offline", platform), MissingNotes(opts)))
}

// ListInstalled implements the seam's list_installed.
func ListInstalled(opts *Options) ([]Resolved, error) {
	ro, err := resolveSettings(opts)
	if err != nil {
		return nil, err
	}
	warnings, err := probeRoots(ro)
	if err != nil {
		return nil, err
	}
	dirs := ro.searchDirs()
	var out []Resolved
	for i, dir := range dirs {
		readOnly := i > 0
		entries, err := listUnpacked(dir)
		if err != nil {
			continue
		}
		source := "cache"
		if readOnly {
			source = "system:" + dir
		}
		for _, e := range entries {
			out = append(out, *recordToResolved(&e.rec, e.dir, e.rec.Platform, e.rec.Version, "", true, source, warnings))
		}
	}
	return out, nil
}

// VerifyInstalled implements the seam's verify_installed: re-hash every
// installed library against its own recorded digests.
func VerifyInstalled(opts *Options) ([]VerifyResult, error) {
	ro, err := resolveOptions(opts)
	if err != nil {
		return nil, err
	}
	if _, err := probeRoots(ro); err != nil {
		return nil, err
	}
	dirs := ro.searchDirs()
	var out []VerifyResult
	for _, dir := range dirs {
		entries, err := listUnpacked(dir)
		if err != nil {
			continue
		}
		for _, e := range entries {
			r := verifyOne(e)
			if ro.ch.revocation {
				if err := reportStoredRevocation(ro, e, &r); err != nil {
					return nil, err
				}
			}
			out = append(out, r)
		}
	}
	return out, nil
}

// reportStoredRevocation reports e's stored revocation on r, when one verifies
// (storedRevocation). The error is that no signature can be checked at all
// (cannotVerify).
func reportStoredRevocation(ro resolvedOptions, e installedEntry, r *VerifyResult) error {
	sub := subjectOf(ro, recordToResolved(&e.rec, e.dir, e.rec.Platform, e.rec.Version, "", true, "", nil))
	stored, _, err := ro.storedRevocation(sub)
	switch {
	case cannotVerify(err):
		return err
	case err != nil:
		r.OK, r.Detail = false, err.Error()
	case stored != nil:
		r.Revocation = stored.rev
		r.Detail = revokedText(sub, stored)
	}
	return nil
}

func verifyOne(e installedEntry) VerifyResult {
	libPath := filepath.Join(e.dir, filepath.FromSlash(e.rec.LibraryPath))
	b, err := os.ReadFile(libPath)
	if err != nil {
		return VerifyResult{Platform: e.rec.Platform, Version: e.rec.Version, Dir: e.dir, OK: false, Detail: err.Error()}
	}
	got := digestOf(b)
	want := stringPredicate(e.rec.Predicate, "library_sha256")
	if want != "" && got.Hex() != want {
		return VerifyResult{Platform: e.rec.Platform, Version: e.rec.Version, Dir: e.dir, OK: false,
			Detail: fmt.Sprintf("library sha256 %s does not match the recorded %s", got.Hex(), printableSigned("library_sha256", want))}
	}
	return VerifyResult{Platform: e.rec.Platform, Version: e.rec.Version, Dir: e.dir, OK: true}
}

// verifyPreseededEntry is best-effort local verification of a pre-seeded
// index.json entry (one with no unpacked/ directory yet): it has no
// registry referrers API to call, so it scans the layout's own index.json
// for a bundle-artifactType entry and treats that as the manifest's
// referrer, exactly what `oras copy -r --to-oci-layout` is expected to have
// pulled alongside the subject manifest.
// verifyPreseededEntry scans srcLayout's index.json for a platform-matching
// entry with no trusted verified.json yet, and verifies and unpacks it
// entirely from srcLayout's own local blobs. The result (the unpacked library and its
// verified.json record) is written into dstLayout, which must be writable —
// srcLayout itself is only ever read from, so this is safe to call with a
// read-only system directory as the source and the user cache as the
// destination (§1 of the guide: "read-only system directories … never
// written to"). For the user cache itself, src and dst are the same layout.
func verifyPreseededEntry(srcLayout, dstLayout *layout, ro resolvedOptions, req Request, platformKey, source string) (*Resolved, error) {
	platform, ok := platformByKey(platformKey)
	if !ok {
		return nil, nil
	}
	// Pass 1: the entries that are still pre-seeded, each with its manifest
	// read and checked against its descriptor. No layer is read here.
	type candidate struct {
		desc, layer Descriptor
	}
	var candidates []candidate
	candidateLayers := map[Digest]bool{}
	for _, desc := range srcLayout.readIndexEntries() {
		if desc.Platform == nil || desc.Platform.OS != platform.OS || desc.Platform.Architecture != platform.Architecture {
			continue
		}
		// Pre-seeded means no unpacked/ directory with a record a reader
		// accepts (§6) and this call trusts. An entry that already has one was
		// read, and passed over, by the record lookup before this scan, so it
		// is excluded here without reading a blob. An unreadable record counts
		// as none, and so does one this call does not trust: the build's own
		// signature, if it is among the blobs, still answers.
		if trustedInstall(ro, srcLayout, desc.Digest) || (dstLayout != srcLayout && trustedInstall(ro, dstLayout, desc.Digest)) {
			continue
		}
		manifestBody, ok := srcLayout.readBlob(desc.Digest)
		if !ok {
			continue
		}
		if verr := verifyDescriptor(manifestBody, desc); verr != nil {
			continue
		}
		var m ImageManifest
		if uerr := strictUnmarshal(manifestBody, &m); uerr != nil || len(m.Layers) != 1 {
			continue
		}
		candidates = append(candidates, candidate{desc: desc, layer: m.Layers[0]})
		candidateLayers[m.Layers[0].Digest] = true
	}
	if len(candidates) == 0 {
		return nil, nil
	}
	// The layout's bundle referrers, read once per lookup rather than once
	// per entry, and never by reading a candidate's layer (public issue #690).
	refs := srcLayout.bundleReferrers(candidateLayers)
	// Pass 2, in index order: the signed statement rules a candidate in or
	// out before its layer is read. Its subject must be the layer digest the
	// manifest (checked against its descriptor above) names, so the layer is
	// read and hashed only for the candidate about to be installed.
	for _, c := range candidates {
		desc, layerDesc := c.desc, c.layer
		manifestDigest := desc.Digest
		stmt, err := verifyLocalBundle(srcLayout, refs[manifestDigest], ro.trustedKeys, layerDesc.Digest, &platform, req.Spelling)
		if err != nil {
			return nil, err
		}
		if stmt == nil {
			continue
		}
		if !ro.ch.visible(stmt.Statement.Predicate) {
			continue // another fingerprint's build: neither the answer nor installed by this lookup
		}
		layerBody, ok := srcLayout.readBlob(layerDesc.Digest)
		if !ok {
			continue
		}
		if verr := verifyDescriptor(layerBody, layerDesc); verr != nil {
			continue
		}
		libraryRelPath, _ := predicateLibraryPath(stmt)
		// The install begins here, and only here is anything created: a
		// lookup that finds nothing to install leaves the cache untouched
		// (docs/guides/fetch-v1.md §6; public issue #486).
		if dstLayout != srcLayout {
			if err := dstLayout.ensureSkeleton(); err != nil {
				continue
			}
		}
		if err := os.MkdirAll(filepath.Join(dstLayout.dir, UnpackedDirName()), dirMode); err != nil {
			continue
		}
		up, err := unpackLibrary(layerBody, filepath.Join(dstLayout.dir, UnpackedDirName()), libraryRelPath)
		if err != nil {
			continue
		}
		rec := verifiedRecord{
			Schema:        active().recordSchema,
			Platform:      platform.Key,
			Version:       stringPredicate(stmt.Statement.Predicate, "clickhouse_version"),
			Channel:       stringPredicate(stmt.Statement.Predicate, "channel"),
			Build:         stringPredicate(stmt.Statement.Predicate, "build"),
			LibraryPath:   up.libraryPath,
			LibrarySHA256: up.librarySHA256,
			LibraryBytes:  up.librarySize,
			SignedBy:      stmt.KeyID,
			Predicate:     stmt.Statement.Predicate,
			Digests: Digests{
				Manifest:       desc.Digest,
				Layer:          layerDesc.Digest,
				Bundle:         stmt.BundleDigest,
				BundleManifest: stmt.BundleManifestDigest,
			},
		}
		onDisk, _, werr := dstLayout.installUntilUsable(manifestDigest, up.dir, rec, ro.atLeastAsTrusted, ro.trusts, func() (*unpackResult, error) {
			return unpackLibrary(layerBody, filepath.Join(dstLayout.dir, UnpackedDirName()), libraryRelPath)
		})
		if werr != nil {
			continue
		}
		return ro.serve(&onDisk.rec, onDisk.dir, platform.Key, req.Spelling, "", true, source, nil), nil
	}
	return nil, nil
}

// trustedInstall reports whether l holds an installed entry of manifest this
// call trusts.
func trustedInstall(ro resolvedOptions, l *layout, manifest Digest) bool {
	rec, _, ok := readInstalledRecord(l, manifest)
	return ok && ro.trusts(rec.SignedBy)
}

// installPreseededByDigest verifies and unpacks ONE pre-seeded index.json
// entry identified by its own manifest digest, entirely from l's local
// blobs, regardless of platform or any particular request. This is not part
// of the seam; it exists for test setup — a conformance cache fixture names
// manifest digests, in its own installed.json, that must already be
// installed (not merely present) before a case's clock starts
// (docs/guides/fetch-v1.md §10, "Cache fixtures and installed.json").
func installPreseededByDigest(l *layout, manifestDigest Digest, trustedKeys []trustedKey) error {
	entries := l.readIndexEntries()
	var target *Descriptor
	for i := range entries {
		if entries[i].Digest == manifestDigest {
			target = &entries[i]
			break
		}
	}
	if target == nil {
		return fmt.Errorf("chtypes: installed.json names %s, which is not in index.json", manifestDigest)
	}
	manifestBody, ok := l.readBlob(target.Digest)
	if !ok {
		return fmt.Errorf("chtypes: manifest blob %s is missing", target.Digest)
	}
	if verr := verifyDescriptor(manifestBody, *target); verr != nil {
		return verr
	}
	var m ImageManifest
	if uerr := strictUnmarshal(manifestBody, &m); uerr != nil {
		return uerr
	}
	if len(m.Layers) != 1 {
		return fmt.Errorf("chtypes: manifest %s carries %d layers, expected 1", target.Digest, len(m.Layers))
	}
	layerDesc := m.Layers[0]
	layerBody, ok := l.readBlob(layerDesc.Digest)
	if !ok {
		return fmt.Errorf("chtypes: layer blob %s is missing", layerDesc.Digest)
	}
	if verr := verifyDescriptor(layerBody, layerDesc); verr != nil {
		return verr
	}
	var platformKey string
	if target.Platform != nil {
		platformKey = target.Platform.key()
	}
	stmt, err := findLocalBundle(l, trustedKeys, target.Digest, layerDesc.Digest, nil, "")
	if err != nil {
		return err
	}
	if stmt == nil {
		return fmt.Errorf("chtypes: no local referrer verifies manifest %s", target.Digest)
	}
	libraryRelPath, _ := predicateLibraryPath(stmt)
	if err := os.MkdirAll(filepath.Join(l.dir, UnpackedDirName()), dirMode); err != nil {
		return err
	}
	up, err := unpackLibrary(layerBody, filepath.Join(l.dir, UnpackedDirName()), libraryRelPath)
	if err != nil {
		return err
	}
	rec := verifiedRecord{
		Schema:        active().recordSchema,
		Platform:      platformKey,
		Version:       stringPredicate(stmt.Statement.Predicate, "clickhouse_version"),
		Channel:       stringPredicate(stmt.Statement.Predicate, "channel"),
		Build:         stringPredicate(stmt.Statement.Predicate, "build"),
		LibraryPath:   up.libraryPath,
		LibrarySHA256: up.librarySHA256,
		LibraryBytes:  up.librarySize,
		SignedBy:      stmt.KeyID,
		Predicate:     stmt.Statement.Predicate,
		Digests: Digests{
			Manifest:       target.Digest,
			Layer:          layerDesc.Digest,
			Bundle:         stmt.BundleDigest,
			BundleManifest: stmt.BundleManifestDigest,
		},
	}
	_, _, werr := l.writeVerifiedRecord(manifestDigest, up.dir, rec, resolvedOptions{trustedKeys: trustedKeys}.atLeastAsTrusted)
	return werr
}

// findLocalBundle finds, among l's own blobs, a bundle-artifactType
// referrer of manifestDigest that verifies its layer's statement, entirely
// from local blobs. platform nil skips the platform/version check (§4's
// validateStatement), for installing a pre-seeded entry by its own digest
// rather than against a live request.
func findLocalBundle(l *layout, trustedKeys []trustedKey, manifestDigest, layerDigest Digest, platform *Platform, request string) (*verifiedStatement, error) {
	return verifyLocalBundle(l, l.bundleReferrers(map[Digest]bool{layerDigest: true})[manifestDigest], trustedKeys, layerDigest, platform, request)
}

// localReferrer is one bundle-artifactType referrer manifest found among a
// layout's blobs, already parsed.
type localReferrer struct {
	digest   Digest
	manifest ImageManifest
}

// bundleReferrers maps each subject manifest digest to the
// bundle-artifactType referrer manifests among l's blobs that name it, in
// blob-listing order. A referrer manifest need not be listed in index.json
// (listAllBlobDigests), so every blob that could be one is read, once. A
// digest in layers (the caller's candidate layers) and a blob larger than
// limits.manifest_bytes, which cannot be a manifest, are never read, so no
// layer is read here (public issue #690).
func (l *layout) bundleReferrers(layers map[Digest]bool) map[Digest][]localReferrer {
	out := map[Digest][]localReferrer{}
	for _, blobDigest := range l.listAllBlobDigests() {
		if layers[blobDigest] {
			continue
		}
		info, err := os.Stat(l.blobPath(blobDigest))
		if err != nil || info.Size() > ManifestMaxBytes {
			continue
		}
		refBody, ok := l.readBlob(blobDigest)
		if !ok {
			continue
		}
		var refManifest ImageManifest
		if uerr := strictUnmarshal(refBody, &refManifest); uerr != nil {
			continue
		}
		if refManifest.ArtifactType != MediaTypeBundle || refManifest.Subject == nil {
			continue
		}
		subject := refManifest.Subject.Digest
		out[subject] = append(out[subject], localReferrer{digest: blobDigest, manifest: refManifest})
	}
	return out
}

// verifyLocalBundle returns the first of refs whose one layer, of the bundle
// media type, is a bundle that verifies under trustedKeys and whose statement
// validates against layerDigest (and against platform and request, when
// platform is not nil), or nil when none does. The error is that no signature
// can be checked at all (cannotVerify).
func verifyLocalBundle(l *layout, refs []localReferrer, trustedKeys []trustedKey, layerDigest Digest, platform *Platform, request string) (*verifiedStatement, error) {
	for _, ref := range refs {
		if len(ref.manifest.Layers) != 1 || ref.manifest.Layers[0].MediaType != MediaTypeBundle {
			continue
		}
		bundleBody, ok := l.readBlob(ref.manifest.Layers[0].Digest)
		if !ok {
			continue
		}
		vr, verr := verifyBundle(bundleBody, trustedKeys)
		if cannotVerify(verr) {
			return nil, verr
		}
		if verr != nil || !vr.verified {
			continue
		}
		if cerr := validateStatement(vr.statement, PredicateTypeArtifact, layerDigest, platform, request); cerr != nil {
			continue
		}
		return &verifiedStatement{KeyID: vr.keyID, Statement: *vr.statement, BundleDigest: ref.manifest.Layers[0].Digest, BundleManifestDigest: ref.digest}, nil
	}
	return nil, nil
}

// FetchSigned implements the seam's fetch_signed: fetch ref, a digest and nothing
// else, from the repository named by appending repositorySuffix ("", or a "/" and
// a repository name) to every configured base, find that manifest's own single
// layer and its own referrer signature, verify, and return the layer bytes
// (docs/guides/fetch-v1.md §9; used for goldens, repositorySuffix="", and
// fixtures, repositorySuffix=FixturesRepoSuffix). For predicateType
// PredicateTypeGoldens, ref is instead a PLATFORM manifest digest and the
// result is its highest-revision verified goldens referrer (goldens.go).
func FetchSigned(ctx context.Context, repositorySuffix, ref, predicateType string, opts *Options) (*SignedArtifact, error) {
	if err := checkAskedDigest(ref); err != nil {
		return nil, err
	}
	if err := checkRepositorySuffix(repositorySuffix); err != nil {
		return nil, err
	}
	ro, err := resolveOptions(opts)
	if err != nil {
		return nil, err
	}
	bases := make([]string, len(ro.bases))
	for i, b := range ro.bases {
		bases[i] = b + repositorySuffix
	}
	s := newSession(ro)
	var got *SignedArtifact
	if predicateType == PredicateTypeGoldens {
		// Goldens are an OCI referrer of a platform manifest (D7) and the
		// registry is append-only, so ref names the PLATFORM manifest and the
		// highest-revision verified goldens referrer is returned (goldens.go).
		got, err = s.fetchGoldens(ctx, ro, bases, ref)
	} else {
		got, err = s.fetchOwnManifest(ctx, ro, bases, ref, predicateType)
	}
	if err != nil {
		return nil, err
	}
	got.Warnings = append(got.Warnings, s.client.warnings...)
	return got, nil
}

// fetchOwnManifest is FetchSigned for every predicate type but goldens': ref
// names the document's own manifest.
func (s *session) fetchOwnManifest(ctx context.Context, ro resolvedOptions, bases []string, ref, predicateType string) (*SignedArtifact, error) {
	result, base, err := s.fetchAcrossBases(ctx, bases, "manifests/"+ref, notFoundRetryOnLast, requestOptions{maxBytes: ManifestMaxBytes, accept: manifestAccept})
	if err != nil {
		return nil, err
	}
	if verr := verifyDescriptor(result.body, Descriptor{Digest: Digest(ref), Size: int64(len(result.body))}); verr != nil {
		return nil, newError(CodeArtifactCorrupt, ref, "", result.url, verr, "manifest at %s does not match the pinned digest %s", result.url, ref)
	}
	var m ImageManifest
	if uerr := strictUnmarshal(result.body, &m); uerr != nil {
		return nil, newError(CodeArtifactCorrupt, ref, "", result.url, uerr, "manifest is not valid JSON: %v", uerr)
	}
	if m.MediaType != MediaTypeManifest {
		return nil, newError(CodeSourceIncompatible, ref, "", result.url, nil, "manifest at %s has another mediaType than %s", result.url, MediaTypeManifest)
	}
	if len(m.Layers) != 1 {
		return nil, newError(CodeArtifactCorrupt, ref, "", result.url, nil, "manifest carries %d layers, expected exactly 1", len(m.Layers))
	}
	if err := checkManifest(&m, ref, result.url); err != nil {
		return nil, err
	}
	layerDesc := m.Layers[0]
	manifestDigest := digestOf(result.body)

	layerResult, _, err := s.fetchAcrossBases(ctx, bases, "blobs/"+string(layerDesc.Digest), notFoundRetryOnLast, requestOptions{maxBytes: MaxUnpackedBytes}.describedBy(layerDesc))
	if err != nil {
		return nil, err
	}
	if verr := verifyDescriptor(layerResult.body, layerDesc); verr != nil {
		return nil, newError(CodeArtifactCorrupt, ref, "", layerResult.url, verr, "layer: %v", verr)
	}

	listing, err := s.readListing(ctx, bases, manifestDigest, false)
	if err != nil {
		return nil, err
	}
	if err := signaturesUnread(ctx, ref, "", manifestDigest); err != nil {
		return nil, err
	}
	skipped := 0
	for _, cand := range listing.signatures {
		body, bundleDigest, bundleManifestDigest, ferr := s.fetchReferrerContent(ctx, bases, manifestDigest, cand)
		if endsCall(ferr) {
			return nil, ferr
		}
		if ferr != nil {
			if err := signaturesUnread(ctx, ref, "", manifestDigest); err != nil {
				return nil, err
			}
			listing.missed(ferr)
			skipped++
			continue
		}
		vr, verr := verifyBundle(body, ro.trustedKeys)
		if cannotVerify(verr) {
			return nil, verr
		}
		if verr != nil {
			return nil, newError(CodeArtifactCorrupt, ref, "", base, verr, "signed statement is corrupt: %v", verr)
		}
		if !vr.verified {
			if vr.unreadable {
				skipped++
			}
			continue
		}
		if cerr := validateStatement(vr.statement, predicateType, layerDesc.Digest, nil, ""); cerr != nil {
			return nil, newError(CodeArtifactCorrupt, ref, "", base, cerr, "%v", cerr)
		}
		return &SignedArtifact{
			Bytes:     layerResult.body,
			Statement: vr.statement.Predicate,
			Digests:   Digests{Manifest: manifestDigest, Layer: layerDesc.Digest, Bundle: bundleDigest, BundleManifest: bundleManifestDigest},
			SignedBy:  vr.keyID,
		}, nil
	}
	if ro.allowUnsigned {
		// As for a build: a signature that could not be read is not none.
		if listing.unread != nil {
			return nil, listing.unread
		}
		return &SignedArtifact{
			Bytes:    layerResult.body,
			Digests:  Digests{Manifest: manifestDigest, Layer: layerDesc.Digest},
			Warnings: []string{TextWarningUnsigned + listing.refused},
		}, nil
	}
	return nil, newError(CodeArtifactUntrusted, ref, "", base, nil, "no referrer signature verifies under a trusted key%s%s", skippedDetail(skipped), listing.refused)
}

// ensureFrozen implements --frozen: skip resolution entirely, fetch the
// platform manifest, bundle and layer by digest from the lock, verify them
// exactly as a normal fetch would, and never touch the index (§6, §7.4).
func (s *session) ensureFrozen(ctx context.Context, ro resolvedOptions, l *layout, req Request, platform Platform) (*Resolved, error) {
	ro = ro.pinned()
	lock, err := readLock(ro.lockPath)
	if err != nil {
		return nil, err
	}
	pin, ok := lock.Pin(req.Spelling, platform.Key)
	if !ok {
		return nil, newError(CodeArtifactPinned, req.Spelling, platform.Key, "", nil,
			"lock file %s names no entry for %s/%s; re-lock with `fetch --lock`", ro.lockPath, req.Spelling, platform.Key)
	}

	// A build already installed under exactly the pinned manifest, layer and
	// bundle digests is used as it is: zero requests (§6, public issues #414
	// and #487). An entry this call does not trust is no install: the pinned
	// bundle is fetched and verified, as on a first install.
	if installed, err := lookupByPin(ro, req, platform, pin); err != nil {
		return nil, err
	} else if installed.res != nil {
		// Under generation 2, the one listing a warm --frozen fetch makes
		// (docs/guides/fetch-v1.md §6, "Build-level revocation").
		if err := s.checkFrozenInstalled(ctx, ro, installed.res); err != nil {
			return nil, err
		}
		return installed.res, nil
	}

	manifestResult, base, err := s.fetchAcrossBases(ctx, ro.bases, "manifests/"+string(pin.Manifest), notFoundRetryOnLast, requestOptions{maxBytes: ManifestMaxBytes, accept: manifestAccept})
	if err != nil {
		return nil, err
	}
	if digestOf(manifestResult.body) != pin.Manifest {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, manifestResult.url, nil, "manifest does not match the locked digest %s", printableDigest(pin.Manifest))
	}
	var m ImageManifest
	if uerr := strictUnmarshal(manifestResult.body, &m); uerr != nil {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, manifestResult.url, uerr, "manifest is not valid JSON: %v", uerr)
	}
	if err := checkManifest(&m, req.Spelling, manifestResult.url); err != nil {
		return nil, err
	}
	if len(m.Layers) != 1 || m.Layers[0].Digest != pin.Layer {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, manifestResult.url, nil, "manifest's layer does not match the locked digest %s", printableDigest(pin.Layer))
	}
	desc := Descriptor{MediaType: MediaTypeManifest, Digest: pin.Manifest, Size: int64(len(manifestResult.body))}

	// The bundle, then (generation 2) the one revocation listing, and only
	// then the layer, so a revoked pin is never downloaded.
	bundleResult, _, err := s.fetchAcrossBases(ctx, ro.bases, "blobs/"+string(pin.Bundle), notFoundRetryOnLast, requestOptions{maxBytes: BundleMaxBytes, signature: true})
	if err != nil {
		return nil, err
	}
	if digestOf(bundleResult.body) != pin.Bundle {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, bundleResult.url, nil, "bundle does not match the locked digest %s", printableDigest(pin.Bundle))
	}
	vr, verr := verifyBundle(bundleResult.body, ro.trustedKeys)
	if cannotVerify(verr) {
		return nil, verr
	}
	if verr != nil {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, bundleResult.url, verr, "signed statement is corrupt: %v", verr)
	}
	if !vr.verified {
		return nil, newError(CodeArtifactUntrusted, req.Spelling, platform.Key, bundleResult.url, nil, "%s", TextPinnedBundleNotVerified)
	}
	if cerr := validateStatement(vr.statement, PredicateTypeArtifact, pin.Layer, &platform, req.Spelling); cerr != nil {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, bundleResult.url, cerr, "%v", cerr)
	}

	stmt := &verifiedStatement{KeyID: vr.keyID, Statement: *vr.statement, BundleDigest: pin.Bundle}
	// The signed predicate is checked, and compared with the pin, before the
	// revocation listing and before the layer is requested.
	predicate := stmt.Statement.Predicate
	if err := checkSignedPredicateFields(predicate, req.Spelling, platform, bundleResult.url); err != nil {
		return nil, err
	}
	if err := checkFrozenPin(predicate, whatSignedPredicate, pin, req.Spelling, platform); err != nil {
		return nil, err
	}
	libraryRelPath, _ := predicateLibraryPath(stmt)
	var warnings []string
	var pending *found
	if ro.ch.revocation {
		sub := subjectOfStatement(stmt, pin.Manifest, pin.Layer, platform.Key, req.Spelling)
		var w []string
		var err error
		pending, w, err = ro.checkInstall(sub, base, func() (revocationOutcome, error) {
			return s.checkListing(ctx, ro, sub, false)
		})
		if err != nil {
			return nil, err
		}
		warnings = append(warnings, w...)
	}

	layerResult, _, err := s.fetchAcrossBases(ctx, ro.bases, "blobs/"+string(pin.Layer), notFoundRetryOnLast, requestOptions{maxBytes: MaxUnpackedBytes}.describedBy(m.Layers[0]))
	if err != nil {
		return nil, err
	}
	if digestOf(layerResult.body) != pin.Layer {
		return nil, newError(CodeArtifactCorrupt, req.Spelling, platform.Key, layerResult.url, nil, "layer does not match the locked digest %s", printableDigest(pin.Layer))
	}

	res, another, err := s.installManifest(ro, l, req, platform, pin.Manifest, desc, manifestResult.body, m.Layers[0], layerResult.body, stmt, libraryRelPath, nil, pin.Index, base, warnings)
	if err != nil {
		return nil, err
	}
	storePending(ro, res, pending)
	if another {
		// A build used without a download of this call's is checked as a warm
		// pin is.
		if err := s.checkFrozenInstalled(ctx, ro, res); err != nil {
			return nil, err
		}
	}
	return res, nil
}

// writeLockForRequest builds pins for every platform idx offers (downloading
// each platform's manifest and verifying its trust, but fetching the LAYER
// only for the host's own platform — "lock-write-all-platforms" asserts zero
// layer GETs for the others) and merges them into the lock at ro.lockPath.
func (s *session) writeLockForRequest(ctx context.Context, ro resolvedOptions, l *layout, idx *ImageIndex, req Request, hostPlatform Platform, hostResolved *Resolved) ([]string, error) {
	// The index digest is never recorded, even for the host platform: it is
	// informational only (§6 of the guide — the index is computed by the
	// host, not stored, so a by-digest GET of it is not guaranteed to be
	// served), and the fixtures lane's own expected-lock fixtures never
	// carry one.
	var warnings []string
	pins := map[string]LockPin{
		hostPlatform.Key: {
			Version:  hostResolved.Version,
			Build:    hostResolved.Build,
			Manifest: hostResolved.Digests.Manifest,
			Layer:    hostResolved.Digests.Layer,
			Bundle:   hostResolved.Digests.Bundle,
		},
	}
	for i := range idx.Manifests {
		d := idx.Manifests[i]
		if d.Platform == nil {
			continue
		}
		key := d.Platform.key()
		if key == hostPlatform.Key {
			continue
		}
		plat, ok := platformByKey(key)
		if !ok {
			continue
		}
		manifest, manifestBody, _, err := s.fetchManifestByDigest(ctx, ro.bases, d)
		if err != nil {
			return nil, err
		}
		manifestDigest := digestOf(manifestBody)
		layerDesc := manifest.Layers[0]
		stmt, w, err := s.verifyLockedPlatform(ctx, ro, manifestDigest, layerDesc.Digest, plat, req.Spelling)
		if err != nil {
			return nil, err
		}
		warnings = append(warnings, w...)
		if stmt == nil {
			continue
		}
		pins[key] = LockPin{
			Version:  stringPredicate(stmt.Statement.Predicate, "clickhouse_version"),
			Build:    stringPredicate(stmt.Statement.Predicate, "build"),
			Manifest: manifestDigest,
			Layer:    layerDesc.Digest,
			Bundle:   stmt.BundleDigest,
		}
	}
	existing, err := readLock(ro.lockPath)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err // the lock holds other requests' pins: it is not written over unread
	}
	merged := mergeLockRequest(existing, req.Spelling, pins)
	return warnings, writeLock(ro.lockPath, merged)
}

// verifyLockedPlatform is the trust check of one platform a lock or an update
// pins, and under generation 2 its revocation check from the same listing: a
// revoked build is refused, whatever AllowRevoked says (resolveOptions drops it
// for a lock and an update).
func (s *session) verifyLockedPlatform(ctx context.Context, ro resolvedOptions, manifestDigest, layerDigest Digest, plat Platform, spelling string) (*verifiedStatement, []string, error) {
	stmt, listing, trustWarnings, err := s.verifyManifestTrustListing(ctx, ro.bases, manifestDigest, layerDigest, plat, spelling, ro.trustedKeys, ro.allowUnsigned, ro.unsignedHint())
	if err != nil || stmt == nil || !ro.ch.revocation {
		// An unsigned platform (stmt nil) is left out of the lock under
		// AllowUnsigned, and its warning says so.
		return stmt, trustWarnings, err
	}
	sub := subjectOfStatement(stmt, manifestDigest, layerDigest, plat.Key, spelling)
	out, err := s.checkReadListing(ctx, ro, listing, sub, false)
	if err != nil {
		return nil, nil, err
	}
	w, err := ro.settle(sub, out, "", false)
	return stmt, w, err
}

// updateLock implements `update`: re-resolve every (spelling, platform) pair
// the existing lock already names against the current index, and rewrite
// the lock from that fresh set alone (§6: "never merges a stale entry with
// a fresh one"). A spelling whose re-resolution verifies no platform at all
// is dropped rather than carried over stale.
func (s *session) updateLock(ctx context.Context, ro resolvedOptions) ([]string, error) {
	existing, err := readLock(ro.lockPath)
	if err != nil {
		return nil, err
	}
	var warnings []string
	fresh := make(map[string]map[string]LockPin, len(existing.Requests))
	for spelling, byPlatform := range existing.Requests {
		idx, _, _, _, err := s.resolveIndex(ctx, ro.bases, spelling)
		if err != nil {
			return nil, err
		}
		pins := make(map[string]LockPin, len(byPlatform))
		for platformKey := range byPlatform {
			plat, ok := platformByKey(platformKey)
			if !ok {
				continue
			}
			desc, err := selectPlatformDescriptor(idx, plat.Key)
			if err != nil {
				return nil, err
			}
			manifest, manifestBody, _, err := s.fetchManifestByDigest(ctx, ro.bases, *desc)
			if err != nil {
				return nil, err
			}
			manifestDigest := digestOf(manifestBody)
			layerDesc := manifest.Layers[0]
			stmt, w, err := s.verifyLockedPlatform(ctx, ro, manifestDigest, layerDesc.Digest, plat, spelling)
			if err != nil {
				return nil, err
			}
			warnings = append(warnings, w...)
			if stmt == nil {
				continue
			}
			pins[platformKey] = LockPin{
				Version:  stringPredicate(stmt.Statement.Predicate, "clickhouse_version"),
				Build:    stringPredicate(stmt.Statement.Predicate, "build"),
				Manifest: manifestDigest,
				Layer:    layerDesc.Digest,
				Bundle:   stmt.BundleDigest,
			}
		}
		if len(pins) > 0 {
			fresh[spelling] = pins
		}
	}
	return warnings, writeLock(ro.lockPath, rewriteLockForUpdate(fresh))
}
