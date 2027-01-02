//! The transport's own rules, over sockets the tests hold: which failure is
//! which class, what is asked again, what is read of an answer, and where a
//! credential goes (docs/guides/fetch-v1.md section 2, "Redirects and
//! credentials", and section 7).

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};

use super::*;
use crate::ocifetch::ensure::entry_trust_support::Loopback;
use crate::ocifetch::oci::{self, Search, Source};

/// A clock whose time passes only by its sleeps, and by the lookups of
/// [`Names`].
#[derive(Clone, Default)]
struct Virtual(Arc<Mutex<(Duration, Vec<f64>)>>);

impl Virtual {
    fn sleeps(&self) -> Vec<f64> {
        self.0.lock().unwrap().1.clone()
    }

    fn pass(&self, seconds: f64) {
        self.0.lock().unwrap().0 += Duration::from_secs_f64(seconds);
    }
}

impl Clock for Virtual {
    fn now(&self) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(1_700_000_000) + self.0.lock().unwrap().0
    }

    fn sleep(&self, seconds: f64) {
        self.pass(seconds);
        self.0.lock().unwrap().1.push(seconds);
    }
}

/// A resolver that answers every name with `to` after it has failed `failing`
/// times, each lookup taking `takes` seconds of the clock.
#[derive(Clone)]
struct Names {
    failing: Arc<AtomicU32>,
    takes: f64,
    clock: Virtual,
    to: SocketAddr,
}

impl std::fmt::Debug for Names {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Names")
    }
}

impl Resolver for Names {
    // `fetch_update` has a new name, which the oldest supported Rust does not have.
    #[allow(deprecated)]
    fn resolve(
        &self,
        uri: &ureq::http::Uri,
        _: &ureq::config::Config,
        _: NextTimeout,
    ) -> std::result::Result<ResolvedSocketAddrs, ureq::Error> {
        let mut found = self.empty();
        if let Ok(address) = format!("{}:{}", uri.host().unwrap(), uri.port_u16().unwrap()).parse()
        {
            found.push(address);
            return Ok(found);
        }
        self.clock.pass(self.takes);
        let left = &self.failing;
        if left
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |n| n.checked_sub(1))
            .is_ok()
        {
            return Err(ureq::Error::Io(std::io::Error::other("no such name")));
        }
        found.push(self.to);
        Ok(found)
    }
}

/// A server on loopback that hands each connection, with the request's head, to
/// `answer`, and keeps every head.
struct Server {
    port: u16,
    heads: Arc<Mutex<Vec<String>>>,
    _server: Loopback,
}

impl Server {
    fn start(answer: impl Fn(&str, &mut TcpStream) + Send + 'static) -> Server {
        let heads: Arc<Mutex<Vec<String>>> = Arc::default();
        let kept = heads.clone();
        let server = Loopback::start(move |mut sock| {
            let mut head = Vec::new();
            let mut byte = [0u8; 1];
            while !head.ends_with(b"\r\n\r\n") && matches!(sock.read(&mut byte), Ok(1)) {
                head.push(byte[0]);
            }
            let head = String::from_utf8_lossy(&head).into_owned();
            kept.lock().unwrap().push(head.clone());
            answer(&head, &mut sock);
        });
        Server {
            port: server.address.port(),
            heads,
            _server: server,
        }
    }

    /// One that sends `status` with `headers` and `body`, whole.
    fn answering(status: &str, headers: &str, body: &str) -> Server {
        let text = answer(status, headers, body);
        Server::start(move |_, sock| sock.write_all(text.as_bytes()).unwrap())
    }

    fn origin(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    fn heads(&self) -> Vec<String> {
        self.heads.lock().unwrap().clone()
    }
}

fn answer(status: &str, headers: &str, body: &str) -> String {
    format!(
        "HTTP/1.1 {status}\r\n{headers}Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

/// A port nothing listens on.
fn closed_port() -> u16 {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap().port()
}

fn client() -> (Client, Virtual) {
    let clock = Virtual::default();
    (Client::with_clock(Box::new(clock.clone())), clock)
}

fn token(value: &str) -> AuthConfig {
    AuthConfig {
        static_token: Some(value.to_string()),
    }
}

fn ask<'a>(auth: &'a AuthConfig, max_bytes: u64) -> Ask<'a> {
    Ask {
        headers: &[],
        auth,
        max_bytes,
        budget: Budget::default(),
        retry_404: false,
    }
}

fn sent(client: &Client) -> usize {
    client.sent.lock().unwrap().len()
}

/// A client whose every request may go through `proxy`, whose names lead to `to`,
/// and whose limits are the client's own unless `limit` shortens them.
fn through(proxy: &str, to: u16, limit: Option<Duration>) -> Client {
    let (mut client, _, names) = naming(0, 0.0, to);
    let own = client.agent.config().clone();
    let connect = Duration::from_secs_f64(constants::CONNECT_TIMEOUT_S);
    let read = Duration::from_secs_f64(constants::IDLE_READ_TIMEOUT_S);
    let timeouts = own.timeouts();
    assert_eq!(timeouts.connect, Some(connect));
    assert_eq!(timeouts.recv_response, Some(read));
    let config = ureq::Agent::config_builder()
        .http_status_as_error(false)
        .max_redirects(0)
        .proxy(Some(ureq::Proxy::new(proxy).unwrap()))
        .timeout_connect(Some(limit.unwrap_or(connect)))
        .timeout_recv_response(Some(limit.unwrap_or(read)))
        .timeout_per_read(Some(limit.unwrap_or(read)))
        .build();
    client.agent =
        ureq::Agent::with_parts(config, DefaultConnector::default(), NamedResolver(names));
    client
}

/// Over http a credential goes to its host itself, past a configured proxy: a
/// download token and an anonymous one. The same request without one goes to the
/// proxy, as it is and with its whole URL, so the proxy is one this client uses.
#[test]
fn a_credential_over_http_never_uses_a_proxy() {
    let proxy = Server::start(|_, _| ());
    let site = Server::answering("200 OK", "", "ok");
    let url = format!("http://a.test:{}/x", site.port);

    let client = through(&proxy.origin(), site.port, None);
    let got = client.ask(&url, &ask(&token("Zq7Marker"), 64)).unwrap();
    assert_eq!((got.status, &got.body[..]), (200, &b"ok"[..]));
    assert_eq!(
        proxy.heads().len(),
        0,
        "the proxy got a credential's request"
    );
    assert!(
        site.heads()[0]
            .to_ascii_lowercase()
            .contains("authorization: bearer zq7marker"),
        "{:?}",
        site.heads()
    );

    let first = Url::parse(&url).unwrap();
    let none = AuthConfig::default();
    let landed = client.chain(&first, Some("Zq7Anonymous"), &ask(&none, 64));
    assert!(landed.is_ok());
    assert_eq!(proxy.heads().len(), 0, "the proxy got an anonymous token");
    assert_eq!(site.heads().len(), 2);

    let fault = client.ask(&url, &ask(&none, 64)).unwrap_err();
    assert_eq!(fault.class, Some(Class::Reset), "{:?}", fault.error);
    assert_eq!(site.heads().len(), 2);
    let heads = proxy.heads();
    assert!(!heads.is_empty(), "the control never used the proxy");
    let line = format!("GET {url} HTTP/1.1\r\n");
    assert!(heads.iter().all(|h| h.starts_with(&line)), "{heads:?}");

    // Over https the same proxy is asked for a tunnel, and a closed connection is no answer to it.
    let tls = format!("https://a.test:{}/x", site.port);
    let fault = client.ask(&tls, &ask(&none, 64)).unwrap_err();
    assert_eq!(fault.class, Some(Class::Proxy), "{:?}", fault.error);
    let tunnel = format!("CONNECT a.test:{} HTTP/1.1\r\n", site.port);
    assert!(proxy.heads().last().unwrap().starts_with(&tunnel));
    assert_eq!(site.heads().len(), 2);
}

/// No request to loopback goes through a proxy: over http and over https, with a
/// credential and without, for a URL this client starts from, for the target of a
/// redirect and for a token server. The listener that stands for the proxy takes
/// no connection.
#[test]
fn a_request_to_loopback_never_uses_a_proxy() {
    let proxy = TcpListener::bind("127.0.0.1:0").unwrap();
    proxy.set_nonblocking(true).unwrap();
    let origin = format!("http://{}", proxy.local_addr().unwrap());
    let unused = |what: &str| {
        let taken = proxy.accept().map(|(_, from)| from);
        assert!(taken.is_err(), "{what}: the proxy took a connection");
    };
    let client = through(&origin, 1, Some(Duration::from_millis(500)));
    let none = AuthConfig::default();
    let site = Server::answering("200 OK", "", "ok");
    let (secure, connections) = unknown_https();
    let first = format!("127.0.0.1:{}", site.port);
    for auth in [&none, &token("Zq7Marker")] {
        let what = if auth.static_token.is_some() {
            "a token"
        } else {
            "no token"
        };
        let got = client.ask(&format!("http://{first}/x"), &ask(auth, 64));
        assert_eq!(got.expect(what).body, b"ok");
        unused(&format!("http, {what}"));
        // Its certificate is not one to accept, which only the server itself says.
        let url = format!("https://{}/x", secure.address);
        let before = connections.load(Ordering::SeqCst);
        let fault = client.ask(&url, &ask(auth, 64)).expect_err(what);
        assert_eq!(fault.class, Some(Class::Certificate), "{:?}", fault.error);
        assert_eq!(connections.load(Ordering::SeqCst), before + 1);
        unused(&format!("https, {what}"));
        let away = format!("Location: http://{first}/x\r\n");
        let away = Server::answering("302 Found", &away, "");
        let got = client.ask(&format!("{}/y", away.origin()), &ask(auth, 64));
        assert_eq!(got.expect(what).body, b"ok");
        unused(&format!("a redirect, {what}"));
    }
    let realm = Server::answering("200 OK", "", "{\"token\":\"good\"}");
    let login = format!(
        "WWW-Authenticate: Bearer realm=\"{}/t\"\r\n",
        realm.origin()
    );
    let closed = Server::start(move |head, sock| {
        let text = if head
            .to_ascii_lowercase()
            .contains("authorization: bearer good")
        {
            answer("200 OK", "", "ok")
        } else {
            answer("401 Unauthorized", &login, "")
        };
        sock.write_all(text.as_bytes()).unwrap();
    });
    let got = client.ask(&closed.origin(), &ask(&none, 64)).unwrap();
    assert_eq!((got.status, realm.heads().len()), (200, 1));
    unused("a token server");
    // The control: another host's request is one for the proxy.
    client
        .ask("http://a.test/x", &single(&none, None))
        .unwrap_err();
    assert!(proxy.accept().is_ok(), "the control never used the proxy");
}

/// [`ask`] with one attempt, and with `deadline` from now.
fn single(auth: &AuthConfig, deadline: Option<Duration>) -> Ask<'_> {
    Ask {
        budget: Budget {
            single: true,
            deadline: deadline.map(|d| Instant::now() + d),
        },
        ..ask(auth, 64)
    }
}

/// What a proxy that is no use does with a connection.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Mute {
    /// It never answers.
    Never,
    /// It answers 200 and nothing after it: a tunnel that nothing comes through,
    /// or a body that does not end.
    AfterTheTunnel,
    /// It sends its answer a byte at a time, and never ends it.
    Drips,
}

/// A proxy of that kind, its origin, and the requests it was sent.
fn mute(kind: Mute) -> Server {
    let held: Mutex<Vec<TcpStream>> = Mutex::default();
    Server::start(move |_, sock| {
        match kind {
            Mute::Never => {}
            Mute::AfterTheTunnel => sock.write_all(b"HTTP/1.1 200 OK\r\n\r\n").unwrap(),
            Mute::Drips => {
                let mut drip = sock.try_clone().unwrap();
                std::thread::spawn(move || {
                    let _ = drip.write_all(b"HTTP/1.1 200 OK\r\nX: ");
                    while drip.write_all(b"x").is_ok() {
                        std::thread::sleep(Duration::from_millis(20));
                    }
                });
            }
        }
        held.lock().unwrap().push(sock.try_clone().unwrap());
    })
}

/// A proxy that says nothing, before the tunnel or through it, costs a request no
/// more than the limit it would cost without one. Over https that is the connect
/// limit until there is a connection to the host itself, its TLS included. A plain
/// http request goes to the proxy as it is, so there it is the limit of an answer.
/// A deadline of the call ends it at any point. A token server behind such a proxy
/// is no different.
#[test]
fn a_proxy_that_says_nothing_is_given_up() {
    let none = AuthConfig::default();
    let short = Duration::from_millis(300);
    let long = Duration::from_secs(20);
    for kind in [Mute::Never, Mute::AfterTheTunnel, Mute::Drips] {
        let proxy = mute(kind);
        // The deadline ends it while the client's own limits are far away, and
        // each limit while there is no deadline.
        for (scheme, deadline) in [
            ("https", Some(short)),
            ("https", None),
            ("http", Some(short)),
            ("http", None),
        ] {
            let what = format!("{kind:?}, {scheme}, deadline {deadline:?}");
            let limit = if deadline.is_some() { long } else { short };
            let client = through(&proxy.origin(), 1, Some(limit));
            let url = format!("{scheme}://a.test/x");
            let before = proxy.heads().len();
            let started = Instant::now();
            let fault = client.ask(&url, &single(&none, deadline)).unwrap_err();
            let took = started.elapsed();
            assert!(took >= short / 2 && took < short * 8, "{what}: {took:?}");
            let class = if deadline.is_some() || scheme == "http" {
                Class::ReadTimeout
            } else {
                Class::ConnectTimeout
            };
            assert_eq!(fault.class, Some(class), "{what}: {:?}", fault.error);
            assert_eq!(
                fault.error.code(),
                Some("CHTYPES_SOURCE_UNREACHABLE"),
                "{what}"
            );
            assert_eq!(proxy.heads().len(), before + 1, "{what}");
        }
        // The registry is loopback, and its token server is behind the proxy.
        let login = "WWW-Authenticate: Bearer realm=\"https://a.test/token\"\r\n";
        let site = Server::answering("401 Unauthorized", login, "");
        let client = through(&proxy.origin(), 1, Some(long));
        let started = Instant::now();
        let fault = client
            .ask(&site.origin(), &single(&none, Some(short)))
            .unwrap_err();
        assert!(started.elapsed() < short * 8, "{kind:?}");
        assert_eq!(fault.class, Some(Class::ReadTimeout), "{kind:?}");
        assert_eq!(site.heads().len(), 1, "{kind:?}");
    }
}

/// A 401 over plain http from a host that is not loopback is answered with no
/// token: its challenge is not read, so nothing is said of one that cannot be.
#[test]
fn a_401_over_http_from_another_host_is_not_answered() {
    let unread = "WWW-Authenticate: Bearer realm=\"unended\r\n";
    let site = Server::answering("401 Unauthorized", unread, "");
    let none = AuthConfig::default();
    let (client, _, _) = naming(0, 0.0, site.port);
    let from = |host: &str| {
        let url = format!("http://{host}:{}/x", site.port);
        let got = client.ask(&url, &ask(&none, 64)).unwrap();
        (got.status, got.why)
    };
    assert_eq!(from("a.test"), (401, None));
    assert_eq!(from("127.0.0.1"), (401, Some(CHALLENGE_UNREAD)));
}

/// A self-signed certificate for 127.0.0.1, whose Ed25519 key is the seed of
/// 32 bytes 7.
const UNKNOWN_CERTIFICATE: &str = "MIIBUDCCAQKgAwIBAgIUGUQ2uLYmSZ9p1VA5qRdvqn82JU8wBQYDK2VwMBQxEjAQBgNVBAMMCTEyNy4wLjAuMTAgFw0yNjEyMjQxNTI0MjNaGA8yMTI2MTEzMDE1MjQyM1owFDESMBAGA1UEAwwJMTI3LjAuMC4xMCowBQYDK2VwAyEA6kpsY+KcUgq+9VB7Ey7F+ZVHdq6+vnuSQh7qaRRG0iyjZDBiMB0GA1UdDgQWBBRMXs5AI6A0HuKs/8xNFxVKhU8C5TAfBgNVHSMEGDAWgBRMXs5AI6A0HuKs/8xNFxVKhU8C5TAPBgNVHRMBAf8EBTADAQH/MA8GA1UdEQQIMAaHBH8AAAEwBQYDK2VwA0EAZGcmmqwYTOl5DZruSOSQuXNK3zT5UsTgwcvJ5z4v8pKCnt6/F139vk/CdCZ8QCoAJnllvoi9BlOJcazDKWbEBQ==";

/// An https server under [`UNKNOWN_CERTIFICATE`], and how many connections it
/// took.
fn unknown_https() -> (Loopback, Arc<AtomicU32>) {
    use base64::Engine as _;
    let certificate = base64::engine::general_purpose::STANDARD
        .decode(UNKNOWN_CERTIFICATE)
        .unwrap();
    // RFC 8410: an Ed25519 PrivateKeyInfo is this prefix and the seed.
    let mut key = vec![
        0x30, 0x2e, 2, 1, 0, 0x30, 5, 6, 3, 0x2b, 0x65, 0x70, 4, 0x22, 4, 0x20,
    ];
    key.extend_from_slice(&[7; 32]);
    let config = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .unwrap()
    .with_no_client_auth()
    .with_single_cert(
        vec![certificate.into()],
        rustls::pki_types::PrivatePkcs8KeyDer::from(key).into(),
    )
    .unwrap();
    let config = Arc::new(config);
    let taken = Arc::new(AtomicU32::new(0));
    let count = taken.clone();
    let server = Loopback::start(move |mut sock| {
        count.fetch_add(1, Ordering::SeqCst);
        let mut tls = rustls::ServerConnection::new(config.clone()).unwrap();
        while tls.is_handshaking() && tls.complete_io(&mut sock).is_ok() {}
    });
    (server, taken)
}

/// Each failure of a real connection: its class, its text, and whether the same
/// base is asked again.
#[test]
fn each_failure_has_its_class_and_is_retried_as_published() {
    let (certificate, taken) = unknown_https();
    let not_http = Server::start(|_, sock| sock.write_all(b"SSH-2.0-Zq7Marker\r\n").unwrap());
    let not_tls = Loopback::start(|mut sock| {
        let _ = sock.read(&mut [0u8; 4096]);
        let _ = sock.write_all(b"HTTP/1.1 400 Zq7Marker\r\nContent-Length: 0\r\n\r\n");
    });
    let closes = Server::start(|_, _| ());
    let cut = Server::start(|_, sock| {
        let _ = sock.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nZq7");
    });
    let table = [
        (
            format!("http://127.0.0.1:{}", closed_port()),
            Class::Refused,
        ),
        (
            format!("https://{}", certificate.address),
            Class::Certificate,
        ),
        (format!("https://{}", not_tls.address), Class::Tls),
        (not_http.origin(), Class::Protocol),
        (closes.origin(), Class::Reset),
        (cut.origin(), Class::Reset),
    ];
    for (origin, class) in table {
        let (client, clock) = client();
        let fault = client
            .ask(&format!("{origin}/x"), &ask(&AuthConfig::default(), 64))
            .unwrap_err();
        assert_eq!(fault.class, Some(class), "{origin}: {:?}", fault.error);
        let text = fault.error.to_string();
        let retried = constants::RETRIED_TRANSPORT_CLASSES.contains(&class.name());
        let (times, waits, said) = if retried {
            let said = format!("exhausted 5 attempts fetching {origin}/x: {}", class.text());
            (5, vec![4.0, 8.0, 16.0, 32.0], said)
        } else {
            (1, vec![], format!("fetching {origin}/x: {}", class.text()))
        };
        assert_eq!(text, format!("CHTYPES_SOURCE_UNREACHABLE: {said}"));
        assert_eq!((sent(&client), clock.sleeps()), (times, waits), "{text}");
    }
    assert_eq!(taken.load(Ordering::SeqCst), 1, "one handshake, not again");
}

/// The published lists name every class but `dns`, which has its own rule, each
/// once.
#[test]
fn every_class_is_in_one_published_list() {
    for class in [
        Class::Dns,
        Class::Refused,
        Class::ConnectTimeout,
        Class::Tls,
        Class::Certificate,
        Class::ReadTimeout,
        Class::Reset,
        Class::Protocol,
        Class::Proxy,
        Class::Other,
    ] {
        let name = class.name();
        let again = constants::RETRIED_TRANSPORT_CLASSES.contains(&name);
        let never = constants::NOT_RETRIED_TRANSPORT_CLASSES.contains(&name);
        if class == Class::Dns {
            assert!(!class.retried(), "dns waits for the other bases");
        } else {
            assert!(again != never, "{name} is in both lists, or in none");
            assert_eq!(class.retried(), again, "{name}");
        }
    }
}

/// What the stack reports for a failure no test can cause on loopback.
#[test]
fn a_timeout_and_a_proxy_have_their_classes() {
    use std::io::{Error as Io, ErrorKind as K};
    use ureq::{Error as E, Timeout as T};
    for (error, direct, proxied) in [
        (E::Timeout(T::Resolve), Class::Dns, Class::Dns),
        (E::HostNotFound, Class::Dns, Class::Proxy),
        (
            E::Timeout(T::Connect),
            Class::ConnectTimeout,
            Class::ConnectTimeout,
        ),
        (
            E::Timeout(T::RecvResponse),
            Class::ReadTimeout,
            Class::ReadTimeout,
        ),
        (
            E::Timeout(T::PerRead),
            Class::ReadTimeout,
            Class::ReadTimeout,
        ),
        (
            E::Timeout(T::Global),
            Class::ReadTimeout,
            Class::ReadTimeout,
        ),
        (
            E::ConnectProxyFailed("Zq7".into()),
            Class::Proxy,
            Class::Proxy,
        ),
        (
            E::Io(Io::from(K::ConnectionRefused)),
            Class::Refused,
            Class::Proxy,
        ),
        (
            E::Io(Io::from(K::ConnectionReset)),
            Class::Reset,
            Class::Reset,
        ),
        (
            E::Io(Io::from(K::UnexpectedEof)),
            Class::Reset,
            Class::Reset,
        ),
        (E::Io(Io::other("Zq7")), Class::Other, Class::Other),
    ] {
        assert_eq!(class_of(&error, false), direct, "{error:?}");
        assert_eq!(class_of(&error, true), proxied, "{error:?}, by a proxy");
    }
}

/// A server that stops sending part way is given up after the idle limit.
#[test]
fn a_body_that_stalls_is_given_up() {
    let held: Arc<Mutex<Vec<TcpStream>>> = Arc::default();
    let hold = held.clone();
    let site = Server::start(move |_, sock| {
        sock.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nZq7")
            .unwrap();
        hold.lock().unwrap().push(sock.try_clone().unwrap());
    });
    let (mut client, _) = client();
    let limit = client.agent.config().timeout_per_read();
    assert_eq!(
        limit,
        Some(Duration::from_secs_f64(constants::IDLE_READ_TIMEOUT_S))
    );
    client.agent = ureq::Agent::config_builder()
        .timeout_per_read(Some(Duration::from_millis(50)))
        .build()
        .into();
    let fault = client
        .ask(&site.origin(), &ask(&AuthConfig::default(), 64))
        .unwrap_err();
    assert_eq!(fault.class, Some(Class::ReadTimeout), "{:?}", fault.error);
}

/// Of a body over its limit one byte more is read, and of a 410 from another
/// origin none: neither answer ever ends here, so a client that wanted more
/// would wait for it.
#[test]
fn no_more_is_read_than_is_used() {
    let held: Arc<Mutex<Vec<TcpStream>>> = Arc::default();
    let hold = move |sock: &mut TcpStream| {
        let sock = sock.try_clone().unwrap();
        held.lock().unwrap().push(sock);
    };
    let (gone, over) = (hold.clone(), hold);
    let elsewhere = Server::start(move |_, sock| {
        sock.write_all(b"HTTP/1.1 410 Gone\r\nContent-Length: 90\r\n\r\n{")
            .unwrap();
        gone(sock);
    });
    let first = Server::answering(
        "302 Found",
        &format!("Location: {}/gone\r\n", elsewhere.origin()),
        "",
    );
    let long = Server::start(move |_, sock| {
        sock.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n123456789")
            .unwrap();
        over(sock);
    });
    let none = AuthConfig::default();
    let (client, clock) = client();
    let got = client.ask(&first.origin(), &ask(&none, 64)).unwrap();
    assert_eq!((got.status, got.body.len()), (410, 0));
    assert_eq!(got.url, first.origin());

    let fault = client.ask(&long.origin(), &ask(&none, 8)).unwrap_err();
    assert_eq!(fault.class, None);
    assert_eq!(
        fault.error.to_string(),
        format!(
            "CHTYPES_ARTIFACT_CORRUPT: fetching {}: the body is over its limit of 8 bytes",
            long.origin()
        )
    );
    assert_eq!(clock.sleeps(), Vec::<f64>::new());
}

/// Of an answer whose status is the news, a server's failure included, no body is
/// read: this one never ends.
#[test]
fn the_body_of_an_unexpected_status_is_not_read() {
    for status in [
        "500 Internal Server Error",
        "503 Busy",
        "403 Forbidden",
        "404 None",
    ] {
        let held: Mutex<Vec<TcpStream>> = Mutex::default();
        let server = Server::start(move |_, sock| {
            let head = format!("HTTP/1.1 {status}\r\nContent-Length: 9000000\r\n\r\nZq7");
            sock.write_all(head.as_bytes()).unwrap();
            held.lock().unwrap().push(sock.try_clone().unwrap());
        });
        let none = AuthConfig::default();
        let started = Instant::now();
        let got = client().0.ask(&server.origin(), &ask(&none, 64)).unwrap();
        assert!(status.starts_with(&got.status.to_string()), "{status}");
        assert_eq!(got.body.len(), 0, "{status}");
        assert!(started.elapsed() < Duration::from_secs(5), "{status}");
    }
}

/// A server that answers `101 Switching Protocols` and keeps the connection, and
/// how many of its connections the client has closed.
fn switching() -> (Server, Arc<AtomicU32>) {
    let closed = Arc::new(AtomicU32::new(0));
    let count = closed.clone();
    let server = Server::start(move |_, sock| {
        sock.write_all(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n",
        )
        .unwrap();
        let (mut sock, count) = (sock.try_clone().unwrap(), count.clone());
        std::thread::spawn(move || {
            // Nothing more is asked on it, and it ends.
            if matches!(sock.read(&mut [0u8; 1]), Ok(0) | Err(_)) {
                count.fetch_add(1, Ordering::SeqCst);
            }
        });
    });
    (server, closed)
}

/// `101 Switching Protocols` is an unexpected status like another, from the
/// address that was asked, from a redirect's target and from a realm, and its
/// connection is closed, not used again.
#[test]
fn a_101_is_an_answer_and_its_connection_is_closed() {
    let none = AuthConfig::default();
    let (switched, closed) = switching();
    let redirect = Server::answering(
        "302 Found",
        &format!("Location: {}/x\r\n", switched.origin()),
        "",
    );
    let challenge = format!(
        "WWW-Authenticate: Bearer realm=\"{}/token\"\r\n",
        switched.origin()
    );
    let wants_token = Server::answering("401 Unauthorized", &challenge, "");
    let (client, clock) = client();
    let started = Instant::now();
    let mut connections = 0;
    for (from, status) in [(&switched, 101), (&redirect, 101), (&wants_token, 401)] {
        for _ in 0..2 {
            let got = client.ask(&from.origin(), &ask(&none, 64)).unwrap();
            assert_eq!((got.status, got.body.len(), got.why), (status, 0, None));
            connections += 1;
            assert_eq!(switched.heads().len(), connections);
        }
    }
    while closed.load(Ordering::SeqCst) < connections as u32 {
        assert!(started.elapsed() < Duration::from_secs(5), "left open");
        std::thread::sleep(Duration::from_millis(5));
    }
    assert_eq!(clock.sleeps(), Vec::<f64>::new());
}

/// A deadline that ends while a token is asked for is the deadline, not the 401
/// that asked for one.
#[test]
fn a_deadline_during_a_token_exchange_is_the_deadline() {
    let held: Mutex<Vec<TcpStream>> = Mutex::default();
    let realm = Server::start(move |_, sock| {
        held.lock().unwrap().push(sock.try_clone().unwrap());
    });
    let challenge = format!(
        "WWW-Authenticate: Bearer realm=\"{}/token\"\r\n",
        realm.origin()
    );
    let site = Server::answering("401 Unauthorized", &challenge, "");
    let none = AuthConfig::default();
    let budget = Budget {
        single: true,
        deadline: Some(Instant::now() + Duration::from_millis(300)),
    };
    let ask = Ask {
        budget,
        ..ask(&none, 64)
    };
    let fault = client().0.ask(&site.origin(), &ask).unwrap_err();
    assert_eq!(realm.heads().len(), 1);
    assert_eq!(fault.class, Some(Class::ReadTimeout));
    assert_eq!(
        fault.error.to_string(),
        format!(
            "CHTYPES_SOURCE_UNREACHABLE: fetching {}: {}",
            site.origin(),
            Class::ReadTimeout.text()
        )
    );
}

/// A site that wants a token, and what its token server answers: the status the
/// request ends with, the reason, and the credential of its second request.
fn exchange(realm_answer: String) -> (Answer, Vec<String>, usize) {
    let realm = Server::start(move |_, sock| {
        let _ = sock.write_all(realm_answer.as_bytes());
    });
    let challenge = format!(
        "WWW-Authenticate: Bearer realm=\"{}/token\",service=\"s\"\r\n",
        realm.origin()
    );
    let site = Server::start(move |head, sock| {
        let text = if head
            .to_ascii_lowercase()
            .contains("authorization: bearer good\r\n")
        {
            answer("200 OK", "", "ok")
        } else {
            answer("401 Unauthorized", &challenge, "")
        };
        sock.write_all(text.as_bytes()).unwrap();
    });
    let (client, clock) = client();
    let none = AuthConfig::default();
    let got = client.ask(&site.origin(), &ask(&none, 64)).unwrap();
    // A second request of the same call, whose exchange ends the same way.
    client.ask(&site.origin(), &ask(&none, 64)).unwrap();
    assert_eq!(clock.sleeps(), Vec::<f64>::new());
    assert_eq!(realm.heads().len(), 2, "one exchange for each request");
    for head in realm.heads() {
        assert!(head.starts_with("GET /token?service=s "), "{head}");
        assert!(
            !head.to_ascii_lowercase().contains("authorization"),
            "{head}"
        );
    }
    (got, client.take_warnings(), site.heads().len())
}

/// Which answers give a token, and what one that gives none leaves: the 401,
/// with its reason, and one warning in a call.
#[test]
fn what_a_token_server_answers() {
    let limit = constants::BUNDLE_MAX_BYTES as usize;
    let padded = |len: usize| {
        let body = "{\"token\":\"good\"}";
        format!("{body}{}", " ".repeat(len - body.len()))
    };
    for (body, good) in [
        ("{\"token\":\"good\"}".to_string(), true),
        ("{\"access_token\":\"good\"}".to_string(), true),
        ("{\"token\":\"good\",\"access_token\":7}".to_string(), true),
        (
            "{\"token\":null,\"access_token\":\"good\"}".to_string(),
            false,
        ),
        (
            "{\"token\":\"\",\"access_token\":\"good\"}".to_string(),
            false,
        ),
        ("{\"Token\":\"good\"}".to_string(), false),
        ("{\"token\":\"good\",\"token\":\"good\"}".to_string(), false),
        ("{\"token\":\"good\\n\"}".to_string(), false),
        ("[\"good\"]".to_string(), false),
        ("Zq7Marker".to_string(), false),
        (padded(limit), true),
        (padded(limit + 1), false),
    ] {
        let (got, warnings, requests) = exchange(answer("200 OK", "", &body));
        let what = &body[..body.len().min(60)];
        if good {
            assert_eq!((got.status, got.why, requests), (200, None, 4), "{what}");
            assert_eq!(warnings, Vec::<String>::new(), "{what}");
            continue;
        }
        assert_eq!((got.status, requests), (401, 2), "{what}");
        assert_eq!(got.why, Some(TOKEN_UNREAD), "{what}");
        let [warning] = &warnings[..] else {
            panic!("{what}: {warnings:?}");
        };
        let origin = warning
            .strip_prefix("chtypes: the token server at http://127.0.0.1:")
            .and_then(|rest| rest.split_once(' '))
            .expect(warning);
        assert_eq!(
            origin.1, "sent an answer that could not be read; the request goes on without a token",
            "{what}"
        );
    }
    // Any other status, and an answer that is not whole, says nothing.
    for text in [
        answer("500 Internal Server Error", "", "{\"token\":\"good\"}"),
        answer("302 Found", "Location: /other\r\n", ""),
        "HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n{\"token\":\"good\"}".to_string(),
    ] {
        let (got, warnings, requests) = exchange(text.clone());
        assert_eq!((got.status, got.why, requests), (401, None, 2), "{text}");
        assert_eq!(warnings, Vec::<String>::new(), "{text}");
    }
}

/// What a `Retry-After` names.
#[test]
fn a_retry_after_is_digits_or_a_date() {
    let now = UNIX_EPOCH + Duration::from_secs(784_111_770); // 08:49:30
    let after = |seconds: f64| Some(Wait::Seconds(seconds));
    for (value, want) in [
        ("0", after(0.0)),
        ("7", after(7.0)),
        (" 7 ", after(7.0)),
        ("4294967295", after(f64::from(u32::MAX))),
        ("4294967296", Some(Wait::TooLong)),
        ("99999999999999999999", Some(Wait::TooLong)),
        ("Sun, 06 Nov 1994 08:49:37 GMT", after(7.0)),
        ("Sun, 06 Nov 1994 08:49:00 GMT", after(0.0)),
        ("Wed, 31 Dec 1969 23:59:59 GMT", after(0.0)),
        ("Mon, 01 Jan 0001 00:00:00 GMT", after(0.0)),
        ("Sat, 01 Jan 0000 00:00:00 GMT", after(0.0)),
        ("", None),
        ("-5", None),
        ("+5", None),
        ("1e3", None),
        ("1.5", None),
        ("soon", None),
    ] {
        assert_eq!(retry_after(value, None, now), want, "{value:?}");
    }
    let value = "Sun, 06 Nov 1994 08:49:37 GMT";
    for (date, want) in [
        ("Sun, 06 Nov 1994 08:49:35 GMT", 2.0),
        ("Wed, 31 Dec 1969 23:59:59 GMT", 784_111_778.0),
    ] {
        assert_eq!(retry_after(value, Some(date), now), after(want), "{date}");
    }
    assert_eq!(retry_budget(), 60.0);
}

/// A `Retry-After` of the whole budget is waited for, and one second more is
/// refused at once: a number of seconds is named, unless it is too large to hold.
#[test]
fn a_retry_after_over_the_budget_is_refused() {
    let none = AuthConfig::default();
    for (value, refused) in [
        ("60", None),
        ("61", Some("the Retry-After of 61s")),
        ("4294967296", Some("the Retry-After")),
        ("99999999999999999999999999", Some("the Retry-After")),
    ] {
        let busy = answer("503 Busy", &format!("Retry-After: {value}\r\n"), "");
        let asked = Arc::new(AtomicU32::new(0));
        let count = asked.clone();
        let server = Server::start(move |_, sock| {
            let first = count.fetch_add(1, Ordering::SeqCst) == 0;
            let text = if first {
                busy.clone()
            } else {
                answer("200 OK", "", "ok")
            };
            sock.write_all(text.as_bytes()).unwrap();
        });
        let (client, clock) = client();
        let got = client.ask(&server.origin(), &ask(&none, 64));
        let Some(named) = refused else {
            assert_eq!(got.unwrap().body, b"ok", "{value}");
            assert_eq!(clock.sleeps(), [60.0], "{value}");
            continue;
        };
        let text = got.expect_err(value).error.to_string();
        let want = format!(
            "CHTYPES_SOURCE_UNREACHABLE: refusing {named} for {}: it exceeds the 60s retry budget",
            server.origin()
        );
        assert_eq!(text, want);
        assert_eq!(clock.sleeps(), Vec::<f64>::new(), "{value}");
        assert_eq!(asked.load(Ordering::SeqCst), 1, "{value}");
    }
}

/// Dates no calendar has, or no year of four digits: each is no date at all, in a
/// `Retry-After` and in the `Date` it is weighed against, and the call goes on
/// with its own wait.
const NO_DATES: [&str; 21] = [
    "Thu, 14 Jan 999999999999 08:00:10 GMT",
    "Thu, 14 Jan 9223372036854775807 08:00:10 GMT",
    "Thu, 14 Jan -9223372036854775808 08:00:10 GMT",
    "Thu, 14 Jan 10000 08:00:10 GMT",
    "Thu, 14 Jan 2027 18446744073709551615:00:10 GMT",
    "Thu, 14 Jan 2027 08:18446744073709551615:10 GMT",
    "Thu, 14 Jan 2027 08:00:18446744073709551615 GMT",
    "Thu, 4294967295 Jan 2027 08:00:10 GMT",
    "Thu, 99 Jan 2027 08:00:10 GMT",
    "Thu, 00 Jan 2027 08:00:10 GMT",
    "Mon, 29 Feb 2027 08:00:10 GMT",
    "Sat, 31 Apr 2027 08:00:10 GMT",
    "Thu, 14 Jan 2027 99:99:99 GMT",
    "Thu, 14 Jan 2027 24:00:00 GMT",
    "Thu, 14 Jan 2027 08:60:00 GMT",
    "Thu, 14 Jan 2027 08:00:60 GMT",
    "Thu, 14 Jan 2027 08:00 GMT",
    "Thu, 14 Jan 2027 08:00:10:10 GMT",
    "Thu, +4 Jan 2027 08:00:10 GMT",
    "Thu, 4 Jan 2027 08:00:10 GMT",
    "Thu, 14 Jan 2027 08:0:10 GMT",
];

#[test]
fn a_date_that_is_none_is_no_header() {
    let good = "Sun, 06 Nov 1994 08:49:37 GMT";
    let now = UNIX_EPOCH + Duration::from_secs(784_111_770); // 08:49:30
    for bad in NO_DATES {
        assert_eq!(retry_after(bad, None, now), None, "{bad}");
        let weighed = retry_after(good, Some(bad), now);
        assert_eq!(weighed, Some(Wait::Seconds(7.0)), "{bad}");
        let head = format!("Retry-After: {bad}\r\nDate: {bad}\r\n");
        let server = Server::answering("503 Busy", &head, "");
        let (client, clock) = client();
        let none = AuthConfig::default();
        let got = client.ask(&server.origin(), &ask(&none, 64)).unwrap();
        assert_eq!(got.status, 503, "{bad}");
        let own: Vec<f64> = (1..constants::RETRY_ATTEMPTS).map(backoff_wait).collect();
        assert_eq!(clock.sleeps(), own, "{bad}");
    }
    for (text, secs) in [
        ("Mon, 01 Jan 0001 00:00:00 GMT", -62_135_596_800_i64),
        ("Wed, 31 Dec 1969 23:59:59 GMT", -1),
        ("Thu, 01 Jan 1970 00:00:00 GMT", 0),
        ("Tue, 29 Feb 2028 23:59:59 GMT", 1_835_481_599),
        ("Fri, 31 Dec 9999 23:59:59 GMT", 253_402_300_799),
    ] {
        assert_eq!(parse_http_date(text), Some(secs as f64), "{text}");
    }
}

/// A base whose port cannot be used has not answered, so a host that does not
/// resolve yet beside it is waited for.
#[test]
fn a_base_whose_port_cannot_be_used_does_not_end_the_wait_for_a_host() {
    let server = Server::answering("200 OK", "", "ok");
    let (client, clock, _) = naming(1, 0.0, server.port);
    let bases = [
        format!("http://a.test:{}/r", server.port),
        "https://zz-user:zz-word/x@zz-host.test/r".to_string(),
    ];
    assert_eq!(fetch_ok(&client, &bases).as_deref(), Ok(&b"ok"[..]));
    assert_eq!(clock.sleeps(), [constants::DNS_WAIT_S]);
}

/// A client whose names fail `failing` times, each lookup taking `takes`
/// seconds, and then lead to `to`. It asks for each name itself: the agent is
/// the one `with_resolver` makes, without the proxy of the environment.
fn naming(failing: u32, takes: f64, to: u16) -> (Client, Virtual, Names) {
    let clock = Virtual::default();
    let names = Names {
        failing: Arc::new(AtomicU32::new(failing)),
        takes,
        clock: clock.clone(),
        to: ([127, 0, 0, 1], to).into(),
    };
    let mut client = Client::with_resolver(Box::new(clock.clone()), names.clone());
    let own = client.agent.config().clone();
    let timeouts = own.timeouts();
    let config = ureq::Agent::config_builder()
        .proxy(None)
        .tls_config(own.tls_config().clone())
        .http_status_as_error(own.http_status_as_error())
        .max_redirects(own.max_redirects())
        .user_agent(own.user_agent().clone())
        .timeout_resolve(timeouts.resolve)
        .timeout_connect(timeouts.connect)
        .timeout_recv_response(timeouts.recv_response)
        .timeout_per_read(own.timeout_per_read())
        .build();
    client.agent = ureq::Agent::with_parts(
        config,
        DefaultConnector::default(),
        NamedResolver(names.clone()),
    );
    (client, clock, names)
}

/// Fetches the blob of the bytes `ok` from `bases`.
fn fetch_ok(client: &Client, bases: &[String]) -> std::result::Result<Vec<u8>, String> {
    let auth = AuthConfig::default();
    let source = Source {
        bases,
        client,
        auth: &auth,
        budget: Budget::default(),
    };
    let digest = format!("sha256:{}", oci::sha256_hex(b"ok"));
    match oci::fetch_blob_by_digest(&source, &digest, 64, Search::Content) {
        Ok(got) => Ok(got.bytes),
        Err(miss) => Err(miss.error.to_string()),
    }
}

/// A host that does not resolve is asked for again once a second, for at most
/// five seconds in a call, and only when no base answered.
#[test]
fn a_host_that_does_not_resolve() {
    let site = Server::answering("200 OK", "", "ok");
    let named = |name: &str| format!("http://{name}.invalid:80/r");
    let ones = |n: usize| vec![1.0; n];

    // The third try resolves.
    let (client, clock, _) = naming(2, 0.0, site.port);
    assert_eq!(fetch_ok(&client, &[named("a")]).unwrap(), b"ok");
    assert_eq!((clock.sleeps(), sent(&client)), (ones(2), 3));

    // None does: the call's time is shared by all its requests.
    let (client, clock, names) = naming(u32::MAX, 0.0, site.port);
    let text = fetch_ok(&client, &[named("a")]).unwrap_err();
    assert!(
        text.ends_with(": the host a.invalid could not be resolved"),
        "{text}"
    );
    assert_eq!((clock.sleeps(), sent(&client)), (ones(5), 6));
    fetch_ok(&client, &[named("b")]).unwrap_err();
    assert_eq!(
        (clock.sleeps(), sent(&client)),
        (ones(5), 7),
        "no more waits"
    );
    names.failing.store(0, Ordering::SeqCst);
    assert_eq!(fetch_ok(&client, &[named("a")]).unwrap(), b"ok");

    // A slow lookup counts: nothing waits once five seconds have passed since
    // the first failure.
    let (client, clock, _) = naming(u32::MAX, 3.0, site.port);
    fetch_ok(&client, &[named("a")]).unwrap_err();
    assert_eq!((clock.sleeps(), sent(&client)), (ones(2), 3));

    // Another base that answers is next, with no wait; one that is missing the
    // document has answered too.
    let (client, clock, _) = naming(u32::MAX, 0.0, site.port);
    let bases = [named("a"), format!("{}/r", site.origin())];
    assert_eq!(fetch_ok(&client, &bases).unwrap(), b"ok");
    assert_eq!((clock.sleeps(), sent(&client)), (ones(0), 2));
    let lacks = Server::answering("400 Bad Request", "", "");
    let (client, clock, _) = naming(u32::MAX, 0.0, site.port);
    let bases = [named("a"), format!("{}/r", lacks.origin())];
    fetch_ok(&client, &bases).unwrap_err();
    assert_eq!((clock.sleeps(), sent(&client)), (ones(0), 2));

    // One that cannot be reached has not: only the name is tried again, and it
    // is what the error names.
    let (client, clock, _) = naming(u32::MAX, 0.0, site.port);
    let bases = [named("a"), format!("http://127.0.0.1:{}/r", closed_port())];
    let text = fetch_ok(&client, &bases).unwrap_err();
    assert!(text.contains("the host a.invalid could not"), "{text}");
    assert_eq!((clock.sleeps(), sent(&client)), (ones(5), 7));
}

/// A host that is not printed is named by its scheme alone when it does not
/// resolve.
#[test]
fn an_odd_host_that_does_not_resolve_is_not_printed() {
    let base = format!("https://{}test:8443/r", "a.".repeat(130));
    let (client, _, _) = naming(u32::MAX, 0.0, 1);
    assert_eq!(
        fetch_ok(&client, &[base]).unwrap_err(),
        "CHTYPES_SOURCE_UNREACHABLE: fetching https://(unreadable host): the host https://(unreadable host) could not be resolved"
    );
}

/// A failure of a chain that stayed at its origin speaks of no redirect.
#[test]
fn a_failure_at_the_same_origin_names_no_redirect() {
    let site = Server::start(|head, sock| {
        if head.starts_with("GET /start ") {
            let text = answer("302 Found", "Location: /next\r\n", "");
            sock.write_all(text.as_bytes()).unwrap();
        }
    });
    let (client, _) = client();
    let url = format!("{}/start", site.origin());
    let fault = client
        .ask(&url, &ask(&AuthConfig::default(), 64))
        .unwrap_err();
    let text = fault.error.to_string();
    assert!(text.starts_with("CHTYPES_SOURCE_UNREACHABLE: "), "{text}");
    assert!(!text.contains("redirect"), "{text}");
}

/// The port of a redirect may have a leading zero, and is printed as it was
/// written.
#[test]
fn the_port_of_a_redirect_stays_as_it_is_written() {
    // A leading zero leaves room for four digits.
    let listener = (2000..10_000).find_map(|port| TcpListener::bind(("127.0.0.1", port)).ok());
    let listener = listener.expect("a free port of four digits");
    let port = listener.local_addr().unwrap().port();
    let heads = std::thread::spawn(move || {
        let (mut sock, _) = listener.accept().unwrap();
        let (mut head, mut byte) = (Vec::new(), [0u8; 1]);
        while !head.ends_with(b"\r\n\r\n") && matches!(sock.read(&mut byte), Ok(1)) {
            head.push(byte[0]);
        }
        let text = answer("302 Found", "Location: http://127.0.0.1:00001/x\r\n", "");
        sock.write_all(text.as_bytes()).unwrap();
        String::from_utf8_lossy(&head).into_owned()
    });
    let to = format!("Location: http://127.0.0.1:0{port}/next\r\n");
    let first = Server::answering("302 Found", &to, "");
    let (client, _) = client();
    let fault = client
        .ask(&first.origin(), &ask(&AuthConfig::default(), 64))
        .unwrap_err();
    let head = heads.join().unwrap().to_ascii_lowercase();
    assert!(head.starts_with("get /next http/1.1\r\n"), "{head}");
    let text = fault.error.to_string();
    assert!(text.contains("http://127.0.0.1:00001"), "{text}");
}

/// A transport failure after a redirect names the origin it led to, and no more
/// of it.
#[test]
fn a_failure_after_a_redirect_names_the_origin() {
    let port = closed_port();
    let first = Server::answering(
        "302 Found",
        &format!("Location: http://127.0.0.1:{port}/Zq7Marker?Zq7Marker\r\n"),
        "",
    );
    let (client, _) = client();
    let fault = client
        .ask(&first.origin(), &ask(&token("Zq7Marker"), 64))
        .unwrap_err();
    assert_eq!(
        fault.error.to_string(),
        format!(
            "CHTYPES_SOURCE_UNREACHABLE: fetching {}: the connection was refused (after a redirect to http://127.0.0.1:{port})",
            first.origin()
        )
    );
}

/// A credential never comes back once a redirect has left its origin, and a
/// retry starts again with it.
#[test]
fn a_credential_never_comes_back_in_a_chain() {
    let ports: Arc<Mutex<(String, u32)>> = Arc::default();
    let shared = ports.clone();
    let site = Server::start(move |head, sock| {
        let mut state = shared.lock().unwrap();
        let text = if head.starts_with("GET /start ") {
            let location = format!("Location: {}/away\r\n", state.0);
            answer("302 Found", &location, "")
        } else {
            state.1 += 1;
            match state.1 {
                1 => answer("503 Service Unavailable", "", ""),
                _ => answer("200 OK", "", "ok"),
            }
        };
        sock.write_all(text.as_bytes()).unwrap();
    });
    let away = Server::answering(
        "302 Found",
        &format!("Location: {}/back\r\n", site.origin()),
        "",
    );
    ports.lock().unwrap().0 = away.origin();
    let (client, clock) = client();
    let url = format!("{}/start", site.origin());
    let got = client.ask(&url, &ask(&token("t"), 64)).unwrap();
    assert_eq!((got.status, clock.sleeps()), (200, vec![4.0]));
    let with = |heads: Vec<String>| -> Vec<bool> {
        heads
            .iter()
            .map(|h| h.to_ascii_lowercase().contains("authorization"))
            .collect()
    };
    assert_eq!(with(site.heads()), [true, false, true, false]);
    assert_eq!(with(away.heads()), [false, false]);
}
