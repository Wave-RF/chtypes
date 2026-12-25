package ocifetch

// revocation_kept.go — the installed-build check, and what a process keeps of
// it (docs/guides/fetch-v1.md, "What a process keeps of a check"). An answer,
// revoked or not revoked, is kept under a key made of everything it depends on
// (answerKey), and calls whose keys are equal share one check while it runs. A
// check that could not be completed is never kept: each call that waited for it
// says so, and the next one checks again. Only one that ran into its deadline
// is remembered, for a short time and as a fact about the servers it asked
// (serversKey), never about a build.

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"sync"
	"time"
	"unique"
)

// revocationCheckDeadline is the installed-build check's one deadline,
// RevocationCheckSeconds; a package variable so a test can shorten it.
var revocationCheckDeadline = time.Duration(RevocationCheckSeconds * float64(time.Second))

// revocationRetryTime is how long a check that ran into its deadline is
// remembered, RevocationRetrySeconds; a package variable so a test can shorten
// it.
var revocationRetryTime = time.Duration(RevocationRetrySeconds * float64(time.Second))

// keptKey stands for the SHA-256 of what a check depends on. A handle, so that
// a debug print shows an address and never the digest: a token and a base's
// address are among what is hashed.
type keptKey = unique.Handle[[sha256.Size]byte]

// keyOf hashes parts in order, each behind its length, so that no two lists of
// parts have one key.
func keyOf(parts []string) keptKey {
	h := sha256.New()
	for _, p := range parts {
		var n [8]byte
		binary.BigEndian.PutUint64(n[:], uint64(len(p)))
		_, _ = h.Write(n[:])
		_, _ = io.WriteString(h, p)
	}
	return unique.Make([sha256.Size]byte(h.Sum(nil)))
}

// serverParts are the servers a check asks as they answer this call: the bases
// in order, which name the repository too, and the token or that there is none.
func (ro resolvedOptions) serverParts() []string {
	parts := append([]string{strconv.Itoa(len(ro.bases))}, ro.bases...)
	if ro.token == "" {
		return append(parts, "no token")
	}
	return append(parts, "token", ro.token)
}

// serversKey is the key of what is remembered of the servers alone.
func (ro resolvedOptions) serversKey() keptKey { return keyOf(ro.serverParts()) }

// answerKey is the key of a check's answer: the servers, the trusted keys, the
// build's two digests, whether it is taken as signed and, when it is, each field
// a revocation is compared with (readRevocation). A check that comes to depend
// on something more takes it into its key.
func (ro resolvedOptions) answerKey(sub revocationSubject) keptKey {
	parts := append(ro.serverParts(), strconv.Itoa(len(ro.trustedKeys)))
	for _, k := range ro.trustedKeys {
		parts = append(parts, string(k.raw))
	}
	parts = append(parts, string(sub.manifest), string(sub.layer))
	if sub.unsigned {
		return keyOf(append(parts, "unsigned"))
	}
	parts = append(parts, "signed")
	for _, f := range append([]string{"abi"}, revocationIdentity...) {
		v, ok := sub.predicate[f]
		text, err := json.Marshal(v)
		if !ok || err != nil {
			parts = append(parts, "absent")
			continue
		}
		parts = append(parts, "present", string(text))
	}
	return keyOf(parts)
}

// revocationMemo is what this process keeps.
var revocationMemo = struct {
	sync.Mutex
	answers map[keptKey]*found        // the completed checks: a nil found is not revoked
	running map[keptKey]*runningCheck // the checks that at least one call waits for
	late    map[keptKey]time.Time     // by serversKey: until when a check over them is not made
}{answers: map[keptKey]*found{}, running: map[keptKey]*runningCheck{}, late: map[keptKey]time.Time{}}

// runningCheck is one check and the calls that wait for it. It belongs to none
// of them: it has a session and a context of its own, so a call that ends leaves
// it to the others, and it is ended once no call waits for it.
type runningCheck struct {
	answer  keptKey
	servers keptKey
	session *session
	cancel  context.CancelFunc
	waiters int           // under revocationMemo
	done    chan struct{} // closed when out and err are written, once
	out     revocationOutcome
	err     error // a 410's
}

// errCheckEnded is why a check that crashed has no answer.
var errCheckEnded = errors.New("the check ended without an answer")

// checkInstalled is the check of a build that is installed and used without a
// download. It judges the build by the record its entry holds now, not by the
// one res was made from: another process may have replaced it. Then come the
// trust policy, the stored revocation and, unless the call is offline, the
// answer the process keeps or one check of the registry.
func (s *session) checkInstalled(ctx context.Context, ro resolvedOptions, res *Resolved) ([]string, error) {
	if res == nil {
		return nil, nil
	}
	if !ro.ch.revocation {
		// This contract has the trust policy alone, and a record that cannot be
		// read leaves res's own signer.
		signedBy := res.SignedBy
		if rec, err := readVerifiedRecord(res.Dir); res.Dir != "" && err == nil {
			signedBy = rec.SignedBy
		}
		return ro.checkEntry(res, signedBy)
	}
	rec, err := installedRecord(res)
	if err != nil {
		return nil, err
	}
	warnings, err := ro.checkEntry(res, rec.SignedBy)
	if err != nil {
		return nil, err
	}
	sub := subjectOf(ro, res)
	sub.unsigned, sub.layer, sub.predicate = !ro.trusts(rec.SignedBy), rec.Digests.Layer, rec.Predicate
	w, decided, err := ro.checkStored(sub)
	warnings = append(warnings, w...)
	if decided || err != nil || ro.offline {
		return warnings, err
	}
	out, err := s.sharedCheck(ctx, ro, sub)
	if err != nil {
		return warnings, err
	}
	w, err = ro.settle(sub, out, "", true)
	return append(warnings, w...), err
}

// installedRecord is the record res's entry holds now. One that is gone, cannot
// be read or names another manifest is CHTYPES_ARTIFACT_MISSING: the build res
// names is not installed any more.
func installedRecord(res *Resolved) (*verifiedRecord, error) {
	if res.Dir != "" {
		if rec, err := readVerifiedRecord(res.Dir); err == nil && rec.Digests.Manifest == res.Digests.Manifest {
			return rec, nil
		}
	}
	return nil, newError(CodeArtifactMissing, res.Request, res.Platform, "", nil,
		"the build of manifest %s is not installed any more: its entry %q holds no record of it", printableDigest(res.Digests.Manifest), res.Dir)
}

// sharedCheck is the answer the process keeps for sub, or that of the check in
// progress for the same key, or of one it starts. Its error is a 410's, or
// ctx's when the call ends before the check does.
//
// A call that does not require the check starts none over servers that let one
// run into its deadline a short time ago.
func (s *session) sharedCheck(ctx context.Context, ro resolvedOptions, sub revocationSubject) (revocationOutcome, error) {
	answer, servers := ro.answerKey(sub), ro.serversKey()
	m := &revocationMemo
	m.Lock()
	if f, ok := m.answers[answer]; ok {
		m.Unlock()
		return revocationOutcome{verified: f}, nil
	}
	c := m.running[answer]
	if c == nil {
		until, late := m.late[servers]
		switch {
		case ro.requireRevocationCheck || !late:
		case time.Now().Before(until):
			m.Unlock()
			return revocationOutcome{unread: fmt.Errorf("a check of these servers ran into its deadline less than %s ago, and none is made before that time is over", revocationRetryTime)}, nil
		default:
			delete(m.late, servers)
		}
		if err := ctx.Err(); err != nil {
			m.Unlock()
			return revocationOutcome{}, err // a call that has ended starts no check
		}
		var cctx context.Context
		c = &runningCheck{answer: answer, servers: servers, session: newSession(ro), done: make(chan struct{})}
		cctx, c.cancel = context.WithTimeout(context.WithoutCancel(ctx), revocationCheckDeadline)
		m.running[answer] = c
		go c.run(cctx, ro, sub)
	}
	c.waiters++
	m.Unlock()

	select {
	case <-c.done:
	default:
		select {
		case <-c.done:
		case <-ctx.Done():
			c.leave()
			return revocationOutcome{}, ctx.Err()
		}
	}
	s.client.adoptWarnings(c.session.client)
	return c.out, ownGone(c.err)
}

// ownGone is a copy of a 410's error for one of the calls that share it.
func ownGone(err error) error {
	var fe *FetchError
	if !errors.As(err, &fe) {
		return err
	}
	own := *fe
	own.Revocation = fe.Revocation.clone()
	return &own
}

// leave is a call that ends before the check does. The last one ends the check,
// and then nothing of it is kept.
func (c *runningCheck) leave() {
	m := &revocationMemo
	m.Lock()
	c.waiters--
	last := c.waiters == 0 && m.running[c.answer] == c
	if last {
		delete(m.running, c.answer)
	}
	m.Unlock()
	if last {
		c.cancel()
	}
}

// run makes the check, on a goroutine of its own. However it ends, a crash
// included, every call that waits for it has an outcome.
func (c *runningCheck) run(ctx context.Context, ro resolvedOptions, sub revocationSubject) {
	defer c.cancel()
	out, err := revocationOutcome{unread: errCheckEnded}, error(nil)
	ended, late := false, false
	defer func() {
		// What a panic says may hold text a server sent, so it is not repeated.
		_ = recover()
		c.land(out, err, ended, late)
	}()
	read, rerr := c.session.checkListing(ctx, ro, sub, true)
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		late = true
		if read.unread != nil {
			read.unread = fmt.Errorf("the check passed its %s deadline: %w", revocationCheckDeadline, read.unread)
		}
	}
	out, err, ended = read, rerr, true
}

// land keeps what may be kept of the check and releases the calls that wait for
// it. A check no call waits for any more, or that crashed, changes nothing.
func (c *runningCheck) land(out revocationOutcome, err error, ended, late bool) {
	m := &revocationMemo
	m.Lock()
	if m.running[c.answer] == c {
		delete(m.running, c.answer)
		if ended {
			unread := err == nil && out.unread != nil && out.verified == nil
			switch {
			case !late:
				delete(m.late, c.servers)
			case unread:
				m.late[c.servers] = time.Now().Add(revocationRetryTime)
			}
			if err == nil && out.corrupt == nil && !unread {
				m.answers[c.answer] = out.verified
			}
		}
	}
	m.Unlock()
	c.out, c.err = out, err
	close(c.done)
}
