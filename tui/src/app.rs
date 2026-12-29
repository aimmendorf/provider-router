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
    pub snap: Snapshot,
    pub history: HistoryResponse,
    pub state: ConnectionState,
    pub received: Instant,
    pub hours: u32,
    pub tab: usize,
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
            hours: 24,
            tab: 0,
            pool: 0,
            toast: None,
            tabs: vec![],
            pools: vec![],
            quit: false,
        }
    }
}
impl App {
    fn notice(&mut self, msg: String) {
        self.toast = Some((msg, Instant::now() + Duration::from_secs(3)))
    }
    pub fn update(&mut self, m: Msg) {
        match m {
            Msg::Snapshot(s) => {
                let old = self.snap.paid.get(self.pool);
                self.pool = old.and_then(|p| s.paid.iter().position(|x| x.pool == p.pool)).unwrap_or(0);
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
                match k.code {
                    K::Char(c) => K::Char(c.to_ascii_lowercase()),
                    other => other,
                }
            }
            Event::Mouse(m) => match m.kind {
                M::ScrollUp => K::Up,
                M::ScrollDown => K::Down,
                M::Down(MouseButton::Left) => {
                    let pos = Position::new(m.column, m.row);
                    if let Some(i) = self.tabs.iter().position(|r| r.contains(pos)) {
                        self.tab = i
                    } else if let Some((_, i)) = self.pools.iter().find(|(r, _)| r.contains(pos)) {
                        self.pool = *i
                    }
                    return;
                }
                _ => return,
            },
            _ => return,
        };
        let n = self.snap.paid.len().max(1);
        let cmd = match code {
            K::Esc | K::Char('q') => {
                self.quit = true;
                return;
            }
            K::Tab => {
                self.tab = (self.tab + 1) % 4;
                return;
            }
            K::Char(c @ '1'..='4') => {
                self.tab = c as usize - '1' as usize;
                return;
            }
            K::Up | K::Char('k') => {
                self.pool = (self.pool + n - 1) % n;
                return;
            }
            K::Down | K::Char('j') => {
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
        if tx.send(cmd).is_err() {
            self.notice("Client unavailable".into())
        }
    }
}

pub struct Run<'a> {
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
        for (list, running) in [(recent, false), (rows(&source["active_runs"]), true)] {
            for v in list {
                let field = |k: &str| text(&v[k]);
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
                if !field("run_id").is_empty() && !seen.insert(field("run_id")) {
                    continue;
                }
                let amount = if hermes {
                    v["tokens_total"].as_i64().map(|n| format!("{n}t"))
                } else {
                    v["net_lines"].as_i64().map(|n| format!("{n:+}L"))
                };
                feed.push(Run {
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
    let banner = if let Some(repo) = conflict {
        format!("CONFLICT: {repo}")
    } else if unknown || s.teammates["running"].as_u64().unwrap_or(0) > 0 {
        "Repo unknown".into()
    } else {
        "".into()
    };
    (feed, banner)
}
