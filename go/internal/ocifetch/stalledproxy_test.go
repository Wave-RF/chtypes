package ocifetch

// stalledproxy_test.go: an https base behind a proxy that takes the connection
// and then says nothing. The call's deadline, its cancel and the connect limit
// each end the call, and the connection too (docs/guides/fetch-v1.md §7).

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// stalledProxy is a proxy that answers CONNECT and is silent in the tunnel, or,
// with mute, never answers. It tells of each connection it holds, and counts
// those that are open.
type stalledProxy struct {
	url  string
	held chan struct{}
	open atomic.Int32
	all  atomic.Int32
}

func newStalledProxy(t *testing.T, mute bool) *stalledProxy {
	t.Helper()
	ln, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	p := &stalledProxy{url: "http://" + ln.Addr().String(), held: make(chan struct{}, 1000)}
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			p.open.Add(1)
			p.all.Add(1)
			go func() {
				defer func() { _ = conn.Close(); p.open.Add(-1) }()
				in := bufio.NewReader(conn)
				if req, err := http.ReadRequest(in); err != nil || req.Method != http.MethodConnect {
					return
				}
				if !mute {
					_, _ = io.WriteString(conn, "HTTP/1.1 200 OK\r\n\r\n")
				}
				p.held <- struct{}{}
				_, _ = io.Copy(io.Discard, in) // until the client closes
			}()
		}
	}()
	return p
}

// wantClosed fails unless every connection to p ends within limit.
func (p *stalledProxy) wantClosed(t *testing.T, name string, limit time.Duration) {
	t.Helper()
	for end := time.Now().Add(limit); p.open.Load() != 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			t.Errorf("%s: %d connections to the proxy are open %v after the call", name, p.open.Load(), limit)
			return
		}
	}
}

func TestAProxyThatSaysNothingHoldsNoCall(t *testing.T) {
	const base = "https://no-such-host.invalid/r"
	calls := map[string]func(ctx context.Context, res *Resolved, o *Options) error{
		"a list of tags": func(ctx context.Context, _ *Resolved, o *Options) error { _, err := ListTags(ctx, o); return err },
		"a fetch": func(ctx context.Context, _ *Resolved, o *Options) error {
			return endingCalls["a fetch"](ctx, published{}, o)
		},
		"a resolve": func(ctx context.Context, _ *Resolved, o *Options) error {
			return endingCalls["a resolve"](ctx, published{}, o)
		},
		"a check": func(ctx context.Context, res *Resolved, o *Options) error {
			strictCheck(o)
			_, err := CheckInstalled(ctx, res, o)
			return err
		},
	}
	for name, call := range calls {
		for _, mute := range []bool{false, true} {
			for _, how := range []string{"a cancel", "a deadline", "the connect limit"} {
				name := name + ", " + how
				if mute {
					name += ", no answer to CONNECT"
				} else {
					name += ", a silent tunnel"
				}
				r, _, res := installedRig(t, olderBuild)
				if !strings.HasPrefix(name, "a check") {
					r.cache = t.TempDir()
				}
				ResetRevocationMemoForTests()
				proxy := newStalledProxy(t, mute)
				was := environmentsProxy
				environmentsProxy = proxyFor(t, proxy.url)
				t.Cleanup(func() { environmentsProxy = was })
				limit := 150 * time.Millisecond
				o := r.opts(func(o *Options) { o.Bases = []string{base}; o.ConnectTimeout, o.IdleReadTimeout = limit, time.Minute })
				if how == "the connect limit" {
					var err error
					start := time.Now()
					inTime(t, 10*time.Second, func() { err = call(context.Background(), res, o) })
					if fetchErrorOf(err) != CodeSourceUnreachable || !strings.Contains(err.Error(), transportClasses[classConnectTimeout].text) {
						t.Errorf("%s: %v; want the connect limit's error", name, err)
					}
					if took := time.Since(start); took < limit {
						t.Errorf("%s: over after %v, before the limit", name, took)
					}
				} else {
					o.ConnectTimeout = 400 * time.Millisecond // the connection is not the call's, and ends by its own limit
					err, ctxErr := endedCall(t, how, proxy.held, func(ctx context.Context) error { return call(ctx, res, o) })
					if ctxErr == nil || !errors.Is(err, ctxErr) {
						t.Errorf("%s: %v; want %v", name, err, ctxErr)
					}
				}
				if proxy.all.Load() == 0 {
					t.Errorf("%s: the proxy was not asked", name)
				}
				proxy.wantClosed(t, name, 3*time.Second)
			}
		}
	}
}

// The limit ends with the connection: an answer that takes longer than it, and a
// second request on the same connection after it, are read.
func TestTheConnectLimitEndsWithTheConnection(t *testing.T) {
	const limit = 200 * time.Millisecond
	slow := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_ = http.NewResponseController(w).Flush()
		time.Sleep(2 * limit)
		_, _ = io.WriteString(w, "whole")
	})
	for _, http2 := range []bool{false, true} {
		srv := httptest.NewUnstartedServer(slow)
		srv.EnableHTTP2 = http2
		srv.StartTLS()
		tr := registryTransport(limit, func(*http.Request) (*url.URL, error) { return nil, nil })
		tr.TLSClientConfig = srv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()
		tr.TLSClientConfig.NextProtos = nil
		c, sleeps := newTestClient()
		c.transport = tr
		for i := range 2 {
			res, err := c.doGet(context.Background(), srv.URL+"/x", requestOptions{maxBytes: 100})
			if err != nil || string(res.body) != "whole" || len(*sleeps) != 0 {
				t.Errorf("http2 %v, request %d: %+v, %v after waits %v", http2, i, res, err, *sleeps)
			}
		}
		tr.CloseIdleConnections()
		srv.Close()
	}
}
