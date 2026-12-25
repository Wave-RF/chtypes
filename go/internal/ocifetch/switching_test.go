package ocifetch

// switching_test.go: a 101 Switching Protocols, which nothing here asks for, is
// an answer like any other unexpected status (docs/guides/fetch-v1.md §2). The
// server is a raw one, and says whether a connection stays open.

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

const switching = "HTTP/1.1 101 Switching Protocols\r\nUpgrade: other\r\nConnection: Upgrade\r\n\r\n"

// switchServer answers every request with the bytes of answer and then waits for
// the other end to close.
type switchServer struct {
	addr  string
	mu    sync.Mutex
	open  int
	asked int
	ready chan struct{} // one value for each answer
}

func newSwitchServer(t *testing.T, answer string) *switchServer {
	t.Helper()
	l, err := new(net.ListenConfig).Listen(t.Context(), "tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &switchServer{addr: l.Addr().String(), ready: make(chan struct{}, 100)}
	t.Cleanup(func() { _ = l.Close() })
	go func() {
		for {
			conn, err := l.Accept()
			if err != nil {
				return
			}
			go s.handle(conn, answer)
		}
	}()
	return s
}

func (s *switchServer) handle(conn net.Conn, answer string) {
	defer func() { _ = conn.Close() }()
	r := bufio.NewReader(conn)
	if _, err := http.ReadRequest(r); err != nil {
		return
	}
	s.count(1, 1)
	defer s.count(-1, 0)
	_, _ = io.WriteString(conn, answer)
	s.ready <- struct{}{}
	_, _ = io.Copy(io.Discard, r)
}

func (s *switchServer) count(open, asked int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.open += open
	s.asked += asked
}

// wantClosed fails unless the server was asked and every connection to it ends.
func (s *switchServer) wantClosed(t *testing.T) {
	t.Helper()
	for deadline := time.Now().Add(3 * time.Second); ; time.Sleep(time.Millisecond) {
		s.mu.Lock()
		open, asked := s.open, s.asked
		s.mu.Unlock()
		if asked == 0 {
			t.Error("the server was not asked")
			return
		}
		if open == 0 {
			return
		}
		if time.Now().After(deadline) {
			t.Errorf("%d of %d connections are still open", open, asked)
			return
		}
	}
}

// inTime fails unless f returns within limit.
func inTime(t *testing.T, limit time.Duration, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() { defer close(done); f() }()
	select {
	case <-done:
	case <-time.After(limit):
		t.Fatalf("the call has not ended after %v", limit)
	}
}

// ofBases are the calls that ask a base, for line and about an installed build: each gives its error, or with none the warnings it has.
func (r *entryRig) ofBases(ctx context.Context, line string, installed *Resolved) map[string]func(*Options) ([]string, error) {
	return map[string]func(*Options) ([]string, error){
		"a fetch": func(o *Options) ([]string, error) {
			res, err := Ensure(ctx, Request{Spelling: line, Platform: rigPlatform}, o)
			if err != nil {
				return nil, err
			}
			return res.Warnings, nil
		},
		"a resolve": func(o *Options) ([]string, error) { _, w, err := Resolve(ctx, line, o); return w, err },
		"the tags":  func(o *Options) ([]string, error) { _, err := ListTags(ctx, o); return nil, err },
		"the check": func(o *Options) ([]string, error) {
			ResetRevocationMemoForTests()
			return CheckInstalled(ctx, installed, o)
		},
		"the required check": func(o *Options) ([]string, error) {
			ResetRevocationMemoForTests()
			o.RequireRevocationCheck = true
			return CheckInstalled(ctx, installed, o)
		},
	}
}

// From a base and from a redirect's target a 101 is an unexpected status, and the
// next base is asked.
func TestASwitchOfProtocolsIsAnUnexpectedStatus(t *testing.T) {
	r, _, installed := installedRig(t, olderBuild)
	r.publish("26.9", rigBuild{version: "26.9.1.1", build: "20260901.000001", signer: r.trusted})
	r.route("tags/list", []byte(`{"name":"main/chtypes","tags":["26.8","26.9"]}`))
	raw := newSwitchServer(t, switching)
	to := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Location", "http://"+raw.addr+req.URL.Path)
		w.WriteHeader(http.StatusTemporaryRedirect)
	}))
	t.Cleanup(to.Close)
	main := r.base("main")
	path := strings.TrimPrefix(main, r.origin)
	for from, base := range map[string]string{"a base": "http://" + raw.addr + path, "a redirect's target": to.URL + path} {
		for name, call := range r.ofBases(context.Background(), "26.9", installed) {
			inTime(t, 10*time.Second, func() {
				w, err := call(r.opts(func(o *Options) { o.Bases = []string{base} }))
				text := strings.Join(w, "\n")
				if err != nil {
					text = err.Error()
				}
				if (err == nil) != (name == "the check") || err != nil && fetchErrorOf(err) != CodeSourceUnreachable || !strings.Contains(text, "unexpected status 101") {
					t.Errorf("%s, %s alone: %q, %v; want an unexpected status 101", name, from, w, err)
				}
			})
		}
		raw.wantClosed(t)
	}
	// The next base has what the first one does not.
	for name, call := range r.ofBases(context.Background(), "26.9", installed) {
		if name == "the check" || name == "the required check" {
			continue // a listing a base did not give is said, whatever the next one has
		}
		inTime(t, 10*time.Second, func() {
			if w, err := call(r.opts(func(o *Options) { o.Bases = []string{"http://" + raw.addr + path, main} })); err != nil {
				t.Errorf("%s with a second base: %q, %v; want its answer", name, w, err)
			}
		})
	}
	raw.wantClosed(t)
}

// From a realm it is no token: the 401 stands.
func TestARealmThatSwitchesProtocolsGivesNoToken(t *testing.T) {
	r, _, installed := installedRig(t, olderBuild)
	raw := newSwitchServer(t, switching)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("WWW-Authenticate", `Bearer realm="http://`+raw.addr+`/token"`)
		w.WriteHeader(http.StatusUnauthorized)
	}))
	t.Cleanup(srv.Close)
	for name, call := range r.ofBases(context.Background(), "26.8", installed) {
		inTime(t, 10*time.Second, func() {
			_, err := call(r.opts(func(o *Options) { o.Bases = []string{srv.URL + "/main/chtypes"} }))
			if want := map[bool]ErrorCode{false: CodeSourceUnauthorized}[name == "the check"]; fetchErrorOf(err) != want {
				t.Errorf("%s: %v, want %q", name, err, want)
			}
		})
	}
	raw.wantClosed(t)
}

// A server that begins such an answer and does not end it holds no call: a cancel
// and a deadline end each, at a base, at a redirect's target and at a realm.
func TestAnUnfinishedSwitchHoldsNoCall(t *testing.T) {
	r, _, installed := installedRig(t, olderBuild)
	raw := newSwitchServer(t, strings.TrimSuffix(switching, "\r\n"))
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if strings.HasPrefix(req.URL.Path, "/v2/realm/") {
			w.Header().Set("WWW-Authenticate", `Bearer realm="http://`+raw.addr+`/token"`)
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Location", "http://"+raw.addr+req.URL.Path)
		w.WriteHeader(http.StatusTemporaryRedirect)
	}))
	t.Cleanup(srv.Close)
	for from, base := range map[string]string{
		"a base": "http://" + raw.addr + "/main/chtypes", "a redirect's target": srv.URL + "/main/chtypes", "a realm": srv.URL + "/realm/chtypes",
	} {
		only := func(o *Options) { o.Bases = []string{base} }
		for name := range r.ofBases(context.Background(), "26.8", installed) {
			ctx, cancel := context.WithCancel(context.Background())
			go func() { <-raw.ready; cancel() }()
			inTime(t, 5*time.Second, func() {
				if _, err := r.ofBases(ctx, "26.8", installed)[name](r.opts(only)); !errors.Is(err, context.Canceled) {
					t.Errorf("%s, canceled at %s: %v, want context.Canceled", name, from, err)
				}
			})
			cancel()
		}
		// The check's own deadline, which no status takes the place of. The text holds
		// the base's port, so the status is looked for in its words.
		was := revocationCheckDeadline
		revocationCheckDeadline = 100 * time.Millisecond
		for _, required := range []bool{false, true} {
			ResetRevocationMemoForTests()
			inTime(t, 5*time.Second, func() {
				w, err := CheckInstalled(context.Background(), installed, r.opts(only, func(o *Options) { o.RequireRevocationCheck = required }))
				if text := strings.Join(w, "\n"); !required && (err != nil || !strings.Contains(text, "revocation status not checked for ") || strings.Contains(text, " returned 401")) ||
					required && fetchErrorOf(err) != CodeSourceUnreachable {
					t.Errorf("the check's deadline at %s, required %v: %q, %v", from, required, w, err)
				}
			})
			<-raw.ready
		}
		revocationCheckDeadline = was
		raw.wantClosed(t)
	}
}
