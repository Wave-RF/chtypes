//! A registry, its builds and its keys, all made in the test: what the
//! entry-trust tests (`ensure_entry_trust.rs`, `registry_entry_trust.rs`)
//! share. Compiled into `src/ocifetch/ensure.rs` under `cfg(test)` with
//! `#[path]`, outside the published crate.
//!
//! The registry is a loopback HTTP server over an in-memory route table. It
//! logs every request and can be told to fail any path, so a test can say what
//! was asked for as well as what was answered.

use std::collections::BTreeMap;
use std::io::{Read as _, Write as _};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use base64::Engine as _;
use ed25519_dalek::{Signer as _, SigningKey};
use serde_json::{Value, json};

use super::Options;
use crate::ocifetch::channel;
use crate::ocifetch::composite::test_support::CompositeSigner;
use crate::ocifetch::constants;
use crate::ocifetch::http::Clock;
use crate::ocifetch::layout::{self, VerifiedRecord};
use crate::ocifetch::oci;
use crate::ocifetch::trust::TrustedKey;

/// Every test's platform.
pub(crate) const PLATFORM: &str = "linux-arm64";
/// The name of every build's library.
pub(crate) const LIBRARY: &str = "libchtypes.so";
/// The layer's payload type in a signed envelope.
const PAYLOAD_TYPE: &str = "application/vnd.in-toto+json";

/// A signing key made from a fixed seed, of the algorithm the active channel
/// verifies when it is made: no key file is read.
pub(crate) struct Key {
    signer: Signer,
    pub(crate) id: String,
    pub(crate) hex: String,
}

enum Signer {
    Ed25519(Box<SigningKey>),
    Composite(Box<CompositeSigner>),
}

impl Key {
    pub(crate) fn new(seed: u8) -> Key {
        match channel::active().signature_algorithm {
            constants::SIGNATURE_ALGORITHM_ED25519 => Key::ed25519(seed),
            _ => Key::composite(seed),
        }
    }

    pub(crate) fn ed25519(seed: u8) -> Key {
        Key::of(Signer::Ed25519(Box::new(SigningKey::from_bytes(
            &[seed; 32],
        ))))
    }

    pub(crate) fn composite(seed: u8) -> Key {
        Key::of(Signer::Composite(Box::new(CompositeSigner::new(seed))))
    }

    fn of(signer: Signer) -> Key {
        let public_key = match &signer {
            Signer::Ed25519(key) => key.verifying_key().to_bytes().to_vec(),
            Signer::Composite(key) => key.public_key.clone(),
        };
        let hex: String = public_key.iter().map(|b| format!("{b:02x}")).collect();
        let id = TrustedKey::from_hex(&hex).unwrap().keyid;
        Key { signer, id, hex }
    }

    /// The raw signature of `message`.
    pub(crate) fn sign(&self, message: &[u8]) -> Vec<u8> {
        match &self.signer {
            Signer::Ed25519(key) => key.sign(message).to_bytes().to_vec(),
            Signer::Composite(key) => key.sign(message),
        }
    }

    /// `statement` in a signed bundle.
    pub(crate) fn bundle(&self, statement: &Value) -> Vec<u8> {
        self.bundle_of(&serde_json::to_vec(statement).unwrap())
    }

    /// Any payload in a signed bundle.
    pub(crate) fn bundle_of(&self, payload: &[u8]) -> Vec<u8> {
        self.bundle_signed(payload, |pae| self.sign(pae))
    }

    /// `payload` in a bundle that names this key and carries what `sign` makes
    /// of the bytes a signature covers.
    pub(crate) fn bundle_signed(
        &self,
        payload: &[u8],
        sign: impl FnOnce(&[u8]) -> Vec<u8>,
    ) -> Vec<u8> {
        let mut pae = format!(
            "DSSEv1 {} {PAYLOAD_TYPE} {} ",
            PAYLOAD_TYPE.len(),
            payload.len()
        )
        .into_bytes();
        pae.extend_from_slice(payload);
        let b64 = base64::engine::general_purpose::STANDARD;
        serde_json::to_vec(&json!({
            "mediaType": constants::MEDIA_TYPE_BUNDLE,
            "verificationMaterial": {"publicKey": {"hint": self.id}},
            "dsseEnvelope": {
                "payload": b64.encode(payload),
                "payloadType": PAYLOAD_TYPE,
                "signatures": [{"sig": b64.encode(sign(&pae)), "keyid": self.id}],
            },
        }))
        .unwrap()
    }
}

pub(crate) fn digest(bytes: &[u8]) -> String {
    format!("sha256:{}", oci::sha256_hex(bytes))
}

/// One build: its library, the predicate that describes it, and the manifest,
/// layer and config blob that carry it.
#[derive(Clone)]
pub(crate) struct Build {
    pub(crate) platform: &'static str,
    pub(crate) version: String,
    pub(crate) build: String,
    pub(crate) library: Vec<u8>,
    pub(crate) predicate: Value,
    pub(crate) manifest: String,
    pub(crate) manifest_bytes: Vec<u8>,
    pub(crate) layer: String,
    pub(crate) layer_bytes: Vec<u8>,
    pub(crate) config: String,
    pub(crate) config_bytes: Vec<u8>,
}

impl Build {
    /// A build of `version` for [`PLATFORM`]. `test` goes into the library's
    /// bytes, so no two tests share a manifest digest.
    pub(crate) fn new(test: &str, version: &str, build: &str) -> Build {
        Build::on(PLATFORM, test, version, build)
    }

    pub(crate) fn on(platform: &'static str, test: &str, version: &str, build: &str) -> Build {
        let library =
            format!("the library of {version} build {build} for {platform}, made by {test}\n");
        Build::of(platform, version, build, library.into_bytes())
    }

    pub(crate) fn of(
        platform: &'static str,
        version: &str,
        build: &str,
        library: Vec<u8>,
    ) -> Build {
        let (os, arch) = platform.split_once('-').unwrap();
        let mut predicate = json!({
            "abi": super::channel::active().abi,
            "abi_fingerprint": crate::ocifetch::abi_fingerprint::DEV_ABI_FINGERPRINT,
            "clickhouse_version": version,
            "channel": "lts",
            "build": build,
            "os": os,
            "arch": arch,
            "library": LIBRARY,
            "library_sha256": oci::sha256_hex(&library),
            "library_bytes": library.len(),
        });
        if os == "linux" {
            predicate["glibc_floor"] = json!("2.17");
        }
        let layer_bytes = layer_of(&library);
        let config_bytes = serde_json::to_vec(&predicate).unwrap();
        let config = digest(&config_bytes);
        let mut made = Build {
            platform,
            version: version.to_string(),
            build: build.to_string(),
            library,
            predicate,
            manifest: String::new(),
            manifest_bytes: Vec::new(),
            layer: digest(&layer_bytes),
            layer_bytes,
            config: config.clone(),
            config_bytes: config_bytes.clone(),
        };
        made.set_config(json!({
            "mediaType": constants::MEDIA_TYPE_CONFIG,
            "digest": config,
            "size": config_bytes.len(),
        }));
        made
    }

    /// Give the manifest another config descriptor (and so another digest).
    pub(crate) fn set_config(&mut self, descriptor: Value) {
        self.manifest_bytes = serde_json::to_vec(&json!({
            "schemaVersion": 2,
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "artifactType": constants::ARTIFACT_TYPE,
            "config": descriptor,
            "layers": [{
                "mediaType": constants::MEDIA_TYPE_LAYER,
                "digest": self.layer,
                "size": self.layer_bytes.len(),
            }],
        }))
        .unwrap();
        self.manifest = digest(&self.manifest_bytes);
    }

    /// The build's signed statement in a bundle by `key`.
    pub(crate) fn signature(&self, key: &Key) -> Vec<u8> {
        key.bundle(&self.statement())
    }

    /// What the build's signature signs.
    pub(crate) fn statement(&self) -> Value {
        json!({
            "_type": constants::STATEMENT_TYPE,
            "subject": [{"name": LIBRARY, "digest": {"sha256": self.layer.trim_start_matches("sha256:")}}],
            "predicateType": constants::PREDICATE_TYPE_ARTIFACT,
            "predicate": self.predicate,
        })
    }

    /// A revocation of the build, signed by `key`.
    pub(crate) fn revocation(&self, key: &Key) -> Vec<u8> {
        key.bundle(&self.revocation_statement())
    }

    /// What a revocation of the build signs.
    pub(crate) fn revocation_statement(&self) -> Value {
        json!({
            "_type": constants::STATEMENT_TYPE,
            "subject": [{"name": LIBRARY, "digest": {"sha256": self.layer.trim_start_matches("sha256:")}}],
            "predicateType": constants::PREDICATE_TYPE_REVOCATION,
            "predicate": {
                "manifest": self.manifest,
                "abi": self.predicate["abi"],
                "abi_fingerprint": self.predicate["abi_fingerprint"],
                "os": self.predicate["os"],
                "arch": self.predicate["arch"],
                "clickhouse_version": self.predicate["clickhouse_version"],
                "build": self.predicate["build"],
                "advisory": {"id": "TEST-1", "url": "https://example.com/TEST-1"},
                "class": "crash",
                "summary": "a test",
                "superseded_by": "",
                "revoked_at": "",
            },
        })
    }

    /// The `unpacked/` entry of this build under `root`.
    pub(crate) fn entry(&self, root: &Path) -> PathBuf {
        layout::unpacked_dir(root, &self.manifest).unwrap()
    }

    /// Write an entry for this build under `root` by hand: a record signed by
    /// `signed_by` (empty: installed without a signature), and `library` as the
    /// library's bytes, which the record describes.
    pub(crate) fn plant(&self, root: &Path, signed_by: &str, library: &[u8]) -> PathBuf {
        let dir = self.entry(root);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(LIBRARY), library).unwrap();
        let signed = !signed_by.is_empty();
        let mut predicate = self.predicate.clone();
        predicate["library_sha256"] = json!(oci::sha256_hex(library));
        predicate["library_bytes"] = json!(library.len());
        let record = VerifiedRecord {
            platform: self.platform.to_string(),
            version: self.version.clone(),
            build: self.build.clone(),
            channel: Some("lts".to_string()),
            index_digest: None,
            manifest_digest: self.manifest.clone(),
            layer_digest: self.layer.clone(),
            bundle_digest: signed.then(|| PLANTED_BUNDLE.to_string()),
            bundle_manifest_digest: signed.then(|| PLANTED_BUNDLE.to_string()),
            signed_by: signed_by.to_string(),
            library: LIBRARY.to_string(),
            library_sha256: oci::sha256_hex(library),
            library_bytes: library.len() as u64,
            predicate,
        };
        std::fs::write(
            dir.join(constants::CACHE_VERIFIED_RECORD),
            record.to_json_bytes().unwrap(),
        )
        .unwrap();
        dir
    }
}

/// The bundle digest a planted record with a signer names.
pub(crate) const PLANTED_BUNDLE: &str =
    "sha256:1111111111111111111111111111111111111111111111111111111111111111";

/// `library` as a layer: a tar of the one file, zstd-framed.
fn layer_of(library: &[u8]) -> Vec<u8> {
    let mut tar_bytes = Vec::new();
    let mut builder = tar::Builder::new(&mut tar_bytes);
    let mut header = tar::Header::new_gnu();
    header.set_size(library.len() as u64);
    header.set_mode(0o755);
    header.set_mtime(0);
    header.set_entry_type(tar::EntryType::Regular);
    builder.append_data(&mut header, LIBRARY, library).unwrap();
    builder.finish().unwrap();
    drop(builder);
    ruzstd::encoding::compress_to_vec(
        &tar_bytes[..],
        ruzstd::encoding::CompressionLevel::Uncompressed,
    )
}

#[derive(Default)]
struct Routes {
    files: BTreeMap<String, Vec<u8>>,
    /// Paths answered with a status and no body, whatever `files` holds.
    failing: BTreeMap<String, u16>,
    /// When set, the status of every request.
    down: Option<u16>,
    log: Vec<String>,
    /// Run once, before its path is answered.
    before: BTreeMap<String, Box<dyn FnOnce() + Send>>,
}

/// A server on loopback that lasts as long as this value. Dropped, it stops
/// listening, its thread ends, and what its closure holds is dropped: the tests of
/// one process share its limit of open files, which is 256 on macOS.
pub(crate) struct Loopback {
    pub(crate) address: SocketAddr,
    stopped: Arc<AtomicBool>,
}

impl Loopback {
    /// Hands each connection to `each`, one after another.
    pub(crate) fn start(each: impl FnMut(TcpStream) + Send + 'static) -> Loopback {
        Loopback::on(TcpListener::bind("127.0.0.1:0").unwrap(), each)
    }

    /// The same on `listener`, for a server that has to know its own address.
    pub(crate) fn on(
        listener: TcpListener,
        mut each: impl FnMut(TcpStream) + Send + 'static,
    ) -> Loopback {
        let address = listener.local_addr().unwrap();
        let stopped = Arc::new(AtomicBool::new(false));
        let stop = stopped.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                if stop.load(Ordering::SeqCst) {
                    break;
                }
                if let Ok(stream) = stream {
                    each(stream);
                }
            }
        });
        Loopback { address, stopped }
    }
}

impl Drop for Loopback {
    fn drop(&mut self) {
        self.stopped.store(true, Ordering::SeqCst);
        // A connection is what wakes the thread out of its wait for one.
        let _ = TcpStream::connect_timeout(&self.address, Duration::from_secs(1));
    }
}

/// A loopback registry, which lasts as long as this value.
pub(crate) struct Site {
    pub(crate) base: String,
    _server: Loopback,
    routes: Arc<Mutex<Routes>>,
}

impl Site {
    pub(crate) fn start() -> Site {
        Site::on(TcpListener::bind("127.0.0.1:0").unwrap())
    }

    /// The same at the address of a server that is gone, once it is free.
    pub(crate) fn at_the_address_of(gone: Site) -> Site {
        let address = gone._server.address;
        drop(gone);
        let started = Instant::now();
        loop {
            match TcpListener::bind(address) {
                Ok(listener) => return Site::on(listener),
                Err(e) if started.elapsed() > Duration::from_secs(10) => {
                    panic!("this test cannot begin: {address} is not free again: {e}")
                }
                Err(_) => std::thread::sleep(Duration::from_millis(10)),
            }
        }
    }

    fn on(listener: TcpListener) -> Site {
        let routes = Arc::new(Mutex::new(Routes::default()));
        let shared = routes.clone();
        let server = Loopback::on(listener, move |stream| {
            let shared = shared.clone();
            std::thread::spawn(move || answer(stream, &shared));
        });
        Site {
            base: format!("http://{}{REPOSITORY}", server.address),
            _server: server,
            routes,
        }
    }

    fn routes(&self) -> MutexGuard<'_, Routes> {
        self.routes.lock().unwrap()
    }

    fn put(&self, path: String, bytes: Vec<u8>) {
        self.routes().files.insert(path, bytes);
    }

    /// Serve `build`, with one signature referrer per key in `signers`.
    pub(crate) fn publish(&self, build: &Build, signers: &[&Key]) {
        let bundles = signers
            .iter()
            .map(|key| (constants::MEDIA_TYPE_BUNDLE, build.signature(key)))
            .collect::<Vec<_>>();
        self.publish_with(build, &bundles);
    }

    /// Serve `build` with the given referrers, each an `artifactType` and a
    /// bundle, listed in order by the referrers API and the fallback tag; with
    /// none, neither exists. Returns the referrers' manifest digests.
    pub(crate) fn publish_with(&self, build: &Build, bundles: &[(&str, Vec<u8>)]) -> Vec<String> {
        self.put(
            format!("manifests/{}", build.manifest),
            build.manifest_bytes.clone(),
        );
        self.put(format!("blobs/{}", build.layer), build.layer_bytes.clone());
        self.put(
            format!("blobs/{}", build.config),
            build.config_bytes.clone(),
        );
        self.refer(&build.manifest, bundles)
    }

    /// List `bundles` as the referrers of `subject`.
    pub(crate) fn refer(&self, subject: &str, bundles: &[(&str, Vec<u8>)]) -> Vec<String> {
        let fallback = format!("sha256-{}", subject.trim_start_matches("sha256:"));
        let mut listed = Vec::new();
        for (artifact_type, bundle) in bundles {
            listed.push(self.document(
                subject,
                artifact_type,
                constants::MEDIA_TYPE_BUNDLE,
                bundle,
            ));
        }
        self.list(subject, &listed);
        if listed.is_empty() {
            let mut routes = self.routes();
            routes.files.remove(&format!("referrers/{subject}"));
            routes.files.remove(&format!("manifests/{fallback}"));
        }
        listed
            .iter()
            .map(|d| d["digest"].as_str().unwrap().to_string())
            .collect()
    }

    /// Serve `descriptors` as the listing of `subject`.
    pub(crate) fn list(&self, subject: &str, descriptors: &[Value]) {
        let fallback = format!("sha256-{}", subject.trim_start_matches("sha256:"));
        let listing = serde_json::to_vec(&json!({
            "schemaVersion": 2,
            "mediaType": constants::MEDIA_TYPE_INDEX,
            "manifests": descriptors,
        }))
        .unwrap();
        self.put(format!("referrers/{subject}"), listing.clone());
        self.put(format!("manifests/{fallback}"), listing);
    }

    /// Serve one single-layer document that refers to `subject`; returns its
    /// descriptor, unlisted.
    pub(crate) fn document(
        &self,
        subject: &str,
        artifact_type: &str,
        layer_type: &str,
        layer: &[u8],
    ) -> Value {
        let layer_digest = digest(layer);
        self.put(format!("blobs/{layer_digest}"), layer.to_vec());
        let manifest = serde_json::to_vec(&json!({
            "schemaVersion": 2,
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "artifactType": artifact_type,
            "config": {"mediaType": constants::MEDIA_TYPE_EMPTY_CONFIG, "digest": digest(b"{}"), "size": 2},
            "layers": [{"mediaType": layer_type, "digest": layer_digest, "size": layer.len()}],
            "subject": {"mediaType": constants::MEDIA_TYPE_MANIFEST, "digest": subject, "size": 2},
        }))
        .unwrap();
        let manifest_digest = digest(&manifest);
        let size = manifest.len();
        self.put(format!("manifests/{manifest_digest}"), manifest);
        json!({
            "mediaType": constants::MEDIA_TYPE_MANIFEST,
            "digest": manifest_digest,
            "size": size,
            "artifactType": artifact_type,
        })
    }

    /// Point `tag` at `builds`, one per platform.
    pub(crate) fn tag(&self, tag: &str, builds: &[&Build]) {
        let manifests: Vec<Value> = builds
            .iter()
            .map(|b| {
                json!({
                    "mediaType": constants::MEDIA_TYPE_MANIFEST,
                    "digest": b.manifest,
                    "size": b.manifest_bytes.len(),
                    "platform": {"os": b.predicate["os"], "architecture": b.predicate["arch"]},
                })
            })
            .collect();
        self.put(
            format!("manifests/{tag}"),
            serde_json::to_vec(&json!({
                "schemaVersion": 2,
                "mediaType": constants::MEDIA_TYPE_INDEX,
                "manifests": manifests,
            }))
            .unwrap(),
        );
    }

    /// Answer `path` with `status` and no body from now on.
    pub(crate) fn fail(&self, path: &str, status: u16) {
        self.routes().failing.insert(path.to_string(), status);
    }

    /// Answer `path` with `body` from now on.
    pub(crate) fn serve(&self, path: &str, body: &[u8]) {
        self.put(path.to_string(), body.to_vec());
    }

    /// Answer every request with `status`.
    pub(crate) fn down(&self, status: u16) {
        self.routes().down = Some(status);
    }

    /// Run `act` once, when `path` is asked for and before it is answered: what
    /// another process does in the middle of a call.
    pub(crate) fn before(&self, path: &str, act: impl FnOnce() + Send + 'static) {
        self.routes().before.insert(path.to_string(), Box::new(act));
    }

    /// The requests answered since the last call, as paths under the base.
    pub(crate) fn requests(&self) -> Vec<String> {
        std::mem::take(&mut self.routes().log)
    }
}

/// The repository every [`Site`] serves, as a base names it.
const REPOSITORY: &str = "/chtypes/v2";

fn answer(mut stream: TcpStream, routes: &Mutex<Routes>) {
    let mut head = Vec::new();
    let mut chunk = [0u8; 1024];
    while !head.windows(4).any(|w| w == b"\r\n\r\n") {
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return,
            Ok(n) => head.extend_from_slice(&chunk[..n]),
        }
    }
    let head = String::from_utf8_lossy(&head).into_owned();
    let target = head.split(' ').nth(1).unwrap_or("");
    let path = target.split('?').next().unwrap_or("");
    let path = path.strip_prefix("/v2").unwrap_or(path);
    let path = path.strip_prefix(REPOSITORY).unwrap_or(path);
    let path = path.trim_start_matches('/').to_string();
    let act = routes.lock().unwrap().before.remove(&path);
    if let Some(act) = act {
        act();
    }
    let (status, body) = {
        let mut routes = routes.lock().unwrap();
        routes.log.push(path.clone());
        match (
            routes.down,
            routes.failing.get(&path),
            routes.files.get(&path),
        ) {
            (Some(status), _, _) => (status, Vec::new()),
            (None, Some(status), _) => (*status, Vec::new()),
            (None, None, Some(body)) => (200, body.clone()),
            (None, None, None) => (404, Vec::new()),
        }
    };
    let _ = write!(
        stream,
        "HTTP/1.1 {status} Status\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    let _ = stream.write_all(&body);
}

/// A clock that never sleeps, so a retried request costs no time.
pub(crate) struct NoSleep;

impl Clock for NoSleep {
    fn now(&self) -> std::time::SystemTime {
        std::time::SystemTime::now()
    }

    fn sleep(&self, _seconds: f64) {}
}

/// A cache of the test's own, removed when dropped.
pub(crate) struct Scratch {
    pub(crate) dir: PathBuf,
}

impl Scratch {
    pub(crate) fn new(test: &str) -> Scratch {
        static SEQ: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "ocifetch-entry-trust-{}-{}-{test}",
            std::process::id(),
            SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Scratch { dir }
    }

    /// The explicit cache a call names.
    pub(crate) fn cache(&self) -> PathBuf {
        self.dir.join("cache")
    }

    /// Where the fetch layer reads that cache, under the active contract.
    pub(crate) fn root(&self) -> PathBuf {
        layout::cache_root(Some(&self.cache().to_string_lossy())).unwrap()
    }

    /// A system directory, which the call searches as it is named.
    pub(crate) fn system(&self) -> PathBuf {
        self.dir.join("system")
    }

    /// A call's options: this cache, no system directory, `bases`, and only
    /// `key` trusted.
    pub(crate) fn options(&self, bases: &[&Site], key: &Key) -> Options {
        Options {
            platform: Some(PLATFORM.to_string()),
            bases: Some(if bases.is_empty() {
                // Nothing listens there: a call that asks is told so.
                vec![format!("http://127.0.0.1:1{REPOSITORY}")]
            } else {
                bases.iter().map(|s| s.base.clone()).collect()
            }),
            cache_dir: Some(self.cache().to_string_lossy().into_owned()),
            system_dirs: Vec::new(),
            trusted_keys: Some(vec![key.hex.clone()]),
            clock: Some(Box::new(NoSleep)),
            ..Options::default()
        }
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}
