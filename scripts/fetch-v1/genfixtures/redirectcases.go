package main

import (
	"encoding/base64"
	"strings"
)

// redirectcases.go — what a request may follow, and what it may carry
// (docs/guides/fetch-v1.md §2, "Redirects and credentials"): five redirects and
// not six, http and https alone, never from https to http, a Location nobody
// can parse, the two credentials along a chain, the challenge's realm, and the
// download token over plain http.
//
// The anonymous token's one exchange, and the 410 that a redirect leads to, are
// here too.
//
// Every case that refuses a redirect follows a good one first, so that
// redirects_followed always names a request that must have been made: a binding
// that follows no redirect at all fails each of these.

const redirectTree = "http-redirect"

// proxiedHost is a host that only a case's stand-in proxy reaches (server.py,
// PROXIES): the name resolves nowhere.
const proxiedHost = "registry.invalid"

const (
	staticToken = "test-static-token"
	anonToken   = "fixture-anonymous-token"
)

func bearer(token string) *string { return strp("Bearer " + token) }

// localFile is a file every machine that runs the suite has, so that a client
// that opens a file: target reads something.
const localFile = "/etc/hosts"

func buildRedirectCases(fs *FileSet) []Case {
	var cases []Case
	tree := NewTree(redirectTree)
	// Two tags of one index: the second is where a chain ends, so its request
	// is told apart from the first in the server's log.
	const first, last = "26.12", "26.12.1"
	art := buildFullIndex(tree, "26.12.1.1", "20261201.000001", "lts", []string{first, last, "26.12.1.1"})
	live := art["linux-arm64"]
	flushTrees(fs, tree)

	const manifests = "/v2/chtypes/v1/manifests/"
	const tokenPath = "/v2/chtypes/v1/token"
	// at is a script path as the client requests it.
	at := func(id, scriptPath string) string { return "/v2/s-" + id + scriptPath[len("/v2"):] }
	to := func(location string) httpResponse {
		return httpResponse{Status: intp(302), Headers: map[string]string{"Location": location}}
	}
	route := func(path string, responses ...httpResponse) httpRoute {
		return httpRoute{Method: "GET", Path: path, Responses: responses}
	}
	challenge := func(realm string) httpResponse {
		return httpResponse{Status: intp(401), Headers: map[string]string{"WWW-Authenticate": `Bearer realm="` + realm + `"`}}
	}
	issue := route(tokenPath, httpResponse{Status: intp(200), Headers: map[string]string{"Content-Type": "application/json"},
		Body: strp(`{"token":"` + anonToken + `"}`)})

	certificate := "" // what is wrong with the certificate of the next script's proxy
	put := func(id string, primary, second, secure []httpRoute) {
		for _, routes := range [][]httpRoute{primary, second, secure} {
			validateLocationHeaders(id, routes)
		}
		if primary == nil {
			primary = []httpRoute{}
		}
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: redirectTree,
			Routes: primary, SecondOriginRoutes: secondOriginRoutesOrEmpty(second), SecureOriginRoutes: secure,
			ProxyCertificate: certificate}))
	}
	add := func(id, transport, code string, edit func(c *Case)) {
		c := newCase(id, redirectTree, transport)
		c.HTTPScript = strp(id)
		c.Request.Spelling = first
		if code == "" {
			c.Expect.OK = true
			c.Expect.Version = strp(live.Predicate.ClickHouseVersion)
			c.Expect.Build = strp(live.Predicate.Build)
			c.Expect.Manifest = strp(live.ManifestDesc.Digest)
			c.Expect.LibrarySHA256 = strp(live.Predicate.LibrarySHA256)
			c.Expect.SignedBy = signedBy(testKey)
		} else {
			c.Expect.OK = false
			c.Expect.Code = strp(code)
		}
		if edit != nil {
			edit(&c)
		}
		cases = append(cases, c)
	}
	withToken := func(c *Case) { c.Env = map[string]string{"CHTYPES_DOWNLOAD_TOKEN": staticToken} }
	followed := func(c *Case, origin, path string) {
		c.Expect.Requests.RedirectsFollowed = append(c.Expect.Requests.RedirectsFollowed, RedirectTarget{Origin: origin, Path: path})
	}
	auth := func(c *Case, origin, path string, value *string) {
		c.Expect.Requests.Authorization = append(c.Expect.Requests.Authorization, AuthorizationExpect{Origin: origin, Path: path, Value: value})
	}
	const unreachable, unauthorized, incompatible = "CHTYPES_SOURCE_UNREACHABLE", "CHTYPES_SOURCE_UNAUTHORIZED", "CHTYPES_SOURCE_INCOMPATIBLE"
	// rawRedirect is a 302 whose header lines are sent as given.
	rawRedirect := func(lines string) httpResponse {
		return httpResponse{RawHead: strp("HTTP/1.1 302 Found\r\n" + lines + "Content-Length: 0\r\nConnection: close\r\n\r\n")}
	}
	hop := func(n int) string { return manifests + first + "-hop" + itoa(n) }

	// --- The limit: limits.max_redirects are followed, one more is refused. --
	chain := func(id string, redirects int) []httpRoute {
		var routes []httpRoute
		from := manifests + first
		for i := 1; i <= redirects; i++ {
			next := hop(i)
			if i == redirects {
				next = manifests + last
			}
			routes = append(routes, route(from, to("{origin}"+at(id, next))))
			from = next
		}
		return routes
	}
	const five, six = "redirect-limit-five", "redirect-limit-six"
	put(five, chain(five, C.Limits.MaxRedirects), nil, nil)
	add(five, "http", "", func(c *Case) {
		for i := 1; i < C.Limits.MaxRedirects; i++ {
			followed(c, "primary", at(five, hop(i)))
		}
		followed(c, "primary", at(five, manifests+last))
	})
	put(six, chain(six, C.Limits.MaxRedirects+1), nil, nil)
	add(six, "http", unreachable, func(c *Case) {
		for i := 1; i <= C.Limits.MaxRedirects; i++ {
			followed(c, "primary", at(six, hop(i)))
		}
		c.Expect.Requests.Max = intp(C.Limits.MaxRedirects + 1)
		c.Expect.Requests.NoneMatching = []string{"GET .*/manifests/" + last + "$"}
	})

	// --- What a Location may name: http and https, and something a URL parser
	// can read. Refused by its scheme, never opened and never read as a
	// relative path; no retry schedule. ---------------------------------------
	refusedAnswer := func(id string, answer httpResponse, neverRequested string) {
		put(id, []httpRoute{
			route(manifests+first, to("{origin}"+at(id, hop(1)))),
			route(hop(1), answer),
			route(manifests+last, httpResponse{FromTree: true}),
		}, nil, nil)
		add(id, "http", unreachable, func(c *Case) {
			followed(c, "primary", at(id, hop(1)))
			c.Expect.Requests.Max = intp(2)
			c.Expect.Requests.NoneMatching = []string{neverRequested}
		})
	}
	refused := func(id, location, neverRequested string) { refusedAnswer(id, to(location), neverRequested) }
	refused("redirect-scheme-file", "file://"+localFile, localFile)
	refused("redirect-scheme-data", "data:application/json,%7B%7D", "data:")
	refused("redirect-scheme-ftp", "ftp://127.0.0.1:1/chtypes", "ftp:")
	refused("redirect-scheme-unknown", "x-chtypes:manifest", "x-chtypes:")
	refused("redirect-location-bad-port", "http://127.0.0.1:99999999/chtypes", "99999999")
	refused("redirect-location-bad-host", "http://[::1/chtypes", "::1")
	refused("redirect-location-host-dot-last", "http://127.0.0.1.:1/never", "never")
	// Decided on the text, before a language's own URL parser reads it.
	refused("redirect-location-empty", "", "GET .*/manifests/"+last+"$")
	refused("redirect-location-one-slash", "http:/never", "never")
	refused("redirect-location-backslash", `\\127.0.0.1:1\never`, "never")
	refused("redirect-location-space", at("redirect-location-space", manifests+"never here"), "never")
	refused("redirect-location-userinfo", "http://user:word@127.0.0.1:1/never", "never")
	const missing, twice, other3xx = "redirect-location-missing", "redirect-location-twice", "redirect-status-300"
	refusedAnswer(missing, httpResponse{Status: intp(302)}, "GET .*/manifests/"+last+"$")
	refusedAnswer(twice, rawRedirect("Location: "+at(twice, manifests+last)+"\r\nLocation: "+at(twice, manifests+last)+"\r\n"),
		"GET .*/manifests/"+last+"$")
	refusedAnswer(other3xx, httpResponse{Status: intp(300), Headers: map[string]string{"Location": "{origin}" + at(other3xx, manifests+last)}},
		"GET .*/manifests/"+last+"$")

	// Followed: a header's name has no case, and a URL in a query is a query.
	readAs := func(id string, answer httpResponse) {
		put(id, []httpRoute{
			route(manifests+first, to("{origin}"+at(id, hop(1)))),
			route(hop(1), answer),
		}, nil, nil)
		add(id, "http", "", func(c *Case) { followed(c, "primary", at(id, hop(1))) })
	}
	const headerCase, queryURL = "redirect-location-header-case", "redirect-location-query-url"
	readAs(headerCase, rawRedirect("LOCATION: "+at(headerCase, manifests+last)+"\r\n"))
	readAs(queryURL, to(at(queryURL, manifests+last)+"?next=http://a.test/x"))

	// A retry starts a new chain at the request's own URL: the hop's second
	// answer, a 400, is never asked for.
	const newChain = "redirect-retry-new-chain"
	put(newChain, []httpRoute{
		route(manifests+first, to("{origin}"+at(newChain, hop(1))), to("{origin}"+at(newChain, manifests+last))),
		route(hop(1), httpResponse{Status: intp(503)}, httpResponse{Status: intp(400)}),
	}, nil, nil)
	add(newChain, "http", "", func(c *Case) {
		followed(c, "primary", at(newChain, hop(1)))
		followed(c, "primary", at(newChain, manifests+last))
		c.Expect.Sleeps = []float64{4}
	})

	// A 410 is a retired repository's only from the origin the chain started
	// at. From any other it is a redirect that led nowhere: no body is read,
	// and the next base is tried.
	const goneThere, goneNext = "redirect-410-second-origin", "redirect-410-second-origin-next-base"
	for _, id := range []string{goneThere, goneNext} {
		second := []httpRoute{route(hop(1), goneResponse(`{"errors":[{"code":"DENIED","message":"`+markerUnit+`"}]}`))}
		if id == goneNext {
			second = append(second, route(manifests+first, httpResponse{FromTree: true}))
		}
		put(id, []httpRoute{route(manifests+first, to("{second-origin}"+at(id, hop(1))))}, second, nil)
	}
	add(goneThere, "http", unreachable, func(c *Case) {
		followed(c, "second", at(goneThere, hop(1)))
		c.Expect.Requests.Max = intp(2)
		c.Expect.ContentExcludes = []string{markerUnit}
	})
	add(goneNext, "http", "", func(c *Case) {
		c.Request.Bases = []string{"{base}", "{base2}"}
		followed(c, "second", at(goneNext, hop(1)))
	})

	// --- A refused redirect ends that base's request, and the next base is
	// tried at once. ----------------------------------------------------------
	const nextBase = "redirect-refused-next-base"
	put(nextBase, []httpRoute{
		route(manifests+first, to("{origin}"+at(nextBase, hop(1)))),
		route(hop(1), to("file://"+localFile)),
	}, []httpRoute{route(manifests+first, httpResponse{FromTree: true})}, nil)
	add(nextBase, "http", "", func(c *Case) {
		c.Request.Bases = []string{"{base}", "{base2}"}
		followed(c, "primary", at(nextBase, hop(1)))
		c.Expect.Requests.NoneMatching = []string{localFile}
	})

	// --- Credentials follow the chain's first origin. ------------------------
	const sameStatic, sameAnon = "redirect-same-origin-static-token", "redirect-same-origin-anonymous-token"
	put(sameStatic, []httpRoute{route(manifests+first, to("{origin}"+at(sameStatic, manifests+last)))}, nil, nil)
	add(sameStatic, "http", "", func(c *Case) {
		withToken(c)
		followed(c, "primary", at(sameStatic, manifests+last))
		auth(c, "primary", at(sameStatic, manifests+first), bearer(staticToken))
		auth(c, "primary", at(sameStatic, manifests+last), bearer(staticToken))
	})
	put(sameAnon, []httpRoute{
		route(manifests+first, challenge("{origin}"+at(sameAnon, tokenPath)), to("{origin}"+at(sameAnon, manifests+last))),
		issue,
	}, nil, nil)
	add(sameAnon, "http", "", func(c *Case) {
		followed(c, "primary", at(sameAnon, manifests+last))
		auth(c, "primary", at(sameAnon, tokenPath), nil)
		auth(c, "primary", at(sameAnon, manifests+last), bearer(anonToken))
	})

	// Leaving: to the second origin, on to another path there, and back. No
	// request after the first hop off the origin carries a credential, the one
	// back to the first origin included.
	leaveRoutes := func(id string) (firstHop httpResponse, second []httpRoute) {
		return to("{second-origin}" + at(id, hop(1))), []httpRoute{
			route(hop(1), to("{second-origin}"+at(id, hop(2)))),
			route(hop(2), to("{origin}"+at(id, manifests+last))),
		}
	}
	leaveExpect := func(c *Case, id string) {
		followed(c, "second", at(id, hop(1)))
		followed(c, "second", at(id, hop(2)))
		followed(c, "primary", at(id, manifests+last))
		auth(c, "second", at(id, hop(1)), nil)
		auth(c, "second", at(id, hop(2)), nil)
		auth(c, "primary", at(id, manifests+last), nil)
	}
	const leaveStatic, leaveAnon = "redirect-leaves-origin-static-token", "redirect-leaves-origin-anonymous-token"
	hop1, second := leaveRoutes(leaveStatic)
	// What the second base would serve, were it ever asked.
	second = append(second, route(manifests+first, httpResponse{FromTree: true}))
	put(leaveStatic, []httpRoute{route(manifests+first, hop1)}, second, nil)
	add(leaveStatic, "http", "", func(c *Case) {
		withToken(c)
		// The second origin is a configured base too: it gets the token as the
		// first origin of its own chain, never as a hop of this one.
		c.Request.Bases = []string{"{base}", "{base2}"}
		auth(c, "primary", at(leaveStatic, manifests+first), bearer(staticToken))
		leaveExpect(c, leaveStatic)
	})
	hop1, second = leaveRoutes(leaveAnon)
	put(leaveAnon, []httpRoute{
		route(manifests+first, challenge("{origin}"+at(leaveAnon, tokenPath)), hop1),
		issue,
	}, second, nil)
	add(leaveAnon, "http", "", func(c *Case) { leaveExpect(c, leaveAnon) })

	// --- https: followed to https with the token, never to http. -------------
	const toHTTPS, toHTTP = "redirect-https-to-https", "redirect-https-to-http"
	put(toHTTPS, nil, nil, []httpRoute{route(manifests+first, to("{secure-origin}"+at(toHTTPS, manifests+last)))})
	add(toHTTPS, "https", "", func(c *Case) {
		withToken(c)
		followed(c, "secure", at(toHTTPS, manifests+last))
		auth(c, "secure", at(toHTTPS, manifests+last), bearer(staticToken))
	})
	put(toHTTP, []httpRoute{route(manifests+last, httpResponse{FromTree: true})}, nil, []httpRoute{
		route(manifests+first, to("{secure-origin}"+at(toHTTP, hop(1)))),
		route(hop(1), to("{origin}"+at(toHTTP, manifests+last))),
	})
	add(toHTTP, "https", unreachable, func(c *Case) {
		followed(c, "secure", at(toHTTP, hop(1)))
		c.Expect.Requests.Max = intp(2)
		c.Expect.Requests.NoneMatching = []string{"GET .*/manifests/" + last + "$"}
	})

	// --- The Bearer challenge's realm: https, or loopback http for a loopback
	// http origin. One that is refused, and an exchange that gives no token,
	// leaves the 401 standing. -------------------------------------------------
	realmRefused := func(id, transport, realm, neverRequested string) {
		answer := []httpRoute{route(manifests+first, challenge(realm), httpResponse{FromTree: true})}
		if transport == "https" {
			put(id, []httpRoute{issue}, nil, answer)
		} else {
			put(id, append(answer, issue), nil, nil)
		}
		add(id, transport, unauthorized, func(c *Case) {
			c.Expect.Requests.Max = intp(1)
			c.Expect.Requests.NoneMatching = []string{neverRequested}
		})
	}
	realmRefused("realm-scheme-file", "http", "file://"+localFile, localFile)
	realmRefused("realm-scheme-data", "http", "data:application/json,%7B%22token%22:%22x%22%7D", "data:")
	realmRefused("realm-bad-port", "http", "http://127.0.0.1:99999999/token", "99999999")
	realmRefused("realm-bad-host", "http", "http://[::1/token", "::1")
	realmRefused("realm-relative", "http", at("realm-relative", tokenPath), "GET .*/token$")
	realmRefused("realm-https-to-http", "https", "{origin}"+at("realm-https-to-http", tokenPath), "GET .*/token$")
	const realmHTTPS = "realm-https-to-https"
	put(realmHTTPS, nil, nil, []httpRoute{
		route(manifests+first, challenge("{secure-origin}"+at(realmHTTPS, tokenPath)), httpResponse{FromTree: true}),
		issue,
	})
	add(realmHTTPS, "https", "", func(c *Case) { auth(c, "secure", at(realmHTTPS, tokenPath), nil) })

	// The exchange is one request: no redirect, no retry, no challenge of its
	// own. Its answer is a token only under the exact keys and in a token's
	// form.
	noToken := func(id string, tokenRoutes ...httpRoute) {
		put(id, append([]httpRoute{
			route(manifests+first, to("{origin}"+at(id, hop(1)))),
			route(hop(1), challenge("{origin}"+at(id, tokenPath)), to("{origin}"+at(id, manifests+last))),
		}, tokenRoutes...), nil, nil)
		add(id, "http", unauthorized, func(c *Case) {
			followed(c, "primary", at(id, hop(1)))
			c.Expect.Requests.Max = intp(3)
			auth(c, "primary", at(id, tokenPath), nil)
		})
	}
	tokenBody := func(body string) httpResponse {
		return httpResponse{Status: intp(200), Headers: map[string]string{"Content-Type": "application/json"}, Body: strp(body)}
	}
	issued := issue.Responses[0]
	const realmMoved, realmAgain = "realm-redirects", "realm-challenges"
	noToken(realmMoved, route(tokenPath, to("{origin}"+at(realmMoved, tokenPath)+"-moved")), route(tokenPath+"-moved", issued))
	for _, status := range []int{201, 206} { // a token comes with a 200 alone
		noToken("realm-"+itoa(status), route(tokenPath, httpResponse{Status: intp(status), Headers: issued.Headers, Body: issued.Body}))
	}
	noToken("realm-503", route(tokenPath, httpResponse{Status: intp(503)}, issued))
	noToken(realmAgain, route(tokenPath, challenge("{origin}"+at(realmAgain, tokenPath)), issued))
	const lineBreak, tooLong = "realm-token-line-break", "realm-token-too-long"
	noToken(lineBreak, route(tokenPath, tokenBody(`{"token":"`+markerUnit+`\r\nlines"}`)))
	noToken(tooLong, route(tokenPath, tokenBody(`{"token":"`+markerUnit+strings.Repeat("a", C.Limits.AnonymousTokenBytes+1-len(markerUnit))+`"}`)))
	for i := range cases {
		switch id := cases[i].ID; id {
		case lineBreak, tooLong:
			cases[i].Expect.ContentExcludes = []string{markerUnit}
			cases[i].Expect.MessageContains = strp(tokenUnreadError)
		case realmMoved, realmAgain, "realm-503", "realm-201", "realm-206", "realm-scheme-file", "realm-scheme-data", "realm-bad-port", "realm-bad-host", "realm-relative", "realm-https-to-http":
			// No answer with a 200: nothing was there to read.
			cases[i].Expect.MessageExcludes = []string{tokenUnreadError}
		}
	}
	noToken("realm-token-key-case", route(tokenPath, tokenBody(`{"Token":"`+anonToken+`","Access_Token":"`+anonToken+`"}`)))
	cases[len(cases)-1].Expect.MessageContains = strp(tokenUnreadError)
	gives := func(id, header, body string, redirects int) {
		routes := chain(id, redirects)
		asked := challenge("{origin}" + at(id, tokenPath))
		if header != "" {
			asked.Headers = map[string]string{header: asked.Headers["WWW-Authenticate"]}
		}
		routes[0].Responses = append([]httpResponse{asked}, routes[0].Responses...)
		put(id, append(routes, route(tokenPath, tokenBody(body))), nil, nil)
		add(id, "http", "", func(c *Case) {
			followed(c, "primary", at(id, manifests+last))
			auth(c, "primary", at(id, tokenPath), nil)
			auth(c, "primary", at(id, manifests+last), bearer(anonToken))
		})
	}
	gives("realm-access-token", "", `{"access_token":"`+anonToken+`"}`, 1)
	gives("realm-token-before-access-token", "", `{"access_token":"other","token":"`+anonToken+`"}`, 1)
	gives("realm-header-case", "WWW-AUTHENTICATE", `{"token":"`+anonToken+`"}`, 1)
	// The exchange is not one of the chain's redirects.
	gives("realm-then-five-redirects", "", `{"token":"`+anonToken+`"}`, C.Limits.MaxRedirects)

	// How a challenge is read: a scheme's name has no case, the fields are one
	// list, and the first Bearer challenge in it is the one answered. What is in
	// a quoted value is that value's. <R> is the realm that gives a token, <N> one
	// that no request may ask.
	const secondField = "www-authenticate" // a second field: the names differ in case alone
	for _, v := range []struct{ id, field, next, unread string }{
		{"realm-scheme-lower-case", `bearer realm="<R>"`, "", ""},
		{"realm-scheme-upper-case", `BEARER realm="<R>"`, "", ""},
		{"realm-after-basic", `Basic realm="x", Bearer realm="<R>"`, "", ""},
		{"realm-after-basic-second-header", `Basic realm="x"`, `Bearer realm="<R>"`, ""},
		{"realm-first-bearer", `Bearer realm="<R>", Bearer realm="<N>"`, "", ""},
		{"realm-after-quoted-bearer", `Basic realm="x, Bearer realm=\"<N>\"", Bearer realm="<R>"`, "", ""},
		{"realm-after-escaped-quotes", `Bearer service="a\", realm=\"x", realm="\<R>"`, "", ""},
		{"realm-only-in-quoted-value", `Basic realm="x, Bearer realm=\"<R>\""`, "", "-"},
		{"realm-repeated", `Bearer realm="<R>", realm="<R>"`, "", challengeUnread},
		{"realm-repeated-name-case", `Bearer realm="<R>", REALM="<N>"`, "", challengeUnread},
		{"realm-challenge-open-quote", `Bearer realm="<R>`, "", challengeUnread},
		{"realm-challenge-no-comma", `Bearer realm="<R>" service="x"`, "", challengeUnread},
	} {
		realms := strings.NewReplacer("<R>", "{origin}"+at(v.id, tokenPath), "<N>", "{origin}"+at(v.id, tokenPath)+"-never")
		if v.id == "realm-after-escaped-quotes" { // \h is h
			realms = strings.NewReplacer(`\<R>`, strings.Replace("{origin}"+at(v.id, tokenPath), "/token", `/\token`, 1), "<N>", "{origin}"+at(v.id, tokenPath)+"-never")
		}
		asked := httpResponse{Status: intp(401), Headers: map[string]string{"WWW-Authenticate": realms.Replace(v.field)}}
		if v.next != "" {
			asked.Headers[secondField] = realms.Replace(v.next)
		}
		code, then := "", to("{origin}"+at(v.id, manifests+last))
		if v.unread != "" {
			code, then = unauthorized, httpResponse{FromTree: true}
		}
		put(v.id, []httpRoute{route(manifests+first, asked, then), issue}, nil, nil)
		add(v.id, "http", code, func(c *Case) {
			switch v.unread {
			case "":
				auth(c, "primary", at(v.id, tokenPath), nil)
				followed(c, "primary", at(v.id, manifests+last))
				auth(c, "primary", at(v.id, manifests+last), bearer(anonToken))
				c.Expect.Requests.NoneMatching = []string{"GET .*-never"}
				return
			case "-": // it was read, and has no Bearer challenge
				c.Expect.MessageExcludes = []string{challengeUnread}
			default:
				c.Expect.MessageContains = strp(v.unread)
			}
			c.Expect.Requests.Max = intp(1)
			c.Expect.Requests.NoneMatching = []string{"GET .*/token"}
		})
	}

	// A challenge from an origin the chain was led to is not answered.
	const challenged = "redirect-second-origin-challenge"
	put(challenged, []httpRoute{route(manifests+first, to("{second-origin}"+at(challenged, hop(1))))}, []httpRoute{
		route(hop(1), challenge("{second-origin}"+at(challenged, tokenPath)), to("{origin}"+at(challenged, manifests+last))),
		issue,
	}, nil)
	add(challenged, "http", unauthorized, func(c *Case) {
		followed(c, "second", at(challenged, hop(1)))
		c.Expect.Requests.Max = intp(2)
		c.Expect.Requests.NoneMatching = []string{"GET .*/token$"}
	})

	// --- A configured token the host refuses stays refused: the challenge
	// beside it is not answered with an anonymous token. ----------------------
	const tokenRefused = "download-token-401-challenge"
	put(tokenRefused, []httpRoute{
		route(manifests+first, challenge("{origin}"+at(tokenRefused, tokenPath)), httpResponse{FromTree: true}),
		issue,
	}, nil, nil)
	add(tokenRefused, "http", unauthorized, func(c *Case) {
		withToken(c)
		c.Expect.Requests.Max = intp(1)
		c.Expect.Requests.NoneMatching = []string{"GET .*/token$"}
		auth(c, "primary", at(tokenRefused, manifests+first), bearer(staticToken))
	})

	// --- A request that carries the token over loopback http goes there itself:
	// nothing listens at the proxy these name. --------------------------------
	const direct, noProxy = "download-token-no-proxy", "http://127.0.0.1:1"
	put(direct, []httpRoute{route(manifests+first, httpResponse{FromTree: true})}, nil, nil)
	add(direct, "http", "", func(c *Case) {
		withToken(c)
		for _, name := range []string{"HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"} {
			c.Env[name] = noProxy
		}
		c.Env["NO_PROXY"], c.Env["no_proxy"] = "", ""
		auth(c, "primary", at(direct, manifests+first), bearer(staticToken))
	})

	// --- A request to a loopback address goes there itself, the login server's
	// included. The proxy the variables name is the second origin, which answers
	// every one of these requests too, so what it is asked is in the server's log;
	// over https it is asked for a tunnel, and refuses. The count leaves no room
	// for a request that goes to the proxy first.
	const loopback, loopbackHTTPS = "realm-no-proxy", "realm-no-proxy-https"
	noProxyAt := func(id, origin string) []httpRoute {
		return []httpRoute{
			route(manifests+first, challenge("{"+origin+"}"+at(id, tokenPath)), to("{"+origin+"}"+at(id, manifests+last))),
			issue,
		}
	}
	put(loopback, noProxyAt(loopback, "origin"), noProxyAt(loopback, "origin"), nil)
	put(loopbackHTTPS, nil, nil, noProxyAt(loopbackHTTPS, "secure-origin"))
	for _, v := range []struct{ id, transport, origin string }{{loopback, "http", "primary"}, {loopbackHTTPS, "https", "secure"}} {
		add(v.id, v.transport, "", func(c *Case) {
			for _, name := range []string{"HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"} {
				c.Env[name] = "{second-origin}"
			}
			c.Env["NO_PROXY"], c.Env["no_proxy"] = "", ""
			followed(c, v.origin, at(v.id, manifests+last))
			auth(c, v.origin, at(v.id, tokenPath), nil)
			auth(c, v.origin, at(v.id, manifests+last), bearer(anonToken))
			c.Expect.Requests.Max = intp(9)
		})
	}

	// --- A proxy whose address is https:// is spoken to over TLS. Python refuses
	// such a proxy before it connects, naming the variable and no part of its
	// value. -------------------------------------------------------------------
	const proxyUser = "proxyuser"
	const userProxy = "https://" + proxyUser + ":" + markerUnit + "@{proxy}"
	const wildcardHost = "0.0.0.0" // this machine, by an address that is not loopback
	secret := []string{proxyUser, markerUnit, base64.StdEncoding.EncodeToString([]byte(proxyUser + ":" + markerUnit))}
	proxiedBase := func(scheme, id string) []string {
		return []string{scheme + "://" + proxiedHost + "/s-" + id + "/chtypes/v1"}
	}
	// variable is the one that a refusal names; empty is a case with no exception.
	throughProxy := func(id, proxy, variable string, env map[string]string, edit func(c *Case)) {
		add(id, "https", "", func(c *Case) {
			c.Env = env
			c.Expect.Proxy = proxy
			c.Expect.ContentExcludes = secret
			edit(c)
			if variable == "" {
				return
			}
			refused := newCase(id, redirectTree, "https").Expect
			refused.OK = false
			refused.Code = strp(incompatible)
			refused.MessageContains = strp(variable + " names an https:// proxy, which Python cannot use yet: write http:// if the proxy speaks plain HTTP")
			refused.ContentExcludes = secret
			refused.Proxy = "unasked"
			if strings.Contains(c.Request.Bases[0], proxiedHost) {
				refused.Requests.Max = intp(0)
				refused.MessageExcludes = []string{"127.0.0.1"} // the proxy's host
			} else {
				refused.Requests.Max = intp(1) // the one that leads to it
			}
			c.ExpectIn = map[string]Exception{"python": {Reason: "Python refuses an https:// proxy before it connects (docs/guides/fetch-v1.md, section 2).", Expect: refused}}
		})
	}
	both := func(proxy string) map[string]string {
		return map[string]string{"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy}
	}
	for _, v := range []struct {
		id, scheme, names string
		env               map[string]string
	}{
		{"https-proxy", "https", "HTTPS_PROXY", both("https://{proxy}")},
		{"https-proxy-password", "https", "https_proxy", map[string]string{"http_proxy": userProxy, "https_proxy": userProxy}},
		{"https-proxy-http-base", "http", "HTTP_PROXY", both(userProxy)},
		{"https-proxy-https-variable-alone", "https", "HTTPS_PROXY", map[string]string{"HTTPS_PROXY": userProxy}},
		{"https-proxy-http-variable-alone", "http", "HTTP_PROXY", map[string]string{"HTTP_PROXY": userProxy}},
	} {
		put(v.id, nil, nil, nil)
		throughProxy(v.id, "tls", v.names, v.env, func(c *Case) { c.Request.Bases = proxiedBase(v.scheme, v.id) })
	}
	// The base is asked directly, on the same machine or by NO_PROXY, and leads to
	// a host that is asked through the proxy.
	const toProxied, pastNoProxy = "https-proxy-redirect-target", "https-proxy-redirect-past-no-proxy"
	toHost := func(id string) []httpRoute {
		return []httpRoute{route(manifests+first, to("https://"+proxiedHost+at(id, manifests+last)))}
	}
	put(toProxied, nil, nil, toHost(toProxied))
	throughProxy(toProxied, "tls", "HTTPS_PROXY", both(userProxy), func(c *Case) {
		followed(c, "secure", at(toProxied, manifests+last))
	})
	put(pastNoProxy, toHost(pastNoProxy), nil, nil)
	throughProxy(pastNoProxy, "tls", "HTTPS_PROXY", map[string]string{"HTTP_PROXY": userProxy, "HTTPS_PROXY": userProxy, "NO_PROXY": wildcardHost}, func(c *Case) {
		c.Request.Bases = []string{"{wildcard-base}"}
		followed(c, "secure", at(pastNoProxy, manifests+last))
	})
	const upgraded = "https-proxy-redirect-http-to-https"
	put(upgraded, toHost(upgraded), nil, nil)
	throughProxy(upgraded, "tls", "HTTP_PROXY", both(userProxy), func(c *Case) {
		c.Request.Bases = proxiedBase("http", upgraded)
		followed(c, "secure", at(upgraded, manifests+last))
	})
	// The base is asked directly, on the same machine, and its challenge names a
	// token server that is asked through the proxy.
	const tokenServer = "https-proxy-realm"
	put(tokenServer, nil, nil, []httpRoute{
		route(manifests+first, challenge("https://"+proxiedHost+at(tokenServer, tokenPath)), httpResponse{FromTree: true}),
		issue,
	})
	throughProxy(tokenServer, "tls", "HTTPS_PROXY", both(userProxy), func(c *Case) {
		auth(c, "secure", at(tokenServer, tokenPath), nil)
	})
	// A certificate of the proxy's that does not verify ends the request before
	// anything is sent inside TLS. It is not asked for again, and the next base is.
	untrusted := func(id, wrong, names string, edit func(c *Case)) {
		certificate = wrong
		put(id, nil, nil, nil)
		certificate = ""
		throughProxy(id, "untrusted", names, both(userProxy), edit)
	}
	for _, wrong := range []string{"unknown-ca", "wrong-name", "expired"} {
		for _, v := range []struct{ id, scheme, names string }{
			{"https-proxy-certificate-" + wrong, "https", "HTTPS_PROXY"},
			{"https-proxy-http-base-certificate-" + wrong, "http", "HTTP_PROXY"},
		} {
			untrusted(v.id, wrong, v.names, func(c *Case) {
				c.Request.Bases = proxiedBase(v.scheme, v.id)
				c.Expect = newCase(v.id, redirectTree, "https").Expect // no build
				c.Expect.Proxy, c.Expect.ContentExcludes = "untrusted", secret
				c.refuses(unreachable, "certificate does not verify")
				c.Expect.MessageExcludes = []string{"127.0.0.1"} // the proxy's host
				c.Expect.Requests.Max = intp(1)
			})
		}
	}
	const untrustedThenNext = "https-proxy-certificate-next-base"
	untrusted(untrustedThenNext, "unknown-ca", "HTTP_PROXY", func(c *Case) {
		c.Request.Bases = append(proxiedBase("http", untrustedThenNext), "{base}")
		c.pastSkipped(live, c.Request.Bases[0], "{base}")
	})
	// Where it applies to no request of the call it is nothing: the call goes on,
	// directly or through the proxy that does apply.
	for _, v := range []struct {
		id, proxy string
		env       map[string]string
		bases     []string
	}{
		{"https-proxy-same-machine", "unasked", both(userProxy), []string{"{base}"}},
		{"https-proxy-no-proxy", "unasked", map[string]string{"HTTP_PROXY": userProxy, "HTTPS_PROXY": userProxy, "NO_PROXY": wildcardHost}, []string{"{wildcard-base}"}},
		{"https-proxy-other-variable", "plain", map[string]string{"HTTP_PROXY": userProxy, "HTTPS_PROXY": "http://{proxy}"}, proxiedBase("https", "https-proxy-other-variable")},
	} {
		put(v.id, nil, nil, nil)
		throughProxy(v.id, v.proxy, "", v.env, func(c *Case) { c.Request.Bases = v.bases })
	}

	// --- Every request of a fetch follows these rules, not the index's alone.
	const blobs = "/v2/chtypes/v1/blobs/"
	const every, layerAnon, layerFile = "redirect-every-request-leaves-origin", "redirect-layer-leaves-origin-anonymous-token", "redirect-layer-scheme-file"
	layer := blobs + live.LayerDesc.Digest
	paths := []string{manifests + first, manifests + live.ManifestDesc.Digest, "/v2/chtypes/v1/referrers/" + live.ManifestDesc.Digest,
		manifests + tree.referrersOf[live.ManifestDesc.Digest][0].Digest, blobs + live.BundleDigest, layer}
	var leaving, there []httpRoute
	for _, p := range paths {
		leaving = append(leaving, route(p, to("{second-origin}"+at(every, p))))
		there = append(there, route(p, httpResponse{FromTree: true}))
	}
	put(every, leaving, there, nil)
	add(every, "http", "", func(c *Case) {
		withToken(c)
		for _, p := range paths {
			followed(c, "second", at(every, p))
			auth(c, "primary", at(every, p), bearer(staticToken))
			auth(c, "second", at(every, p), nil)
		}
	})
	put(layerAnon, []httpRoute{
		route(layer, challenge("{origin}"+at(layerAnon, tokenPath)), to("{second-origin}"+at(layerAnon, layer))),
		issue,
	}, []httpRoute{route(layer, httpResponse{FromTree: true})}, nil)
	add(layerAnon, "http", "", func(c *Case) {
		followed(c, "second", at(layerAnon, layer))
		auth(c, "primary", at(layerAnon, tokenPath), nil)
		auth(c, "second", at(layerAnon, layer), nil)
	})
	put(layerFile, []httpRoute{
		route(layer, to("{origin}"+at(layerFile, blobs+"hop1"))),
		route(blobs+"hop1", to("file://"+localFile)),
	}, nil, nil)
	add(layerFile, "http", unreachable, func(c *Case) {
		followed(c, "primary", at(layerFile, blobs+"hop1"))
		c.Expect.Requests.NoneMatching = []string{localFile}
	})

	// --- A chain that left its origin and came back is not that origin's again:
	// the challenge there is not answered. -------------------------------------
	const returned = "redirect-returns-then-challenge"
	put(returned, []httpRoute{
		route(manifests+first, to("{second-origin}"+at(returned, hop(1)))),
		route(manifests+last, challenge("{origin}"+at(returned, tokenPath)), httpResponse{FromTree: true}),
		issue,
	}, []httpRoute{route(hop(1), to("{origin}"+at(returned, manifests+last)))}, nil)
	add(returned, "http", unauthorized, func(c *Case) {
		followed(c, "second", at(returned, hop(1)))
		followed(c, "primary", at(returned, manifests+last))
		c.Expect.Requests.Max = intp(3)
		c.Expect.Requests.NoneMatching = []string{"GET .*/token$"}
	})

	// --- One exchange in a chain: an anonymous token the registry refuses is
	// not asked for again. -----------------------------------------------------
	const again = "realm-token-refused"
	ask := challenge("{origin}" + at(again, tokenPath))
	put(again, []httpRoute{route(manifests+first, ask, ask, httpResponse{FromTree: true}), issue}, nil, nil)
	add(again, "http", unauthorized, func(c *Case) {
		c.Expect.Requests.Max = intp(3)
		auth(c, "primary", at(again, tokenPath), nil)
	})

	// --- http to https is followed without the token, and http after it is a
	// downgrade: judged at the hop, not against the chain's first scheme. ------
	const upDown = "redirect-http-to-https-to-http"
	put(upDown, []httpRoute{
		route(manifests+first, to("{secure-origin}"+at(upDown, hop(1)))),
		route(manifests+last, httpResponse{FromTree: true}),
	}, nil, []httpRoute{route(hop(1), to("{origin}"+at(upDown, manifests+last)))})
	add(upDown, "https", unreachable, func(c *Case) {
		withToken(c)
		c.Request.Bases = []string{"{http-base}"}
		followed(c, "secure", at(upDown, hop(1)))
		auth(c, "secure", at(upDown, hop(1)), nil)
		c.Expect.Requests.Max = intp(2)
		c.Expect.Requests.NoneMatching = []string{"GET .*/manifests/" + last + "$"}
	})

	// --- Bases that are refused when the options are read, before anything is
	// sent and wherever in the list they are: an http one that is not loopback
	// beside a download token (its host is in a zone that never resolves), and
	// one with user information, which the message leaves out. -----------------
	const plainBase = "http://registry.invalid/chtypes/v1"
	for _, v := range []struct {
		id    string
		bases []string
		token bool
	}{
		{"download-token-plain-http", []string{plainBase}, true},
		{"download-token-plain-http-second-base", []string{"{base}", plainBase}, true},
		{"base-userinfo", []string{"http://user:" + markerUnit + "@127.0.0.1:1/chtypes/v1"}, false},
		{"base-userinfo-second-base", []string{"{base}", "https://" + markerUnit + "@registry.invalid/chtypes/v1"}, false},
		// Not well formed: a space before it, and a query that names a URL.
		{"base-userinfo-leading-space", []string{" https://" + markerUnit + ":" + markerUnit + "@127.0.0.1:1/chtypes/v1"}, false},
		{"base-userinfo-url-in-query", []string{"https://" + markerUnit + ":" + markerUnit + "@127.0.0.1:1/chtypes/v1?next=https://" + markerUnit + ".invalid/"}, false},
		// No scheme at the start: no URL, but what stands before the first "/", "?"
		// or "#" has a login all the same.
		{"base-userinfo-no-scheme", []string{markerUnit + ":" + markerUnit + "@127.0.0.1:1/chtypes/v1?next=https://" + markerUnit + ".invalid/"}, false},
	} {
		c := newCase(v.id, redirectTree, "http")
		c.Request.Spelling = first
		c.Request.Bases = v.bases
		if v.token {
			withToken(&c)
			c.Expect.MessageContains = strp("CHTYPES_DOWNLOAD_TOKEN")
		} else {
			c.Expect.ContentExcludes = []string{markerUnit}
		}
		c.Expect.OK = false
		c.Expect.Code = strp(incompatible)
		c.Expect.Requests.Max = intp(0)
		cases = append(cases, c)
	}

	// The same from CHTYPES_ARTIFACTS_URL, which is split at its commas: a password
	// that has some leaves a part between two of them that is no URL.
	setting := newCase("base-setting-password-with-commas", redirectTree, "http")
	setting.Request.Spelling = first
	setting.Request.Bases = []string{}
	setting.Env = map[string]string{C.Registry.EnvBases: "https://" + markerUnit + ":" + markerUnit + "-1," + markerUnit + "-2," + markerUnit + "-3@127.0.0.1:1/chtypes/v1"}
	setting.refuses(incompatible, "the base (not shown) is not a URL")
	setting.Expect.ContentExcludes = []string{markerUnit}
	setting.Expect.Requests.Max = intp(0)
	cases = append(cases, setting)

	// A file: base is no exception.
	local := newCase("base-userinfo-file", redirectTree, "file")
	local.Request.Spelling = first
	local.Request.Bases = []string{"file://" + markerUnit + ":" + markerUnit + "@localhost/srv/chtypes/v1"}
	local.refuses(incompatible, "")
	local.Expect.ContentExcludes = []string{markerUnit}
	local.Expect.Requests.Max = intp(0)
	cases = append(cases, local)

	// The same refusal for every call that reads the options: an open and a
	// lookup of a build that is installed, a resolve, a list, a goldens and a
	// fixtures fetch. No text has the user or the password: not the message, not
	// the error object, no warning, and nothing is printed (notices is empty).
	const installed = "redirect-installed"
	layout := NewLayout(installed)
	copyArtifactIntoLayout(layout, tree, live, first)
	layout.SetInstalled(live.ManifestDesc.Digest)
	layout.Flush(fs)
	const userBase = "http://" + markerUnit + ":" + markerUnit + "@127.0.0.1:1/chtypes/v1"
	digest, version := live.ManifestDesc.Digest, live.Predicate.ClickHouseVersion
	for _, k := range []struct {
		id, spelling, cache string
		opens, required     bool
		bases               []string
	}{
		{"open-base-userinfo", version, installed, true, false, []string{userBase}},
		{"open-base-userinfo-second-base", version, installed, true, false, []string{"{base}", userBase}},
		{"open-base-userinfo-check-required", version, installed, true, true, []string{userBase}},
		{"resolve-installed-base-userinfo", version, installed, false, false, []string{userBase}},
		{"resolve-build-base-userinfo", first, "", false, false, []string{userBase}},
		{"list-tags-base-userinfo", "", "", false, false, []string{userBase}},
		{"goldens-base-userinfo", digest, "", false, false, []string{userBase}},
		{"fixtures-base-userinfo", digest, "", false, false, []string{userBase}},
	} {
		c := newCase(k.id, redirectTree, "http")
		c.Request.Spelling = k.spelling
		c.Request.Bases = k.bases
		c.Request.RequireRevocationCheck = k.required
		if k.cache != "" {
			c.Setup.Cache = k.cache
		}
		if k.opens {
			c.Request.Opens = intp(1)
		}
		c.refuses(incompatible, "127.0.0.1:1/chtypes/v1")
		c.Expect.ContentExcludes = []string{markerUnit}
		c.Expect.Requests.Max = intp(0)
		cases = append(cases, c)
	}

	// --- A download token that has not a token's form is refused in the same
	// place, for every call and whatever the base: the message names the
	// variable, never the value. ----------------------------------------------
	const tokenForm = "CHTYPES_DOWNLOAD_TOKEN holds a line break or another character that is not allowed"
	for _, k := range []struct {
		id, transport, spelling, cache, token string
		edit                                  func(c *Case)
	}{
		{"download-token-form-line-break", "http", first, "", markerUnit + "\n", nil},
		{"download-token-form-space", "http", first, "", markerUnit + " " + markerUnit, nil},
		{"download-token-form-colon", "http", first, "", markerUnit + ":" + markerUnit, nil},
		{"download-token-form-file", "file", first, "", markerUnit + "\n", nil},
		{"download-token-form-offline", "http", version, installed, markerUnit + "\n", func(c *Case) { c.offline() }},
		{"open-download-token-form", "http", version, installed, markerUnit + "\n", func(c *Case) { c.Request.Opens = intp(1) }},
		{"resolve-installed-download-token-form", "http", version, installed, markerUnit + "\n", nil},
		{"resolve-build-download-token-form", "http", first, "", markerUnit + "\n", nil},
		{"list-tags-download-token-form", "http", "", "", markerUnit + "\n", nil},
		{"goldens-download-token-form", "http", digest, "", markerUnit + "\n", nil},
		{"fixtures-download-token-form", "http", digest, "", markerUnit + "\n", nil},
	} {
		c := newCase(k.id, redirectTree, k.transport)
		c.Request.Spelling = k.spelling
		if k.cache != "" {
			c.Setup.Cache = k.cache
		}
		c.Env = map[string]string{"CHTYPES_DOWNLOAD_TOKEN": k.token}
		c.refuses(incompatible, tokenForm)
		c.Expect.ContentExcludes = []string{markerUnit}
		c.Expect.Requests.Max = intp(0)
		if k.edit != nil {
			k.edit(&c)
		}
		cases = append(cases, c)
	}
	return cases
}
