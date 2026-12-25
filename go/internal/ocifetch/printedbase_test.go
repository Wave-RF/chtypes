package ocifetch

// printedbase_test.go: a configured base that is no URL, or that holds user
// information, as every call names it (docs/guides/fetch-v1.md §2 and §8).

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"
)

const (
	noURLText       = "chtypes: the base (not shown) is not a URL [CHTYPES_SOURCE_INCOMPATIBLE]"
	userInfoText    = "chtypes: the base (not shown) was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead [CHTYPES_SOURCE_INCOMPATIBLE]"
	otherSchemeText = "chtypes: the base (not shown) has a scheme that is not https, http or file [CHTYPES_SOURCE_INCOMPATIBLE]"
)

// refusedBases are bases no call takes, each with the whole text of its refusal,
// its code included. pw stands for a
// password and sig for a query, which no text shows.
var refusedBases = map[string]string{
	"bob:pw@reg.test/r?next=https://x.test/y": userInfoText,
	"bob:pw@reg.test/://x":                    userInfoText,
	"bob:pw@reg.test/r":                       userInfoText,
	"bob:pw@reg.test":                         userInfoText,
	"bob:pw@reg.test?sig=https://x.test":      userInfoText,
	"bob:pw@reg.test#https://x.test":          userInfoText,
	"pw@reg.test/r?u=https://x.test":          userInfoText,
	"https:bob:pw@reg.test/r":                 userInfoText,
	"http:bob:pw@reg.test/r?u=https://x.test": userInfoText,
	"HTTPS:\\\\bob:pw@reg.test/r":             userInfoText,
	"1https://bob:pw@reg.test/r":              noURLText,
	"//bob:pw@reg.test/x":                     noURLText,
	"//bob:pw@reg.test/x?u=https://x.test":    noURLText,
	"http:/bob:pw@reg.test/r":                 noURLText,
	"https:/bob:pw@reg.test/r?u=https://x":    noURLText,
	"\u0020https://bob:pw@reg.test/r":         noURLText,
	"\thttps://bob:pw@reg.test/r":             noURLText,
	"reg.test/r?sig=https://x.test":           noURLText,
	"reg.test:443/r?sig=1&u=https://x.test":   noURLText,
	"reg.test/r#sig=https://x.test":           noURLText,
	"a'b.test:8443/r?u=https://x.test/y":      noURLText,
	"a'b://reg.test/r":                        noURLText,
	"://bob:pw@reg.test/r":                    noURLText,
	"cache":                                   noURLText,
	"https://bob:pw@reg.test/r?sig=1":         "chtypes: the base https://reg.test/r was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead [CHTYPES_SOURCE_INCOMPATIBLE]",
	"HTTPS://bob:pw@reg.test/r?sig=1":         "chtypes: the base https://reg.test/r was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead [CHTYPES_SOURCE_INCOMPATIBLE]",
	"FTP://bob:pw@reg.test/r":                 otherSchemeText,
	"oci://reg.test/r?sig=1":                  otherSchemeText,
	"httpss://reg.test/r":                     otherSchemeText,
	"pw://":                                   otherSchemeText,
	"https://":                                "chtypes: the base https://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
	"https://?sig":                            "chtypes: the base https://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
	"https://#sig":                            "chtypes: the base https://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
	"http://:443/r":                           "chtypes: the base http://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
	"https://:443":                            "chtypes: the base https://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
	"https:///r?sig=1":                        "chtypes: the base https://(unreadable host) names no host [CHTYPES_SOURCE_INCOMPATIBLE]",
}

// callsWithOptions are the calls that read a base, those that make no request
// included.
var callsWithOptions = map[string]func(o *Options) error{
	"ListTags": func(o *Options) error { _, err := ListTags(context.Background(), o); return err },
	"Resolve":  func(o *Options) error { _, _, err := Resolve(context.Background(), "26.8", o); return err },
	"Ensure": func(o *Options) error {
		_, err := Ensure(context.Background(), Request{Spelling: "26.8", Platform: "linux-arm64"}, o)
		return err
	},
	"FetchSigned": func(o *Options) error {
		_, err := FetchSigned(context.Background(), FixturesRepoSuffix, "sha256:"+hex64('a'), "p", o)
		return err
	},
	"ResolveInstalled": func(o *Options) error {
		_, err := ResolveInstalled(Request{Spelling: "26.8"}, "linux-arm64", o)
		return err
	},
	"ListInstalled":   func(o *Options) error { _, err := ListInstalled(o); return err },
	"VerifyInstalled": func(o *Options) error { _, err := VerifyInstalled(o); return err },
	"CheckInstalled":  func(o *Options) error { _, err := CheckInstalled(context.Background(), &Resolved{}, o); return err },
	"Prune":           func(o *Options) error { _, err := Prune(o, PruneOptions{Keep: 1}); return err },
	"ProbeCache":      func(o *Options) error { _, err := ProbeCache(o); return err },
	"CacheRoot":       func(o *Options) error { _, err := CacheRoot(o); return err },
	"SearchDirs":      func(o *Options) error { _, err := SearchDirs(o); return err },
}

// readTheVariable are the calls that ask a base for something, or may: what the
// variable holds is theirs to refuse.
var readTheVariable = []string{"ListTags", "Resolve", "Ensure", "FetchSigned", "CheckInstalled"}

// Every call refuses such a base with one text, whole, whether the base is the
// option's or the variable's, and whatever stands beside it.
func TestABaseThatIsNoURLIsNamedWithoutItsText(t *testing.T) {
	prodV2ForTest(t)
	for base, want := range refusedBases {
		for name, call := range callsWithOptions {
			for _, way := range []string{"the option", "the second of two", "the variable"} {
				o := &Options{CacheDir: t.TempDir()}
				t.Setenv(EnvBasesName, "")
				switch way {
				case "the option":
					o.Bases = []string{base}
				case "the second of two":
					o.Bases = []string{"http://127.0.0.1:1/r", base}
				case "the variable":
					if strings.Trim(base, " \t") != base || !slices.Contains(readTheVariable, name) {
						continue // the variable's bases are read without the space around them
					}
					t.Setenv(EnvBasesName, base)
				}
				if err := call(o); err == nil || err.Error() != want {
					t.Errorf("%s, %s %q:\n got %v\nwant %s", name, way, base, err, want)
				}
			}
		}
	}
}

// The variable's bases are separated by commas, so a password that has some
// leaves parts that look like anything: a host and a port, or a word.
func TestAPasswordWithCommasIsNotShown(t *testing.T) {
	prodV2ForTest(t)
	for bases, want := range map[string]string{
		"https://bob:pw1,pw2,pw3@reg.test/r": noURLText, // of "pw2"
		"https://bob:111,222,333@reg.test/r": noURLText,
		"https://bob:pw1,pw2@reg.test/r":     userInfoText,
		"bob:pw1,pw2,pw3@reg.test/r":         noURLText,
	} {
		t.Setenv(EnvBasesName, bases)
		for _, name := range readTheVariable {
			call := callsWithOptions[name]
			if err := call(&Options{CacheDir: t.TempDir()}); err == nil || err.Error() != want {
				t.Errorf("%s with %q:\n got %v\nwant %s", name, bases, err, want)
			}
		}
	}
}

// A known scheme is known in any case: the base is asked as its lower-case form is.
func TestASchemeInAnyCase(t *testing.T) {
	r := newEntryRig(t)
	p := r.publish("26.8", olderBuild.signedBy(r))
	base := r.base("main")
	upper := "HTTP" + strings.TrimPrefix(base, "http")
	res, err := r.ensure("26.8", func(o *Options) { o.Bases, o.Token = []string{upper}, "t0ken" })
	if err != nil || res.Digests.Manifest != p.manifest {
		t.Errorf("a fetch from %s: %+v, %v", upper, res, err)
	}
	for base, want := range map[string]string{
		"HTTPS://a.test/r":    "https://a.test/v2/r/tags/list",
		"File:///srv/Mirror/": "file:///srv/Mirror/tags/list",
	} {
		if got, err := buildRequestURL(base, "tags/list"); err != nil || got != want {
			t.Errorf("%s is asked as %s, %v; want %s", base, got, err, want)
		}
	}
	if got := printableURL("FILE:///srv/a?b#c"); got != "file:///srv/a?b#c" {
		t.Errorf("a file base is printed as %s", got)
	}
}

// An "@" after the first "/", "?" or "#" is no user information: the address is
// malformed by it.
func TestAnAtSignFurtherOnIsNoUserInformation(t *testing.T) {
	const want = "chtypes: the base (not shown) is malformed [CHTYPES_SOURCE_INCOMPATIBLE]"
	for _, base := range []string{"https://reg.test/r@x", "https://reg.test?u=a:b@x", "https://reg.test#a:b@x"} {
		if err := checkBase(base, false); err == nil || err.Error() != want {
			t.Errorf("%q: %v, want %s", base, err, want)
		}
	}
}

// What every base is comes before where the token may go, so a part of a list
// that is cut at a password's commas is not named as a base that is plain http.
func TestWhatEveryBaseIsComesBeforeTheToken(t *testing.T) {
	prodV2ForTest(t)
	const token = "t0ken"
	for bases, want := range map[string]string{
		"http://bob:111,222@reg.test/r":          userInfoText,
		"http://bob:111,222,333@reg.test/r":      noURLText,
		"http://a.test/r,https://b:pw@reg.test/": "chtypes: the base https://reg.test/ was given with user information, which is not accepted; set CHTYPES_DOWNLOAD_TOKEN instead [CHTYPES_SOURCE_INCOMPATIBLE]",
		"http://a.test/r,https://b.test/r":       "chtypes: CHTYPES_DOWNLOAD_TOKEN is set, and it is sent only over https or over http to loopback, not to the base http://a.test/r [CHTYPES_SOURCE_INCOMPATIBLE]",
	} {
		t.Setenv(EnvBasesName, bases)
		for _, name := range readTheVariable {
			if err := callsWithOptions[name](&Options{CacheDir: t.TempDir(), Token: token}); err == nil || err.Error() != want {
				t.Errorf("%s with %q:\n got %v\nwant %s", name, bases, err, want)
			}
		}
	}
}

// A token that cannot be sent is named before a base that cannot be used,
// whatever is wrong with that.
func TestAWrongTokenIsNamedBeforeAWrongBase(t *testing.T) {
	prodV2ForTest(t)
	const want = "chtypes: the Token option holds a line break or another character that is not allowed [CHTYPES_SOURCE_INCOMPATIBLE]"
	for _, base := range []string{"reg.test/r", "https://bob:pw@reg.test/r", "http://reg.test/r", "https:///r"} {
		for name, call := range callsWithOptions {
			if err := call(&Options{CacheDir: t.TempDir(), Bases: []string{base}, Token: "pw\n"}); err == nil || err.Error() != want {
				t.Errorf("%s with %q:\n got %v\nwant %s", name, base, err, want)
			}
		}
	}
}

// The table's malformed bases (tests/fixtures/redirect-rules/cases.json), each as
// the option and as the variable: a call fails and sends nothing, and neither its message nor what its error holds has a hidden text.
func TestMalformedBasesTable(t *testing.T) {
	prodV2ForTest(t)
	// A row without a code is a URL whose host cannot be read: it is refused where
	// a request to it would be made, so a call that makes none has no error for it.
	// CheckInstalled is given no build.
	unreadableHost := map[string]ErrorCode{
		"ListTags": CodeSourceUnreachable, "Resolve": CodeSourceUnreachable, "Ensure": CodeSourceUnreachable,
		"FetchSigned": CodeSourceUnreachable, "CheckInstalled": CodeArtifactMissing,
	}
	for _, row := range readRedirectRules(t).MalformedBases {
		if (row.Base == "") == (row.Setting == "") || len(row.Hidden) == 0 || row.Text == "" {
			t.Fatalf("%s: a row has a base or a setting, a text, and what is hidden", row.Name)
		}
		for name, call := range callsWithOptions {
			check := func(way string, bases []string) {
				sent := 0
				o := &Options{CacheDir: t.TempDir(), Bases: bases, OnRequest: func(*http.Request) { sent++ }}
				if row.WithToken {
					o.Token = "t0ken"
				}
				err := call(o)
				want := cmp.Or(row.Code, unreadableHost[name])
				if code, _ := fetchErrorCode(err); code != want || sent != 0 || (err == nil) != (want == "") {
					t.Errorf("%s, %s, %s: %v after %d requests, want %q after none", row.Name, name, way, err, sent, want)
					return
				}
				if err == nil || want == CodeArtifactMissing {
					return // no text of a base is due
				}
				if whole := "chtypes: " + row.Text + " [" + string(row.Code) + "]"; !strings.Contains(err.Error(), row.Text) || row.Code != "" && err.Error() != whole {
					t.Errorf("%s, %s, %s:\n got %v\nwant %s", row.Name, name, way, err, whole)
				}
				for held := err; held != nil; held = errors.Unwrap(held) {
					for _, hidden := range row.Hidden {
						if text := fmt.Sprintf("%v %+v %#v", held, held, held); strings.Contains(text, hidden) {
							t.Errorf("%s, %s, %s: %q is in %s", row.Name, name, way, hidden, text)
						}
					}
				}
			}
			t.Setenv(EnvBasesName, "")
			if row.Base != "" {
				check("the option", []string{row.Base})
			}
			if !row.OptionOnly && slices.Contains(readTheVariable, name) {
				t.Setenv(EnvBasesName, row.Base+row.Setting)
				check("the variable", nil)
			}
		}
	}
}

// What a message shows of a text that has a "://" is a URL's scheme, host and
// path, and only when the text begins with the scheme.
func TestATextWithALaterSchemeIsNoURL(t *testing.T) {
	for base := range refusedBases {
		if baseScheme.MatchString(base) || base == "cache" {
			continue
		}
		if got := printableURL(base + "://x"); got != "(not a URL)" {
			t.Errorf("%q is printed as %q", base+"://x", got)
		}
	}
}
