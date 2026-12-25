package ocifetch

// http.go — one request with its redirects, its credentials and its retries
// (docs/guides/fetch-v1.md §2, "Redirects and credentials", and §7). redirect.go
// decides where a request may go, transport.go makes it and names its failure.
//
// Every attempt goes through a single retrying core so the retry table (§7,
// constants_gen.go) has exactly one implementation. A Clock lets the
// conformance suite inject sleep(seconds) and now() so retry cases run
// instantly and assert their sleep sequence exactly (plan §3.2).

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Clock is the fetch layer's only source of time and delay, so tests can
// replace both with deterministic, instant equivalents.
type Clock struct {
	Now   func() time.Time
	Sleep func(ctx context.Context, d time.Duration)
}

// DefaultClock is wall-clock time and a real sleep, cancellable by ctx.
func DefaultClock() Clock {
	return Clock{
		Now: time.Now,
		Sleep: func(ctx context.Context, d time.Duration) {
			if d <= 0 {
				return
			}
			t := time.NewTimer(d)
			defer t.Stop()
			select {
			case <-t.C:
			case <-ctx.Done():
			}
		},
	}
}

// retryPolicy is the one retry table every request in this package shares
// (constants_gen.go: RetryAttempts, RetryFirstWaitSeconds, RetryMultiplier).
type retryPolicy struct {
	attempts   int
	firstWait  time.Duration
	multiplier float64
}

func defaultRetryPolicy() retryPolicy {
	return retryPolicy{
		attempts:   RetryAttempts,
		firstWait:  time.Duration(RetryFirstWaitSeconds * float64(time.Second)),
		multiplier: RetryMultiplier,
	}
}

// wait returns the backoff before the (i+2)th attempt, i is 0-based over the
// waits between attempts (attempts-1 of them).
func (p retryPolicy) wait(i int) time.Duration {
	return time.Duration(float64(p.firstWait) * math.Pow(p.multiplier, float64(i)))
}

// totalBudget is the sum of every wait the full schedule would spend. A
// Retry-After larger than this is refused rather than shortened
// (docs/guides/fetch-v1.md §7; spec layout-v2 A6): the SDK's own reading of
// "past the remaining budget" is the schedule's own total, computed from the
// generated constants rather than a second hand-typed number.
func (p retryPolicy) totalBudget() time.Duration {
	var total time.Duration
	for i := 0; i < p.attempts-1; i++ {
		total += p.wait(i)
	}
	return total
}

func retryableStatus(status int, extra ...int) bool {
	for _, s := range RetryStatuses {
		if s == status {
			return true
		}
	}
	for _, s := range extra {
		if s == status {
			return true
		}
	}
	return false
}

func honorsRetryAfter(status int) bool {
	for _, s := range RetryAfterStatuses {
		if s == status {
			return true
		}
	}
	return false
}

// parseRetryAfter reads Retry-After in either form: delta-seconds, or an
// HTTP-date, resolved against baseline (the response's own Date header when
// present, else the clock's now()).
func parseRetryAfter(h http.Header, baseline time.Time) (time.Duration, bool) {
	v := strings.TrimSpace(h.Get("Retry-After"))
	if v == "" {
		return 0, false
	}
	if strings.Trim(v, "0123456789") == "" {
		// A number too large for a Duration is the largest one: over any budget.
		const most = int64(math.MaxInt64 / time.Second)
		secs, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			secs = most
		}
		return time.Duration(min(secs, most)) * time.Second, true
	}
	if t, err := http.ParseTime(v); err == nil {
		d := t.Sub(baseline)
		if d < 0 {
			d = 0
		}
		return d, true
	}
	return 0, false
}

func retryAfterBaseline(h http.Header, now time.Time) time.Time {
	if d := strings.TrimSpace(h.Get("Date")); d != "" {
		if t, err := http.ParseTime(d); err == nil {
			return t
		}
	}
	return now
}

// httpResult is one answer, of any status. Only a 200's body is read.
type httpResult struct {
	status int
	body   []byte
	url    string // the URL the request started at, as a message shows it
	// why is what a 401 stands for beside its status, "" for nothing: that the
	// challenge, or the token server's answer to it, could not be read.
	why string
}

// client makes this package's requests: the redirect, retry, credential and
// size rules in one place. One client is shared across a session.
type client struct {
	transport       http.RoundTripper
	clock           Clock
	connectTimeout  time.Duration
	idleReadTimeout time.Duration
	token           string     // CHTYPES_DOWNLOAD_TOKEN, sent only to tokenOrigins
	tokenOrigins    []*url.URL // the configured bases
	// onRequest, when set, is called with every outgoing request just
	// before it is sent, and with every read of a file base: test-only, for a
	// conformance runner to count requests and inspect headers without a
	// server-side log.
	onRequest func(*http.Request)
	// warnings are what the call's result has to say of what its requests were
	// answered (warn), and tokenWarned that a token server's answer is in them.
	warnings    []string
	tokenWarned bool
	// revocation reads a 410 whose body says the tag is revoked as
	// CHTYPES_ARTIFACT_REVOKED (generation 2; revocation.go). Off, every 410
	// is a retired repository.
	revocation bool
}

// environmentsProxy is what HTTPS_PROXY, HTTP_PROXY and NO_PROXY say, which
// net/http reads once in a process: a test sets another one here.
var environmentsProxy = http.ProxyFromEnvironment

func newClient(clock Clock, connectTimeout, idleReadTimeout time.Duration, token string, bases []string, onRequest func(*http.Request)) *client {
	c := &client{
		transport:       registryTransport(connectTimeout, environmentsProxy),
		clock:           clock,
		connectTimeout:  connectTimeout,
		idleReadTimeout: idleReadTimeout,
		token:           token,
		onRequest:       onRequest,
	}
	for _, b := range bases {
		if u, why := parseHTTPURL(b); why == "" {
			c.tokenOrigins = append(c.tokenOrigins, u)
		}
	}
	return c
}

// requestOptions is what one request asks for beside its URL.
type requestOptions struct {
	// maxBytes is the most of a 200's body that is read; one byte more is
	// CHTYPES_ARTIFACT_CORRUPT. No request is without a limit: 0 is no body.
	maxBytes int64
	// described says that maxBytes is the size the body's own descriptor states
	// (describedBy): a longer body is not the one described, which is a
	// verification failure and no reason to ask the next base.
	described bool
	// extraRetryStatuses adds to RetryStatuses for this one request; used
	// only by the digest-fetch-on-last-base path (§7 A5: digest 404 retries
	// on the last base rather than failing immediately).
	extraRetryStatuses []int
	// accept, when set, becomes the request's Accept header. Every
	// manifests/<ref> GET (by tag or by digest) sets manifestAccept: our
	// host ignores it, but a mirror may need it for content negotiation
	// (the delivery side's review).
	accept string
	// single makes one attempt and never sleeps: the installed-build
	// revocation check's budget (revocation.go), never the retry table.
	single bool
	// signature marks a build's signature and revocation documents, for the
	// lookup over the bases (fetchAcrossBases): a body over maxBytes ends it, as
	// bytes that do not match their digest do, and when no base serves the
	// document the error is the first that is not temporary, not the last.
	signature bool
	// folder is the folder of the file base the request is made to, which every
	// file that is read lies in; "" is none, so nothing is read.
	folder string
}

// describedBy limits the body to the size desc states, when that is less than
// the limit o already has: a layer has no limit of its own that is worth
// reading up to.
func (o requestOptions) describedBy(desc Descriptor) requestOptions {
	if size := max(desc.Size, 0); size < o.maxBytes {
		o.maxBytes, o.described = size, true
	}
	return o
}

// manifestAccept is the Accept header every GET …/manifests/<ref> sends,
// whether <ref> is a tag or a digest.
var manifestAccept = MediaTypeIndex + ", " + MediaTypeManifest

// statusError is the last attempt's HTTP status, under an error that says the
// retry schedule ran out on it.
type statusError int

func (e statusError) Error() string { return fmt.Sprintf("status %d", int(e)) }

// redirectError is a redirect that was not followed. It never holds the
// Location.
type redirectError struct{ why refusal }

func (e *redirectError) Error() string {
	if e.why == "" {
		return fmt.Sprintf("more than %d redirects", MaxRedirects)
	}
	return "a redirect was not followed: " + string(e.why)
}

// retriedOnSchedule reports whether a chain's failure is tried again on the
// same base after the retry table's wait. A redirect that is not followed and a
// body over its limit would be the same again; a host that does not resolve is
// overBases' to try again.
func retriedOnSchedule(err error) bool {
	var te *transportError
	return errors.As(err, &te) && transportClasses[te.class].retry == retrySchedule
}

// doGet performs one logical GET: rawURL, its redirects, its retries, its
// Retry-After and its credentials. It returns the answer whatever its status
// (200, 401, 403, 404, …); a transport failure, an exhausted retry budget, a
// redirect not followed, a body over its limit and a retired repository are
// errors, always a *FetchError.
//
// A retry starts a new chain at rawURL, with a new count and the credentials of
// a first request.
func (c *client) doGet(ctx context.Context, rawURL string, opts requestOptions) (*httpResult, error) {
	shown := printableURL(rawURL)
	fail := func(cause error, format string, args ...any) (*httpResult, error) {
		return nil, newError(CodeSourceUnreachable, "", "", shown, cause, format, args...)
	}
	var first *url.URL
	if !strings.HasPrefix(rawURL, "file://") {
		var why refusal
		if first, why = parseHTTPURL(rawURL); why != "" {
			return fail(nil, "%s was not requested: %s", shown, why)
		}
	}
	policy := defaultRetryPolicy()
	if opts.single {
		policy.attempts = 1
	}
	anonymous, exchanged, why := "", false, ""
	for attempt := 0; ; attempt++ {
		attemptCtx, cancel := context.WithTimeout(ctx, c.connectTimeout+c.idleReadTimeout)
		var a *answer
		var err error
		if first == nil {
			a, err = c.readLocal(attemptCtx, rawURL, opts)
		} else {
			a, err = c.chain(attemptCtx, first, anonymous, opts)
		}
		cancel()

		var lastErr error
		switch {
		case err == nil:
			// A 410 (§2, RetiredStatuses) is permanent: never retried, and the
			// error tells every base loop to stop here. Under generation 2 one
			// whose body says the tag is revoked is CHTYPES_ARTIFACT_REVOKED.
			// Only the origin that was asked can say either.
			if isRetiredStatus(a.status) && !a.elsewhere {
				return nil, goneError(shown, a.status, a.body, c.revocation)
			}
			// A 401 with no download token configured may be answered with an
			// anonymous one, once. With one configured the 401 stands
			// (download-token-401), and so it does when there is no token to be
			// had.
			if a.status == http.StatusUnauthorized && !exchanged && c.token == "" && a.mayExchange {
				exchanged = true
				if anonymous, why = c.anonymousToken(ctx, a); anonymous != "" {
					attempt--
					continue
				}
				if ctx.Err() != nil { // the call has ended, and the 401 is not why
					return fail(ctx.Err(), "fetching %s: %v", shown, ctx.Err())
				}
			}
			if !retryableStatus(a.status, opts.extraRetryStatuses...) {
				return &httpResult{status: a.status, body: a.body, url: shown, why: why}, nil
			}
			lastErr = statusError(a.status)
		case ctx.Err() != nil:
			return fail(ctx.Err(), "fetching %s: %v", shown, ctx.Err())
		case errors.Is(err, errOutsideFolder):
			outside := newError(CodeSourceIncompatible, "", "", shown, err, "%s was not read: %v", shown, err)
			outside.endsCall = true
			return nil, outside
		case errors.Is(err, errBodyTooLarge):
			return nil, newError(CodeArtifactCorrupt, "", "", shown, err, "fetching %s: %v", shown, err)
		case !retriedOnSchedule(err):
			return fail(err, "fetching %s: %v", shown, err)
		default:
			lastErr = err
		}
		if attempt == policy.attempts-1 {
			return fail(lastErr, "exhausted %d attempts fetching %s: %v", policy.attempts, shown, lastErr)
		}
		wait := policy.wait(attempt)
		if a != nil && a.retryAfter != nil {
			if *a.retryAfter > policy.totalBudget() {
				return fail(nil, "refusing Retry-After of %s for %s: exceeds the %s retry budget",
					*a.retryAfter, shown, policy.totalBudget())
			}
			wait = *a.retryAfter
		}
		c.clock.Sleep(ctx, wait)
	}
}

// answer is what a chain ended on.
type answer struct {
	status     int
	body       []byte         // a 200's, and a 410's from the origin asked
	retryAfter *time.Duration // a Retry-After, on a status that honors one
	// elsewhere is true of an answer from another origin than the chain started
	// at.
	elsewhere bool
	from      *url.URL // the URL that sent it
	// mayExchange is true of a 401 whose challenges, its WWW-Authenticate
	// fields, are read: the chain never left its first origin, and that is https
	// or loopback.
	mayExchange bool
	challenges  []string
}

// chain makes one attempt at first: the request and the redirects that follow
// it, at most MaxRedirects of them (§2). A credential goes only to the origin
// the chain started at, and never again once a redirect has left it.
func (c *client) chain(ctx context.Context, first *url.URL, anonymous string, opts requestOptions) (*answer, error) {
	credential := anonymous
	if credential == "" && c.sendsTokenTo(first) {
		credential = c.token
	}
	current, left := first, false
	for followed := 0; ; followed++ {
		resp, p, err := c.send(ctx, current, credential, opts.accept)
		if err != nil {
			return nil, atHost(err, first, current)
		}
		if isRedirect(resp.StatusCode) {
			_ = resp.Body.Close()
			if followed == MaxRedirects {
				return nil, &redirectError{}
			}
			next, why := nextHop(current, locationOf(resp.Header))
			if why != "" {
				return nil, &redirectError{why}
			}
			if !sameOrigin(first, next) {
				left, credential = true, ""
			}
			current = next
			continue
		}
		a := &answer{status: resp.StatusCode, from: current, elsewhere: !sameOrigin(first, current)}
		switch {
		case a.status == http.StatusOK:
			if a.body, err = readAnswer(resp, p, opts.maxBytes); err != nil {
				return nil, atHost(err, first, current)
			}
			return a, nil
		case isRetiredStatus(a.status) && !a.elsewhere:
			// Only the registry's message is wanted: at most
			// RetiredBodyMaxBytes, and a body that fails part way is no body.
			if body, err := io.ReadAll(io.LimitReader(resp.Body, RetiredBodyMaxBytes)); err == nil {
				a.body = body
			}
		case a.status == http.StatusUnauthorized && !left:
			a.mayExchange, a.challenges = mayExchange(current), resp.Header.Values("WWW-Authenticate")
		case honorsRetryAfter(a.status):
			if ra, ok := parseRetryAfter(resp.Header, retryAfterBaseline(resp.Header, c.clock.Now())); ok {
				a.retryAfter = &ra
			}
		}
		_ = resp.Body.Close()
		return a, nil
	}
}

// isRedirect reports whether status sends a request elsewhere. Any other 3xx is
// an unexpected status.
func isRedirect(status int) bool {
	switch status {
	case http.StatusMovedPermanently, http.StatusFound, http.StatusSeeOther,
		http.StatusTemporaryRedirect, http.StatusPermanentRedirect:
		return true
	}
	return false
}

// atHost names on a transport failure what it concerns: the host that did not
// resolve, or the origin a redirect led to.
func atHost(err error, first, current *url.URL) error {
	var te *transportError
	if !errors.As(err, &te) {
		return err
	}
	host, elsewhere := current.Hostname(), !sameOrigin(first, current)
	switch {
	case te.class == classDNS && hostForm.MatchString(host):
		te.at = host
	case elsewhere:
		te.at = originText(current)
	}
	return err
}

// sendsTokenTo reports whether u is on a configured base's origin.
func (c *client) sendsTokenTo(u *url.URL) bool {
	for _, base := range c.tokenOrigins {
		if sameOrigin(base, u) {
			return true
		}
	}
	return false
}

// readLocal reads one object of a file base: a path that is not there is a 404,
// as a registry answers. Only doGet calls it, for a URL built from a configured
// base; no Location and no realm leads here. The file lies in the base's folder,
// opts.folder, once every link on the way to either is followed: one that does not
// is refused, and that ends the call (docs/guides/fetch-v1.md §3, "Checked names").
func (c *client) readLocal(ctx context.Context, rawURL string, opts requestOptions) (*answer, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, errors.New(string(refusedUnparsable))
	}
	if opts.accept != "" {
		req.Header.Set("Accept", opts.accept)
	}
	req.Header.Set("User-Agent", userAgent())
	if c.onRequest != nil {
		c.onRequest(req)
	}
	name, ok := filePath(strings.TrimPrefix(rawURL, "file://"))
	if !ok {
		return nil, errors.New(string(refusedUnparsable))
	}
	folder, err := filepath.EvalSymlinks(opts.folder)
	if err == nil {
		name, err = filepath.EvalSymlinks(name) // a link that leads to nothing is no file
	}
	if err == nil && !strings.HasPrefix(name, strings.TrimSuffix(folder, "/")+"/") {
		return nil, errOutsideFolder
	}
	var f *os.File
	if err == nil {
		f, err = os.Open(name)
	}
	switch {
	case err == nil:
	case errors.Is(err, fs.ErrNotExist), errors.Is(err, syscall.ENOTDIR):
		return &answer{status: http.StatusNotFound}, nil
	case errors.Is(err, fs.ErrPermission):
		return &answer{status: http.StatusForbidden}, nil
	default:
		return &answer{status: http.StatusInternalServerError}, nil
	}
	defer func() { _ = f.Close() }()
	if info, err := f.Stat(); err == nil && info.IsDir() {
		return &answer{status: http.StatusNotFound}, nil
	}
	body, err := readLimited(f, opts.maxBytes)
	if errors.Is(err, errBodyTooLarge) {
		return nil, err
	}
	if err != nil {
		return nil, &transportError{class: classOther}
	}
	return &answer{status: http.StatusOK, body: body}, nil
}

// errOutsideFolder is a file of a file base that a link leads out of its folder.
var errOutsideFolder = errors.New("a link leads out of the registry's folder")

// errBodyTooLarge is readLimited's sentinel for an oversized response body
// (errors.Is-able), so doGet can tell "the server sent real content, just
// too much of it" apart from every other transport failure and map it to
// CHTYPES_ARTIFACT_CORRUPT rather than CHTYPES_SOURCE_UNREACHABLE.
var errBodyTooLarge = errors.New("the body is over its limit")

// readLimited reads all of r, and fails once it has more than maxBytes: it
// reads one byte past them and no further, so what a server sends beyond a
// limit is never held.
func readLimited(r io.Reader, maxBytes int64) ([]byte, error) {
	maxBytes = min(max(maxBytes, 0), math.MaxInt64-1)
	b, err := io.ReadAll(io.LimitReader(r, maxBytes+1))
	if err != nil {
		return nil, err
	}
	if int64(len(b)) > maxBytes {
		return nil, fmt.Errorf("%w of %d bytes", errBodyTooLarge, maxBytes)
	}
	return b, nil
}

// What the error of a 401 says beside its status.
const (
	whyChallengeUnread = "the login challenge could not be read"
	whyTokenUnread     = "the token server's answer could not be read"
)

// anonymousToken asks a 401's realm for an anonymous token (WWW-Authenticate:
// Bearer realm="…",service="…",scope="…"), "" when there is none to be had: the
// challenge names no realm that may be asked, or the answer is no token. It is
// one plain request that carries no credential, and nothing it answers is
// followed, retried or answered. why is what could not be read, "" for nothing:
// the challenge, or an answer of 200, and that whole, with no token that can be
// used, for whatever reason. The second is also one warning in a call.
func (c *client) anonymousToken(ctx context.Context, a *answer) (token, why string) {
	params, readable := bearerChallenge(a.challenges)
	if !readable {
		return "", whyChallengeUnread
	}
	u, refused := realmURL(a.from, params["realm"])
	if refused != "" {
		return "", ""
	}
	q := u.Query()
	for _, name := range []string{"service", "scope"} {
		if v := params[name]; v != "" {
			q.Set(name, v)
		}
	}
	u.RawQuery = q.Encode()
	ctx, cancel := context.WithTimeout(ctx, c.connectTimeout+c.idleReadTimeout)
	defer cancel()
	resp, p, err := c.send(ctx, u, "", "")
	if err != nil {
		return "", ""
	}
	if resp.StatusCode != http.StatusOK {
		_ = resp.Body.Close()
		return "", ""
	}
	body, err := readAnswer(resp, p, BundleMaxBytes)
	if err != nil && !errors.Is(err, errBodyTooLarge) {
		return "", ""
	}
	if err == nil {
		token = extractToken(body)
	}
	if token != "" {
		return token, ""
	}
	if !c.tokenWarned {
		c.tokenWarned = true
		c.warn("chtypes: the token server at " + originText(u) + " sent an answer that could not be read; the request goes on without a token")
	}
	return "", whyTokenUnread
}

// adoptWarnings takes over what the requests of another client had to say, but
// for a token server's answer when c has said that of its own.
func (c *client) adoptWarnings(from *client) {
	if !c.tokenWarned {
		for _, w := range from.warnings {
			c.warn(w)
		}
		c.tokenWarned = from.tokenWarned
	}
}

// warn adds text to what the call's result says, once.
func (c *client) warn(text string) {
	if !slices.Contains(c.warnings, text) {
		c.warnings = append(c.warnings, text)
	}
}

// extractToken is the token in a realm's answer: the string under "token", or
// under "access_token" in an answer that has no key "token" (the distribution
// spec allows both), each key exactly; "" when that is none that can be sent.
func extractToken(body []byte) string {
	var doc map[string]json.RawMessage // exact keys: a struct would also match "Token"
	if strictUnmarshal(body, &doc) != nil {
		return ""
	}
	value, ok := doc["token"]
	if !ok {
		value = doc["access_token"]
	}
	var token string
	if json.Unmarshal(value, &token) != nil || !isBearerToken(token) {
		return ""
	}
	return token
}
