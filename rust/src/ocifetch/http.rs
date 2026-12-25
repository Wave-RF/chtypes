//! The HTTP transport: one request with its redirects, its credentials and its
//! retries (docs/guides/fetch-v1.md §2, "Redirects and credentials", §7 and §8).
//! `url.rs` decides where a request may go.
//!
//! One blocking client, built once per [`crate::ocifetch::ensure`] call:
//! `ureq`'s rustls provider with the platform certificate-verifier plugged in
//! as the root-cert source (the system CA store, honoring `SSL_CERT_FILE`/
//! `SSL_CERT_DIR` the way the platform verifier itself does), proxy settings
//! read from the environment by `ureq` itself (`ALL_PROXY`, `HTTPS_PROXY`,
//! `NO_PROXY`), and no automatic redirect following: this module follows
//! redirects itself, and says where a credential goes.
//!
//! The HTTP stack's own error is read for its class ([`Class`]) and dropped: it
//! can hold a URL with its query, a proxy's address or a line the server sent.
//!
//! No tokio: every call in this module blocks the calling thread.

use std::io::Read as _;
use std::path::Path;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use ureq::unversioned::resolver::{DefaultResolver, ResolvedSocketAddrs, Resolver};
use ureq::unversioned::transport::{DefaultConnector, NextTimeout};

use super::challenge;
use super::checked;
use super::constants;
use super::error::{Error, Result};
use super::json;
use super::retired;
use super::url::{self, Refused, Url};

// The request log the conformance runner reads, which `Client::send` and
// `read_file` write: compiled only under `cfg(test)`, from a file under
// tests/unit/ outside the published crate.
#[cfg(test)]
#[path = "../../tests/unit/request_log_support.rs"]
pub mod request_log;

/// An injectable source of time and sleep, so the conformance suite can
/// assert exact retry sleeps (plan §3.2 "Sleeps are asserted exactly")
/// without a real clock. Production code uses [`RealClock`].
pub trait Clock: Send + Sync {
    /// The current wall-clock time.
    fn now(&self) -> SystemTime;
    /// Block for (approximately) this many seconds.
    fn sleep(&self, seconds: f64);
}

/// The production clock: `SystemTime::now()` and `std::thread::sleep`.
pub struct RealClock;

impl Clock for RealClock {
    fn now(&self) -> SystemTime {
        SystemTime::now()
    }

    fn sleep(&self, seconds: f64) {
        if seconds > 0.0 {
            std::thread::sleep(Duration::from_secs_f64(seconds));
        }
    }
}

/// The budget of one request chain: the retry table (the default), or the
/// installed-build revocation check's own (docs/guides/fetch-v1.md §7 and
/// "Build-level revocation"): one attempt, no backoff and no sleep, and an
/// optional deadline for the whole check.
#[derive(Clone, Copy, Debug, Default)]
pub struct Budget {
    /// Make one attempt and never sleep.
    pub single: bool,
    /// The moment the whole check must be over: a request in flight is cut at
    /// it, and none starts after it.
    pub deadline: Option<Instant>,
}

impl Budget {
    /// Whether the deadline has passed. A failure after it is the deadline's, and
    /// says nothing of what was asked for.
    pub fn passed(&self) -> bool {
        self.deadline.is_some_and(|d| Instant::now() >= d)
    }
}

/// What went wrong with a request that got no whole answer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Class {
    Dns,
    Refused,
    ConnectTimeout,
    Tls,
    Certificate,
    ReadTimeout,
    Reset,
    Protocol,
    Proxy,
    Other,
}

impl Class {
    /// The class's name in the shared constants.
    pub fn name(self) -> &'static str {
        match self {
            Class::Dns => "dns",
            Class::Refused => "refused",
            Class::ConnectTimeout => "connect-timeout",
            Class::Tls => "tls",
            Class::Certificate => "certificate",
            Class::ReadTimeout => "read-timeout",
            Class::Reset => "reset",
            Class::Protocol => "protocol",
            Class::Proxy => "proxy",
            Class::Other => "other",
        }
    }

    /// Whether the same base is asked again after the retry table's wait. A
    /// host that does not resolve is `oci::over_bases`'s to try again.
    fn retried(self) -> bool {
        self != Class::Dns && constants::RETRIED_TRANSPORT_CLASSES.contains(&self.name())
    }

    fn text(self) -> &'static str {
        match self {
            Class::Dns => "the host could not be resolved",
            Class::Refused => "the connection was refused",
            Class::ConnectTimeout => "no connection was made in time",
            Class::Tls => "the TLS handshake failed",
            Class::Certificate => "the server's certificate does not verify",
            Class::ReadTimeout => "the answer did not arrive in time",
            Class::Reset => "the connection was closed before the answer was complete",
            Class::Protocol => "the answer is not HTTP",
            Class::Proxy => "the proxy refused the request or could not be reached",
            Class::Other => "the request failed",
        }
    }
}

/// A request that gave no answer to act on: the error, and its class when no
/// whole answer arrived. A redirect that is not followed, a body over its limit
/// and a 410 have none: the base answered.
#[derive(Clone, Debug)]
pub struct Fault {
    pub error: Error,
    pub class: Option<Class>,
}

impl From<Fault> for Error {
    fn from(fault: Fault) -> Error {
        fault.error
    }
}

impl Fault {
    /// Whether no other base is asked after it: a 410, or an address or a file the
    /// call may not use.
    pub fn ends_call(&self) -> bool {
        self.error.is_gone() || matches!(self.error, Error::SourceIncompatible(_))
    }

    /// The failure of a base that answered.
    pub fn answered(error: Error) -> Fault {
        Fault { error, class: None }
    }
}

/// One answer of any status. Only a 200's body is read.
#[derive(Debug)]
pub struct Answer {
    pub status: u16,
    pub body: Vec<u8>,
    /// The URL the request started at, as a message shows it.
    pub url: String,
    /// What a 401 stands for beside its status: that the challenge, or the
    /// token server's answer to it, could not be read.
    pub why: Option<&'static str>,
}

/// What an error of a 401 says beside its status.
const CHALLENGE_UNREAD: &str = "the login challenge could not be read";
const TOKEN_UNREAD: &str = "the token server's answer could not be read";

/// What one request asks for beside its URL.
#[derive(Clone, Copy)]
pub struct Ask<'a> {
    /// Sent on every request of the chain. None is a credential.
    pub headers: &'a [(String, String)],
    pub auth: &'a AuthConfig,
    /// The most of a 200's body that is read; one byte more is
    /// `CHTYPES_ARTIFACT_CORRUPT`.
    pub max_bytes: u64,
    pub budget: Budget,
    /// Retry a 404 like a 503: a listed digest on the last base.
    pub retry_404: bool,
}

/// A bearer token sent with every request to the configured bases, per
/// `CHTYPES_DOWNLOAD_TOKEN`. Never sent to an origin other than the one a
/// request starts at, and never confused with the anonymous registry token the
/// 401/`WWW-Authenticate` flow obtains for mirrors.
#[derive(Clone, Default)]
pub struct AuthConfig {
    /// The static bearer token from `CHTYPES_DOWNLOAD_TOKEN`, if set.
    pub static_token: Option<String>,
}

impl AuthConfig {
    /// The download token of one call: `option`, else
    /// `$CHTYPES_DOWNLOAD_TOKEN`, an empty one being not set. It is checked
    /// here, with `bases`, for every call, whatever the call then does: a token
    /// of another form, a base that is no registry's address
    /// ([`checked::address`]), and a token beside a plain http base that is not
    /// loopback are each `CHTYPES_SOURCE_INCOMPATIBLE` before any request. No
    /// message holds the token.
    ///
    /// The second value is `bases` as every later step uses them.
    pub fn configured(option: Option<&str>, bases: &[String]) -> Result<(AuthConfig, Vec<String>)> {
        let env = constants::ENV_TOKEN_NAME;
        let (token, setting) = match option.filter(|t| !t.is_empty()) {
            Some(token) => (Some(token.to_string()), "the token option"),
            None => match std::env::var_os(env).filter(|t| !t.is_empty()) {
                Some(token) => {
                    let token = token.into_string().map_err(|_| url::token_refused(env))?;
                    (Some(token), env)
                }
                None => (None, env),
            },
        };
        if let Some(token) = &token {
            url::check_token(token, setting)?;
        }
        // Every base by itself first: one that is no base may be a piece of the
        // one before it, cut at a comma, and that one's text is not to be shown.
        let addresses = checked::addresses(bases)?;
        let bases: Vec<String> = addresses.into_iter().map(|a| a.text).collect();
        if token.is_some() {
            bases
                .iter()
                .try_for_each(|base| url::check_token_base(base))?;
        }
        let auth = AuthConfig {
            static_token: token,
        };
        Ok((auth, bases))
    }
}

/// Stands in for the package version when none is available; the header is
/// never omitted.
const USER_AGENT_DEV_VERSION: &str = "0.0.0-dev";

/// `chtypes-rust/<version>`, the `User-Agent` on every request this module
/// makes (docs/guides/fetch-v1.md section 2): delivery hosts may refuse a
/// generic library agent (ureq's own is `ureq/<version>`). The version is
/// this crate's own, from `CARGO_PKG_VERSION`.
pub fn user_agent() -> String {
    let v = option_env!("CARGO_PKG_VERSION").unwrap_or(USER_AGENT_DEV_VERSION);
    let v = if v.is_empty() {
        USER_AGENT_DEV_VERSION
    } else {
        v
    };
    format!("chtypes-rust/{v}")
}

/// `ureq`'s own resolver, whose failure is always
/// [`ureq::Error::HostNotFound`]: an I/O error of a name lookup is otherwise
/// like any other.
#[derive(Debug)]
struct NamedResolver<R>(R);

impl<R: Resolver> Resolver for NamedResolver<R> {
    fn resolve(
        &self,
        uri: &ureq::http::Uri,
        config: &ureq::config::Config,
        timeout: NextTimeout,
    ) -> std::result::Result<ResolvedSocketAddrs, ureq::Error> {
        self.0
            .resolve(uri, config, timeout)
            .map_err(|_| ureq::Error::HostNotFound)
    }
}

/// What a call's requests have to say or to share.
#[derive(Default)]
struct CallState {
    warnings: Vec<String>,
    /// When a host first did not resolve, and the waits spent on that since.
    dns_failed: Option<SystemTime>,
    dns_waits: u32,
}

/// The blocking HTTP client of one call, for every request the call makes.
pub struct Client {
    agent: ureq::Agent,
    clock: Box<dyn Clock>,
    state: Mutex<CallState>,
    /// The URL of every request sent, for the unit tests.
    #[cfg(test)]
    pub sent: Mutex<Vec<String>>,
}

/// One request's result on the wire.
struct Received {
    response: ureq::http::Response<ureq::Body>,
    proxied: bool,
}

/// How long a `Retry-After` asks to wait.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Wait {
    Seconds(f64),
    /// A number of seconds too large to hold, which is over any budget.
    TooLong,
}

/// What a chain ended on.
struct Landed {
    status: u16,
    /// A 200's, and a 410's from the origin asked.
    body: Vec<u8>,
    /// What a `Retry-After` asks for, on a status that honors one.
    retry_after: Option<Wait>,
    /// The answer came from another origin than the chain started at.
    elsewhere: bool,
    /// For a 401 that may be answered with a token: the URL that sent it, and
    /// its `WWW-Authenticate` fields. The chain never left its first origin,
    /// and that is https or loopback.
    challenge: Option<(Url, Vec<String>)>,
}

/// Why a chain ended with no answer.
enum Broken {
    /// The request to `at` failed. `left` says whether that is another origin
    /// than the chain's first.
    Transport { class: Class, at: Url, left: bool },
    /// A redirect that is not followed, and why; `None` for one too many.
    Redirect(Option<Refused>),
    /// A body longer than its limit.
    TooLarge,
    /// A file of a `file://` base that lies outside the base's folder.
    Outside,
}

impl Broken {
    fn class(&self) -> Option<Class> {
        match self {
            Broken::Transport { class, .. } => Some(*class),
            _ => None,
        }
    }

    /// What happened, holding no text a server sent: a transport failure is a
    /// class, with the host that did not resolve or the origin a redirect led
    /// to.
    fn text(&self, max_bytes: u64) -> String {
        match self {
            Broken::Transport {
                class: Class::Dns,
                at,
                ..
            } => format!("the host {} could not be resolved", at.shown_host()),
            Broken::Transport {
                class,
                at,
                left: true,
            } => format!("{} (after a redirect to {})", class.text(), at.origin()),
            Broken::Transport { class, .. } => class.text().to_string(),
            Broken::Redirect(Some(why)) => format!("a redirect was not followed: {why}"),
            Broken::Redirect(None) => {
                format!("more than {} redirects", constants::MAX_REDIRECTS)
            }
            Broken::TooLarge => format!("the body is over its limit of {max_bytes} bytes"),
            Broken::Outside => "a link leads out of the registry's folder".to_string(),
        }
    }
}

impl Client {
    /// Build the production client: rustls with the platform verifier as the
    /// root-cert source, no automatic redirects, and 4xx/5xx returned as
    /// ordinary responses (never `Err`) so this module can inspect the
    /// status itself.
    pub fn new() -> Self {
        Self::with_clock(Box::new(RealClock))
    }

    /// Build a client with an injected [`Clock`], for the conformance suite.
    pub fn with_clock(clock: Box<dyn Clock>) -> Self {
        Self::with_resolver(clock, DefaultResolver::default())
    }

    fn with_resolver(clock: Box<dyn Clock>, resolver: impl Resolver) -> Self {
        let tls = ureq::tls::TlsConfig::builder()
            .root_certs(ureq::tls::RootCerts::PlatformVerifier)
            .build();
        let connect = Duration::from_secs_f64(constants::CONNECT_TIMEOUT_S);
        let read = Duration::from_secs_f64(constants::IDLE_READ_TIMEOUT_S);
        let config = ureq::Agent::config_builder()
            .tls_config(tls)
            .http_status_as_error(false)
            .max_redirects(0)
            .user_agent(user_agent())
            .timeout_resolve(Some(connect))
            .timeout_connect(Some(connect))
            .timeout_recv_response(Some(read))
            .timeout_per_read(Some(read))
            .build();
        Client {
            agent: ureq::Agent::with_parts(
                config,
                DefaultConnector::default(),
                NamedResolver(resolver),
            ),
            clock,
            state: Mutex::default(),
            #[cfg(test)]
            sent: Mutex::default(),
        }
    }

    fn state(&self) -> MutexGuard<'_, CallState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Adds `text` to what the call's result says, once.
    pub fn warn(&self, text: String) {
        let mut state = self.state();
        if !state.warnings.contains(&text) {
            state.warnings.push(text);
        }
    }

    /// What the call's requests have to say in its result, once: a second call
    /// returns only what was added since.
    pub fn take_warnings(&self) -> Vec<String> {
        std::mem::take(&mut self.state().warnings)
    }

    /// Notes that a host did not resolve: the call's time for that starts at
    /// the first.
    pub fn note_unresolved(&self) {
        let now = self.clock.now();
        self.state().dns_failed.get_or_insert(now);
    }

    /// Waits before the hosts that did not resolve are tried again, or reports
    /// that the call has spent its time on that: `constants::DNS_TOTAL_S` from
    /// the first failure, and as many waits as they hold.
    pub fn wait_for_dns(&self) -> bool {
        let now = self.clock.now();
        {
            let mut state = self.state();
            let spent = state
                .dns_failed
                .and_then(|first| now.duration_since(first).ok())
                .unwrap_or_default();
            let most = (constants::DNS_TOTAL_S / constants::DNS_WAIT_S) as u32;
            if state.dns_waits >= most || spent.as_secs_f64() >= constants::DNS_TOTAL_S {
                return false;
            }
            state.dns_waits += 1;
        }
        self.clock.sleep(constants::DNS_WAIT_S);
        true
    }

    /// [`Client::ask`] with the retry table and nothing else.
    pub fn get(
        &self,
        url: &str,
        headers: &[(String, String)],
        auth: &AuthConfig,
        max_bytes: u64,
    ) -> Result<Answer> {
        let ask = Ask {
            headers,
            auth,
            max_bytes,
            budget: Budget::default(),
            retry_404: false,
        };
        Ok(self.ask(url, &ask)?)
    }

    /// One logical `GET` of `url`: its redirects, its retries
    /// (`constants::RETRY_*`), its `Retry-After` and its credentials. It
    /// returns the answer whatever its status, the last one when the retries
    /// ran out on it. A retry starts a new chain at `url`, with a new count and
    /// the credentials of a first request. With `ask.budget.single` it makes
    /// one attempt and never sleeps.
    ///
    /// `url` is one this client built from a configured base.
    pub fn ask(&self, url: &str, ask: &Ask<'_>) -> std::result::Result<Answer, Fault> {
        let first = Url::parse(url).map_err(|why| {
            Fault::answered(Error::SourceIncompatible(format!(
                "{} was not requested: {why}",
                url::shown(url)
            )))
        })?;
        self.attempts(url, ask, |anonymous| self.chain(&first, anonymous, ask))
    }

    /// [`Client::ask`] for `suffix` of the repository in `folder`, a `file://`
    /// base's, by the same rules: a file that is not there is a 404, as a registry
    /// answers. `url` names it in messages. No `Location` and no realm leads here.
    pub fn read(
        &self,
        url: &str,
        folder: &Path,
        suffix: &str,
        ask: &Ask<'_>,
    ) -> std::result::Result<Answer, Fault> {
        let read = |_: Option<&str>| read_file(url, folder, suffix, ask.max_bytes);
        self.attempts(url, ask, read)
    }

    /// The retry table over `once`, which takes the anonymous token to send.
    fn attempts(
        &self,
        url: &str,
        ask: &Ask<'_>,
        once: impl Fn(Option<&str>) -> std::result::Result<Landed, Broken>,
    ) -> std::result::Result<Answer, Fault> {
        let shown = url::shown(url);
        let unreachable = |text: String, class: Option<Class>| Fault {
            error: Error::SourceUnreachable(text),
            class,
        };
        let attempts = if ask.budget.single {
            1
        } else {
            constants::RETRY_ATTEMPTS
        };
        // The anonymous token, once a 401 was answered with a request for one,
        // and what could not be read of that.
        let mut anonymous: Option<String> = None;
        let mut exchanged = false;
        let mut why: Option<&'static str> = None;
        let mut attempt = 0u32;
        loop {
            attempt += 1;
            let wait = match once(anonymous.as_deref()) {
                Ok(landed) => {
                    // Permanent: never retried, and every base loop ends on it.
                    // Only the origin that was asked can say so.
                    if retired::is_retired_status(landed.status) && !landed.elsewhere {
                        return Err(Fault::answered(super::revocation::gone_error(
                            &shown,
                            landed.status,
                            &landed.body,
                            super::channel::active().revocation,
                        )));
                    }
                    if let (Some((from, fields)), false) = (&landed.challenge, exchanged) {
                        exchanged = true;
                        (anonymous, why) = self.anonymous_token(from, fields, ask.budget);
                        if anonymous.is_some() {
                            attempt -= 1;
                            continue;
                        }
                        // A token that did not come in time is the deadline's
                        // doing, not an answer of 401.
                        if ask.budget.deadline.is_some_and(|d| Instant::now() >= d) {
                            let class = Class::ReadTimeout;
                            let text = format!("fetching {shown}: {}", class.text());
                            return Err(unreachable(text, Some(class)));
                        }
                    }
                    let retry = constants::RETRY_STATUSES.contains(&landed.status)
                        || (ask.retry_404 && landed.status == 404);
                    if !retry || attempt >= attempts {
                        return Ok(Answer {
                            status: landed.status,
                            body: landed.body,
                            url: shown,
                            why,
                        });
                    }
                    match landed.retry_after {
                        Some(Wait::Seconds(seconds)) if seconds <= retry_budget() => seconds,
                        Some(over) => {
                            let asked = match over {
                                Wait::Seconds(seconds) => format!(" of {seconds}s"),
                                Wait::TooLong => String::new(),
                            };
                            return Err(unreachable(
                                format!(
                                    "refusing the Retry-After{asked} for {shown}: it exceeds the {}s retry budget",
                                    retry_budget()
                                ),
                                None,
                            ));
                        }
                        None => backoff_wait(attempt),
                    }
                }
                Err(broken) => {
                    let text = broken.text(ask.max_bytes);
                    let class = broken.class();
                    if matches!(broken, Broken::Outside) {
                        return Err(Fault::answered(Error::SourceIncompatible(format!(
                            "{shown} was not read: {text}"
                        ))));
                    }
                    if matches!(broken, Broken::TooLarge) {
                        return Err(Fault::answered(Error::ArtifactCorrupt(format!(
                            "fetching {shown}: {text}"
                        ))));
                    }
                    if !class.is_some_and(Class::retried) {
                        return Err(unreachable(format!("fetching {shown}: {text}"), class));
                    }
                    if attempt >= attempts {
                        let text = if attempts == 1 {
                            format!("fetching {shown}: {text}")
                        } else {
                            format!("exhausted {attempts} attempts fetching {shown}: {text}")
                        };
                        return Err(unreachable(text, class));
                    }
                    backoff_wait(attempt)
                }
            };
            self.clock.sleep(wait);
        }
    }

    /// One attempt at `first`: the request and the redirects that follow it, at
    /// most `constants::MAX_REDIRECTS` of them. A credential, the download token
    /// or an anonymous one, goes only to the origin the chain started at, and
    /// never again once a redirect has left it.
    fn chain(
        &self,
        first: &Url,
        anonymous: Option<&str>,
        ask: &Ask<'_>,
    ) -> std::result::Result<Landed, Broken> {
        let credential = anonymous.or(ask.auth.static_token.as_deref());
        let mut current = first.clone();
        let mut left = false;
        let mut followed = 0;
        loop {
            let elsewhere = !first.same_origin(&current);
            let failed = |class: Class| Broken::Transport {
                class,
                at: current.clone(),
                left: elsewhere,
            };
            let credential = credential.filter(|_| !left);
            let received = self
                .send(&current, credential, ask.headers, ask.budget)
                .map_err(failed)?;
            let status = received.response.status().as_u16();
            if is_redirect(status) {
                if followed == constants::MAX_REDIRECTS {
                    return Err(Broken::Redirect(None));
                }
                let next = the_location(received.response.headers())
                    .ok_or(Refused::Unparsable)
                    .and_then(|location| current.next_hop(location))
                    .map_err(|why| Broken::Redirect(Some(why)))?;
                followed += 1;
                left |= !first.same_origin(&next);
                current = next;
                continue;
            }
            let mut landed = Landed {
                status,
                body: Vec::new(),
                retry_after: None,
                elsewhere,
                challenge: None,
            };
            let headers = received.response.headers();
            if status == 200 {
                landed.body = match received.read(ask.max_bytes) {
                    Ok(body) => body.ok_or(Broken::TooLarge)?,
                    Err(class) => return Err(failed(class)),
                };
            } else if retired::is_retired_status(status) && !elsewhere {
                // Only the registry's message is wanted: at most
                // RETIRED_BODY_MAX_BYTES of it, and a body that fails part way
                // is no body.
                landed.body = received.read_some(constants::RETIRED_BODY_MAX_BYTES);
            } else if status == 401
                && !left
                && ask.auth.static_token.is_none()
                && current.may_exchange()
            {
                let fields = headers
                    .get_all("WWW-Authenticate")
                    .iter()
                    .map(|v| String::from_utf8_lossy(v.as_bytes()).into_owned())
                    .collect();
                landed.challenge = Some((current, fields));
            } else if constants::RETRY_AFTER_STATUSES.contains(&status) {
                let text = |name: &str| headers.get(name).and_then(|v| v.to_str().ok());
                landed.retry_after = text("Retry-After")
                    .and_then(|value| retry_after(value, text("Date"), self.clock.now()));
            }
            return Ok(landed);
        }
    }

    /// Asks a 401's realm for an anonymous token (`WWW-Authenticate: Bearer
    /// realm="...",service="...",scope="..."`), `None` when there is none to be
    /// had: the challenge names no realm that may be asked, or the answer is no
    /// token. It is one plain request that carries no credential, and nothing it
    /// answers is followed, retried or answered. The second value is what could
    /// not be read: the challenge, or an answer of 200, and that whole, with no
    /// token that can be used, for whatever reason. The latter is also one
    /// warning in a call.
    fn anonymous_token(
        &self,
        from: &Url,
        fields: &[String],
        budget: Budget,
    ) -> (Option<String>, Option<&'static str>) {
        let Ok(params) = challenge::bearer(fields) else {
            return (None, Some(CHALLENGE_UNREAD));
        };
        let params = params.unwrap_or_default();
        let realm = params.get("realm").map_or("", String::as_str);
        let Ok(mut realm) = from.realm(realm) else {
            return (None, None);
        };
        for name in ["service", "scope"] {
            if let Some(value) = params.get(name).filter(|v| !v.is_empty()) {
                let sep = if realm.path.contains('?') { '&' } else { '?' };
                realm.path = format!("{}{sep}{name}={}", realm.path, urlencode(value));
            }
        }
        let whole =
            Duration::from_secs_f64(constants::CONNECT_TIMEOUT_S + constants::IDLE_READ_TIMEOUT_S);
        let budget = Budget {
            deadline: Some(match budget.deadline {
                Some(deadline) => deadline.min(Instant::now() + whole),
                None => Instant::now() + whole,
            }),
            ..budget
        };
        let Ok(received) = self.send(&realm, None, &[], budget) else {
            return (None, None);
        };
        if received.response.status().as_u16() != 200 {
            return (None, None);
        }
        let Ok(body) = received.read(constants::BUNDLE_MAX_BYTES) else {
            return (None, None);
        };
        let token = body.as_deref().and_then(token_in);
        if token.is_none() {
            let origin = realm.origin();
            // One a call, whichever token server it is.
            let mut state = self.state();
            if !state.warnings.iter().any(|w| w.starts_with(TOKEN_WARNING)) {
                state.warnings.push(format!(
                    "{TOKEN_WARNING}{origin} sent an answer that could not be read; the request goes on without a token"
                ));
            }
            return (None, Some(TOKEN_UNREAD));
        }
        (token, None)
    }

    /// One request to `url`, which `url.rs` accepted. It follows nothing and
    /// retries nothing. Every request this module makes to a host is made here,
    /// so this is the one place the agent is set, replacing any caller-supplied
    /// one.
    fn send(
        &self,
        url: &Url,
        credential: Option<&str>,
        headers: &[(String, String)],
        budget: Budget,
    ) -> std::result::Result<Received, Class> {
        let text = url.to_string();
        let mut builder = self.agent.get(&text);
        for (name, value) in headers {
            if !name.eq_ignore_ascii_case("user-agent") {
                builder = builder.header(name.as_str(), value.as_str());
            }
        }
        builder = builder.header("User-Agent", user_agent());
        let uri: ureq::http::Uri = text.parse().map_err(|_| Class::Other)?;
        let mut proxied = self
            .agent
            .config()
            .proxy()
            .is_some_and(|proxy| !proxy.is_no_proxy(&uri));
        if let Some(token) = credential {
            builder = builder.header("Authorization", format!("Bearer {token}"));
        }
        // Whatever the settings say, a request to loopback goes to its host
        // itself, and so does a credential over http.
        if url.is_loopback() || (credential.is_some() && url.scheme == "http") {
            builder = builder.config().proxy(None).build();
            proxied = false;
        }
        // The installed-build revocation check's one deadline: no request starts
        // after it, and one in flight is cut at it.
        if let Some(deadline) = budget.deadline {
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(Class::ReadTimeout);
            }
            builder = builder.config().timeout_global(Some(left)).build();
        }
        #[cfg(test)]
        {
            request_log::record("GET", &text);
            self.sent.lock().unwrap().push(text.clone());
        }
        match builder.call() {
            Ok(response) => Ok(Received { response, proxied }),
            Err(e) => Err(class_of(&e, proxied)),
        }
    }
}

impl Received {
    /// The whole body, `None` when it is longer than `max_bytes`: it is read one
    /// byte past them and no further.
    fn read(mut self, max_bytes: u64) -> std::result::Result<Option<Vec<u8>>, Class> {
        let mut body = Vec::new();
        self.response
            .body_mut()
            .as_reader()
            .take(max_bytes.saturating_add(1))
            .read_to_end(&mut body)
            .map_err(|e| class_of(&ureq::Error::from(e), self.proxied))?;
        Ok((body.len() as u64 <= max_bytes).then_some(body))
    }

    /// The first `max_bytes` of the body, or none of it when it fails part way.
    fn read_some(mut self, max_bytes: u64) -> Vec<u8> {
        let mut body = Vec::new();
        let read = self
            .response
            .body_mut()
            .as_reader()
            .take(max_bytes)
            .read_to_end(&mut body);
        if read.is_ok() { body } else { Vec::new() }
    }
}

impl Default for Client {
    fn default() -> Self {
        Self::new()
    }
}

/// What the warning of a token server's answer that is no token begins with.
const TOKEN_WARNING: &str = "chtypes: the token server at ";

/// One object of a `file://` base, answered as a registry would. Its real path,
/// every link followed, lies in the real path of `folder`, and that is the path
/// that is read; a link that leads to nothing is a missing file.
fn read_file(
    url: &str,
    folder: &Path,
    suffix: &str,
    max_bytes: u64,
) -> std::result::Result<Landed, Broken> {
    #[cfg(test)]
    request_log::record("GET", url);
    let _ = url;
    let answer = |status: u16, body: Vec<u8>| Landed {
        status,
        body,
        retry_after: None,
        elsewhere: false,
        challenge: None,
    };
    let mut body = Vec::new();
    let read = folder.canonicalize().and_then(|folder| {
        let real = folder.join(suffix).canonicalize()?;
        let inside = real.starts_with(&folder);
        if inside {
            let mut file = std::fs::File::open(real)?.take(max_bytes.saturating_add(1));
            file.read_to_end(&mut body)?;
        }
        Ok(inside)
    });
    use std::io::ErrorKind as K;
    match read.map_err(|e| e.kind()) {
        Ok(false) => Err(Broken::Outside),
        Ok(_) if body.len() as u64 > max_bytes => Err(Broken::TooLarge),
        Ok(_) => Ok(answer(200, body)),
        Err(K::NotFound | K::NotADirectory | K::IsADirectory) => Ok(answer(404, Vec::new())),
        Err(K::PermissionDenied) => Ok(answer(403, Vec::new())),
        Err(_) => Ok(answer(500, Vec::new())),
    }
}

/// Whether `status` sends a request elsewhere. Any other 3xx is an unexpected
/// status.
fn is_redirect(status: u16) -> bool {
    matches!(status, 301 | 302 | 303 | 307 | 308)
}

/// A redirect's one `Location`, or `None` when it has none or several: neither
/// names a place to go.
fn the_location(headers: &ureq::http::HeaderMap) -> Option<&str> {
    let mut all = headers.get_all("Location").iter();
    match (all.next(), all.next()) {
        (Some(one), None) => std::str::from_utf8(one.as_bytes()).ok(),
        _ => None,
    }
}

/// The token in a realm's answer: the string under `token`, or under
/// `access_token` in an answer that has no key `token` (the distribution spec
/// allows both), each key exactly. `None` when that is none that can be sent.
fn token_in(body: &[u8]) -> Option<String> {
    let doc: serde_json::Map<String, serde_json::Value> = json::strict(body).ok()?;
    let token = doc
        .get("token")
        .or_else(|| doc.get("access_token"))?
        .as_str()?;
    url::is_anonymous_token(token).then(|| token.to_string())
}

/// What `e` was, from the request or from reading its answer. `proxied` says
/// that it went through a proxy.
fn class_of(e: &ureq::Error, proxied: bool) -> Class {
    use std::io::ErrorKind as K;
    use ureq::Error as E;
    use ureq::Timeout as T;
    match e {
        E::ConnectProxyFailed(_) | E::InvalidProxyUrl => Class::Proxy,
        E::HostNotFound if proxied => Class::Proxy,
        E::HostNotFound | E::Timeout(T::Resolve) => Class::Dns,
        E::Timeout(T::Connect) => Class::ConnectTimeout,
        E::Timeout(_) => Class::ReadTimeout,
        E::Rustls(e) => tls_class(e),
        E::Tls(_) | E::TlsRequired | E::Pem(_) => Class::Tls,
        E::Protocol(_) | E::Http(_) | E::BadUri(_) | E::LargeResponseHeader(..) => Class::Protocol,
        E::Io(io) => match io.get_ref().and_then(|e| e.downcast_ref::<rustls::Error>()) {
            Some(e) => tls_class(e),
            None => match io.kind() {
                K::ConnectionRefused if proxied => Class::Proxy,
                K::ConnectionRefused => Class::Refused,
                K::TimedOut => Class::ConnectTimeout,
                K::ConnectionReset
                | K::ConnectionAborted
                | K::BrokenPipe
                | K::NotConnected
                | K::UnexpectedEof => Class::Reset,
                _ => Class::Other,
            },
        },
        _ => Class::Other,
    }
}

fn tls_class(e: &rustls::Error) -> Class {
    match e {
        rustls::Error::InvalidCertificate(_) | rustls::Error::NoCertificatesPresented => {
            Class::Certificate
        }
        _ => Class::Tls,
    }
}

/// `2^(attempt-1) * RETRY_FIRST_WAIT_S`: 4, 8, 16, 32 for attempts 1-4.
fn backoff_wait(attempt: u32) -> f64 {
    constants::RETRY_FIRST_WAIT_S * constants::RETRY_MULTIPLIER.powi((attempt - 1) as i32)
}

/// The sum of every wait the retry table has: a `Retry-After` past it is
/// refused rather than shortened.
fn retry_budget() -> f64 {
    (1..constants::RETRY_ATTEMPTS).map(backoff_wait).sum()
}

/// What a `Retry-After` asks for: digits alone, or a date, against the answer's
/// own `Date` when it has one, where a date that has passed asks for no wait.
/// Anything else is `None`, and the retry table's own wait is used.
fn retry_after(value: &str, date: Option<&str>, now: SystemTime) -> Option<Wait> {
    let value = value.trim();
    if !value.is_empty() && value.bytes().all(|b| b.is_ascii_digit()) {
        let seconds = value.parse::<u32>().map(f64::from);
        return Some(seconds.map_or(Wait::TooLong, Wait::Seconds));
    }
    let when = parse_http_date(value)?;
    let base = date.and_then(|d| parse_http_date(d.trim()));
    let base = base.unwrap_or_else(|| match now.duration_since(UNIX_EPOCH) {
        Ok(after) => after.as_secs_f64(),
        Err(before) => -before.duration().as_secs_f64(),
    });
    Some(Wait::Seconds((when - base).max(0.0)))
}

fn urlencode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

/// Parse an RFC 1123 HTTP-date (`Sun, 06 Nov 1994 08:49:37 GMT`), the only
/// form `Date`/`Retry-After` use on these hosts. `None` for anything that is not
/// one, a day or an hour that does not exist and a year without four digits
/// included.
///
/// The date is in seconds from the Unix epoch, below zero before it.
fn parse_http_date(s: &str) -> Option<f64> {
    const MONTHS: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    // A number of exactly `digits` digits, no more than `most`.
    let number = |text: &str, digits: usize, most: u32| {
        let whole = text.len() == digits && text.bytes().all(|b| b.is_ascii_digit());
        let n: u32 = text.parse().ok().filter(|_| whole)?;
        (n <= most).then_some(n)
    };
    let parts: Vec<&str> = s.split_whitespace().collect();
    let [_, day, month, year, time, "GMT"] = parts[..] else {
        return None;
    };
    let time: Vec<&str> = time.split(':').collect();
    let [hour, minute, second] = time[..] else {
        return None;
    };
    let month = MONTHS.iter().position(|m| *m == month)? as u32 + 1;
    let year = number(year, 4, 9999)?;
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let days_in_month = match month {
        2 if leap => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    };
    let day = number(day, 2, days_in_month).filter(|d| *d >= 1)?;
    let (hour, minute, second) = (
        number(hour, 2, 23)?,
        number(minute, 2, 59)?,
        number(second, 2, 59)?,
    );
    let days = days_from_civil(i64::from(year), month, day);
    let seconds = days * 86_400 + i64::from(hour * 3600 + minute * 60 + second);
    Some(seconds as f64)
}

/// Days since the Unix epoch for a (year, month, day) civil date.
/// Howard Hinnant's `days_from_civil` algorithm (proleptic Gregorian).
fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400; // [0, 399]
    let mp = (m as i64 + 9) % 12; // [0, 11]
    let doy = (153 * mp + 2) / 5 + d as i64 - 1; // [0, 365]
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy; // [0, 146096]
    era * 146_097 + doe - 719_468
}

#[cfg(test)]
#[path = "../../tests/unit/transport_tests.rs"]
mod transport_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn http_date_round_trips_known_value() {
        // RFC 7231's own example.
        let t = parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT").unwrap();
        assert_eq!(t, 784_111_777.0);
    }

    #[test]
    fn user_agent_is_chtypes_rust_with_the_crate_version() {
        let ua = user_agent();
        assert_eq!(ua, format!("chtypes-rust/{}", env!("CARGO_PKG_VERSION")));
        let (name, version) = ua.split_once('/').unwrap();
        assert_eq!(name, "chtypes-rust");
        assert!(!version.is_empty());
        assert!(
            version
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '+' | '-')),
            "version {version:?} outside [0-9A-Za-z.+-]"
        );
    }

    #[test]
    fn requests_carry_the_user_agent_on_every_hop() {
        use std::io::{Read, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let mut agents = Vec::new();
            for hop in 0..2 {
                let (mut sock, _) = listener.accept().unwrap();
                let mut buf = [0u8; 4096];
                let n = sock.read(&mut buf).unwrap();
                let req = String::from_utf8_lossy(&buf[..n]).to_string();
                let agent = req
                    .lines()
                    .find_map(|l| {
                        let (k, v) = l.split_once(':')?;
                        k.eq_ignore_ascii_case("user-agent")
                            .then(|| v.trim().to_string())
                    })
                    .unwrap_or_default();
                agents.push(agent);
                let resp = if hop == 0 {
                    "HTTP/1.1 302 Found\r\nLocation: /end\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                } else {
                    "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
                };
                sock.write_all(resp.as_bytes()).unwrap();
            }
            agents
        });
        let client = Client::new();
        let resp = client
            .get(
                &format!("http://127.0.0.1:{port}/start"),
                &[("User-Agent".to_string(), "Something-Else/1".to_string())],
                &AuthConfig::default(),
                1024,
            )
            .unwrap();
        assert_eq!(resp.status, 200);
        let agents = handle.join().unwrap();
        assert_eq!(agents, vec![user_agent(), user_agent()]);
    }

    /// A clock that records every sleep instead of sleeping.
    struct RecordingClock(std::sync::Arc<std::sync::Mutex<Vec<f64>>>);

    impl Clock for RecordingClock {
        fn now(&self) -> SystemTime {
            SystemTime::now()
        }

        fn sleep(&self, seconds: f64) {
            self.0.lock().unwrap().push(seconds);
        }
    }

    /// A retired repository (docs/guides/fetch-v1.md §2, public issue #571):
    /// a 410 is `SourceRetired` with the URL and the registry's message,
    /// read past the request's own byte cap, and is never retried.
    #[test]
    fn a_410_is_retired_and_never_retried() {
        use std::io::{Read, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let body =
            r#"{"errors":[{"code":"DENIED","message":"chtypes/v1 is retired: use chtypes/v2"}]}"#;
        let handle = std::thread::spawn(move || {
            let (mut sock, _) = listener.accept().unwrap();
            let mut buf = [0u8; 4096];
            let n = sock.read(&mut buf).unwrap();
            assert!(n > 0, "the client sent nothing");
            let resp = format!(
                "HTTP/1.1 410 Gone\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            sock.write_all(resp.as_bytes()).unwrap();
        });
        let sleeps = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let client = Client::with_clock(Box::new(RecordingClock(sleeps.clone())));
        let url = format!("http://127.0.0.1:{port}/v2/chtypes/v1/manifests/26.9");
        let err = client
            .get(&url, &[], &AuthConfig::default(), 16)
            .expect_err("a 410 is an error");
        handle.join().unwrap();
        let Error::SourceRetired(message) = &err else {
            panic!("want SourceRetired, got {err:?}");
        };
        assert_eq!(
            message,
            &format!(
                "{url} answered 410 Gone: the repository is retired; the registry says: chtypes/v1 is retired: use chtypes/v2"
            )
        );
        assert_eq!(err.code(), Some("CHTYPES_SOURCE_RETIRED"));
        assert_eq!(err.exit_code(), Some(10));
        assert!(sleeps.lock().unwrap().is_empty(), "a 410 was retried");
    }

    #[test]
    fn backoff_doubles_from_4() {
        assert_eq!(backoff_wait(1), 4.0);
        assert_eq!(backoff_wait(2), 8.0);
        assert_eq!(backoff_wait(3), 16.0);
        assert_eq!(backoff_wait(4), 32.0);
    }
}
