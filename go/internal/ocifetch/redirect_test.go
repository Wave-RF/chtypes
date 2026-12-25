package ocifetch

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// redirectRules is tests/fixtures/redirect-rules/cases.json, the table of
// single decisions every binding answers alike.
type redirectRules struct {
	Locations []struct{ Name, From, Location, To, Refused string }
	Realms    []struct {
		Name, From, Realm string
		Allowed           bool
	}
	Origins []struct {
		Name, A, B string
		Same       bool
	}
	TokenBases []baseRow `json:"token_bases"`
	Bases      []baseRow
	Tokens     []tokenRow
	Challenges []struct {
		Name     string
		Headers  []string
		Realm    *string
		Readable bool
	}
	DownloadTokens []tokenRow                            `json:"download_tokens"`
	PrintedOrigins []struct{ Name, URL, Printed string } `json:"printed_origins"`
	MalformedBases []malformedBase                       `json:"malformed_bases"`
	BaseSettings   []struct {
		Name, Setting string
		Bases         []string
	} `json:"base_settings"`
	PrintedObjects []printedObject `json:"printed_objects"`
	PrintingWays   []struct {
		Name, Language, Way string
		Of                  []string
	} `json:"printing_ways"`
}

// malformedBase is a base, or a whole value of the variable (Setting), that every
// call that uses a base refuses with Text, and with Code where there is one, and
// without a text of Hidden.
type malformedBase struct {
	Name, Base, Setting, Text string
	Code                      ErrorCode
	Hidden                    []string
	OptionOnly                bool `json:"option_only"`
	WithToken                 bool `json:"with_token"`
}

// printedObject is a setting, or a token a login server gave, and what no printed
// object holds of it. SameAs names the row it prints the same as.
type printedObject struct {
	Name, Token, Base, Printed string
	AnonymousToken             string `json:"anonymous_token"`
	SameAs                     string `json:"same_as"`
	Hidden                     []string
}

type tokenRow struct {
	Name, Token string
	Repeat      int
	Allowed     bool
}

func (r tokenRow) text() string { return strings.Repeat(r.Token, max(r.Repeat, 1)) }

type baseRow struct {
	Name, Base string
	Allowed    bool
}

func readRedirectRules(t *testing.T) redirectRules {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "tests", "fixtures", "redirect-rules", "cases.json"))
	if errors.Is(err, os.ErrNotExist) {
		t.Skipf("SKIPPED: the shared redirect-rules table is not beside this checkout (%v)", err)
	}
	if err != nil {
		t.Fatal(err)
	}
	var rules redirectRules
	if err := json.Unmarshal(raw, &rules); err != nil {
		t.Fatal(err)
	}
	sections := map[string]int{
		"locations": len(rules.Locations), "realms": len(rules.Realms), "origins": len(rules.Origins),
		"token_bases": len(rules.TokenBases), "bases": len(rules.Bases), "tokens": len(rules.Tokens),
		"challenges": len(rules.Challenges), "download_tokens": len(rules.DownloadTokens),
		"printed_origins": len(rules.PrintedOrigins), "malformed_bases": len(rules.MalformedBases),
		"base_settings":   len(rules.BaseSettings),
		"printed_objects": len(rules.PrintedObjects), "printing_ways": len(rules.PrintingWays),
	}
	for name, n := range sections {
		if n == 0 {
			t.Fatalf("the redirect-rules table has no %s", name)
		}
	}
	var table map[string]json.RawMessage
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	for name := range table {
		if _, read := sections[name]; !read && name != "_comment" {
			t.Fatalf("no test here reads the redirect-rules table's %s", name)
		}
	}
	return rules
}

// checkBase is what a call finds of one configured base, with or without a token.
func checkBase(base string, withToken bool) error {
	address, _, err := checkAddress(base)
	if err == nil && withToken {
		err = checkTokenAddress(address)
	}
	return err
}

func TestRedirectRulesTable(t *testing.T) {
	rules := readRedirectRules(t)
	for _, row := range rules.Locations {
		next, why := nextHop(mustParse(t, row.From), row.Location)
		if (row.Refused != "") == (row.To != "") {
			t.Fatalf("location %s: the row is neither followed nor refused", row.Name)
		}
		if row.Refused != "" {
			if why == "" {
				t.Errorf("location %s: followed to %s, want it refused (%s)", row.Name, next, row.Refused)
			}
			continue
		}
		if why != "" || next.String() != row.To {
			t.Errorf("location %s: %v (%s), want %s", row.Name, next, why, row.To)
		}
	}
	for _, row := range rules.Realms {
		if u, why := realmURL(mustParse(t, row.From), row.Realm); (why == "") != row.Allowed {
			t.Errorf("realm %s: %v (%s), want allowed %v", row.Name, u, why, row.Allowed)
		}
	}
	for _, row := range rules.Origins {
		// A URL that is refused has no origin, so it is the same as none.
		a, whyA := parseHTTPURL(row.A)
		b, whyB := parseHTTPURL(row.B)
		if row.Same && whyA+whyB != "" {
			t.Errorf("origin %s: refused: %s%s", row.Name, whyA, whyB)
		}
		if whyA+whyB == "" && (sameOrigin(a, b) != row.Same || sameOrigin(b, a) != row.Same) {
			t.Errorf("origin %s: want same %v", row.Name, row.Same)
		}
	}
	for _, row := range rules.TokenBases {
		if err := checkBase(row.Base, true); (err == nil) != row.Allowed {
			t.Errorf("token base %s: %v, want allowed %v", row.Name, err, row.Allowed)
		}
	}
	for _, row := range rules.Bases {
		if err := checkBase(row.Base, false); (err == nil) != row.Allowed {
			t.Errorf("base %s: %v, want allowed %v", row.Name, err, row.Allowed)
		}
	}
	for _, row := range rules.Tokens {
		if isBearerToken(row.text()) != row.Allowed {
			t.Errorf("token %s: want allowed %v", row.Name, row.Allowed)
		}
	}
	for _, row := range rules.Challenges {
		params, readable := bearerChallenge(row.Headers)
		realm, has := params["realm"]
		if readable != row.Readable || readable && (has != (row.Realm != nil) || has && realm != *row.Realm) {
			t.Errorf("challenge %s: %q, readable %v; want %v, readable %v", row.Name, params, readable, row.Realm, row.Readable)
		}
	}
	for _, row := range rules.DownloadTokens {
		err := checkToken(row.text(), "a setting")
		if (err == nil) != row.Allowed {
			t.Errorf("download token %s: %v, want allowed %v", row.Name, err, row.Allowed)
		}
		if want := "chtypes: a setting holds a line break or another character that is not allowed [CHTYPES_SOURCE_INCOMPATIBLE]"; err != nil && err.Error() != want {
			t.Errorf("download token %s: %v, want %s", row.Name, err, want)
		}

	}
	for _, row := range rules.PrintedOrigins {
		if _, why := parseHTTPURL(row.URL); why != "" {
			// Refused as a target and as a realm, so there is no origin to print
			// (TestARefusedHostIsNeitherAskedNorShown).
			if row.Printed != "https://(unreadable host)" {
				t.Errorf("printed origin %s: refused: %s", row.Name, why)
			}
			continue
		}
		if got, want := realmsWarning(t, row.URL), tokenServerWarning(row.Printed); got != want {
			t.Errorf("printed origin %s, a realm:\n got %.400q\nwant %.400q", row.Name, got, want)
		}
		if got, want := targetsError(t, row.URL, errors.New("planted")), redirectFailure(row.Printed); got != want {
			t.Errorf("printed origin %s, a redirect's target:\n got %.400q\nwant %.400q", row.Name, got, want)
		}
	}
}

// roundTrip is a transport a test answers for.
type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

func respond(req *http.Request, status int, header http.Header, body string) *http.Response {
	rec := httptest.NewRecorder()
	rec.Code = status
	rec.Body.WriteString(body)
	resp := rec.Result()
	resp.StatusCode, resp.Request = status, req
	if header != nil {
		resp.Header = header
	}
	return resp
}

// A host a server sent is an address in one spelling, or a name.
func TestOneHostCheck(t *testing.T) {
	for host, ok := range map[string]bool{
		"127.0.0.1": true, "a.test": true, "a.test.": false, "1a.test": true, "10.a": true, "a.0xg": true, "a.x1": true, "[::1]": true,
		"127.1": false, "2130706433": false, "0x7f000001": false, "0X7F.1": false, "a.1": false, "a.0x": false, "a.0xF": false,
		"127.0.0.1.": false, "127.0.0.01": false, "127.0.0.256": false, "1.2.3.4.5": false,
	} {
		from := mustParse(t, "https://a.test/x")
		for _, location := range []string{"https://" + host + "/y", "//" + host + ":8443/y"} {
			if u, why := nextHop(from, location); (why == "") != ok {
				t.Errorf("Location %s: %v (%s), want it followed: %v", location, u, why, ok)
			}
		}
		if u, why := realmURL(from, "https://"+host+"/token"); (why == "") != ok {
			t.Errorf("realm at %s: %v (%s), want it asked: %v", host, u, why, ok)
		}
		if _, _, err := checkAddress("https://" + host + "/r"); (err == nil) != ok {
			t.Errorf("a base at %s: %v, want it accepted: %v", host, err, ok)
		}
	}
}

// A Location or a realm that is refused reaches no transport: what is counted
// is what the transport was asked for, not the error.
func TestARefusedURLReachesNoTransport(t *testing.T) {
	rules := readRedirectRules(t)
	run := func(name, from string, answer func(req *http.Request) *http.Response, want ErrorCode) {
		t.Helper()
		c, sleeps := newTestClient()
		var asked []string
		c.transport = roundTrip(func(req *http.Request) (*http.Response, error) {
			asked = append(asked, req.URL.String())
			return answer(req), nil
		})
		res, err := c.doGet(context.Background(), from, requestOptions{maxBytes: 1 << 10})
		if len(asked) != 1 || asked[0] != from {
			t.Errorf("%s: the transport was asked for %q, want %s alone", name, asked, from)
		}
		if len(*sleeps) != 0 {
			t.Errorf("%s: waited %v, want no wait", name, *sleeps)
		}
		if want == "" {
			if err != nil || res.status != http.StatusUnauthorized {
				t.Errorf("%s: %+v, %v; want the 401 to stand", name, res, err)
			}
			return
		}
		if code, _ := fetchErrorCode(err); code != want {
			t.Errorf("%s: %v, want %s", name, err, want)
		}
	}
	refused := 0
	for _, row := range rules.Locations {
		if row.Refused == "" {
			continue
		}
		refused++
		run("location "+row.Name, row.From, func(req *http.Request) *http.Response {
			return respond(req, http.StatusFound, http.Header{"Location": {row.Location}}, "")
		}, CodeSourceUnreachable)
	}
	for _, row := range rules.Realms {
		if row.Allowed {
			continue
		}
		refused++
		run("realm "+row.Name, row.From, func(req *http.Request) *http.Response {
			return respond(req, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="` + row.Realm + `"`}}, "")
		}, "")
	}
	if refused == 0 {
		t.Fatal("the table refuses nothing")
	}
	for name, header := range map[string]http.Header{
		"no Location": {}, "two Locations": {"Location": {"/a", "/a"}},
		"a file on this host":    {"Location": {"file://localhost/etc/hostname"}},
		"a file on another host": {"Location": {"FILE://a.test/x"}},
	} {
		run(name, "http://a.test/v2/r/manifests/26.8", func(req *http.Request) *http.Response {
			return respond(req, http.StatusFound, header, "")
		}, CodeSourceUnreachable)
	}
	run("a realm that is a file", "https://a.test/v2/r/manifests/26.8", func(req *http.Request) *http.Response {
		return respond(req, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="file://localhost/etc/hostname"`}}, "")
	}, "")
}

// The transport that talks to registries has no protocol but http and https.
func TestTheRegistryTransportReadsNoFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "x")
	if err := os.WriteFile(path, []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	tr := newClient(DefaultClock(), time.Second, time.Second, "", nil, nil).transport
	for _, u := range []string{"file://" + path, "ftp://a.test/x", "data:text/plain,x", "unix:/run/x.sock"} {
		parsed, err := url.Parse(u)
		if err != nil {
			t.Fatal(err)
		}
		resp, err := tr.RoundTrip((&http.Request{Method: http.MethodGet, URL: parsed, Header: http.Header{}}).WithContext(context.Background()))
		if err == nil {
			_ = resp.Body.Close()
			t.Errorf("%s: the registry transport answered %d", u, resp.StatusCode)
		}
	}
}

// A file base is read as a registry answers: 404 for what is not there, and no
// byte past the request's limit.
func TestReadLocal(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "dir"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "ten"), []byte("0123456789"), 0o644); err != nil {
		t.Fatal(err)
	}
	c, sleeps := newTestClient()
	for name, want := range map[string]int{"ten": 200, "none": 404, "dir": 404, "ten/below": 404} {
		res, err := c.doGet(context.Background(), "file://"+root+"/"+name, requestOptions{maxBytes: 10, folder: root})
		if err != nil || res.status != want {
			t.Errorf("%s: %+v, %v; want %d", name, res, err, want)
		}
	}
	_, err := c.doGet(context.Background(), "file://"+root+"/ten", requestOptions{maxBytes: 9, folder: root})
	if code, _ := fetchErrorCode(err); code != CodeArtifactCorrupt {
		t.Errorf("a file over the limit: %v, want CHTYPES_ARTIFACT_CORRUPT", err)
	}
	if len(*sleeps) != 0 {
		t.Errorf("waited %v", *sleeps)
	}
}

// credentialServer answers through answer and keeps each request's path and
// Authorization header.
func credentialServer(t *testing.T, answer http.HandlerFunc) (base string, seen *[]string) {
	t.Helper()
	seen = &[]string{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		*seen = append(*seen, r.URL.Path+" "+r.Header.Get("Authorization"))
		answer(w, r)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, seen
}

func wantSeen(t *testing.T, name string, got []string, want ...string) {
	t.Helper()
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Errorf("%s saw %q, want %q", name, got, want)
	}
}

// Once a redirect has left the origin a chain started at, no credential is sent
// again in it: not on a hop back, and not to another configured base.
func TestACredentialNeverComesBack(t *testing.T) {
	var first, second string
	first, firstSeen := credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/a" {
			http.Redirect(w, r, second+"/b", http.StatusFound)
		}
	})
	second, secondSeen := credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/b" {
			http.Redirect(w, r, "/c", http.StatusFound)
			return
		}
		http.Redirect(w, r, first+"/d", http.StatusFound)
	})
	c, _ := newTestClient()
	c.token = "word"
	c.tokenOrigins = []*url.URL{mustParse(t, first), mustParse(t, second)}
	if _, err := c.doGet(context.Background(), first+"/a", requestOptions{maxBytes: 10}); err != nil {
		t.Fatal(err)
	}
	wantSeen(t, "the first origin", *firstSeen, "/a Bearer word", "/d ")
	wantSeen(t, "the second origin", *secondSeen, "/b ", "/c ")
}

// A retry starts at the first URL again, with the credentials of a first
// request and a new count of redirects.
func TestARetryStartsANewChain(t *testing.T) {
	var first, second string
	fails := 1
	second, _ = credentialServer(t, func(w http.ResponseWriter, _ *http.Request) {
		if fails > 0 {
			fails--
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	})
	first, seen := credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		if len(r.URL.Path) < len("/aaaaa") {
			http.Redirect(w, r, r.URL.Path+"a", http.StatusFound)
			return
		}
		http.Redirect(w, r, second+"/b", http.StatusFound)
	})
	c, sleeps := newTestClient()
	c.token = "word"
	c.tokenOrigins = []*url.URL{mustParse(t, first)}
	if _, err := c.doGet(context.Background(), first+"/a", requestOptions{maxBytes: 10}); err != nil {
		t.Fatal(err)
	}
	one := []string{"/a Bearer word", "/aa Bearer word", "/aaa Bearer word", "/aaaa Bearer word", "/aaaaa Bearer word"}
	wantSeen(t, "the first origin", *seen, append(one, one...)...)
	if len(*sleeps) != 1 {
		t.Errorf("waited %v, want once", *sleeps)
	}
}

// A 401 from a chain that left its origin and came back gets no exchange.
func TestNoExchangeAfterLeavingTheOrigin(t *testing.T) {
	var first, second string
	first, firstSeen := credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/a" {
			http.Redirect(w, r, second+"/b", http.StatusFound)
			return
		}
		w.Header().Set("WWW-Authenticate", `Bearer realm="`+first+`/token"`)
		w.WriteHeader(http.StatusUnauthorized)
	})
	second, _ = credentialServer(t, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, first+"/c", http.StatusFound)
	})
	c, sleeps := newTestClient()
	res, err := c.doGet(context.Background(), first+"/a", requestOptions{maxBytes: 10})
	if err != nil || res.status != http.StatusUnauthorized {
		t.Fatalf("%+v, %v; want the 401 to stand", res, err)
	}
	wantSeen(t, "the first origin", *firstSeen, "/a ", "/c ")
	if len(*sleeps) != 0 {
		t.Errorf("waited %v", *sleeps)
	}
}

// Both checks of a base are made over every base before any request, and
// neither message holds the word.
func TestBasesAreCheckedBeforeAnyRequest(t *testing.T) {
	srv, seen := credentialServer(t, func(http.ResponseWriter, *http.Request) {})
	const word = "s3cr3t-w0rd"
	for name, o := range map[string]Options{
		"user information":  {Bases: []string{srv + "/r", "https://" + word + ":" + word + "@a.test:8443/r?" + word}},
		"a token over http": {Bases: []string{srv + "/r", "http://a.test:8443/r"}, Token: word},
	} {
		t.Run(name, func(t *testing.T) {
			prodV2ForTest(t)
			o.CacheDir = t.TempDir()
			_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: "linux-arm64"}, &o)
			code, msg := fetchErrorCode(err)
			if code != CodeSourceIncompatible || !strings.Contains(msg, "://a.test:8443/r") || !strings.Contains(msg, EnvTokenName) {
				t.Errorf("%v; want CHTYPES_SOURCE_INCOMPATIBLE naming the base and %s", err, EnvTokenName)
			}
			if strings.Contains(msg, word) {
				t.Errorf("the message holds the word: %s", msg)
			}
		})
	}
	wantSeen(t, "the good base", *seen)
}

// Every entry point refuses a base with user information and sends nothing, an
// open that the cache would answer included, and none of them says what it was.
func TestNoEntryPointTakesABaseWithUserInformation(t *testing.T) {
	const word = "s3cr3t-w0rd"
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	dir := r.plant(r.cache, p, r.trustedID)
	installed := &Resolved{Request: "26.8", Platform: rigPlatform, Version: p.version, Build: p.build, Dir: dir,
		Digests: Digests{Manifest: p.manifest, Layer: p.layer}, Predicate: p.predicate, SignedBy: r.trustedID}
	plain := r.base("main")
	hidden := strings.Replace(plain, "://", "://"+word+":"+word+"@", 1)
	ctx := context.Background()
	calls := map[string]func(o *Options) ([]string, error){
		"Ensure": func(o *Options) ([]string, error) {
			res, err := Ensure(ctx, Request{Spelling: "26.8", Platform: rigPlatform}, o)
			if err != nil {
				return nil, err
			}
			return res.Warnings, nil
		},
		"ResolveInstalled": func(o *Options) ([]string, error) {
			res, err := ResolveInstalled(Request{Spelling: "26.8"}, rigPlatform, o)
			if err != nil {
				return nil, err
			}
			return res.Warnings, nil
		},
		"CheckInstalled": func(o *Options) ([]string, error) { return CheckInstalled(ctx, installed, o) },
		"CheckInstalled, required": func(o *Options) ([]string, error) {
			o.RequireRevocationCheck = true
			return CheckInstalled(ctx, installed, o)
		},
		"Resolve": func(o *Options) ([]string, error) {
			_, warnings, err := Resolve(ctx, "26.8", o)
			return warnings, err
		},
		"ListTags":        func(o *Options) ([]string, error) { return ListTags(ctx, o) },
		"ListInstalled":   func(o *Options) ([]string, error) { _, err := ListInstalled(o); return nil, err },
		"VerifyInstalled": func(o *Options) ([]string, error) { _, err := VerifyInstalled(o); return nil, err },
		"Prune": func(o *Options) ([]string, error) {
			_, err := Prune(o, PruneOptions{Keep: 1, DryRun: true})
			return nil, err
		},
		"FetchSigned": func(o *Options) ([]string, error) {
			_, err := FetchSigned(ctx, "", string(p.manifest), PredicateTypeGoldens, o)
			return nil, err
		},
	}
	for name, call := range calls {
		ResetRevocationMemoForTests()
		r.mu.Lock()
		before := len(r.log)
		r.mu.Unlock()
		// After a good base, so that nothing is sent to it either.
		warnings, err := call(r.opts(func(o *Options) { o.Bases = []string{plain, hidden} }))
		if code, _ := fetchErrorCode(err); code != CodeSourceIncompatible {
			t.Errorf("%s: %v, want CHTYPES_SOURCE_INCOMPATIBLE", name, err)
		}
		for e := err; e != nil; e = errors.Unwrap(e) {
			if strings.Contains(fmt.Sprintf("%v %#v", e, e), word) {
				t.Errorf("%s: the error holds the user information: %v", name, e)
			}
		}
		if strings.Contains(strings.Join(warnings, "\n"), word) {
			t.Errorf("%s: a warning holds the user information: %q", name, warnings)
		}
		r.mu.Lock()
		if sent := r.log[before:]; len(sent) != 0 {
			t.Errorf("%s: requested %q, want nothing", name, sent)
		}
		r.mu.Unlock()
	}

	// The control: with the plain base alone an open is checked, and says so.
	ResetRevocationMemoForTests()
	if _, err := CheckInstalled(ctx, installed, r.opts()); err != nil {
		t.Errorf("the control: %v", err)
	}
	if r.requests("referrers/"+string(p.manifest)) == 0 {
		t.Error("the control: no listing was asked for")
	}
}

// No text about a base shows its user information or its query, whatever the
// base answered: the check above is not what keeps them out of a message.
func TestNoTextAboutABaseShowsMoreThanItsPath(t *testing.T) {
	const word = "s3cr3t-w0rd"
	base := "https://" + word + ":" + word + "@a.test/r?" + word
	sub := revocationSubject{manifest: digestOf([]byte("a manifest"))}
	c, _ := newTestClient()
	c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
		t.Errorf("requested %s", r.URL)
		return respond(r, http.StatusOK, nil, ""), nil
	})
	s := &session{client: c, ch: active()}
	_, _, err := s.fetchAcrossBases(context.Background(), []string{base}, "manifests/26.8", notFoundUnpublished, requestOptions{maxBytes: 1})
	if err == nil {
		t.Fatal("a base with user information was fetched from")
	}
	texts := []string{fmt.Sprintf("%v %#v", err, err), notCheckedText(sub, []string{base}, err)}
	for _, status := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		refused := refusedByHost(&httpResult{status: status, url: printableURL(base)})
		texts = append(texts, fmt.Sprintf("%v %#v", refused, refused))
	}
	if _, err = s.checkListing(context.Background(), resolvedOptions{bases: []string{base}, ch: active()}, sub, true); err == nil {
		t.Fatal("the listing of a base with user information was read")
	}
	texts = append(texts, fmt.Sprintf("%v %#v", err, err))
	for _, text := range texts {
		if strings.Contains(text, word) {
			t.Errorf("%s", text)
		}
	}
}

// A realm's answer has a limit: a token in a longer one is not used.
func TestTheRealmsAnswerHasALimit(t *testing.T) {
	for _, tc := range []struct {
		size  int
		asked int
	}{{BundleMaxBytes, 3}, {BundleMaxBytes + 1, 2}} {
		c, _ := newTestClient()
		asked := 0
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			asked++
			switch {
			case r.URL.Host == "realm.test":
				body := `{"token":"word"}`
				return respond(r, http.StatusOK, nil, body+strings.Repeat(" ", tc.size-len(body))), nil
			case r.Header.Get("Authorization") == "Bearer word":
				return respond(r, http.StatusOK, nil, "ok"), nil
			default:
				return respond(r, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="https://realm.test/token"`}}, ""), nil
			}
		})
		res, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10})
		if err != nil || (res.status == http.StatusOK) != (tc.asked == 3) || asked != tc.asked {
			t.Errorf("an answer of %d bytes: %+v, %v after %d requests, want %d", tc.size, res, err, asked, tc.asked)
		}
	}
}

// Of an answer only a 200's body is read, and a 410's from the origin asked.
func TestOnlyWhatIsUsedIsRead(t *testing.T) {
	for _, tc := range []struct {
		name, location string
		status         int
		read           bool
	}{
		{"a 410", "", http.StatusGone, true},
		{"a 410 after a redirect on the same origin", "/b", http.StatusGone, true},
		{"a 410 from another origin", "https://b.test/b", http.StatusGone, false},
		{"a 404", "", http.StatusNotFound, false},
		{"a 403", "", http.StatusForbidden, false},
		{"a 503", "", http.StatusServiceUnavailable, false},
	} {
		c, _ := newTestClient()
		body := &endless{}
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			if tc.location != "" && r.URL.Path == "/a" {
				return respond(r, http.StatusFound, http.Header{"Location": {tc.location}}, ""), nil
			}
			resp := respond(r, tc.status, nil, "")
			resp.Body = io.NopCloser(body)
			return resp, nil
		})
		_, err := c.doGet(context.Background(), "https://a.test/a", requestOptions{maxBytes: 10})
		if (body.read > 0) != tc.read || body.read > RetiredBodyMaxBytes || endsCall(err) != tc.read {
			t.Errorf("%s: read %d bytes, %v; want it read: %v", tc.name, body.read, err, tc.read)
		}
	}
}

// What the caller configured is printed too, as far as it is text to print.
func TestABasesOwnTextIsSafeToPrint(t *testing.T) {
	const word = "s3cr3t-w0rd"
	for base, want := range map[string]string{
		"https://a.test:8443/r/x?" + word + "#" + word: "https://a.test:8443/r/x",
		"http://[::1]:5000/r":                          "http://[::1]:5000/r",
		"http://user%3A" + word + "%40127.0.0.1:1/r":   "http://(unreadable host)",
		"http://" + word + "\n.test/r":                 "http://(unreadable host)",
		"http://a.test/r\nchtypes: " + word:            "http://a.test/(unreadable path)",
		"http://a.test/\x1b[2J" + word:                 "http://a.test/(unreadable path)",
		"http://a.test/\u202e" + word:                  "http://a.test/(unreadable path)",
		"http://a.test/\xff" + word:                    "http://a.test/(unreadable path)",
		"file:///srv/a b/é?#@":                         "file:///srv/a b/é?#@",
		"file:///srv/\r" + word:                        "file:///(unreadable path)",
		"file://" + word + ":" + word + "@a.test/r":    "file://a.test/r",
		"x\n" + word + "://a.test/r":                   "(not a URL)",
		"cache":                                        "cache",
	} {
		if got := printableURL(base); got != want {
			t.Errorf("%q is printed as %q, want %q", base, got, want)
		}
	}
	prodV2ForTest(t)
	for _, base := range []string{
		"http://127.0.0.1:1/r\nchtypes: " + word, "http://user%3A" + word + "%40127.0.0.1:1/r", "file://" + word + ":" + word + "@a.test/r",
	} {
		for _, token := range []string{"", "a-token"} {
			_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: "linux-arm64"}, &Options{Bases: []string{base}, CacheDir: t.TempDir(), Token: token})
			if err == nil || strings.Contains(err.Error(), word) || strings.Contains(err.Error(), "\n") {
				t.Errorf("%q: %q, want an error without its text", base, err)
			}
		}
	}
	// Rule 9 is about every base.
	if err := checkBase("file://"+word+"@a.test/r", false); fetchErrorOf(err) != CodeSourceIncompatible {
		t.Errorf("a file base with user information: %v, want CHTYPES_SOURCE_INCOMPATIBLE", err)
	}
	if err := checkBase("file:///srv/a@b/r", false); err != nil {
		t.Errorf("a file base with an @ in its path: %v", err)
	}
}

// What of the grammar the shared table has no row for.
func TestTheChallengeGrammar(t *testing.T) {
	const unreadable = "(unreadable)"
	for list, want := range map[string]string{
		`Bearer , realm="r"`:                    "r", // a list may have empty elements
		`Bearer	realm="r"`:                      unreadable,
		`Bearer, realm="r"`:                     unreadable, // no scheme's
		`Negotiate YWJj, realm="r"`:             unreadable, // one value, or parameters
		`Bearer x realm="r"`:                    unreadable,
		`Bearer realm=https://a.test/`:          unreadable, // no token
		`Bearer YWJj==`:                         "",
		`Bearer realm=`:                         "", // one value: "realm="
		`Bearer realm="r" , Negotiate`:          "r",
		`Bearer realm="r", Negotiate YWJj==`:    "r",
		`Bearer realm="r", Bearer a="b", a="c"`: "r",
		`Bearer realm="r\`:                      unreadable,
		"Bearer realm=\"r\\\x01\"":              unreadable,
		"Bearer realm=\"\xc3\xa9\"":             "é",
		`Bearer SCOPE="s",Service=v, realm="r"`: "r",
		`"Bearer realm="r"`:                     unreadable,
		`Basic realm="x", Bearer realm="r", ,"`: unreadable,
	} {
		params, readable := bearerChallenge([]string{list})
		got := params["realm"]
		if !readable {
			got = unreadable
		}
		if got != want {
			t.Errorf("%q: %q, want %q", list, got, want)
		}
	}
	params, _ := bearerChallenge([]string{`Bearer SCOPE="a \"b\"",Service=v`, `realm="r"`})
	if want := map[string]string{"scope": `a "b"`, "service": "v", "realm": "r"}; !maps.Equal(params, want) {
		t.Errorf("%q, want %q", params, want)
	}
}

// The challenge is read only where one is answered, and its service and scope
// go to the realm as they were meant.
func TestWhereAChallengeIsRead(t *testing.T) {
	const unread = `Bearer realm="https://realm.test/token`
	for _, tc := range []struct{ name, url, token, challenge, why, asked string }{
		{"https", "https://a.test/x", "", unread, whyChallengeUnread, ""},
		{"http", "http://a.test/x", "", unread, "", ""},
		{"a configured token", "https://a.test/x", "word", unread, "", ""},
		{"no challenge", "https://a.test/x", "", "", "", ""},
		{"its parameters", "https://a.test/x", "", `bearer SERVICE="a&b\"c", Scope=s, realm="https://realm.test/token?k=v"`, "", "k=v&scope=s&service=a%26b%22c"},
	} {
		c, _ := newTestClient()
		c.token = tc.token
		asked := ""
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != "a.test" {
				asked = r.URL.RawQuery
				return respond(r, http.StatusForbidden, nil, ""), nil
			}
			h := http.Header{}
			if tc.challenge != "" {
				h.Set("WWW-Authenticate", tc.challenge)
			}
			return respond(r, http.StatusUnauthorized, h, ""), nil
		})
		res, err := c.doGet(context.Background(), tc.url, requestOptions{maxBytes: 10})
		if err != nil || res.status != http.StatusUnauthorized || res.why != tc.why || asked != tc.asked {
			t.Errorf("%s: %+v, %v, asked %q; want %q and %q", tc.name, res, err, asked, tc.why, tc.asked)
		}
	}
}

// The setting that holds a token that cannot be sent is named, and what it holds
// is not, before anything else is done.
func TestATokenThatCannotBeSentIsRefused(t *testing.T) {
	const word = "s3cr3t-w0rd"
	t.Setenv(EnvTokenName, word+"\n")
	for _, tc := range []struct{ option, setting string }{
		{"", EnvTokenName}, {word + "\r\nx", "the Token option"}, {" " + word, "the Token option"},
	} {
		for _, base := range []string{"http://127.0.0.1:1/r", "file:///srv/r"} {
			for _, offline := range []bool{false, true} {
				_, err := resolveOptions(&Options{Bases: []string{base}, CacheDir: t.TempDir(), Token: tc.option, Offline: offline})
				if fetchErrorOf(err) != CodeSourceIncompatible || !strings.Contains(err.Error(), tc.setting+" holds a line break or another character that is not allowed") || strings.Contains(err.Error(), word) {
					t.Errorf("%q at %s, offline %v: %v; want %s named", tc.option, base, offline, err, tc.setting)
				}
			}
		}
	}
	if ro, err := resolveOptions(&Options{Bases: []string{"file:///srv/r"}, CacheDir: t.TempDir(), Token: word}); err != nil || ro.token != word {
		t.Errorf("a token that can be sent beside a variable that is not read: %v", err)
	}
}

// The token in a realm's answer, and the only status that has one.
func TestWhatGivesAToken(t *testing.T) {
	for body, want := range map[string]string{
		`{"token":"a","access_token":"b"}`:   "a",
		`{"access_token":"b"}`:               "b",
		`{"token":"","access_token":"b"}`:    "", // whatever is under "token" is the answer
		`{"token":null,"access_token":"b"}`:  "",
		`{"token":1,"access_token":"b"}`:     "",
		`{"token":"a b","access_token":"b"}`: "",
		`{"Token":"a","access_token":"b"}`:   "b",
		`{}`:                                 "",
	} {
		if got := extractToken([]byte(body)); got != want {
			t.Errorf("the token in %s is %q, want %q", body, got, want)
		}
	}
	for _, status := range []int{http.StatusCreated, http.StatusPartialContent} {
		c, _ := newTestClient()
		c.transport = roundTrip(func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != "a.test" {
				return respond(r, status, nil, `{"token":"a"}`), nil
			}
			if r.Header.Get("Authorization") != "" {
				t.Errorf("a token from a %d was sent", status)
			}
			return respond(r, http.StatusUnauthorized, http.Header{"Www-Authenticate": {`Bearer realm="https://realm.test/token"`}}, ""), nil
		})
		if res, err := c.doGet(context.Background(), "https://a.test/x", requestOptions{maxBytes: 10}); err != nil || res.status != http.StatusUnauthorized || res.why != "" {
			t.Errorf("a realm that answers %d: %+v, %v; want the 401 and nothing said of it", status, res, err)
		}
	}
}
