use crate::{
    app::{pipelines, App},
    model::*,
    theme::*,
    widgets::*,
};
use ratatui::{prelude::*, widgets::Block};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
fn row(a: Rect, i: u16) -> Rect {
    Rect::new(a.x, a.y.saturating_add(i), a.width, u16::from(i < a.height))
}
fn card(f: &mut Frame, a: Rect, title: &str, focus: bool) -> Rect {
    let b = card_block(title, focus);
    let inner = b.inner(a);
    f.render_widget(b, a);
    inner
}
fn status(label: &str, ok: bool) -> Span<'static> {
    pill(label, if ok { EMERALD } else { MUTED }, SURFACE_ALT)
}
fn ribbon(f: &mut Frame, a: Rect, app: &mut App, now: u64) {
    let s = &app.snap;
    let elapsed = app.received.elapsed();
    let age = elapsed.as_secs_f64();
    let (badge, next) = match app.state {
        ConnectionState::Live => {
            let dot = if elapsed.as_millis() % 1500 < 450 { "◉" } else { "●" };
            let poll = if s.daemon.poll_in_flight == Some(true) {
                "polling".into()
            } else {
                format!("next {:.0}s", (s.daemon.next_full_s.unwrap_or_default() - age).max(0.))
            };
            (pill(format!("{dot} LIVE {age:.0}s"), BG, EMERALD), poll)
        }
        ConnectionState::CachedOffline => (pill("◐ CACHED", BG, AMBER), String::new()),
        _ => (pill("○ OFFLINE", BG, CORAL), "retrying".into()),
    };
    f.render_widget(
        Line::from(vec![" ◆ PROVIDER ROUTER ".fg(CYAN).bold(), pill("v3", BG, VIOLET), "  ".into(), badge]),
        row(a, 0),
    );
    let clock = format!("{next}   {:02}:{:02}:{:02} UTC ", now / 3600 % 24, now / 60 % 60, now % 60);
    f.render_widget(Line::from(clock).right_aligned().fg(MUTED), row(a, 0));
    let gpu =
        if s.locked() { pill("GPU 503 LOCK", BG, CORAL) } else { status("GPU 9070 XT", gpu_state(s) != "OFFLINE") };
    f.render_widget(
        Line::from(vec![
            status("BIFROST :8080", s.online()),
            " ".into(),
            gpu,
            " ".into(),
            status("HERMES", s.teammates["available"] == true),
            " ".into(),
            status("HERDR", s.herdr["available"] == true),
        ]),
        row(a, 1),
    );
    let mut x = 0;
    app.tabs.clear();
    for (i, label) in ["[1] Cockpit", "[2] FreePool", "[3] Pipelines", "[4] Calibration"].iter().enumerate() {
        let r = Rect::new(x, 2, label.len() as u16 + 2, 1);
        app.tabs.push(r);
        x = r.right() + 1;
        f.render_widget(if i == app.tab { pill(*label, BG, CYAN) } else { pill(*label, MUTED, BG) }, r)
    }
}
fn paid(f: &mut Frame, a: Rect, app: &mut App, now: u64) {
    let a = card(f, a, "Paid Subscriptions & Pace", true);
    let s = &app.snap;
    if s.paid.is_empty() {
        f.render_widget(" Waiting for subscription telemetry".fg(MUTED), row(a, 0));
        return;
    }
    let step = if a.height >= 9 { 2 } else { 1 };
    let cap = (a.height / step) as usize;
    let first = (app.pool + 1).saturating_sub(cap);
    if step == 2 && s.paid.len() * 2 < a.height as usize {
        f.render_widget(
            Line::from(vec![
                "  █ Usable   ".fg(EMERALD),
                "▒ Capped   ".fg(VIOLET),
                "┃ Pace   ".fg(TEXT),
                "[T] 6h / 24h / 7d".fg(MUTED),
            ]),
            row(a, a.height - 1),
        )
    }
    for (i, p) in s.paid.iter().enumerate().skip(first).take(cap) {
        let y = a.y + (i - first) as u16 * step;
        let area = Rect::new(a.x, y, a.width, step);
        app.pools.push((area, i));
        let selected = i == app.pool;
        if selected {
            f.render_widget(Block::new().bg(SURFACE_ALT), area)
        }
        let b = p.primary();
        let w = b.map_or("", |b| b.window.as_str());
        let pace = s.pace.get(&format!("{}|{w}", p.pool));
        let pct = b.and_then(Bucket::pct);
        let secs = b.and_then(|b| epoch(b.reset_utc.as_deref()?)).map(|t| t as f64 - now as f64).or_else(|| {
            Some(pace?.remaining_s? - s.daemon.age_s.unwrap_or_default() - app.received.elapsed().as_secs_f64())
        });
        let reset = secs.map_or_else(
            || "--".into(),
            |v| {
                let m = v as u64 / 60;
                format!("{}h{:02}m", m / 60, m % 60)
            },
        );
        let badge = p.plan.as_deref().filter(|x| !x.is_empty()).or(p.source.as_deref()).unwrap_or("--");
        let eq = p.eq().map_or_else(|| "-- eq".into(), |v| format!("{:.1}k eq", v / 1000.));
        let prefix = if selected { "▸ ".fg(CYAN) } else { "  ".into() };
        let percent = pct.map_or_else(|| "--".into(), |v| format!("{v:.1}%"));
        let head = Line::from(vec![
            prefix,
            format!("{:<17.17}", p.name()).fg(TEXT).bold(),
            pill(format!("{badge:.9}"), VIOLET, SURFACE),
            format!(" {percent:>6} ").fg(health_color(pct.unwrap_or_default())),
            pace_badge(pace.and_then(|p| p.pace_status.as_deref()).unwrap_or("")),
        ]);
        let tail = format!(" {w:.7} {reset}  {eq}");
        let mut r = row(area, step - 1);
        let offset = if step == 1 { head.width() as u16 + 1 } else { 2 };
        f.render_widget(head, row(area, 0));
        r.x += offset;
        r.width = r.width.saturating_sub(offset);
        f.render_widget(Line::from(tail.clone()).fg(MUTED).right_aligned(), r);
        r.width = r.width.saturating_sub(tail.len() as u16 + 1);
        if let Some(b) = b {
            render_pace_bar(f, r, b, pace.and_then(|p| p.window_elapsed_pct))
        }
    }
}
fn gateway(f: &mut Frame, a: Rect, s: &Snapshot) {
    let a = card(f, a, "Gateway & Local GPU", false);
    let d = &s.gateway_deltas;
    let t = &d["inference_totals"];
    let num =
        |v: &Value| v.as_f64().map_or_else(|| "--".into(), |n| format!("{n:.1}").trim_end_matches(".0").to_string());
    let online = if s.online() { "ONLINE" } else { "OFFLINE" };
    let ok = num(&t["success"]);
    let control = num(&d["control_errors"]);
    let rates = format!(
        " {} req/m  {} tok/s  {} 429/m  {} err/m",
        num(&d["req_per_min"]),
        num(&d["tok_per_s"]),
        num(&d["rate_limit_429_per_min"]),
        num(&d["err_per_min"])
    );
    let aliases = Line::from(
        ["free-fast", "free-balanced", "free-structured"]
            .map(|k| status(k, !rows(&s.gateway["configured_routes"]["free_aliases"][k]).is_empty()))
            .to_vec(),
    );
    let gpu = s.gpu();
    let count = rows(&gpu["registered_models"]).len().max(rows(&gpu["configured_models"]).len());
    let state = match gpu_state(s) {
        "IDLE" => format!("IDLE 0/{count}"),
        "LOADED" => gpu["detail"].as_str().unwrap_or("LOADED").into(),
        other => other.into(),
    };
    let hints = if s.locked() { " [G] Unlock   [U] Unload" } else { " [G] Lock   [U] Unload" };
    let color = if s.locked() { CORAL } else { TEAL };
    if (6..9).contains(&a.height) {
        f.render_widget(format!(" Bifrost {online} │ Inference {ok} OK").fg(TEXT), row(a, 0));
        f.render_widget(format!(" Control probes {control} errors").fg(MUTED), row(a, 1));
        f.render_widget(rates.fg(CYAN), row(a, 2));
        f.render_widget(aliases, row(a, 3));
        f.render_widget(format!(" llama-swap {state}").fg(color), row(a, 4));
        f.render_widget(hints.fg(GOLD), row(a, 5));
        return;
    }
    if a.height < 9 {
        f.render_widget(
            format!(" Bifrost {online} │ Inference {ok} OK │ Control probes {control} errors").fg(TEXT),
            row(a, 0),
        );
        f.render_widget(rates.fg(CYAN), row(a, 1));
        f.render_widget(aliases, row(a, 2));
        f.render_widget(format!(" llama-swap {state:.36}  {hints}").fg(color), row(a, 3));
        return;
    }
    let tokens = format!(" Input {}  │  Output {}", num(&t["input_tokens"]), num(&t["output_tokens"]));
    let lines = [
        format!(" BIFROST :8080   {online}").fg(CYAN).bold(),
        format!(" Inference {ok} OK · Control {control} errors").fg(TEXT),
        tokens.fg(MUTED),
        rates.fg(CYAN),
        " Control probes: model=\"\"".fg(MUTED),
        " LLAMA-SWAP  /  GPU".fg(VIOLET).bold(),
        format!(" {state}").fg(color).bold(),
        hints.fg(GOLD),
    ];
    for (i, l) in lines.into_iter().enumerate() {
        let y = if i >= 5 { a.height - 8 + i as u16 } else { i as u16 };
        f.render_widget(l, row(a, y))
    }
    f.render_widget(aliases, row(a, 5));
}
fn pipeline_card(f: &mut Frame, a: Rect, s: &Snapshot) {
    let a = card(f, a, "Unified Pipelines", false);
    let (runs, banner) = pipelines(s);
    let color = if banner.starts_with("CONFLICT") {
        CORAL
    } else if banner.is_empty() {
        TEAL
    } else {
        AMBER
    };
    f.render_widget(pill(format!("One-Owner-Per-Repo  {banner}"), BG, color), row(a, 0));
    if runs.is_empty() {
        f.render_widget(" No recent runs".fg(MUTED), row(a, 1))
    }
    for (i, r) in runs.iter().take(a.height.saturating_sub(1) as usize).enumerate() {
        let tag = if r.hermes { "[HERMES]".fg(CYAN) } else { "[HERDR] ".fg(VIOLET) };
        let time = r.time.get(11..16).unwrap_or("--:--");
        let label = format!("{} {}", r.repo, r.role);
        let color = match r.status {
            "VERIFIED" => EMERALD,
            "RUNNING" => CYAN,
            "FAILED" => CORAL,
            _ => AMBER,
        };
        let n = (a.width as usize).saturating_sub(33);
        f.render_widget(
            Line::from(vec![
                tag,
                format!(" {:n$.n$}", label.trim()).fg(TEXT),
                pill(r.status, color, SURFACE_ALT),
                format!(" {:>7.7} {time}", r.amount).fg(MUTED),
            ]),
            row(a, i as u16 + 1),
        )
    }
}
pub fn draw(f: &mut Frame, app: &mut App) {
    let a = f.area();
    f.render_widget(Block::new().fg(TEXT).bg(BG), a);
    app.pools.clear();
    app.tabs.clear();
    if a.width < 64 || a.height < 23 {
        f.render_widget("Resize to 64x23 or larger · Q quit", a);
        return;
    }
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs();
    ribbon(f, a, app, now);
    let body = Rect::new(0, 3, a.width, a.height - 5);
    let wide = a.width >= 96;
    let keys = if wide {
        " [1-4] Tabs  [↑/↓] Pool  [T] Horizon(6h/24h/7d)  [G] GPU Lock  [U] Unload  [R] Refresh  [Q] Quit"
    } else {
        " [1-4] Tabs  [↑/↓] Pool  [T] Time  [G] Lock  [U] Unload  [R] Refresh  [Q] Quit"
    };
    let footer = row(a, a.height - 1);
    if let Some((msg, _)) = app.toast.as_ref().filter(|(_, end)| *end > Instant::now()) {
        f.render_widget(format!(" {msg}   │   [Q] Quit").fg(GOLD), footer)
    } else {
        f.render_widget(keys.fg(MUTED), footer)
    }
    if app.tab != 0 {
        f.render_widget(" Coming in WO-3B — press 1 for Cockpit".fg(CYAN), body);
        return;
    }
    use Constraint::Percentage as P;
    let [p, b, g, u] = if wide {
        let [l, r] = Layout::horizontal([P(58), P(42)]).areas(body);
        let [p, b] = Layout::vertical([P(55), P(45)]).areas(l);
        let [g, u] = Layout::vertical([P(48), P(52)]).areas(r);
        [p, b, g, u]
    } else {
        Layout::vertical([P(24), P(24), P(28), P(24)]).areas(body)
    };
    paid(f, p, app, now);
    let s = &app.snap;
    let pool = s.paid.get(app.pool);
    let h = match app.hours {
        6 => "6h",
        24 => "24h",
        _ => "7d",
    };
    let chart =
        card(f, b, &format!("Braille Burn Curve  [T] {h}  │  {:.24}", pool.map_or("--", PaidPool::name)), false);
    render_burn_chart(f, chart, &app.history, pool.map_or("", |p| p.pool.as_str()), app.hours);
    gateway(f, g, s);
    pipeline_card(f, u, s);
    f.render_widget(compute_routing_advice(s).fg(TEAL).bg(SURFACE_ALT), row(a, a.height - 2))
}
