package ocifetch

import (
	"bufio"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"net/url"
	"os"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

// rawServer answers every connection with what answer writes, and counts them.
func rawServer(t *testing.T, answer func(net.Conn)) (base string, n func() int) {
	t.Helper()
	ln, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	conns := make(chan struct{}, 100)
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			conns <- struct{}{}
			go func() {
				defer func() { _ = conn.Close() }()
				_, _ = http.ReadRequest(bufio.NewReader(conn))
				answer(conn)
			}()
		}
	}()
	t.Cleanup(func() { _ = ln.Close() })
	return "http://" + ln.Addr().String(), func() int { return len(conns) }
}

func classOf(t *testing.T, err error) transportClass {
	t.Helper()
	var te *transportError
	if !errors.As(err, &te) {
		t.Fatalf("%v holds no transport error", err)
	}
	return te.class
}

// Each failure has its class, and the class alone says whether the same base is
// asked again.
func TestTransportClasses(t *testing.T) {
	retries := map[transportClass]retryRule{
		classDNS: retryBriefly, classRefused: retryNever, classConnectTimeout: retrySchedule, classTLS: retryNever,
		classCertificate: retryNever, classReadTimeout: retrySchedule, classReset: retrySchedule,
		classProtocol: retryNever, classProxy: retrySchedule, classOther: retrySchedule,
	}
	if len(transportClasses) != len(retries) {
		t.Fatalf("%d classes, want %d", len(transportClasses), len(retries))
	}
	for class, retry := range retries {
		if got := transportClasses[class]; got.retry != retry || got.text == "" {
			t.Errorf("%s: %+v, want retry rule %d and a text", class, got, retry)
		}
	}

	quiet := log.New(io.Discard, "", 0)
	const marker = "chosen-by-the-server"
	stalled := make(chan struct{})
	t.Cleanup(func() { close(stalled) })

	closed := httptest.NewServer(http.NotFoundHandler())
	closed.Close()
	untrusted := httptest.NewUnstartedServer(http.NotFoundHandler())
	untrusted.Config.ErrorLog = quiet
	untrusted.StartTLS()
	t.Cleanup(untrusted.Close)
	plain := httptest.NewUnstartedServer(http.NotFoundHandler())
	plain.Config.ErrorLog = quiet
	plain.Start()
	t.Cleanup(plain.Close)
	write := func(text string) func(net.Conn) {
		return func(c net.Conn) { _, _ = io.WriteString(c, text) }
	}
	notHTTP, _ := rawServer(t, write("SSH-2.0-"+marker+"\r\n\r\n"))
	badStatus, _ := rawServer(t, write("HTTP/1.1 2x0 "+marker+"\r\n\r\n"))
	badHeader, _ := rawServer(t, write("HTTP/1.1 200 OK\r\n"+marker+"\r\n\r\n"))
	badChunk, _ := rawServer(t, write("HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"+marker+"\r\n"))
	silent, _ := rawServer(t, func(net.Conn) {})
	short, _ := rawServer(t, write("HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n"+marker))
	stall, _ := rawServer(t, func(net.Conn) { <-stalled })
	stalledBody, _ := rawServer(t, func(c net.Conn) {
		_, _ = io.WriteString(c, "HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n"+marker)
		<-stalled
	})

	for _, tc := range []struct {
		name, url string
		class     transportClass
	}{
		{"a name that does not resolve", "http://no-such-host.invalid", classDNS},
		{"nothing listens", closed.URL, classRefused},
		{"an untrusted certificate", untrusted.URL, classCertificate},
		{"no TLS on the port", "https" + strings.TrimPrefix(plain.URL, "http"), classTLS},
		{"another protocol", notHTTP, classProtocol},
		{"a status that is no number", badStatus, classProtocol},
		{"a header that is none", badHeader, classProtocol},
		{"a chunk that is none", badChunk, classProtocol},
		{"closed without an answer", silent, classReset},
		{"a body cut short", short, classReset},
		{"no answer in time", stall, classReadTimeout},
		{"no body in time", stalledBody, classReadTimeout},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, sleeps := newTestClient()
			c.connectTimeout, c.idleReadTimeout = 150*time.Millisecond, 150*time.Millisecond
			attempts := 0
			c.onRequest = func(*http.Request) { attempts++ }
			_, err := c.doGet(context.Background(), tc.url+"/x", requestOptions{maxBytes: 1 << 10})
			if code, _ := fetchErrorCode(err); code != CodeSourceUnreachable {
				t.Fatalf("%v, want CHTYPES_SOURCE_UNREACHABLE", err)
			}
			if got := classOf(t, err); got != tc.class {
				t.Errorf("%v: class %s, want %s", err, got, tc.class)
			}
			want := 1
			if transportClasses[tc.class].retry == retrySchedule {
				want = RetryAttempts
			}
			if attempts != want || len(*sleeps) != want-1 {
				t.Errorf("%d attempts and waits %v, want %d attempts", attempts, *sleeps, want)
			}
			if strings.Contains(err.Error(), marker) {
				t.Errorf("the message holds what the server sent: %v", err)
			}
		})
	}
}

// Every class the constants publish is made, and is asked for again on the same
// base, or not, as its list says.
func TestEachClassIsRetriedAsPublished(t *testing.T) {
	conn, other := net.Pipe()
	defer func() { _, _ = conn.Close(), other.Close() }()
	const hidden = "text of the stack"
	failures := map[transportClass]func(*httptrace.ClientTrace) error{
		classDNS:            func(*httptrace.ClientTrace) error { return &net.DNSError{Err: hidden} },
		classRefused:        func(*httptrace.ClientTrace) error { return &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED} },
		classConnectTimeout: func(*httptrace.ClientTrace) error { return &net.OpError{Op: "dial", Err: os.ErrDeadlineExceeded} },
		classTLS: func(tr *httptrace.ClientTrace) error {
			err := errors.New(hidden)
			tr.TLSHandshakeDone(tls.ConnectionState{}, err)
			return err
		},
		classCertificate: func(*httptrace.ClientTrace) error { return &tls.CertificateVerificationError{Err: errors.New(hidden)} },
		classReadTimeout: func(tr *httptrace.ClientTrace) error {
			tr.GotConn(httptrace.GotConnInfo{Conn: conn})
			return &net.OpError{Op: "read", Err: os.ErrDeadlineExceeded}
		},
		classReset: func(*httptrace.ClientTrace) error { return fmt.Errorf(hidden+": %w", io.ErrUnexpectedEOF) },
		classProtocol: func(tr *httptrace.ClientTrace) error {
			tr.GotConn(httptrace.GotConnInfo{Conn: conn})
			tr.GotFirstResponseByte()
			return errors.New(hidden)
		},
		classProxy: func(*httptrace.ClientTrace) error { return &net.OpError{Op: "proxyconnect", Err: errors.New(hidden)} },
		classOther: func(*httptrace.ClientTrace) error { return errors.New(hidden) },
	}
	if n := len(RetriedTransportClasses) + len(NotRetriedTransportClasses); n != len(failures) {
		t.Fatalf("%d published classes, %d failures here", n, len(failures))
	}
	for class, fail := range failures {
		c, sleeps := newTestClient()
		attempts := 0
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			attempts++
			return nil, fail(httptrace.ContextClientTrace(r.Context()))
		})
		_, _, err := (&session{client: c}).fetchAcrossBases(context.Background(), []string{"https://a.test/r"}, "x", notFoundUnpublished, requestOptions{maxBytes: 10})
		if got := classOf(t, err); got != class {
			t.Errorf("%s: %v is of the class %s", class, err, got)
		}
		if strings.Contains(fmt.Sprintf("%v %#v", err, errors.Unwrap(err)), hidden) {
			t.Errorf("%s: the error holds the stack's own text: %v", class, err)
		}
		want := 1
		switch {
		case class == classDNS:
			want = 1 + int(DNSTotalSeconds/DNSWaitSeconds)
		case slices.Contains(RetriedTransportClasses, string(class)):
			want = RetryAttempts
		case !slices.Contains(NotRetriedTransportClasses, string(class)):
			t.Errorf("%s is in neither list", class)
		}
		if attempts != want || len(*sleeps) != want-1 {
			t.Errorf("%s: %d attempts and %d waits, want %d and %d", class, attempts, len(*sleeps), want, want-1)
		}
	}
}

// A connection not made in time, and a class told apart from a slow answer.
func TestConnectTimeoutClass(t *testing.T) {
	p := &progress{}
	if got := p.class(context.DeadlineExceeded); got != classConnectTimeout {
		t.Errorf("a deadline before any connection: %s", got)
	}
	p.resolving.Store(true)
	if got := p.class(context.DeadlineExceeded); got != classDNS {
		t.Errorf("a deadline during the lookup: %s", got)
	}
	p.connected.Store(true)
	if got := p.class(context.DeadlineExceeded); got != classReadTimeout {
		t.Errorf("a deadline once connected: %s", got)
	}
}

// A redirect's failure names the host it led to, and nothing else of it.
func TestAFailureAfterARedirectNamesTheHost(t *testing.T) {
	srv, _ := credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "http://no-such-host.invalid/hidden-path?hidden=query", http.StatusFound)
	})
	c, _ := newTestClient()
	_, err := c.doGet(context.Background(), srv+"/a", requestOptions{maxBytes: 10})
	if err == nil || !strings.Contains(err.Error(), "the host no-such-host.invalid could not be resolved") || strings.Contains(err.Error(), "hidden") {
		t.Errorf("%v; want the host alone", err)
	}
	// What did resolve is named by its origin.
	c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "a.test" {
			return respond(r, http.StatusFound, http.Header{"Location": {"https://b.test:8443/hidden-path?hidden=query"}}, ""), nil
		}
		return nil, &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}
	})
	_, err = c.doGet(context.Background(), "https://a.test/a", requestOptions{maxBytes: 10})
	if err == nil || !strings.Contains(err.Error(), "(after a redirect to https://b.test:8443)") || strings.Contains(err.Error(), "hidden") {
		t.Errorf("%v; want the origin alone", err)
	}
}

// A body is read as it was sent: no compression is asked for or undone.
func TestABodyIsWhatWasSent(t *testing.T) {
	const sent = "\x1f\x8b no gzip"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if got := r.Header.Values("Accept-Encoding"); len(got) != 0 {
			t.Errorf("Accept-Encoding: %q was sent", got)
		}
		w.Header().Set("Content-Encoding", "gzip")
		_, _ = io.WriteString(w, sent)
	}))
	defer srv.Close()
	c, _ := newTestClient()
	if res, err := c.doGet(context.Background(), srv.URL+"/a", requestOptions{maxBytes: 100}); err != nil || string(res.body) != sent {
		t.Errorf("%+v, %v; want the bytes as sent", res, err)
	}
}

// proxyFor is a proxy setting for every host, loopback included, which net/http's
// own reading of the environment never proxies.
func proxyFor(t *testing.T, base string) func(*http.Request) (*url.URL, error) {
	t.Helper()
	u := mustParse(t, base)
	return func(*http.Request) (*url.URL, error) { return u, nil }
}

func TestACredentialOverHTTPNeverUsesAProxy(t *testing.T) {
	proxy, proxySeen := credentialServer(t, func(http.ResponseWriter, *http.Request) {})
	const origin = "http://no-such-host.invalid"
	c, _ := newTestClient()
	c.transport = registryTransport(time.Second, proxyFor(t, proxy))
	if _, err := c.doGet(context.Background(), origin+"/plain", requestOptions{maxBytes: 10}); err != nil {
		t.Fatal(err)
	}
	wantSeen(t, "the proxy", *proxySeen, "/plain ")
	c.token, c.tokenOrigins = "word", []*url.URL{mustParse(t, origin)}
	if _, err := c.doGet(context.Background(), origin+"/secret", requestOptions{maxBytes: 10}); err == nil || classOf(t, err) != classDNS {
		t.Errorf("%v; want the host itself asked, which does not resolve", err)
	}
	wantSeen(t, "the proxy", *proxySeen, "/plain ")
}

// Loopback is asked itself, in every spelling that names it, over http and https,
// with a credential and without: no connection reaches what the setting names. A
// host that is not loopback goes through it.
func TestLoopbackIsNeverAskedThroughAProxy(t *testing.T) {
	answer := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = io.WriteString(w, r.Host) })
	plain := httptest.NewServer(answer)
	defer plain.Close()
	secure := httptest.NewUnstartedServer(answer)
	secure.Config.ErrorLog = log.New(io.Discard, "", 0)
	secure.StartTLS()
	defer secure.Close()
	proxy, connections := rawServer(t, func(net.Conn) {})
	port := func(srv *httptest.Server) string { return srv.URL[strings.LastIndexByte(srv.URL, ':'):] }
	for _, origin := range []string{
		"http://127.0.0.1" + port(plain), "http://localhost" + port(plain), "http://LocalHost" + port(plain),
		"https://127.0.0.1" + port(secure), "https://localhost" + port(secure), "https://LOCALHOST" + port(secure),
	} {
		for _, token := range []string{"", "word"} {
			c, _ := newTestClient()
			tr := registryTransport(time.Second, proxyFor(t, proxy))
			tr.TLSClientConfig = &tls.Config{InsecureSkipVerify: true} // the certificate names no localhost
			c.transport = tr
			if token != "" {
				c.token, c.tokenOrigins = token, []*url.URL{mustParse(t, origin)}
			}
			res, err := c.doGet(context.Background(), origin+"/x", requestOptions{maxBytes: 100})
			if err != nil || !strings.HasPrefix(origin, "http") || !strings.Contains(origin, string(res.body)) {
				t.Errorf("%s, token %q: %+v, %v", origin, token, res, err)
			}
			if n := connections(); n != 0 {
				t.Fatalf("%s, token %q: %d connections to the proxy, want none", origin, token, n)
			}
		}
	}
	c, _ := newTestClient()
	c.transport = registryTransport(time.Second, proxyFor(t, proxy))
	if _, err := c.doGet(context.Background(), "https://127.0.0.1.a.test/x", requestOptions{maxBytes: 100}); err == nil || connections() == 0 {
		t.Errorf("%v after %d connections to the proxy, want some", err, connections())
	}
}

// A proxy that refuses or cannot be reached is a class of its own, and neither
// its address nor its answer is in the error.
func TestProxyFailures(t *testing.T) {
	refusing, _ := rawServer(t, func(c net.Conn) {
		_, _ = io.WriteString(c, "HTTP/1.1 407 chosen-by-the-proxy\r\nContent-Length: 0\r\n\r\n")
	})
	closed := httptest.NewServer(http.NotFoundHandler())
	closed.Close()
	for name, proxy := range map[string]func(*http.Request) (*url.URL, error){
		"refuses":     proxyFor(t, refusing),
		"not there":   proxyFor(t, closed.URL),
		"bad setting": func(*http.Request) (*url.URL, error) { return nil, errors.New("proxy http://user:hidden-word@x") },
	} {
		c, sleeps := newTestClient()
		c.transport = registryTransport(time.Second, proxy)
		_, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10})
		if got := classOf(t, err); got != classProxy || len(*sleeps) != RetryAttempts-1 {
			t.Errorf("%s: %v, class %s, waits %v; want the proxy class and every retry", name, err, got, *sleeps)
		}
		for _, hidden := range []string{"chosen-by-the-proxy", "hidden-word", "127.0.0.1"} {
			if strings.Contains(err.Error(), hidden) {
				t.Errorf("%s: the message holds %q: %v", name, hidden, err)
			}
		}
	}
}

// dnsRig is a session over bases that answer by name: a host in failing does not
// resolve that many more times.
func dnsRig(t *testing.T, failing map[string]int, answer func(req *http.Request) int) (s *session, asked *[]string, sleeps *[]time.Duration) {
	t.Helper()
	c, sleeps := newTestClient()
	now := time.Unix(0, 0)
	record := c.clock.Sleep
	c.clock = Clock{Now: func() time.Time { return now }, Sleep: func(ctx context.Context, d time.Duration) {
		now = now.Add(d)
		record(ctx, d)
	}}
	asked = &[]string{}
	c.transport = roundTrip(func(req *http.Request) (*http.Response, error) {
		*asked = append(*asked, req.URL.Host)
		if n := failing[req.URL.Host]; n > 0 {
			failing[req.URL.Host] = n - 1
			return nil, &net.OpError{Op: "dial", Err: &net.DNSError{Err: "no such host", Name: req.URL.Host, IsNotFound: true}}
		}
		status := answer(req)
		if status == 0 {
			return nil, &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}
		}
		return respond(req, status, nil, "ok"), nil
	})
	return &session{client: c}, asked, sleeps
}

func TestAHostThatDoesNotResolve(t *testing.T) {
	const never = 1 << 20
	second := []time.Duration{time.Second, time.Second, time.Second, time.Second, time.Second}
	for _, tc := range []struct {
		name    string
		failing map[string]int
		status  int
		bases   []string
		opts    requestOptions
		asked   string
		waits   []time.Duration
		err     string // "" when it is served
	}{
		{"for good", map[string]int{"a.test": never}, 200, []string{"a.test"}, requestOptions{}, strings.Repeat("a.test ", 6), second, "the host a.test could not be resolved"},
		{"until the third try", map[string]int{"a.test": 2}, 200, []string{"a.test"}, requestOptions{}, strings.Repeat("a.test ", 3), second[:2], ""},
		{"another base first", map[string]int{"a.test": never}, 200, []string{"a.test", "b.test"}, requestOptions{}, "a.test b.test ", nil, ""},
		{"neither, one wait for both", map[string]int{"a.test": never, "b.test": never}, 200, []string{"a.test", "b.test"}, requestOptions{}, strings.Repeat("a.test b.test ", 6), second, "the host b.test could not be resolved"},
		{"another base's answer stands", map[string]int{"a.test": never}, 404, []string{"a.test", "b.test"}, requestOptions{}, "a.test b.test ", nil, "no tag at http://b.test/v2/r/x"},
		{"a single attempt", map[string]int{"a.test": never}, 200, []string{"a.test"}, requestOptions{single: true}, "a.test ", nil, "the host a.test could not be resolved"},
	} {
		s, asked, sleeps := dnsRig(t, tc.failing, func(*http.Request) int { return tc.status })
		var bases []string
		for _, b := range tc.bases {
			bases = append(bases, "http://"+b+"/r")
		}
		tc.opts.maxBytes = 10
		_, _, err := s.fetchAcrossBases(context.Background(), bases, "x", notFoundUnpublished, tc.opts)
		if (tc.err == "") != (err == nil) || (err != nil && !strings.Contains(err.Error(), tc.err)) {
			t.Errorf("%s: %v, want %q", tc.name, err, tc.err)
		}
		if got := strings.Join(*asked, " ") + " "; got != tc.asked {
			t.Errorf("%s: asked %q, want %q", tc.name, got, tc.asked)
		}
		if len(*sleeps) != len(tc.waits) {
			t.Errorf("%s: waited %v, want %v", tc.name, *sleeps, tc.waits)
		}
	}
}

// A refused connection is no answer: the host that did not resolve is waited
// for, and it is the one named, wherever it stands among the bases. An answer
// is reported as it is without that host.
func TestTheHostThatDidNotResolveIsNamed(t *testing.T) {
	const never = 1 << 20
	again := strings.Repeat(" a.test", 5)
	const unresolvedText = "the host a.test could not be resolved"
	for _, tc := range []struct {
		bases  string
		status map[string]int // 0 refuses the connection
		asked  string
		waits  int
		err    string
	}{
		{"a.test b.test", nil, "a.test b.test" + again, 5, unresolvedText},
		{"b.test a.test", nil, "b.test a.test" + again, 5, unresolvedText},
		{"b.test a.test c.test", nil, "b.test a.test c.test" + again, 5, unresolvedText},
		{"a.test b.test c.test", map[string]int{"b.test": 403}, "a.test b.test", 0, "http://b.test/v2/r/x returned 403"},
		{"a.test b.test", map[string]int{"b.test": 400}, "a.test b.test", 0, "http://b.test/v2/r/x returned unexpected status 400"},
	} {
		var bases []string
		for _, b := range strings.Fields(tc.bases) {
			bases = append(bases, "http://"+b+"/r")
		}
		for name, lookup := range map[string]func(s *session) error{
			"a request": func(s *session) error {
				_, _, err := s.fetchAcrossBases(context.Background(), bases, "x", notFoundUnpublished, requestOptions{maxBytes: 10})
				return err
			},
			"a signature lookup": func(s *session) error {
				_, _, err := s.fetchAcrossBases(context.Background(), bases, "x", notFoundUnpublished, requestOptions{maxBytes: 10, signature: true})
				return err
			},
			"a listing": func(s *session) error {
				var l referrerListing
				if _, err := s.listingIndex(context.Background(), bases, "x", "", false, &l); err != nil {
					return err
				}
				return l.unread
			},
		} {
			s, asked, sleeps := dnsRig(t, map[string]int{"a.test": never}, func(req *http.Request) int { return tc.status[req.URL.Host] })
			err := lookup(s)
			wantAsked := tc.asked
			if name != "a request" && tc.status["b.test"] == http.StatusForbidden {
				wantAsked += " c.test" // a 403 does not end these two
			}
			if err == nil || !strings.Contains(err.Error(), tc.err) {
				t.Errorf("%s from %s: %v, want %q", name, tc.bases, err, tc.err)
			}
			if got := strings.Join(*asked, " "); got != wantAsked || len(*sleeps) != tc.waits {
				t.Errorf("%s from %s: asked %q with %d waits, want %q with %d", name, tc.bases, got, len(*sleeps), wantAsked, tc.waits)
			}
		}
	}
}

// The time is the call's, not each request's.
func TestTheDNSWaitIsTheCallsOwn(t *testing.T) {
	s, _, sleeps := dnsRig(t, map[string]int{"a.test": 1 << 20}, nil)
	for range 3 {
		if _, _, err := s.fetchAcrossBases(context.Background(), []string{"http://a.test/r"}, "x", notFoundUnpublished, requestOptions{maxBytes: 10}); err == nil {
			t.Fatal("served")
		}
	}
	if len(*sleeps) != 5 {
		t.Errorf("three requests of one call waited %v, want five waits of 1 s in all", *sleeps)
	}
}

// endless is a body without an end. It counts what is read of it.
type endless struct{ read int64 }

func (e *endless) Read(p []byte) (int, error) {
	e.read += int64(len(p))
	return len(p), nil
}

func TestReadLimitedStopsAtTheFirstByteBeyond(t *testing.T) {
	for _, limit := range []int64{-1, 0, 1, 4096, 100_000} {
		body := &endless{}
		if _, err := readLimited(body, limit); !errors.Is(err, errBodyTooLarge) {
			t.Errorf("limit %d: %v, want the limit's error", limit, err)
		}
		if most := max(limit, 0) + 1; body.read > most {
			t.Errorf("limit %d: read %d bytes, want at most %d", limit, body.read, most)
		}
		if limit < 0 {
			continue
		}
		if b, err := readLimited(io.LimitReader(&endless{}, limit), limit); err != nil || int64(len(b)) != limit {
			t.Errorf("a body of exactly %d bytes: %d bytes, %v", limit, len(b), err)
		}
	}
}
