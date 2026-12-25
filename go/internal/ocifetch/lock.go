package ocifetch

// lock.go — chtypes.lock, schema 3 (docs/guides/fetch-v1.md §6,
// spec/fetch-v1/schema/lock3.schema.json). A v0 lock (schema 1 or 2) is
// refused outright, never silently reinterpreted, as is a lock that fails
// schema 3 validation or names another ABI generation — all three name
// re-lock in their message. The index digest is informational only: it is
// never read back by --frozen (§7.4 of the layout-v2 spec: the index is
// computed by the host, not stored).

import (
	"encoding/json"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
)

// LockPin is one declared platform's resolved pin for one requested
// spelling.
type LockPin struct {
	Version  string `json:"version"`
	Build    string `json:"build"`
	Manifest Digest `json:"manifest"`
	Layer    Digest `json:"layer"`
	Bundle   Digest `json:"bundle"`
	Index    Digest `json:"index,omitempty"`
}

// Lock is chtypes.lock, schema 3.
type Lock struct {
	Schema    int                           `json:"schema"`
	ABI       int                           `json:"abi"`
	Platforms []string                      `json:"platforms"`
	Requests  map[string]map[string]LockPin `json:"requests"`
}

// readLock reads and validates a lock file, refusing anything that is not
// exactly schema 3 at this package's ABI generation. One that repeats a key is
// CHTYPES_ARTIFACT_CORRUPT, every other refusal CHTYPES_ARTIFACT_PINNED.
func readLock(path string) (*Lock, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var probe struct {
		Schema int `json:"schema"`
	}
	perr := strictUnmarshal(b, &probe)
	if repeatsKey(perr) {
		return nil, newError(CodeArtifactCorrupt, "", "", path, perr,
			"lock file %s is not valid JSON: %v; "+relock, path, perr)
	}
	if perr != nil {
		return nil, newError(CodeArtifactPinned, "", "", path, perr,
			"lock file %s is not valid JSON; "+relock, path)
	}
	if probe.Schema != LockSchema {
		return nil, newError(CodeArtifactPinned, "", "", path, nil,
			"lock file %s is schema %d; v1 requires schema %d and never reinterprets an older one; "+relock,
			path, probe.Schema, LockSchema)
	}
	var lock Lock
	if uerr := strictUnmarshal(b, &lock); uerr != nil {
		return nil, newError(CodeArtifactPinned, "", "", path, uerr,
			"lock file %s fails schema %d validation: %v; "+relock, path, LockSchema, uerr)
	}
	if lock.ABI != active().abi {
		return nil, newError(CodeArtifactPinned, "", "", path, nil,
			"lock file %s names abi %d, this fetcher speaks abi %d; "+relock, path, lock.ABI, active().abi)
	}
	if err := checkLock(path, b, &lock); err != nil {
		return nil, err
	}
	return &lock, nil
}

// checkLock refuses a lock that declares no platform, or that holds a malformed
// name anywhere, in the entry this call asks for or in another: a request, a
// platform, or a pin's digest (docs/guides/fetch-v1.md §3, "Checked names"). The
// message names the entry. A well-formed platform that this SDK does not know is no
// fault, and its pins are held to the same forms. b is the file, which alone tells
// an index of "" from none.
func checkLock(path string, b []byte, lock *Lock) error {
	malformed := func(what, text, where string) error {
		return newError(CodeArtifactPinned, "", "", path, nil,
			"lock file %s holds the malformed %s %.200q%s; "+relock, path, what, text, where)
	}
	if len(lock.Platforms) == 0 {
		return newError(CodeArtifactPinned, "", "", path, nil, "lock file %s declares no platform; "+relock, path)
	}
	for _, p := range lock.Platforms {
		if !isPlatform(p) {
			return malformed("platform", p, "")
		}
	}
	var written struct {
		Requests map[string]map[string]map[string]json.RawMessage `json:"requests"`
	}
	if err := strictUnmarshal(b, &written); err != nil {
		return newError(CodeArtifactPinned, "", "", path, err, "lock file %s fails schema %d validation: %v; "+relock, path, LockSchema, err)
	}
	for _, request := range slices.Sorted(maps.Keys(lock.Requests)) {
		if !isTag(request) {
			return malformed("request", request, "")
		}
		pins := lock.Requests[request]
		for _, platform := range slices.Sorted(maps.Keys(pins)) {
			where := fmt.Sprintf(" in the entry of %s for %.200q", request, platform)
			if !isPlatform(platform) {
				return malformed("platform", platform, " in the entry of "+request)
			}
			pin := pins[platform]
			digests := []Digest{pin.Manifest, pin.Layer, pin.Bundle}
			if _, has := written.Requests[request][platform]["index"]; has {
				digests = append(digests, pin.Index)
			}
			for i, d := range digests {
				if !d.Valid() {
					return malformed([]string{"manifest", "layer", "bundle", "index"}[i]+" digest", string(d), where)
				}
			}
		}
	}
	return nil
}

// relock is what every refusal of a lock says to do about it: `fetch --lock` reads
// the lock that is there, so it does not write over one it cannot read.
const relock = "remove the file and re-lock with `fetch --lock`"

// Pin looks up one (spelling, platform) pair. ok is false when the lock
// names no entry at all for it — the frozen-unpinned case, which the caller
// turns into CHTYPES_ARTIFACT_PINNED.
func (l *Lock) Pin(spelling, platform string) (LockPin, bool) {
	byPlatform, ok := l.Requests[spelling]
	if !ok {
		return LockPin{}, false
	}
	pin, ok := byPlatform[platform]
	return pin, ok
}

// writeLock writes lock to path by temp-then-rename.
func writeLock(path string, lock *Lock) error {
	sorted := *lock
	sorted.Platforms = append([]string(nil), lock.Platforms...)
	sortPlatformKeys(sorted.Platforms)
	out, err := json.MarshalIndent(&sorted, "", "  ")
	if err != nil {
		return err
	}
	out = append(out, '\n')
	return writeFileAtomic(filepath.Dir(path), path, out)
}

// mergeLockRequest returns a new Lock equal to existing (nil means "no
// existing lock") with spelling's pins replaced by pins, and platforms
// extended (never shrunk) to include every key pins declares. `fetch --lock`
// uses this: it touches only the spelling it just resolved, leaving every
// other spelling's pins untouched.
func mergeLockRequest(existing *Lock, spelling string, pins map[string]LockPin) *Lock {
	out := &Lock{Schema: LockSchema, ABI: active().abi, Requests: map[string]map[string]LockPin{}}
	if existing != nil {
		for k, v := range existing.Requests {
			out.Requests[k] = v
		}
		out.Platforms = append([]string(nil), existing.Platforms...)
	}
	out.Requests[spelling] = pins
	platformSet := map[string]bool{}
	for _, p := range out.Platforms {
		platformSet[p] = true
	}
	for p := range pins {
		platformSet[p] = true
	}
	out.Platforms = out.Platforms[:0]
	for p := range platformSet {
		out.Platforms = append(out.Platforms, p)
	}
	sortPlatformKeys(out.Platforms)
	return out
}

// rewriteLockForUpdate returns a new Lock carrying only freshResults: `update`
// re-resolves every locked request and rewrites the lock from scratch,
// "never merges a stale entry with a fresh one" (§6).
func rewriteLockForUpdate(freshResults map[string]map[string]LockPin) *Lock {
	out := &Lock{Schema: LockSchema, ABI: active().abi, Requests: map[string]map[string]LockPin{}}
	platformSet := map[string]bool{}
	for spelling, byPlatform := range freshResults {
		out.Requests[spelling] = byPlatform
		for p := range byPlatform {
			platformSet[p] = true
		}
	}
	for p := range platformSet {
		out.Platforms = append(out.Platforms, p)
	}
	sortPlatformKeys(out.Platforms)
	return out
}
