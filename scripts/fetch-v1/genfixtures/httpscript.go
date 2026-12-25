package main

// httpscript.go — the Go-side shape of
// spec/fetch-v1/schema/http-script.schema.json. Field tags with
// `omitempty` on every variant-specific field are deliberate: the schema's
// `response` is a `oneOf` of five shapes, each `additionalProperties:
// false`, so a response object must carry EXACTLY the keys its one active
// variant uses — `omitempty` is what makes a flat Go struct emit that.

type HTTPScript struct {
	Schema             int         `json:"schema"`
	ID                 string      `json:"id"`
	Tree               string      `json:"tree"`
	Routes             []httpRoute `json:"routes"`
	SecondOriginRoutes []httpRoute `json:"second_origin_routes"`
	// SecureOriginRoutes are served on the server's https origin; absent in
	// every script that scripts nothing there.
	SecureOriginRoutes []httpRoute `json:"secure_origin_routes,omitempty"`
	// ProxyCertificate is what is wrong with the certificate of the case's
	// stand-in proxy (server.py, PROXIES); absent where nothing is.
	ProxyCertificate string `json:"proxy_certificate,omitempty"`
}

type httpRoute struct {
	Method string `json:"method"`
	Path   string `json:"path"`
	// Authorization, when set, is the header a request must have for the route
	// to answer it.
	Authorization string         `json:"authorization,omitempty"`
	Responses     []httpResponse `json:"responses"`
}

// httpResponse is exactly one oneOf variant, selected by which field is
// set: FromTree, Stall, Close, NotHTTP, Slow (with FromTree), Truncate (with FromTree, and optionally Chunked), Overrun (with FromTree), or Status (with optional Headers /
// BodyFromTree). server.py documents the two header-value placeholders it
// substitutes at serve time: `{origin}`/`{second-origin}` in a Location
// header (the actual ephemeral port is not known until the server binds
// it), and the literal string "@date+N" in a Retry-After header (N
// seconds after that response's own Date header, for the HTTP-date form).
type httpResponse struct {
	FromTree bool `json:"from_tree,omitempty"`
	Stall    bool `json:"stall,omitempty"`
	Close    bool `json:"close,omitempty"`
	// NotHTTP is one line that is no HTTP response.
	NotHTTP bool `json:"not_http,omitempty"`
	// Slow, with FromTree, is a whole 200 sent one byte every tenth of a second,
	// from its first byte ("head") or from its body's ("body").
	Slow string `json:"slow,omitempty"`
	// Truncate, with FromTree, is a body cut off part way: the full
	// Content-Length is declared and only the first *Truncate bytes sent.
	// With Chunked, the head is Transfer-Encoding: chunked with no
	// Content-Length, the first *Truncate bytes go out as one complete chunk,
	// and the connection closes without the terminating zero-length chunk.
	Truncate *int `json:"truncate,omitempty"`
	Chunked  bool `json:"chunked,omitempty"`
	// Overrun, with FromTree, is a body that goes on past its size: the tree's
	// bytes and *Overrun more, chunked, and the connection closes without the
	// terminating zero-length chunk.
	Overrun      *int              `json:"overrun,omitempty"`
	Status       *int              `json:"status,omitempty"`
	Headers      map[string]string `json:"headers,omitempty"`
	BodyFromTree bool              `json:"body_from_tree,omitempty"`
	// Body, when set, is the response body as text (a registry's error
	// document: retiredcases.go's 410 Gone). Never together with BodyFromTree.
	Body *string `json:"body,omitempty"`
	// RawHead, alone, is sent as it is in place of a status line and headers,
	// and the connection closes: an answer that is not HTTP, or header lines a
	// map cannot hold.
	RawHead *string `json:"raw_head,omitempty"`
}
