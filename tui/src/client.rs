use crate::model::*;
use io::Result as Io;
use std::{
    fs,
    io::{self, BufRead, BufReader, Read, Write},
    net::{SocketAddr, TcpStream},
    path::{Path, PathBuf},
    sync::mpsc::{self, Sender},
    thread,
    time::Duration,
};
const LIMIT: u64 = 16 << 20;
pub enum ClientEvent {
    Snapshot(Box<Snapshot>),
    History(HistoryResponse),
    Status(ConnectionState),
    ActionResult(Result<String, String>),
}
pub enum ClientCommand {
    Refresh,
    GamingLock(bool),
    UnloadModel(Option<String>),
    ClearCooldown(String),
    SetHistoryHours(u32),
    Sync,
}
use ClientCommand::*;
use ClientEvent as E;

pub fn address(url: &str) -> Option<SocketAddr> {
    let host = url.strip_prefix("http://")?;
    let host = host.strip_suffix('/').unwrap_or(host);
    let (ip, port) = if matches!(host, "localhost" | "127.0.0.1" | "[::1]") { (host, "80") } else { host.rsplit_once(':')? };
    if !port.bytes().all(|c| c.is_ascii_digit()) || port.parse::<u16>().ok()? == 0 {
        return None;
    }
    let ip = match ip {
        "localhost" | "127.0.0.1" => "127.0.0.1",
        "[::1]" => "[::1]",
        _ => return None,
    };
    format!("{ip}:{port}").parse().ok()
}
fn wipe(data: &mut [u8]) {
    for byte in data {
        unsafe { std::ptr::write_volatile(byte, 0) }
    }
}
struct Secret(Vec<u8>);
impl Drop for Secret {
    fn drop(&mut self) {
        wipe(&mut self.0)
    }
}
#[cfg(windows)]
fn decrypt(dir: &Path) -> Option<Secret> {
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB as Blob},
    };
    let file = fs::read(dir.join("daemon/api-token.dpapi")).ok()?;
    let hex = if let Some(b) = file.strip_prefix(&[255, 254]) {
        String::from_utf16(&b.as_chunks::<2>().0.iter().map(|p| u16::from_le_bytes([p[0], p[1]])).collect::<Vec<_>>())
            .ok()?
    } else {
        String::from_utf8(file).ok()?
    };
    let hex = hex.trim_start_matches('\u{feff}').trim();
    if !hex.is_ascii() || !hex.len().is_multiple_of(2) || hex.len() > 65536 {
        return None;
    }
    let mut raw =
        (0..hex.len()).step_by(2).map(|i| u8::from_str_radix(&hex[i..i + 2], 16)).collect::<Result<Vec<_>, _>>().ok()?;
    let input = Blob { cbData: raw.len() as u32, pbData: raw.as_mut_ptr() };
    let mut out = Blob { cbData: 0, pbData: null_mut() };
    // DPAPI owns the allocation until LocalFree; erase it before returning on either validation outcome.
    unsafe {
        if CryptUnprotectData(&input, null_mut(), null(), null(), null(), CRYPTPROTECT_UI_FORBIDDEN, &mut out) == 0
            || out.pbData.is_null()
        {
            return None;
        }
        let bytes = std::slice::from_raw_parts_mut(out.pbData, out.cbData as usize);
        let valid = bytes.len().is_multiple_of(2) && bytes.as_chunks::<2>().0.iter().all(|p| p[1] == 0);
        let token = valid.then(|| Secret(bytes.iter().step_by(2).copied().collect()));
        wipe(bytes);
        LocalFree(out.pbData.cast());
        token
    }
}
#[cfg(not(windows))]
fn decrypt(_: &Path) -> Option<Secret> {
    None
}
fn token(dir: &Path) -> Option<Secret> {
    std::env::var("PROVIDER_ROUTER_DAEMON_TOKEN")
        .ok()
        .filter(|v| !v.is_empty())
        .map(|v| Secret(v.into_bytes()))
        .or_else(|| decrypt(dir))
        .filter(|v| !v.0.is_empty() && v.0.iter().all(u8::is_ascii_graphic))
}

fn invalid() -> io::Error {
    io::ErrorKind::InvalidData.into()
}
fn line(r: &mut impl BufRead, max: u64) -> Io<String> {
    let mut s = String::new();
    r.take(max).read_line(&mut s)?;
    if !s.ends_with('\n') {
        return Err(invalid());
    }
    s.pop();
    if s.ends_with('\r') {
        s.pop();
    }
    Ok(s)
}
// Preserve framing even when a chunk splits a UTF-8 sequence or an SSE line.
struct Chunks<R>(R, u64, bool);
impl<R: BufRead> Read for Chunks<R> {
    fn read(&mut self, b: &mut [u8]) -> Io<usize> {
        if b.is_empty() {
            return Ok(0);
        }
        if self.1 == 0 {
            if self.2 && !line(&mut self.0, 2)?.is_empty() {
                return Err(invalid());
            }
            let header = line(&mut self.0, 1024)?;
            self.1 = u64::from_str_radix(header.split(';').next().unwrap_or("").trim(), 16).map_err(|_| invalid())?;
            if self.1 == 0 {
                return Ok(0);
            }
            self.2 = true;
        }
        let n = self.0.by_ref().take(self.1).read(b)?;
        if n == 0 {
            return Err(invalid());
        }
        self.1 -= n as u64;
        Ok(n)
    }
}
fn request(addr: SocketAddr, path: &str, post: Option<(&Secret, String)>) -> Io<BufReader<Box<dyn Read>>> {
    let mut s = TcpStream::connect_timeout(&addr, Duration::from_millis(800))?;
    s.set_nodelay(true)?;
    s.set_read_timeout(Some(Duration::from_secs(if path == "/api/events" { 22 } else { 5 })))?;
    s.set_write_timeout(Some(Duration::from_secs(3)))?;
    let method = if post.is_some() { "POST" } else { "GET" };
    write!(s, "{method} {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n")?;
    if let Some((key, body)) = post {
        s.write_all(b"Authorization: Bearer ")?;
        s.write_all(&key.0)?;
        write!(s, "\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}", body.len())?;
    } else {
        s.write_all(b"\r\n")?;
    }
    let mut r = BufReader::new(s);
    if line(&mut r, 4096)?.split_whitespace().nth(1) != Some("200") {
        return Err(invalid());
    }
    let (mut chunked, mut len) = (false, u64::MAX);
    for _ in 0..100 {
        let h = line(&mut r, 8192)?;
        if h.is_empty() {
            let reader: Box<dyn Read> = if chunked { Box::new(Chunks(r, 0, false)) } else { Box::new(r.take(len)) };
            return Ok(BufReader::new(reader));
        }
        let (k, v) = h.split_once(':').ok_or_else(invalid)?;
        if k.eq_ignore_ascii_case("transfer-encoding") {
            chunked = v.trim().eq_ignore_ascii_case("chunked")
        } else if k.eq_ignore_ascii_case("content-length") {
            len = v.trim().parse().map_err(|_| invalid())?
        }
    }
    Err(invalid())
}
fn action(addr: SocketAddr, dir: &Path, cmd: ClientCommand) -> Result<String, String> {
    let (path, body) = match cmd {
        Refresh => ("refresh", serde_json::json!({})),
        GamingLock(enable) => ("gaming-lock", serde_json::json!({"enable":enable})),
        UnloadModel(model) => ("unload-model", model.map_or(serde_json::json!({}), |m| serde_json::json!({"model":m}))),
        ClearCooldown(slug) if matches!(slug.as_str(), "agy" | "codex" | "google" | "anthropic") => {
            ("clear-cooldown", serde_json::json!({"provider":slug}))
        }
        ClearCooldown(_) => return Err("Invalid cooldown provider".into()),
        _ => unreachable!(),
    };
    let key = token(dir).ok_or("Action unavailable: no valid token")?;
    let ok = request(addr, &format!("/api/action/{path}"), Some((&key, body.to_string())))
        .ok()
        .and_then(|r| serde_json::from_reader::<_, Value>(r.take(8192)).ok())
        .is_some_and(|v| v["ok"] == true);
    if ok {
        Ok(format!("{path} accepted"))
    } else {
        Err(format!("{path} failed"))
    }
}
fn send<T>(tx: &Sender<T>, v: T) -> Io<()> {
    tx.send(v).map_err(|_| invalid())
}
fn stream(addr: SocketAddr, tx: &Sender<E>, cmd: &Sender<ClientCommand>) -> Io<()> {
    let mut reader = request(addr, "/api/events", None)?;
    let (mut kind, mut data, mut first) = (String::new(), String::new(), true);
    loop {
        let l = line(&mut reader, LIMIT)?;
        if l.is_empty() {
            if !data.is_empty() && matches!(kind.as_str(), "" | "snapshot" | "fast" | "full") {
                let snap = serde_json::from_str(&data).map_err(|_| invalid())?;
                send(tx, E::Snapshot(snap))?;
                if first {
                    send(tx, E::Status(ConnectionState::Live))?;
                }
                if first || kind == "full" {
                    send(cmd, Sync)?;
                }
                first = false;
            }
            kind.clear();
            data.clear();
        } else if let Some(k) = l.strip_prefix("event:") {
            kind = k.trim().into()
        } else if let Some(v) = l.strip_prefix("data:") {
            data.push_str(v);
            data.push('\n');
            if data.len() > LIMIT as usize {
                return Err(invalid());
            }
        }
    }
}
pub fn start(addr: SocketAddr, dir: PathBuf) -> (Sender<ClientCommand>, mpsc::Receiver<E>) {
    let (tx, rx) = mpsc::channel();
    let (cmd, commands) = mpsc::channel();
    let sync = cmd.clone();
    let events = tx.clone();
    let cache_dir = dir.clone();
    thread::spawn(move || {
        let mut hours = 168;
        for c in commands {
            let result = match c {
                SetHistoryHours(_) | Sync => {
                    if let SetHistoryHours(h) = c {
                        hours = h;
                    }
                    let path = format!("/api/history?hours={hours}&max_points=120");
                    match request(addr, &path, None).ok().and_then(|r| serde_json::from_reader(r.take(LIMIT)).ok()) {
                        Some(h) => E::History(h),
                        None => E::ActionResult(Err("History unavailable".into())),
                    }
                }
                other => E::ActionResult(action(addr, &dir, other)),
            };
            if events.send(result).is_err() {
                break;
            }
        }
    });
    thread::spawn(move || {
        let cache = fs::File::open(cache_dir.join("latest-snapshot.json"))
            .ok()
            .and_then(|f| serde_json::from_reader(f.take(LIMIT)).ok());
        if let Some(snapshot) = cache {
            let _ = tx.send(E::Snapshot(snapshot));
            let _ = tx.send(E::Status(ConnectionState::CachedOffline));
        }
        loop {
            let _ = stream(addr, &tx, &sync);
            if tx.send(E::Status(ConnectionState::Reconnecting("Retry in 2s".into()))).is_err() {
                break;
            }
            thread::sleep(Duration::from_secs(2))
        }
    });
    (cmd, rx)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn split_chunks() {
        let mut b = String::new();
        Chunks(&b"1;x=y\r\n\xc3\r\n2\r\n\xa9!\r\n0\r\n\r\n"[..], 0, false).read_to_string(&mut b).unwrap();
        assert_eq!(b, "é!");
    }

    #[cfg(windows)]
    #[test]
    fn native_round_trip() {
        use std::ptr::{null, null_mut};
        use windows_sys::Win32::{
            Foundation::LocalFree,
            Security::Cryptography::{CryptProtectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB as Blob},
        };
        let dir = std::env::temp_dir().join(format!("dpapi-fixture-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let base = dir.join("daemon");
        fs::create_dir(&base).unwrap();
        let file = base.join("api-token.dpapi");
        let mut sample = [b'x', 0, b'y', 0];
        let input = Blob { cbData: 4, pbData: sample.as_mut_ptr() };
        let mut out = Blob { cbData: 0, pbData: null_mut() };
        // Protect only synthetic bytes in a newly created test directory.
        let encrypted = unsafe {
            assert_ne!(CryptProtectData(&input, null(), null(), null(), null(), CRYPTPROTECT_UI_FORBIDDEN, &mut out), 0);
            let v = std::slice::from_raw_parts(out.pbData, out.cbData as usize).to_vec();
            LocalFree(out.pbData.cast());
            v
        };
        let mut hex = String::new();
        for b in encrypted {
            use std::fmt::Write;
            write!(hex, "{b:02x}").unwrap()
        }
        fs::write(&file, hex).unwrap();
        assert!(decrypt(&dir).is_some_and(|s| s.0 == b"xy"));
        fs::remove_file(file).unwrap();
        fs::remove_dir(base).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
