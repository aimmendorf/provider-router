use crate::{
    client::{ClientCommand as Cmd, ClientEvent as Msg},
    model::*,
};
use crossterm::event::{Event, KeyCode as K, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind as M};
use ratatui::layout::{Position, Rect};
use std::{
    sync::mpsc::Sender,
    time::{Duration, Instant},
};
pub struct App {
    pub motion: crate::fx::MotionState,
    pub snap: Snapshot,
    pub history: HistoryResponse,
    pub state: ConnectionState,
    pub received: Instant,
    pub hours: u32,
    pub tab: usize,
    pub search: String,
    pub search_mode: bool,
    pub show_archived: bool,
    pub metric: usize,
    pub palette_open: bool,
    pub palette_query: String,
    pub palette_idx: usize,
    pub help_open: bool,
    pub pane: usize,
    pub panes: [Rect; 2],
    pub scroll: [usize; 4],
    pub right_scroll: [usize; 4],
    pub pool: usize,
    pub toast: Option<(String, Instant)>,
    pub tabs: Vec<Rect>,
    pub pools: Vec<(Rect, usize)>,
    pub quit: bool,
}
impl Default for App {
    fn default() -> Self {
        Self {
            snap: Snapshot::default(),
            history: HistoryResponse::default(),
            state: ConnectionState::Reconnecting("Connecting".into()),
            received: Instant::now(),
            motion: Default::default(),
            hours: 168,
            tab: 0,
            search: String::new(),
            search_mode: false,
            show_archived: false,
            metric: 0,
            palette_open: false,
            palette_query: String::new(),
            palette_idx: 0,
            help_open: false,
            pane: 0,
            panes: [Rect::default(); 2],
            scroll: [0; 4],
            right_scroll: [0; 4],
            pool: 0,
            toast: None,
            tabs: vec![],
            pools: vec![],
            quit: false,
        }
    }
}
impl App {
    pub fn notice(&mut self, msg: String) {
        self.toast = Some((msg, Instant::now() + Duration::from_secs(3)))
    }
    pub fn update(&mut self, m: Msg) {
        match m {
            Msg::Snapshot(s) => {
                let old = self.snap.paid.get(self.pool);
                self.pool = old.and_then(|p| s.paid.iter().position(|x| x.pool == p.pool)).unwrap_or(0);
                self.motion.ingest(&s);
                self.snap = *s;
                self.received = Instant::now();
            }
            Msg::Status(ConnectionState::Reconnecting(_)) if matches!(self.state, ConnectionState::CachedOffline) => {}
            Msg::Status(s) => self.state = s,
            Msg::History(h) => {
                if h.hours == self.hours as f64 || h.hours == 0. {
                    self.history = h
                }
            }
            Msg::ActionResult(Ok(s) | Err(s)) => self.notice(s),
        }
    }
    pub fn input(&mut self, event: Event, tx: &Sender<Cmd>) {
        let code = match event {
            Event::Key(k) if k.kind != KeyEventKind::Release => {
                if k.modifiers.contains(KeyModifiers::CONTROL) && matches!(k.code, K::Char('c' | 'C')) {
                    self.quit = true;
                    return;
                }
                if k.kind == KeyEventKind::Repeat && !matches!(k.code, K::Up | K::Down | K::Char('j' | 'k')) {
                    return;
                }
                if crate::overlays::handle(self, k, tx) {
                    return;
                }
                match k.code {
                    K::Char('L') => k.code,
                    K::Char(c) => K::Char(c.to_ascii_lowercase()),
                    other => other,
                }
            }
            Event::Mouse(_) if self.help_open || self.palette_open || self.search_mode => return,
            Event::Mouse(m) => match m.kind {
                M::ScrollUp => K::Up,
                M::ScrollDown => K::Down,
                M::Down(MouseButton::Left) => {
                    let pos = Position::new(m.column, m.row);
                    if let Some(i) = self.tabs.iter().position(|r| r.contains(pos)) {
                        self.switch_tab(i)
                    } else if let Some((_, i)) = self.pools.iter().find(|(r, _)| self.tab == 0 && r.contains(pos)) {
                        self.pane = 0;
                        self.motion.curve_reset = Instant::now();
                        self.pool = *i
                    } else if let Some(i) = self.panes.iter().position(|r| r.contains(pos)) {
                        self.pane = i
                    }
                    return;
                }
                _ => return,
            },
            _ => return,
        };
        self.shortcut(code, tx);
    }
    fn switch_tab(&mut self, tab: usize) {
        self.motion.tab_sweep = Some(Instant::now());
        self.tab = tab;
        self.pane = usize::from(tab == 3);
        if tab == 0 {
            self.search.clear();
        }
    }
    pub fn shortcut(&mut self, code: K, tx: &Sender<Cmd>) {
        let n = self.snap.paid.len().max(1);
        let split = self.tab != 0;
        let cmd = match code {
            K::Esc if !self.search.is_empty() => {
                self.search.clear();
                return;
            }
            K::Char('/') if self.tab == 0 => {
                self.notice("Filter is available on tabs 2–4".into());
                return;
            }
            K::Char('/') => {
                self.search_mode = true;
                return;
            }
            K::Char('a') => {
                self.show_archived = !self.show_archived;
                return;
            }
            K::Char('x') => {
                self.motion.bg_mode = self.motion.bg_mode.next();
                self.notice(format!("BG/FX · {:?}", self.motion.bg_mode));
                return;
            }
            K::Char('m') => {
                self.metric = (self.metric + 1) % 4;
                return;
            }
            K::Left | K::Right | K::Char('h' | 'l') if split => {
                self.pane = usize::from(matches!(code, K::Right | K::Char('l')));
                return;
            }
            K::Char(c @ ('b' | 'L')) => {
                let url = if c == 'b' { "http://127.0.0.1:8080" } else { "http://127.0.0.1:8090" };
                match crate::overlays::open_loopback_browser(url) {
                    Ok(()) => self.notice(format!("Opening {url}")),
                    Err(e) => self.notice(format!("Launch failed: {e}")),
                }
                return;
            }
            K::Up | K::Down | K::Char('j' | 'k') if self.tab != 0 => {
                let pos = if split && self.pane == 1 { &mut self.right_scroll } else { &mut self.scroll };
                let delta = if matches!(code, K::Up | K::Char('k')) { -1 } else { 1 };
                pos[self.tab] = pos[self.tab].saturating_add_signed(delta);
                return;
            }
            K::Esc | K::Char('q') => {
                self.quit = true;
                return;
            }
            K::Tab => {
                self.switch_tab((self.tab + 1) % 4);
                return;
            }
            K::Char(c @ '1'..='4') => {
                self.switch_tab(c as usize - '1' as usize);
                return;
            }
            K::Up | K::Char('k') => {
                self.motion.curve_reset = Instant::now();
                self.pool = (self.pool + n - 1) % n;
                return;
            }
            K::Down | K::Char('j') => {
                self.motion.curve_reset = Instant::now();
                self.pool = (self.pool + 1) % n;
                return;
            }
            K::Char('t') => {
                self.hours = match self.hours {
                    6 => 24,
                    24 => 168,
                    _ => 6,
                };
                self.history = HistoryResponse::default();
                Cmd::SetHistoryHours(self.hours)
            }
            K::Char('g') => Cmd::GamingLock(!self.snap.locked()),
            K::Char('r') => Cmd::Refresh,
            K::Char('u') => Cmd::UnloadModel(None),
            _ => return,
        };
        self.send(cmd, tx);
    }
    pub fn send(&mut self, cmd: Cmd, tx: &Sender<Cmd>) {
        if tx.send(cmd).is_err() {
            self.notice("Client unavailable".into())
        }
    }
}

pub struct Run<'a> {
    pub raw: &'a Value,
    pub hermes: bool,
    pub repo: &'a str,
    pub role: &'a str,
    pub time: &'a str,
    pub status: &'static str,
    pub amount: String,
}
fn base(s: &str) -> &str {
    s.trim_end_matches(['/', '\\']).rsplit(['/', '\\']).next().unwrap_or_default()
}
pub fn pipelines(s: &Snapshot) -> (Vec<Run<'_>>, String) {
    let mut feed = vec![];
    let mut active = [Vec::new(), Vec::new()];
    let mut unknown = false;
    for (i, source) in [&s.teammates, &s.herdr].into_iter().enumerate() {
        let hermes = i == 0;
        for p in rows(&source["active_projects"]) {
            active[i].push(base(text(p)))
        }
        let recent = source["recent_runs"].as_array().map_or_else(|| rows(&source["recent"]), Vec::as_slice);
        let mut seen = std::collections::HashSet::new();
        for (list, running) in [(rows(&source["active_runs"]), true), (recent, false)] {
            for v in list {
                let field = |k: &str| text(&v[k]);
                if !field("run_id").is_empty() && !seen.insert(field("run_id")) {
                    continue;
                }
                let repo = base(
                    ["project", "repo", "source_root"]
                        .into_iter()
                        .map(field)
                        .find(|x| !x.is_empty())
                        .unwrap_or_default(),
                );
                let state = v["display_status"].as_str().unwrap_or(field("status"));
                let status = if running || matches!(state, "running" | "building" | "testing" | "reviewing" | "active")
                {
                    if repo.is_empty() {
                        unknown = true
                    } else {
                        active[i].push(repo)
                    }
                    "RUNNING"
                } else {
                    match state {
                        "verified" | "succeeded" => "VERIFIED",
                        "failed" => "FAILED",
                        _ => "OPEN",
                    }
                };
                let amount = if hermes {
                    v["tokens_total"].as_f64().map(|_| crate::widgets::fmt_tokens(&v["tokens_total"]))
                } else {
                    v["net_lines"].as_i64().map(|n| format!("{n:+}L"))
                };
                feed.push(Run {
                    raw: v,
                    hermes,
                    repo,
                    role: if hermes { field("teammate") } else { field("phase") },
                    time: v["updated_utc"].as_str().unwrap_or(field("created_utc")),
                    status,
                    amount: amount.unwrap_or_else(|| "--".into()),
                });
            }
        }
    }
    feed.sort_by(|a, b| b.time.cmp(a.time));
    let conflict = active[0].iter().find(|r| !r.is_empty() && active[1].iter().any(|x| x.eq_ignore_ascii_case(r)));
    let running = s.teammates["totals"]["running"].as_u64().or_else(|| s.teammates["running"].as_u64());
    let known = feed.iter().filter(|r| r.hermes && r.status == "RUNNING" && !r.repo.is_empty()).count();
    let banner = if let Some(repo) = conflict {
        format!("CONFLICT: {repo}")
    } else if unknown || running.unwrap_or(0) > known as u64 {
        "Repo unknown".into()
    } else {
        "CLEAN".into()
    };
    (feed, banner)
}
