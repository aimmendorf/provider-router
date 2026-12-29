mod app;
mod charts;
mod fx;
#[cfg(test)]
mod visual_tests;
mod client;
pub mod model;
mod overlays;
mod theme;
mod ui_calibration;
mod ui_cockpit;
mod ui_freepool;
mod ui_pipelines;
mod widgets;
use app::App;
use crossterm::{
    cursor::Show,
    event::{self, DisableMouseCapture, EnableMouseCapture},
    execute,
    terminal::*,
};
use ratatui::{
    backend::{CrosstermBackend, TestBackend},
    Terminal,
};
use std::{
    env, fs,
    io::{self, stdout},
    path::PathBuf,
    time::{Duration, Instant},
};
fn fixture(raw: &[u8]) -> io::Result<App> {
    let mut data: model::Value = serde_json::from_slice(raw).map_err(|_| io::ErrorKind::InvalidData)?;
    let history = if data["history"].is_object() {
        serde_json::from_value(data["history"].take()).map_err(|_| io::ErrorKind::InvalidData)?
    } else {
        model::HistoryResponse::default()
    };
    if data["snapshot"].is_object() {
        data = data["snapshot"].take()
    }
    let snap = serde_json::from_value(data).map_err(|_| io::ErrorKind::InvalidData)?;
    let hours = match history.hours as u32 {
        6 => 6,
        24 => 24,
        _ => 168,
    };
    let mut app = App { snap, history, hours, state: model::ConnectionState::CachedOffline, ..Default::default() };
    app.motion.ingest(&app.snap);
    app.tick();
    Ok(app)
}
fn screen(app: &mut App, w: u16, h: u16) -> io::Result<String> {
    let mut term = Terminal::new(TestBackend::new(w, h))?;
    term.draw(|f| ui_cockpit::draw(f, app))?;
    Ok(term
        .backend()
        .buffer()
        .content
        .chunks(w as usize)
        .map(|row| row.iter().map(|c| c.symbol()).collect::<String>())
        .collect::<Vec<_>>()
        .join("\n"))
}
struct Restore;
fn restore() {
    let _ = disable_raw_mode();
    let _ = execute!(stdout(), DisableMouseCapture, LeaveAlternateScreen, Show);
}
impl Drop for Restore {
    fn drop(&mut self) {
        restore()
    }
}
fn main() -> Result<(), &'static str> {
    run().map_err(|_| "Check loopback URL, data directory, fixture and terminal")
}
fn run() -> io::Result<()> {
    let mut url = "http://127.0.0.1:8085".to_string();
    let mut dir = env::var_os("LOCALAPPDATA").map(|p| PathBuf::from(p).join("ProviderRouter"));
    let mut dump = None;
    let mut tab = None;
    let mut args = env::args_os().skip(1);
    let invalid = io::ErrorKind::InvalidInput;
    while let Some(k) = args.next() {
        let v = args.next().ok_or(invalid)?;
        match k.to_str() {
            Some("--daemon-url") => url = v.into_string().map_err(|_| invalid)?,
            Some("--data-dir") => dir = Some(v.into()),
            Some("--dump-frame") => dump = Some(v),
            Some("--tab") => {
                let n = v.to_str().and_then(|s| s.parse::<usize>().ok()).ok_or(invalid)?;
                tab = Some((1..=4).contains(&n).then_some(n).ok_or(invalid)? - 1);
            }
            _ => return Err(invalid.into()),
        }
    }
    let addr = client::address(&url).ok_or(invalid)?;
    if let Some(path) = dump {
        let mut app = fixture(&fs::read(path)?)?;
        app.tab = tab.unwrap_or(0);
        println!("{}", screen(&mut app, 120, 36)?);
        return Ok(());
    }
    if tab.is_some() {
        return Err(invalid.into());
    }
    let dir = dir.ok_or(invalid)?;
    std::panic::set_hook(Box::new(|_| {
        restore();
        std::process::exit(1)
    }));
    let _guard = Restore;
    enable_raw_mode()?;
    execute!(stdout(), EnterAlternateScreen, EnableMouseCapture)?;
    let (tx, rx) = client::start(addr, dir);
    let mut term = Terminal::new(CrosstermBackend::new(stdout()))?;
    let mut app = App::default();
    app.motion.fx_enabled = true;
    if let Ok(msg) = rx.recv_timeout(Duration::from_millis(4)) {
        app.update(msg)
    }
    let mut last = Instant::now();
    let mut dirty = true;
    while !app.quit {
        let start = Instant::now();
        for msg in rx.try_iter().take(64) {
            app.update(msg);
            dirty = true
        }
        let frame = Duration::from_millis(if app.motion.on() { 33 } else { 200 });
        if dirty || last.elapsed() >= frame {
            app.tick();
            term.draw(|f| ui_cockpit::draw(f, &mut app))?;
            dirty = false;
            last = Instant::now()
        }
        while !app.quit && start.elapsed() < frame && event::poll(frame.saturating_sub(start.elapsed()))? {
            app.input(event::read()?, &tx);
            dirty = true;
        }
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    use event::{Event, KeyCode, KeyEvent, KeyModifiers};
    const RICH: &[u8] = br#"{
        "free":[{"title":"Orion","health":"ready","bifrost_wired":true,"next_action":"Wait"},
                {"title":"Legacy","archived":true}],
        "model_performance":[{"model":"Nova","eval_tier":"S","eval_cases":18},
                             {"model":"Lite","eval_cases":6,"eval_quick":true}],
        "teammates":{"totals":{"running":1},"active_runs":[{"teammate":"Writer","repo":"alpha"}]},
        "herdr":{"available":true,"recent_runs":[{"project":"beta","net_lines":23}]},
        "subscription_rollups":[{"title":"Bundle","cap_wk":{"eq":181400000,"tot":450000}}],
        "calibration_matrix":[{"model":"Nova","confidence":"HIGH","weekly_norm":{"subdivided_month":true}}]
    }"#;

    #[test]
    fn rich_frames() {
        let mut a = fixture(RICH).unwrap();
        for (w, h) in [(120, 36), (88, 26)] {
            for (tab, labels) in [
                vec!["WEEKLY QUOTA HERO LIST", "UNIFIED PIPELINES"],
                vec!["Orion", "[W]", "Wait", "[S]", "18c", "6c quick"],
                vec!["CLEAN", "Writer", "beta", "+23L"],
                vec!["Bundle", "181.4M/wk", "HIGH", "mo/4.35"],
            ].into_iter().enumerate() {
                a.tab = tab;
                let frame = screen(&mut a, w, h).unwrap();
                for label in labels {
                    assert!(frame.contains(label), "missing {label}\n{frame}");
                }
                assert!(!frame.contains("Legacy"));
            }
        }
    }

    #[test]
    fn controls() {
        use client::ClientCommand as C;
        use KeyCode::{Char, Down, Enter, Esc};
        let mut a = fixture(RICH).unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        let key = |a: &mut App, k| a.input(Event::Key(KeyEvent::new(k, KeyModifiers::NONE)), &tx);
        let type_in = |a: &mut App, s: &str| s.chars().for_each(|c| key(a, Char(c)));
        type_in(&mut a, "2A/wAiT");
        let frame = screen(&mut a, 88, 26).unwrap();
        assert!(frame.contains("Orion") && !frame.contains("Legacy") && !frame.contains("Nova"));
        key(&mut a, Esc);
        assert!(screen(&mut a, 88, 26).unwrap().contains("Legacy"));
        type_in(&mut a, "4M");
        assert!(screen(&mut a, 88, 26).unwrap().contains("450k/wk"));
        a.input(Event::Key(KeyEvent::new(Char('p'), KeyModifiers::CONTROL)), &tx);
        assert!(screen(&mut a, 88, 26).unwrap().contains("Command Palette"));
        type_in(&mut a, "cooldown");
        key(&mut a, Down);
        key(&mut a, Enter);
        assert!(matches!(rx.try_recv(), Ok(C::ClearCooldown(s)) if s == "codex"));
        type_in(&mut a, ":refresh");
        key(&mut a, Enter);
        assert!(matches!(rx.try_recv(), Ok(C::Refresh)));
        type_in(&mut a, "?q");
        assert!(screen(&mut a, 88, 26).unwrap().contains("Help"));
        key(&mut a, Esc);
        assert!(!a.help_open && !a.palette_open && !a.quit);
    }

    #[test]
    fn browser_targets() {
        use overlays::validate_loopback_url as validate;
        for host in ["localhost", "127.0.0.1", "[::1]"] {
            assert!(validate(&format!("http://{host}:8080")).is_some());
        }
        for host in ["localhost", "[::1]", "evil:80", "localhost:80/", "localhost:80/x",
                     "127.0.0.1:1?x", "localhost:80&calc", "localhost:0", "localhost:80\n"] {
            assert!(validate(&format!("http://{host}")).is_none());
        }
    }
    const DATA:&[u8]=br#"{"paid":[{"pool":"Codex","buckets":[{"window":"5h","remaining_pct":84,"effective_pct":46,"phantom_pct":38}]}],"pace":{"Codex|5h":{"window_elapsed_pct":25}},"history":{"hours":24,"series":{"Codex|5h":[{"ts_utc":"2026-12-27T02:00:00Z","remaining_pct":88},{"ts_utc":"2026-12-28T01:59:00Z","remaining_pct":30}]}},"llama_swap":{"status":"paused"},"teammates":{"active_runs":[{"project":"app","teammate":"builder"}]},"herdr":{"active_runs":[{"project":"App"}]}}"#;
    #[test]
    fn cockpit() {
        for (w, h) in [(120, 36), (88, 26)] {
            let mut app = fixture(DATA).unwrap();
            let s = screen(&mut app, w, h).unwrap();
            for label in [
                "PROVIDER ROUTER",
                "WEEKLY QUOTA HERO LIST",
                "Codex",
                "BURN TRAJECTORY",
                "ROUTING CONDUIT",
                "UNIFIED PIPELINES",
                "[HERMES]",
                "[HERDR]",
                "503 LOCK",
                "CONFLICT",
                "┃",
                "▒",
            ] {
                assert!(s.contains(label), "missing {label}\n{s}")
            }
            assert!(s.chars().any(|c| ('\u{2801}'..='\u{28ff}').contains(&c)), "{s}");
            let (tx, _) = std::sync::mpsc::channel();
            for (c, label) in [('2', "FREEPOOL FLEET"), ('3', "HERMES TEAMMATES"),
                               ('4', "CALIBRATION MATRIX"), ('1', "WEEKLY QUOTA")] {
                app.input(Event::Key(KeyEvent::new(KeyCode::Char(c), KeyModifiers::NONE)), &tx);
                assert!(screen(&mut app, w, h).unwrap().contains(label), "missing {label}")
            }
        }
    }

    #[test]
    fn reconnect_history_and_horizon() {
        use client::{ClientCommand as C, ClientEvent as E};
        use model::ConnectionState as State;
        use std::{
            io::{BufRead, BufReader, Write},
            net::TcpListener,
        };
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let root = env::temp_dir().join(format!("router-fixture-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let file = root.join("latest-snapshot.json");
        fs::write(&file, br#"{"paid":{"offline":{}}}"#).unwrap();
        let (tx, rx) = client::start(addr, root.clone());
        let next = || rx.recv_timeout(Duration::from_secs(6)).unwrap();
        assert!(matches!(next(),E::Snapshot(s) if s.paid[0].pool=="offline"));
        assert!(matches!(next(), E::Status(State::CachedOffline)));
        fs::remove_file(file).unwrap();
        fs::remove_dir(root).unwrap();
        let server = std::thread::spawn(move || {
            for pass in 0..2 {
                let accept = |path: &str| {
                    let mut sock = listener.accept().unwrap().0;
                    let mut r = BufReader::new(&mut sock);
                    let mut first = String::new();
                    r.read_line(&mut first).unwrap();
                    assert_eq!(first, format!("GET {path} HTTP/1.1\r\n"));
                    for l in r.lines() {
                        let l = l.unwrap();
                        if l.is_empty() {
                            break;
                        }
                        assert!(!l.to_lowercase().contains("authorization"))
                    }
                    sock
                };
                let mut stream = accept("/api/events");
                let body = ": ping\n\nevent: snapshot\ndata: {}\n\nevent: fast\ndata: {\ndata: }\n\n";
                if pass == 0 {
                    write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{:x}\r\n{body}\r\n",
                        body.len()
                    )
                    .unwrap()
                } else {
                    write!(stream, "HTTP/1.1 200 OK\r\n\r\n{body}").unwrap()
                }
                for h in if pass == 0 { vec![168, 6] } else { vec![6] } {
                    let mut history = accept(&format!("/api/history?hours={h}&max_points=120"));
                    write!(history, "HTTP/1.1 200 OK\r\n\r\n{{\"hours\":{h}}}").unwrap()
                }
            }
        });
        for pass in 0..2 {
            assert!(matches!(next(), E::Snapshot(_)));
            assert!(matches!(next(), E::Status(State::Live)));
            let mut fast = false;
            let mut history = false;
            let mut offline = false;
            while !(fast && history && offline) {
                match next() {
                    E::Snapshot(_) => fast = true,
                    E::History(h) if h.hours == 168. => tx.send(C::SetHistoryHours(6)).unwrap(),
                    E::History(h) if h.hours == 6. => history = true,
                    E::Status(State::Reconnecting(_)) => offline = true,
                    _ => panic!("unexpected event on pass {pass}"),
                }
            }
        }
        server.join().unwrap();
    }
    #[test]
    fn resize_and_mouse() {
        use event::{MouseButton, MouseEvent, MouseEventKind};
        let mut a = fixture(DATA).unwrap();
        a.snap.paid.push(model::PaidPool::default());
        let (tx, _) = std::sync::mpsc::channel();
        for (w, h) in [(1, 1), (64, 23), (95, 25), (96, 26), (120, 36)] {
            screen(&mut a, w, h).unwrap();
        }
        let click = |r: ratatui::layout::Rect| {
            Event::Mouse(MouseEvent {
                kind: MouseEventKind::Down(MouseButton::Left),
                column: r.x,
                row: r.y,
                modifiers: KeyModifiers::NONE,
            })
        };
        a.input(click(a.pools[1].0), &tx);
        assert_eq!(a.pool, 1);
        a.input(click(a.tabs[3]), &tx);
        assert_eq!(a.tab, 3);
    }
    #[test]
    fn loopback_only() {
        for h in ["localhost", "127.0.0.1", "[::1]"] {
            assert!(client::address(&format!("http://{h}:8085")).unwrap().ip().is_loopback())
        }
        for h in
            ["localhost@evil", "127.0.0.2", "localhost/path", "[::]", "localhost.evil", "0.0.0.0", "localhost:80\r\n"]
        {
            assert!(client::address(&format!("http://{h}:8085")).is_none())
        }
    }
}
