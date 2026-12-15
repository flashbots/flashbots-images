use bytes::Bytes;
use http_body_util::{combinators::BoxBody, BodyExt, Empty};
use hyper::{
    body::Incoming,
    header::{HeaderMap, HeaderName, HeaderValue},
    Method, Request, Response, Uri, Version,
};
use hyper_util::rt::{TokioExecutor, TokioIo};
use std::convert::Infallible;
use std::fs;
use std::future::{poll_fn, Future};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{chown, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};
use tokio::io::AsyncWriteExt;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

const DIR: &str = "/run/flashbox/sandboxes";
const IMAGE: &str = "/run/flashbox/image";
const LOGS: &str = "/run/flashbox/logs";
const MAX_STREAMS: u32 = 16;
const STREAM_WINDOW: u32 = 256 << 10;

// Pin socket file to prevent attacks by symlinking
async fn connect_socket(path: &Path) -> io::Result<tokio::net::UnixStream> {
    const O_PATH: i32 = 0o10000000;
    const O_NOFOLLOW: i32 = 0o400000;
    let pin = fs::OpenOptions::new()
        .read(true)
        .custom_flags(O_PATH | O_NOFOLLOW)
        .open(path)?;
    tokio::net::UnixStream::connect(format!("/proc/self/fd/{}", pin.as_raw_fd())).await
}

struct Cfg {
    listen: String,
    max_active: usize,
    request_timeout: Duration,
}

fn cfg() -> Cfg {
    let mut c = Cfg {
        listen: "127.0.0.1:8081".into(),
        max_active: 1,
        request_timeout: Duration::from_secs(30),
    };
    let secs = |v: &str| Duration::from_secs(v.parse().expect("seconds"));
    let mut args = std::env::args().skip(1);
    while let Some(k) = args.next() {
        let v = args.next().expect("flag value");
        match k.as_str() {
            "--listen" => c.listen = v,
            "--max-active" => c.max_active = v.parse().expect("--max-active"),
            "--request-timeout" => c.request_timeout = secs(&v),
            _ => panic!("unknown flag {k}"),
        }
    }
    c
}

fn delegate_cgroup() -> io::Result<String> {
    let cgroup = fs::read_to_string("/proc/self/cgroup")?
        .lines()
        .find_map(|l| l.strip_prefix("0::"))
        .ok_or_else(|| io::Error::other("cgroup v2 required"))?
        .to_owned();
    // Move to child cgroup
    let relay = PathBuf::from(format!("/sys/fs/cgroup{cgroup}/relay"));
    fs::create_dir_all(&relay)?;
    fs::write(relay.join("cgroup.procs"), "0")?;
    Ok(cgroup)
}

fn crun() -> Command {
    let mut c = Command::new("crun");
    c.arg("--root")
        .arg(format!("{DIR}/.crun"))
        .stdin(Stdio::null());
    c
}

fn run(c: &mut Command) -> io::Result<()> {
    if c.status()?.success() {
        Ok(())
    } else {
        Err(io::Error::other(format!("{c:?} failed")))
    }
}

struct SandboxGuard(Option<Sandbox>);

impl Drop for SandboxGuard {
    fn drop(&mut self) {
        let sandbox = self.0.take();
        tokio::task::spawn_blocking(move || drop(sandbox));
    }
}

struct Sandbox {
    name: String,
    dir: PathBuf,
    cgroup: PathBuf,
    mounted: bool,
    started: bool,
    _slot: OwnedSemaphorePermit,
}

impl Sandbox {
    fn spawn(
        cgroup: &str,
        expires: Instant,
        slot: OwnedSemaphorePermit,
    ) -> io::Result<SandboxGuard> {
        let check_deadline = || {
            (Instant::now() < expires)
                .then_some(())
                .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "deadline"))
        };
        check_deadline()?;
        let name = fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .to_owned();
        let dir = PathBuf::from(DIR).join(&name);
        let cgroup = format!("{cgroup}/{name}");
        fs::create_dir_all(dir.join("flashbox"))?;
        let mut guard = SandboxGuard(Some(Sandbox {
            name,
            dir,
            cgroup: PathBuf::from(format!("/sys/fs/cgroup{cgroup}")),
            mounted: false,
            started: false,
            _slot: slot,
        }));
        let sb = guard.0.as_mut().unwrap();
        fs::create_dir(sb.dir.join("rootfs"))?;
        let log = fs::File::options()
            .create_new(true)
            .append(true)
            .open(sb.dir.join("log"))?;
        log.set_permissions(fs::Permissions::from_mode(0o666))?;
        fs::set_permissions(sb.dir.join("flashbox"), fs::Permissions::from_mode(0o1777))?;
        let config = fs::read_to_string(format!("{IMAGE}/config.json"))?;
        fs::write(
            sb.dir.join("config.json"),
            config.replace("@CGROUP@", &cgroup),
        )?;
        let mut c = Command::new("mount");
        c.args(["-t", "overlay", "overlay", "-o"])
            .arg(format!("lowerdir={IMAGE}/rootfs:{IMAGE}/empty"))
            .arg(sb.dir.join("rootfs"));
        run(&mut c)?;
        sb.mounted = true;
        check_deadline()?;
        sb.started = true;
        c = crun();
        c.args(["run", "-d", "--bundle"])
            .arg(&sb.dir)
            .arg(&sb.name)
            .stdout(log.try_clone()?)
            .stderr(log);
        run(&mut c)?;
        Ok(guard)
    }

    async fn connect(&self) -> io::Result<tokio::net::UnixStream> {
        let path = self.dir.join("flashbox/sock");
        loop {
            match connect_socket(&path).await {
                Ok(up) => return Ok(up),
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
                    ) => {}
                Err(e) => return Err(e),
            }
            tokio::time::sleep(Duration::from_millis(1)).await;
        }
    }
}

impl Drop for Sandbox {
    fn drop(&mut self) {
        let cleanup = || -> io::Result<()> {
            if self.started {
                // Avoid crun's 10 ms retry when removing a populated cgroup
                if self.cgroup.try_exists()? {
                    fs::write(self.cgroup.join("cgroup.kill"), "1")?;
                    let events = self.cgroup.join("cgroup.events");
                    let until = Instant::now() + Duration::from_millis(10);
                    while !fs::read_to_string(&events)?
                        .lines()
                        .any(|s| s == "populated 0")
                        && Instant::now() < until
                    {
                        std::thread::sleep(Duration::from_micros(100));
                    }
                }
                run(crun().args(["delete", "-f", &self.name]))?;
                if self.cgroup.try_exists()? {
                    return Err(io::Error::other("sandbox cgroup still exists"));
                }
            }
            if self.mounted {
                run(Command::new("umount").arg(self.dir.join("rootfs")))?;
            }
            let log = self.dir.join("log");
            if log.exists() {
                chown(&log, Some(0), Some(0))?;
                fs::set_permissions(&log, fs::Permissions::from_mode(0o600))?;
                fs::File::options()
                    .write(true)
                    .open(&log)?
                    .set_times(fs::FileTimes::new().set_modified(SystemTime::now()))?;
                fs::copy(&log, PathBuf::from(LOGS).join(format!("{}.log", self.name)))?;
            }
            fs::remove_dir_all(&self.dir)
        };
        if let Err(e) = cleanup() {
            eprintln!("{}: cleanup failed: {e}", self.name);
            std::process::exit(1);
        }
    }
}

fn clean_headers(h: &mut HeaderMap) {
    let listed: Vec<HeaderName> = h
        .get_all("connection")
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .filter_map(|v| v.trim().parse().ok())
        .collect();
    for name in listed {
        h.remove(name);
    }
    for name in [
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-sandbox-id",
        "x-relay-ms",
        "x-deadline-ms",
    ] {
        h.remove(name);
    }
}

type HttpBody = BoxBody<Bytes, hyper::Error>;

fn body(b: Incoming) -> HttpBody {
    b.map_frame(|mut f| {
        if let Some(h) = f.trailers_mut() {
            clean_headers(h);
        }
        f
    })
    .boxed()
}

fn error(status: u16) -> Response<HttpBody> {
    let body = Empty::new().map_err(|e: Infallible| match e {}).boxed();
    Response::builder().status(status).body(body).unwrap()
}

fn ms(d: Duration) -> HeaderValue {
    HeaderValue::from(d.as_millis() as u64)
}

// Remaining time left in milliseconds
fn budget(h: &HeaderMap, max: Duration) -> Result<Duration, u16> {
    let mut values = h.get_all("x-deadline-ms").iter();
    let Some(v) = values.next() else {
        return Ok(max);
    };
    match v
        .to_str()
        .ok()
        .filter(|v| v.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|v| v.parse::<u64>().ok())
    {
        Some(n) if n > 0 && values.next().is_none() => Ok(Duration::from_millis(n).min(max)),
        _ => Err(400),
    }
}

async fn relay(
    cgroup: Arc<String>,
    slots: Arc<Semaphore>,
    expires: Result<Instant, u16>,
    mut req: Request<Incoming>,
) -> Result<Response<HttpBody>, u16> {
    let expires = expires?;
    if Instant::now() >= expires {
        return Err(504);
    }
    if req.method() == Method::CONNECT || req.headers().contains_key("upgrade") {
        return Err(400);
    }
    let relay_started = Instant::now();
    let slot = if req.version() == Version::HTTP_2 {
        tokio::time::timeout_at(expires.into(), slots.acquire_owned())
            .await
            .map_err(|_| 504u16)?
            .map_err(|_| 503u16)?
    } else {
        slots.try_acquire_owned().map_err(|_| 503u16)?
    };
    let mut name = None;
    let result = tokio::time::timeout_at(expires.into(), async {
        let guard = tokio::task::spawn_blocking(move || Sandbox::spawn(&cgroup, expires, slot))
            .await
            .map_err(io::Error::other)??;
        let sandbox = guard.0.as_ref().unwrap();
        name = Some(sandbox.name.clone());
        let up = sandbox.connect().await?;
        let (mut sender, conn) = hyper::client::conn::http1::Builder::new()
            .max_buf_size(64 << 10)
            .handshake(TokioIo::new(up))
            .await
            .map_err(io::Error::other)?;
        tokio::spawn(async move {
            let _ = tokio::time::timeout_at(expires.into(), conn).await;
            drop(guard);
        });
        let parts = std::mem::take(req.uri_mut()).into_parts();
        *req.uri_mut() = parts.path_and_query.map_or_else(Uri::default, Uri::from);
        *req.version_mut() = Version::HTTP_11;
        let h = req.headers_mut();
        clean_headers(h);
        h.insert("connection", HeaderValue::from_static("close"));
        h.insert(
            "x-deadline-ms",
            ms(expires.saturating_duration_since(Instant::now())),
        );
        sender
            .send_request(req.map(body))
            .await
            .map(|r| r.map(body))
            .map_err(io::Error::other)
    })
    .await;
    let mut resp = match result {
        Ok(Ok(r)) => r,
        Ok(Err(e)) if e.kind() == io::ErrorKind::TimedOut => error(504),
        Ok(Err(e)) => {
            eprintln!("sandbox: {e}");
            error(502)
        }
        Err(_) => error(504),
    };
    let h = resp.headers_mut();
    clean_headers(h);
    if let Some(name) = name {
        h.insert("x-sandbox-id", name.parse().unwrap());
        h.insert("x-relay-ms", ms(relay_started.elapsed()));
    }
    Ok(resp)
}

async fn handle(
    request_timeout: Duration,
    cgroup: Arc<String>,
    slots: Arc<Semaphore>,
    client: TcpStream,
    started: Instant,
) -> io::Result<()> {
    let deadline = Mutex::new(Box::pin(tokio::time::sleep_until(
        (started + request_timeout).into(),
    )));
    let service = hyper::service::service_fn(|req: Request<Incoming>| {
        let (cgroup, slots) = (cgroup.clone(), slots.clone());
        let expires = budget(req.headers(), request_timeout).map(|budget| {
            if req.version() == Version::HTTP_2 {
                Instant::now() + budget
            } else {
                let expires = started + budget;
                deadline.lock().unwrap().as_mut().reset(expires.into());
                expires
            }
        });
        async move {
            let response = relay(cgroup, slots, expires, req).await;
            Ok::<_, Infallible>(response.unwrap_or_else(error))
        }
    });
    let mut http = hyper_util::server::conn::auto::Builder::new(TokioExecutor::new());
    http.http1().keep_alive(false).max_buf_size(64 << 10);
    http.http2()
        .max_concurrent_streams(MAX_STREAMS)
        .initial_stream_window_size(STREAM_WINDOW)
        .initial_connection_window_size(MAX_STREAMS * STREAM_WINDOW);
    tokio::select! {
        biased;
        r = http.serve_connection(TokioIo::new(client), service) => r.map_err(io::Error::other),
        _ = poll_fn(|cx| deadline.lock().unwrap().as_mut().poll(cx)) => {
            Err(io::Error::new(io::ErrorKind::TimedOut, "deadline"))
        }
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    let cfg = cfg();
    let cgroup = Arc::new(delegate_cgroup().expect("delegate cgroup"));
    fs::metadata(format!("{IMAGE}/config.json")).expect("no image deployed");
    let slots = Arc::new(Semaphore::new(cfg.max_active));
    let connections = Arc::new(Semaphore::new(cfg.max_active.saturating_mul(2)));
    let listener = TcpListener::bind(&cfg.listen).await.expect("bind");
    eprintln!(
        "listening on {} max-active={}",
        listener.local_addr().unwrap(),
        cfg.max_active
    );
    loop {
        let Ok((mut client, _)) = listener.accept().await else {
            continue;
        };
        let started = Instant::now();
        let Ok(connection) = connections.clone().try_acquire_owned() else {
            let _ = tokio::time::timeout(Duration::from_millis(100), client.write_all(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )).await;
            continue;
        };
        let (cgroup, slots) = (cgroup.clone(), slots.clone());
        tokio::spawn(async move {
            let _connection = connection;
            if let Err(e) = handle(cfg.request_timeout, cgroup, slots, client, started).await {
                eprintln!("request: {e}");
            }
        });
    }
}
