//! The unit tests of `src/ocifetch/http.rs`, compiled into that module under
//! `cfg(test)` with `#[path]`, so they keep their module path
//! (`ocifetch::http::tests`). They live outside the published crate.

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
