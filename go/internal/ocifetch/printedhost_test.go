package ocifetch

// printedhost_test.go: a host that a server named, as a warning or an error
// shows it (docs/guides/fetch-v1.md §8, "What an error may print").

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"strings"
	"testing"
)

// namedHosts are the hosts, some with a port, that a Location or a realm may
// name, and whether a message may show each: only one of letters, digits, '.',
// '_', ':' and '-', or an address in its brackets, of at most 255 bytes.
var namedHosts = []struct {
	host  string
	shown bool
}{
	{"b.test", true}, {"b.test:8443", true}, {"B_1-c.test", true}, {"192.0.2.1:8443", true}, {"[2001:db8::1]:8443", true},
	{longHost(255), true}, {longHost(255) + ":8443", true},
	{longHost(256), false}, {longHost(256) + ":8443", false}, {strings.Repeat("a.", 2000) + "test", false},
}

// longHost is a host of n characters whose labels are short.
func longHost(n int) string {
	return strings.Repeat(strings.Repeat("a", 40)+".", n/41+1)[:n-1] + "a"
}

// refusedHosts are hosts that no URL has: nothing is asked of one, and no message
// shows it.
var refusedHosts = []string{
	"a'b.test", "a(b).test", "a!b.test", "a$b.test", "a&b.test", "a*b.test", "a+b.test", "a,b.test", "a;b.test", "a=b.test", "a<b>.test",
	"a~b.test", "a)b.test", "a>b.test", `a"b.test`, strings.Repeat("a", 64) + ".test", "-a.test", "a-.test", "a..test", "a.test.", "127.1", "[::1%25a]",
}

func TestARefusedHostIsNeitherAskedNorShown(t *testing.T) {
	for _, host := range refusedHosts {
		for _, at := range []string{host, host + ":8443"} {
			c, _ := newTestClient()
			asked := 0
			c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
				asked++
				if strings.HasSuffix(r.URL.Path, "/realm") {
					return respond(r, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="https://` + strings.ReplaceAll(at, `"`, `\"`) + `/token"`}}, ""), nil
				}
				return respond(r, http.StatusFound, http.Header{"Location": {"https://" + at + "/y"}}, ""), nil
			})
			_, target := c.doGet(context.Background(), "https://b.test/location", requestOptions{maxBytes: 10})
			answer, err := c.doGet(context.Background(), "https://b.test/realm", requestOptions{maxBytes: 10})
			if target == nil || err != nil || answer.status != http.StatusUnauthorized || asked != 2 {
				t.Errorf("%.40q: %v; %+v, %v; %d requests, want the target and the realm refused and two requests", at, target, answer, err, asked)
				continue
			}
			for _, text := range append(c.warnings, target.Error(), fmt.Sprintf("%+v", answer)) {
				if strings.Contains(text, host) {
					t.Errorf("%.40q is in %q", host, text)
				}
			}
		}
	}
}

func shownAt(host string, shown bool) string {
	if shown {
		return "https://" + host
	}
	return "https://(unreadable host)"
}

// realmsWarning is the one warning of a call whose 401 names realm, which
// answers without a token.
func realmsWarning(t *testing.T, realm string) string {
	t.Helper()
	c, _ := newTestClient()
	asked := 0
	c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "a.test" {
			return respond(r, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="` + strings.ReplaceAll(realm, `"`, `\"`) + `"`}}, ""), nil
		}
		asked++
		return respond(r, http.StatusOK, nil, `{"no":"token"}`), nil
	})
	if _, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10}); err != nil || asked != 1 || len(c.warnings) != 1 {
		t.Fatalf("the realm %.60q: %v, asked %d times, warnings %.300q; want one of each and no error", realm, err, asked, c.warnings)
	}
	return c.warnings[0]
}

func tokenServerWarning(at string) string {
	return "chtypes: the token server at " + at + " sent an answer that could not be read; the request goes on without a token"
}

// targetsError is the error of a call that is redirected to location, where the
// request ends with failure.
func targetsError(t *testing.T, location string, failure error) string {
	t.Helper()
	c, _ := newTestClient()
	asked := 0
	c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "a.test" {
			return respond(r, http.StatusFound, http.Header{"Location": {location}}, ""), nil
		}
		asked++
		return nil, failure
	})
	_, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10, single: true})
	if err == nil || asked != 1 {
		t.Fatalf("the target %.60q: %v, asked %d times; want an error and one request", location, err, asked)
	}
	return err.Error()
}

func redirectFailure(at string) string {
	return "chtypes: exhausted 1 attempts fetching https://a.test/x: the request failed (after a redirect to " + at + ") [CHTYPES_SOURCE_UNREACHABLE]"
}

// A token server is named by its scheme and host in the one warning about its
// answer, whole.
func TestATokenServersHostIsShownOnlyInItsForm(t *testing.T) {
	for _, tc := range namedHosts {
		if got, want := realmsWarning(t, "https://"+tc.host+"/token?q=1"), tokenServerWarning(shownAt(tc.host, tc.shown)); got != want {
			t.Errorf("a realm at %.40q:\n got %.400q\nwant %.400q", tc.host, got, want)
		}
	}
}

// A redirect's target is named by its scheme and host in the error of a request
// that failed there, whole; one that did not resolve by its host.
func TestARedirectsTargetIsShownOnlyInItsForm(t *testing.T) {
	for _, tc := range namedHosts {
		location := "https://" + tc.host + "/y?q=1"
		if got, want := targetsError(t, location, errors.New("planted")), redirectFailure(shownAt(tc.host, tc.shown)); got != want {
			t.Errorf("a target %.40q that fails:\n got %.400q\nwant %.400q", tc.host, got, want)
		}
		host := shownAt(tc.host, false)
		if tc.shown {
			host = mustParse(t, location).Hostname()
		}
		want := "chtypes: fetching https://a.test/x: the host " + host + " could not be resolved [CHTYPES_SOURCE_UNREACHABLE]"
		if got := targetsError(t, location, &net.DNSError{IsNotFound: true}); got != want {
			t.Errorf("a target %.40q that does not resolve:\n got %.400q\nwant %.400q", tc.host, got, want)
		}
	}
}

// A request that never left its origin is not said to have been redirected,
// whether no redirect was followed or one to the same origin.
func TestAFailureAtTheFirstOriginNamesNoRedirect(t *testing.T) {
	for name, location := range map[string]string{"no redirect": "", "a path": "/y", "the origin's own port": "https://a.test:443/y", "the host in upper case": "https://A.TEST/y"} {
		c, _ := newTestClient()
		asked := 0
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			if asked++; asked == 1 && location != "" {
				return respond(r, http.StatusFound, http.Header{"Location": {location}}, ""), nil
			}
			return nil, errors.New("planted")
		})
		_, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10, single: true})
		const want = "chtypes: exhausted 1 attempts fetching https://a.test/x: the request failed [CHTYPES_SOURCE_UNREACHABLE]"
		if err == nil || err.Error() != want || asked != 1+min(1, len(location)) {
			t.Errorf("%s: %v after %d requests, want %s", name, err, asked, want)
		}
	}
}
