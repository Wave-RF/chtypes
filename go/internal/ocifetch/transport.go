package ocifetch

// transport.go — one request on the wire, and what its failure means
// (docs/guides/fetch-v1.md §7 and §8, "What an error may print"). The HTTP
// stack's own error is read here for its class and dropped: it can hold a URL
// with its query, a proxy's address or a line the server sent.

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"net/url"
	"sync/atomic"
	"syscall"
	"time"
)

// transportClass is what went wrong with a request that got no whole answer.
type transportClass string

const (
	classDNS            transportClass = "dns"
	classRefused        transportClass = "refused"
	classConnectTimeout transportClass = "connect-timeout"
	classTLS            transportClass = "tls"
	classCertificate    transportClass = "certificate"
	classReadTimeout    transportClass = "read-timeout"
	classReset          transportClass = "reset"
	classProtocol       transportClass = "protocol"
	classProxy          transportClass = "proxy"
	classOther          transportClass = "other"
)

// retryRule is what a class of failure means for the same base. The next base
// is tried whatever it is.
type retryRule int

const (
	retryNever    retryRule = iota // the same base fails the same way
	retrySchedule                  // the retry table's waits (§7)
	retryBriefly                   // after every other base, for DNSTotalSeconds (overBases)
)

// transportClasses is the one table of the classes: each one's retry rule and
// the words a message has for it.
var transportClasses = map[transportClass]struct {
	retry retryRule
	text  string
}{
	classDNS:            {retryBriefly, "the host could not be resolved"},
	classRefused:        {retryNever, "the connection was refused"},
	classConnectTimeout: {retrySchedule, "no connection was made in time"},
	classTLS:            {retryNever, "the TLS handshake failed"},
	classCertificate:    {retryNever, "the server's certificate does not verify"},
	classReadTimeout:    {retrySchedule, "the answer did not arrive in time"},
	classReset:          {retrySchedule, "the connection was closed before the answer was complete"},
	classProtocol:       {retryNever, "the answer is not HTTP"},
	classProxy:          {retrySchedule, "the proxy refused the request or could not be reached"},
	classOther:          {retrySchedule, "the request failed"},
}

// transportError is a request that got no whole answer: its class, and what it
// was sent to: the host when that did not resolve, the origin when a redirect
// led there, otherwise nothing. It wraps nothing.
type transportError struct {
	class transportClass
	at    string
	proxy bool // the certificate that does not verify is the proxy's own
}

func (e *transportError) Error() string {
	text := transportClasses[e.class].text
	if e.proxy {
		text = "the proxy's certificate does not verify"
	}
	switch {
	case e.at == "":
		return text
	case e.class == classDNS:
		return "the host " + e.at + " could not be resolved"
	default:
		return text + " (after a redirect to " + e.at + ")"
	}
}

// unresolved reports whether err is a host that did not resolve.
func unresolved(err error) bool {
	var te *transportError
	return errors.As(err, &te) && te.class == classDNS
}

// unanswered reports whether err is a request that no server answered: a transport
// failure, or an address that cannot be reached.
func unanswered(err error) bool {
	var te *transportError
	return errors.As(err, &te) || errors.Is(err, errNoPort)
}

// errProxy stands for whatever a proxy setting or a proxy's own answer said.
var errProxy = errors.New("proxy")

// progress is how far one request got, as httptrace saw it: the error alone
// does not say whether a timeout came before the connection or after it, nor
// whether an error was made by reading what the server sent.
type progress struct {
	resolving atomic.Bool // a name lookup began and has not succeeded
	connected atomic.Bool
	answered  atomic.Bool // the first byte of an answer arrived
	http2     atomic.Bool
	handshake atomic.Bool // a TLS handshake failed
	proxied   atomic.Bool
}

type progressKey struct{}

func (p *progress) attach(ctx context.Context) context.Context {
	ctx = context.WithValue(ctx, progressKey{}, p)
	return httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{
		DNSStart: func(httptrace.DNSStartInfo) { p.resolving.Store(true) },
		DNSDone:  func(i httptrace.DNSDoneInfo) { p.resolving.Store(i.Err != nil) },
		GotConn: func(i httptrace.GotConnInfo) {
			p.connected.Store(true)
			_ = i.Conn.SetDeadline(time.Time{}) // connectLimit's
			if c, ok := i.Conn.(*tls.Conn); ok {
				p.http2.Store(c.ConnectionState().NegotiatedProtocol == "h2")
			}
		},
		TLSHandshakeDone: func(_ tls.ConnectionState, err error) {
			if err != nil {
				p.handshake.Store(true)
			}
		},
		GotFirstResponseByte: func() { p.answered.Store(true) },
	})
}

// class is what err, from the transport or from reading a body, was.
func (p *progress) class(err error) transportClass {
	if errors.Is(err, errProxy) || throughProxy(err) {
		if certificateError(err) {
			return classCertificate // a proxy's whose own address is https
		}
		return classProxy
	}
	var op *net.OpError
	isOp := errors.As(err, &op)
	var dns *net.DNSError
	if errors.As(err, &dns) {
		return classDNS
	}
	var timed net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &timed) && timed.Timeout()) {
		switch {
		case p.connected.Load():
			return classReadTimeout
		case p.resolving.Load():
			return classDNS
		default:
			return classConnectTimeout
		}
	}
	if certificateError(err) {
		return classCertificate
	}
	for _, closed := range []error{io.EOF, io.ErrUnexpectedEOF, syscall.ECONNRESET, syscall.ECONNABORTED, syscall.EPIPE} {
		if errors.Is(err, closed) {
			return classReset
		}
	}
	var errno syscall.Errno
	switch {
	case errors.Is(err, syscall.ECONNREFUSED):
		return classRefused
	case p.handshake.Load():
		return classTLS
	case p.proxied.Load() && !p.connected.Load():
		return classProxy
	case p.http2.Load():
		return classReset // HTTP/2 ends one answer without closing the connection
	case p.answered.Load() && !isOp && !errors.As(err, &errno):
		return classProtocol
	}
	return classOther
}

// throughProxy reports whether err is of the connection to a proxy.
func throughProxy(err error) bool {
	var op *net.OpError
	return errors.As(err, &op) && op.Op == "proxyconnect"
}

func certificateError(err error) bool {
	var (
		verification *tls.CertificateVerificationError
		authority    x509.UnknownAuthorityError
		hostname     x509.HostnameError
		invalid      x509.CertificateInvalidError
		roots        x509.SystemRootsError
	)
	return errors.As(err, &verification) || errors.As(err, &authority) || errors.As(err, &hostname) ||
		errors.As(err, &invalid) || errors.As(err, &roots)
}

// connectLimit dials, and holds everything up to a connection a request can use to
// limit: the name lookup, the TCP connection, a proxy's answer to CONNECT and the
// TLS handshakes. The deadline is on the connection itself, so it also ends one
// that no request waits for any more. GotConn (progress.attach) lifts it.
func connectLimit(limit time.Duration) func(ctx context.Context, network, addr string) (net.Conn, error) {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		end := time.Now().Add(limit)
		conn, err := (&net.Dialer{Deadline: end}).DialContext(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		if err := conn.SetDeadline(end); err != nil {
			_ = conn.Close()
			return nil, err
		}
		return conn, nil
	}
}

// registryTransport is net/http's transport as this package uses it: the
// system's certificates, HTTPS_PROXY and NO_PROXY through proxy, which a request
// to a loopback address never asks, and http and https alone. No other protocol is registered on it, a file one least of all:
// a file base is read by readLocal.
func registryTransport(connectTimeout time.Duration, proxy func(*http.Request) (*url.URL, error)) *http.Transport {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.DisableCompression = true // a body is what was sent, and its limit counts that
	t.DialContext = connectLimit(connectTimeout)
	t.TLSHandshakeTimeout = 0 // the handshake is within connectLimit
	t.Proxy = func(req *http.Request) (*url.URL, error) {
		// What is asked of this machine never leaves it by a proxy, whatever the
		// variables say, and a credential over http goes to its host itself.
		if isLoopback(req.URL) || req.URL.Scheme == "http" && req.Header.Get("Authorization") != "" {
			return nil, nil
		}
		u, err := proxy(req)
		if err != nil {
			return nil, errProxy // its text holds the setting, a password included
		}
		if p, ok := req.Context().Value(progressKey{}).(*progress); ok && u != nil {
			p.proxied.Store(true)
		}
		return u, nil
	}
	t.OnProxyConnectResponse = func(_ context.Context, _ *url.URL, _ *http.Request, resp *http.Response) error {
		if resp.StatusCode != http.StatusOK {
			return errProxy
		}
		return nil
	}
	return t
}

// send makes one request to u, whose text parseHTTPURL or nextHop accepted. It
// follows nothing and retries nothing. Every request this package makes to a
// host is made here, so this is the one place the agent is set. Its error is
// always a *transportError; so is a reading error of the body, through
// readAnswer.
func (c *client) send(ctx context.Context, u *url.URL, credential, accept string) (*http.Response, *progress, error) {
	p := &progress{}
	req, err := http.NewRequestWithContext(p.attach(ctx), http.MethodGet, u.String(), nil)
	if err != nil {
		return nil, p, &transportError{class: classOther}
	}
	if credential != "" {
		req.Header.Set("Authorization", "Bearer "+credential)
	}
	if accept != "" {
		req.Header.Set("Accept", accept)
	}
	req.Header.Set("User-Agent", userAgent())
	if c.onRequest != nil {
		c.onRequest(req)
	}
	// The transport itself, not an http.Client: a Client reads a Location with
	// its own parser before it asks whether to follow it.
	resp, err := c.transport.RoundTrip(req)
	if err != nil {
		class := p.class(err)
		return nil, p, &transportError{class: class, proxy: class == classCertificate && throughProxy(err)}
	}
	return resp, p, nil
}

// readAnswer reads a response's body, at most limit bytes of it, and closes it.
func readAnswer(resp *http.Response, p *progress, limit int64) ([]byte, error) {
	body, err := readLimited(resp.Body, limit)
	_ = resp.Body.Close()
	if err != nil && !errors.Is(err, errBodyTooLarge) {
		return nil, &transportError{class: p.class(err)}
	}
	return body, err
}
