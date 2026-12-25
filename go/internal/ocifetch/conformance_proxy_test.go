package ocifetch

// conformance_proxy_test.go — the stand-in proxy of a case (docs/guides/
// fetch-v1.md §10, "The stand-in proxy"), and the exceptions that were decided
// (expect_in). Every binding's runner has the same rules and the same plants.

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
)

// confException is what a case expects in one binding, in place of its expect,
// and why.
type confException struct {
	Reason string     `json:"reason"`
	Expect confExpect `json:"expect"`
}

// decidedExceptions names every case in which one binding answers otherwise than
// the rest: the same list as the generator's (scripts/fetch-v1/genfixtures/
// checks.go), so that a corpus cannot let a difference pass by itself.
var decidedExceptions = map[string][]string{
	"https-proxy":                                  {"python"},
	"https-proxy-certificate-expired":              {"python"},
	"https-proxy-certificate-next-base":            {"python"},
	"https-proxy-certificate-unknown-ca":           {"python"},
	"https-proxy-certificate-wrong-name":           {"python"},
	"https-proxy-http-base":                        {"python"},
	"https-proxy-http-base-certificate-expired":    {"python"},
	"https-proxy-http-base-certificate-unknown-ca": {"python"},
	"https-proxy-http-base-certificate-wrong-name": {"python"},
	"https-proxy-http-variable-alone":              {"python"},
	"https-proxy-https-variable-alone":             {"python"},
	"https-proxy-password":                         {"python"},
	"https-proxy-realm":                            {"python"},
	"https-proxy-redirect-http-to-https":           {"python"},
	"https-proxy-redirect-past-no-proxy":           {"python"},
	"https-proxy-redirect-target":                  {"python"},
}

// applyExceptions refuses a corpus whose expect_in is not that list, and gives
// each case what it expects in this binding.
func applyExceptions(cases []confCase, binding string) error {
	for i := range cases {
		c := &cases[i]
		decided := decidedExceptions[c.ID]
		for name := range c.ExpectIn {
			if !slices.Contains(decided, name) {
				return fmt.Errorf("case %s: expect_in has an entry for %s, which is not on the list of decided exceptions", c.ID, name)
			}
		}
		for _, name := range decided {
			e, held := c.ExpectIn[name]
			switch {
			case !held:
				return fmt.Errorf("case %s: it is on the list of decided exceptions for %s and has no expect_in entry for it", c.ID, name)
			case strings.TrimSpace(e.Reason) == "":
				return fmt.Errorf("case %s: expect_in for %s gives no reason", c.ID, name)
			case reflect.DeepEqual(e.Expect, c.Expect):
				return fmt.Errorf("case %s: expect_in for %s is the same as expect", c.ID, name)
			}
		}
		if e, held := c.ExpectIn[binding]; held {
			c.Expect = e.Expect
		}
	}
	return nil
}

// proxySeen is what a case's stand-in proxy saw (server.py: GET /_proxy/s-<id>).
type proxySeen struct {
	Listening   bool              `json:"listening"`
	Connections []proxyConnection `json:"connections"`
}

type proxyConnection struct {
	TLS   bool   `json:"tls"`
	First string `json:"first"`
	Sent  int    `json:"sent"` // bytes inside TLS
}

// askProxy reads path from the fixture server into v. Its client names no proxy:
// the default one would read the proxy variables, once for the whole process,
// before the case has set them.
func askProxy(port int, path string, v any) error {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d%s", port, path), nil)
	if err != nil {
		return err
	}
	resp, err := (&http.Client{Transport: &http.Transport{DisableKeepAlives: true}}).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s answered %d", path, resp.StatusCode)
	}
	return json.NewDecoder(resp.Body).Decode(v)
}

// openProxy opens the case's stand-in proxy and returns its host and port.
func openProxy(port int, caseID string) (string, error) {
	var opened struct {
		At string `json:"at"`
	}
	err := askProxy(port, "/_proxy/open/s-"+caseID, &opened)
	return opened.At, err
}

// checkProxy holds what the stand-in proxy saw to expect.proxy; empty is right.
func checkProxy(want string, excluded []string, seen proxySeen) string {
	if !seen.Listening {
		return "proxy: the stand-in proxy was not listening"
	}
	for _, c := range seen.Connections {
		for _, text := range excluded {
			if strings.Contains(c.First, text) {
				return fmt.Sprintf("proxy: the first bytes of a connection contain %q", text)
			}
		}
	}
	n := len(seen.Connections)
	if want == "unasked" {
		if n > 0 {
			return fmt.Sprintf("proxy: %d connection(s), want none", n)
		}
		return ""
	}
	if want != "tls" && want != "plain" && want != "untrusted" {
		return fmt.Sprintf("proxy: expect.proxy is %q, not unasked, tls, plain or untrusted", want)
	}
	if n == 0 {
		return "proxy: no connection, want " + want
	}
	for _, c := range seen.Connections {
		if want != "plain" && !c.TLS {
			return "proxy: a connection began in the clear, want a TLS handshake"
		}
		if want == "untrusted" && c.Sent > 0 {
			return fmt.Sprintf("proxy: %d byte(s) sent to a proxy whose certificate does not verify", c.Sent)
		}
		if want == "plain" && c.TLS {
			return "proxy: a connection began with a TLS handshake, want one in the clear"
		}
	}
	return ""
}

// proxyVariable is whether name is one of the variables that name a proxy.
func proxyVariable(name string) bool { return strings.HasSuffix(strings.ToLower(name), "_proxy") }

// namesProxy is whether a case's env names a proxy.
func namesProxy(c confCase) bool {
	for name := range c.Env {
		if proxyVariable(name) {
			return true
		}
	}
	return false
}

// namesNoHost is whether a case has a base whose host does not resolve (RFC 6761:
// no name under .invalid does). Such a name must be looked up by the client
// itself, and a proxy would do that in its place.
func namesNoHost(c confCase) bool {
	for _, base := range c.Request.Bases {
		if u, err := url.Parse(base); err == nil && strings.HasSuffix(u.Hostname(), ".invalid") {
			return true
		}
	}
	return false
}

// runInOwnProcess runs one pair in a process of its own, for a case that names a
// proxy or must have none: net/http reads the proxy variables once in a process,
// so in this one they hold what the first request found.
func runInOwnProcess(t confT, fixturesDir, subroot string, port, port2 int, c confCase, transport string) reportResult {
	t.Helper()
	corpus := "fetch-v1"
	if subroot != "" {
		corpus = "fetch-v2"
	}
	notices := ""
	for _, line := range c.Expect.Notices {
		notices += line + "\n"
	}
	spec := pipedSpec{Corpus: corpus, Dir: fixturesDir, Case: c.ID, Transport: transport, Port: port, Port2: port2, Verdict: filepath.Join(t.TempDir(), "verdict.json")}
	row := reportResult{ID: c.ID, Transport: transport, Verdict: "pass"}
	if problem := runPipedSpec(t, spec, notices); problem != "" {
		row.Verdict, row.Detail = "fail", problem
	}
	return row
}

// plantExceptions: a corpus that lets a difference pass that nobody decided is
// refused, and so is one that has lost a decided one.
func plantExceptions(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join(repoCorpus(t), "cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	const listed = "https-proxy"
	for _, p := range []struct {
		name, id string
		edit     func(c map[string]any)
		want     string
	}{
		{"unplanted", listed, func(map[string]any) {}, ""},
		{"not on the list", "line-ok", func(c map[string]any) {
			c["expect_in"] = map[string]any{"python": map[string]any{"reason": "planted", "expect": c["expect"]}}
		}, "case line-ok: expect_in has an entry for python, which is not on the list of decided exceptions"},
		{"missing", listed, func(c map[string]any) { delete(c, "expect_in") },
			"case https-proxy: it is on the list of decided exceptions for python and has no expect_in entry for it"},
		{"no reason", listed, func(c map[string]any) {
			c["expect_in"].(map[string]any)["python"].(map[string]any)["reason"] = " "
		}, "case https-proxy: expect_in for python gives no reason"},
		{"no difference", listed, func(c map[string]any) {
			c["expect_in"].(map[string]any)["python"].(map[string]any)["expect"] = c["expect"]
		}, "case https-proxy: expect_in for python is the same as expect"},
	} {
		var doc map[string]any
		if err := json.Unmarshal(raw, &doc); err != nil {
			t.Fatal(err)
		}
		for _, one := range doc["cases"].([]any) {
			if c := one.(map[string]any); c["id"] == p.id {
				p.edit(c)
				doc["cases"] = []any{c}
				break
			}
		}
		planted, err := json.Marshal(doc)
		if err != nil {
			t.Fatal(err)
		}
		got := ""
		var cf casesFile
		if err := decodeCorpus(planted, &cf); err != nil {
			got = err.Error()
		}
		if got != p.want || len(doc["cases"].([]any)) != 1 {
			t.Errorf("NOT CAUGHT: %s: got %q, want %q", p.name, got, p.want)
			continue
		}
		t.Logf("caught: %s: %s", p.name, got)
	}
}

// plantProxySeen: each thing a stand-in proxy can have seen, against each that a
// case can expect.
func plantProxySeen(t *testing.T) {
	over := proxyConnection{TLS: true, First: "\x16\x03\x01"}
	plain := proxyConnection{First: "CONNECT registry.invalid:443 HTTP/1.1\r\n\r\n"}
	told := proxyConnection{First: "Proxy-Authorization: Basic planted"}
	for _, p := range []struct {
		want  string
		seen  proxySeen
		found string
	}{
		{"unasked", proxySeen{true, nil}, ""},
		{"tls", proxySeen{true, []proxyConnection{over, over}}, ""},
		{"plain", proxySeen{true, []proxyConnection{plain}}, ""},
		{"unasked", proxySeen{false, nil}, "proxy: the stand-in proxy was not listening"},
		{"unasked", proxySeen{true, []proxyConnection{{}}}, "proxy: 1 connection(s), want none"},
		{"tls", proxySeen{true, nil}, "proxy: no connection, want tls"},
		{"tls", proxySeen{true, []proxyConnection{over, plain}}, "proxy: a connection began in the clear, want a TLS handshake"},
		{"plain", proxySeen{true, []proxyConnection{over}}, "proxy: a connection began with a TLS handshake, want one in the clear"},
		{"plain", proxySeen{true, []proxyConnection{told}}, `proxy: the first bytes of a connection contain "planted"`},
		{"untrusted", proxySeen{true, []proxyConnection{over}}, ""},
		{"untrusted", proxySeen{true, []proxyConnection{plain}}, "proxy: a connection began in the clear, want a TLS handshake"},
		{"untrusted", proxySeen{true, []proxyConnection{{TLS: true, Sent: 9}}}, "proxy: 9 byte(s) sent to a proxy whose certificate does not verify"},
		{"", proxySeen{true, nil}, `proxy: expect.proxy is "", not unasked, tls, plain or untrusted`},
	} {
		if got := checkProxy(p.want, []string{"planted"}, p.seen); got != p.found {
			t.Errorf("NOT CAUGHT: want %q of %+v: got %q, want %q", p.want, p.seen, got, p.found)
		}
	}
}

// plantProxy: the same with a call and a stand-in proxy: a proxy asked in the
// clear, one that is told a password in the clear, and one that is asked at all.
func plantProxy(t *testing.T) {
	if testing.Short() || !httpsPairsRun {
		t.Skip("the https pairs run on Linux only")
	}
	for _, p := range []struct {
		name string
		edit func(c map[string]any)
		want string
	}{
		{"in the clear", setExpect("proxy", "tls"), "proxy: a connection began in the clear, want a TLS handshake"},
		{"a password in the clear", func(c map[string]any) {
			c["env"].(map[string]any)["HTTPS_PROXY"] = "http://proxyuser:Zq7Marker@{proxy}"
		}, "proxy: the first bytes of a connection contain"},
		{"asked at all", setExpect("proxy", "unasked"), "connection(s), want none"},
	} {
		t.Run(p.name, func(t *testing.T) {
			plantedPair{spec: plantSpec{transports: []string{"https"}}, ids: []string{"https-proxy-other-variable"}, edit: p.edit, want: p.want}.run(t)
		})
	}
}
