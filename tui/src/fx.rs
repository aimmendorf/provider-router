use crate::{app::App, model::*, theme::*};
use ratatui::prelude::*;
use std::{
    collections::{HashMap, VecDeque},
    time::Instant,
};

#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub enum BgMode {
    #[default]
    ContourDrift,
    HorizonFlow,
    TelemetryGrid,
    Off,
}
impl BgMode {
    pub fn next(self) -> Self {
        match self {
            Self::ContourDrift => Self::HorizonFlow,
            Self::HorizonFlow => Self::TelemetryGrid,
            Self::TelemetryGrid => Self::Off,
            Self::Off => Self::ContourDrift,
        }
    }
}

pub struct MotionState {
    pub fx_enabled: bool,
    pub bg_mode: BgMode,
    pub started: Instant,
    pub tab_sweep: Option<Instant>,
    pub sse_ripple: Option<Instant>,
    pub curve_reset: Instant,
    pub bar_anim: HashMap<String, f64>,
    pub num_anim: HashMap<String, f64>,
    pub tok_history: VecDeque<f64>,
    pub ttl_track: Option<(String, u64, Instant)>,
    last: Instant,
}
impl Default for MotionState {
    fn default() -> Self {
        let now = Instant::now();
        Self {
            fx_enabled: false,
            bg_mode: BgMode::default(),
            started: now,
            tab_sweep: None,
            sse_ripple: None,
            curve_reset: now,
            bar_anim: HashMap::new(),
            num_anim: HashMap::new(),
            tok_history: VecDeque::new(),
            ttl_track: None,
            last: now,
        }
    }
}
impl MotionState {
    pub fn on(&self) -> bool {
        self.fx_enabled && self.bg_mode != BgMode::Off
    }
    pub fn sec(&self) -> f64 {
        if self.on() {
            self.started.elapsed().as_secs_f64()
        } else {
            0.
        }
    }
    pub fn ingest(&mut self, s: &Snapshot) {
        let now = Instant::now();
        self.sse_ripple = Some(now);
        if let Some(rate) = s.gateway_deltas["tok_per_s"].as_f64() {
            self.tok_history.push_back(rate);
            if self.tok_history.len() > 48 {
                self.tok_history.pop_front();
            }
        }
        let detail = text(&s.llama_swap["detail"]);
        self.ttl_track = detail
            .split_once("TTL ")
            .and_then(|(name, rest)| Some((name.to_owned(), rest.split_once('s')?.0.parse().ok()?, now)));
    }
    pub fn value(&self, key: &str, target: f64, bar: bool) -> f64 {
        let map = if bar { &self.bar_anim } else { &self.num_anim };
        if self.on() {
            map.get(key).copied().unwrap_or(0.)
        } else {
            target
        }
    }
    pub fn shade(&self, f: &mut Frame, area: Rect, alert: bool) {
        if !self.on() {
            return;
        }
        let age = self.sse_ripple.map(|t| t.elapsed().as_secs_f64());
        let burst = self.tok_history.back().copied().unwrap_or_default() / 100.;
        apply_ambient_background(f.buffer_mut(), area, self.bg_mode, self.sec(), alert, burst, age);
        let (start, duration) = self.tab_sweep.map_or((self.started, 300.), |t| (t, 120.));
        apply_coalesce_sweep(f.buffer_mut(), area, start.elapsed().as_secs_f64() * 1000., duration);
    }
}
impl App {
    pub fn tick(&mut self) {
        let m = &mut self.motion;
        let dt = m.last.elapsed().as_secs_f64().min(0.08);
        m.last = Instant::now();
        let alpha = if m.on() { 1. - (-10. * dt).exp() } else { 1. };
        let ease = |map: &mut HashMap<String, f64>, key: &str, target: f64| {
            let n = map.entry(key.to_owned()).or_default();
            *n += (target - *n) * alpha;
        };
        for p in &self.snap.paid {
            if let Some(n) = p.primary().and_then(|b| b.pct()) {
                ease(&mut m.bar_anim, &p.pool, n);
                ease(&mut m.num_anim, &p.pool, n);
            }
            if let Some(n) = p.burst_5h().and_then(|b| b.pct()) {
                ease(&mut m.bar_anim, &format!("5h:{}", p.pool), n);
            }
        }
        let key = ["eq", "tot", "io", "out"][self.metric];
        for bill in rows(&self.snap.subscription_rollups) {
            let id = text(&bill["title"]);
            let cap = bill["cap_wk"][key].as_f64().unwrap_or_default();
            let usable = bill["usable_now"][key].as_f64().unwrap_or_default();
            ease(&mut m.num_anim, id, cap);
            ease(&mut m.bar_anim, id, usable);
        }
    }
}

pub fn apply_ambient_background(
    buf: &mut Buffer,
    area: Rect,
    mode: BgMode,
    sec: f64,
    alert: bool,
    burst: f64,
    ripple_age: Option<f64>,
) {
    if mode == BgMode::Off {
        return;
    }
    let (w, h) = (area.width as f64, area.height as f64 * 2.);
    for pos in area.positions() {
        let cell = &mut buf[pos];
        if cell.bg != BG || cell.symbol() != " " || cell.fg != Color::Reset {
            continue;
        }
        let x = (pos.x - area.x) as f64;
        let y = (pos.y - area.y) as f64 * 2.;
        let radius = (x - w / 2.).hypot(y - h / 2.);
        let ring = ripple_age.is_some_and(|t| t < 0.85 && (radius - t * w.hypot(h) / 1.7).abs() < 0.55);
        let phase = (x * 0.13 + sec * 0.4).sin() + (y * 0.16 - sec * 0.2).cos();
        let idx = ((x + y + sec) as usize) % 3;
        let glyph = if ring {
            '∘'
        } else {
            match mode {
                BgMode::ContourDrift if (phase * 3.).fract().abs() < 0.075 => ['·', '⠁', '∶'][idx],
                BgMode::HorizonFlow if (x + y.sin() * 38. - sec * 4.).rem_euclid(23.) < 1. => ['⠒', '⠂', '⠄'][idx],
                BgMode::TelemetryGrid if pos.y % 5 == 0 && (x - sec).rem_euclid(8.) < 1. => {
                    if idx == 0 {
                        '┼'
                    } else {
                        '·'
                    }
                }
                _ => continue,
            }
        };
        let t = if ring { 1. } else { (phase + 2.) / 5. + burst.clamp(0., 1.) * 0.2 };
        let color = if ring {
            mix_rgb(TEAL, CYAN, 0.5)
        } else {
            mix_rgb(Color::Rgb(24, 46, 68), Color::Rgb(50, 94, 128), t)
        };
        cell.set_char(glyph).set_fg(if alert { mix_rgb(color, Color::Rgb(115, 38, 58), 0.65) } else { color });
    }
}

pub fn apply_coalesce_sweep(buf: &mut Buffer, area: Rect, elapsed_ms: f64, dur_ms: f64) {
    if elapsed_ms >= dur_ms {
        return;
    }
    let edge = (area.width as f64 + 6.) * elapsed_ms / dur_ms;
    for pos in area.positions() {
        let d = (pos.x - area.x) as f64 - edge;
        let c = &mut buf[pos];
        if d > -6. && c.symbol() != " " {
            c.set_fg(mix_rgb(BG, c.fg, (-d / 6.).clamp(0.18, 1.)));
        } else if d.abs() < 1. && c.symbol() == " " && c.bg == BG && c.fg == Color::Reset {
            c.set_symbol("⠿").set_fg(HAIRLINE);
        }
    }
}

pub fn render_poll_beam(f: &mut Frame, area: Rect, busy: bool, sec: f64) {
    for pos in area.positions() {
        let d = (pos.x as f64 - sec * 45.).rem_euclid(area.width as f64);
        let t = if busy { (1. - d / 18.).max(0.) } else { 0. };
        f.buffer_mut()[pos].set_symbol("─").set_fg(mix_rgb(HAIRLINE, CYAN, t));
    }
}

#[allow(clippy::too_many_arguments)]
pub fn render_hue_bar(
    f: &mut Frame,
    area: Rect,
    pct: f64,
    fg: Color,
    pace_tick: Option<f64>,
    phantom_pct: f64,
    over_pace: bool,
    crit: bool,
    sec: f64,
    fx_on: bool,
) {
    let width = area.width as f64;
    let fill = pct.clamp(0., 100.) * width / 100.;
    let tick = pace_tick.map(|t| ((100. - t.clamp(0., 100.)) * (width - 1.) / 100.).round());
    for pos in area.positions() {
        let i = (pos.x - area.x) as f64;
        let wave = (sec * 3. + i * 0.3).sin();
        let (symbol, color) = if tick == Some(i) {
            ("┃", Color::White)
        } else if fill - i >= 0.5 {
            let color =
                if crit { mix_rgb(CORAL, BG, if fx_on { 0.15 + 0.14 * (sec * 3.).sin() } else { 0. }) } else { fg };
            let symbol = if fill - i < 1. {
                "▌"
            } else if fx_on && over_pace && wave > 0.93 {
                "▓"
            } else {
                "█"
            };
            (symbol, color)
        } else if i < fill + phantom_pct * width / 100. && phantom_pct > 0. {
            ("▒", mix_rgb(VIOLET, BG, if fx_on { 0.25 + wave * 0.2 } else { 0. }))
        } else {
            ("░", hue_track(fg))
        };
        let c = &mut f.buffer_mut()[pos];
        c.set_symbol(symbol).set_fg(color);
        if symbol == "┃" {
            c.set_style(Style::new().bold());
        }
    }
}

pub fn braille_spinner(sec: f64) -> char {
    ['⣾', '⣽', '⣻', '⢿', '⡿', '⣟', '⣯', '⣷'][(sec * 10.) as usize % 8]
}
