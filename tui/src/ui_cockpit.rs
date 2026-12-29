use crate::{
    app::{pipelines, App},
    charts::*,
    fx::*,
    model::*,
    theme::*,
    widgets::*,
};
use ratatui::{prelude::*, widgets::Block};

pub fn draw(f: &mut Frame, app: &mut App) {
    let a = f.area();
    f.render_widget(Block::new().bg(BG), a);
    app.tabs.clear();
    app.pools.clear();
    app.panes = [Rect::default(); 2];
    if a.width < 64 || a.height < 23 {
        f.render_widget("Resize to 64 × 23", a);
        return;
    }
    header(f, row(a, 0), app);
    render_poll_beam(f, row(a, 1), app.snap.daemon.poll_in_flight == Some(true), app.motion.sec());
    let mut body = below(a, 2);
    body.height -= 2;
    let (runs, banner) = pipelines(&app.snap);
    let conflict = banner.starts_with("CONFLICT");
    match app.tab {
        1 => crate::ui_freepool::draw(f, body, app),
        2 => crate::ui_pipelines::draw(f, body, app),
        3 => crate::ui_calibration::draw(f, body, app),
        _ => {
            let [left, right] = split(f, body, 60, 9 + (body.height - 19) / 2);
            app.panes = [left, right];
            let [list, curve] = divide(f, left, false, if left.height < 14 { 4 } else { left.height / 2 });
            let area = section(f, list, "WEEKLY QUOTA HERO LIST", app.pane == 0);
            let count = usize::from(area.height / 3);
            let first = selected(&mut app.pool, app.snap.paid.len(), count);
            for (i, p) in app.snap.paid.iter().enumerate().skip(first).take(count) {
                let mut block = below(area, 3 * (i - first) as u16);
                block.height = 3;
                app.pools.push((block, i));
                quota(f, block, app, p, i == app.pool);
            }
            let horizon = match app.hours {
                168 => "7D",
                6 => "6H",
                _ => "24H",
            };
            let plot = section(f, curve, &format!("{horizon} BURN TRAJECTORY"), app.pane == 0);
            render_filled_burn_trajectory(f, plot, app);
            let [router, feed] =
                divide(f, right, false, if right.height < 14 { right.height - 4 } else { right.height / 2 });
            let area = section(f, router, "ROUTING CONDUIT", app.pane == 1);
            render_routing_conduit(f, area, app);
            let area = section(f, feed, &format!("UNIFIED PIPELINES · {banner}"), app.pane == 1);
            let items = runs
                .iter()
                .map(|r| {
                    let (label, color) = if r.hermes { ("[HERMES]", CYAN) } else { ("[HERDR] ", VIOLET) };
                    let (mark, c) = match r.status {
                        "RUNNING" => (braille_spinner(app.motion.sec()), CYAN),
                        "VERIFIED" => ('✓', EMERALD),
                        "FAILED" => ('✕', CORAL),
                        _ => (' ', MUTED),
                    };
                    let name = if r.hermes { r.role } else { r.repo };
                    [Line::from(vec![
                        label.fg(color),
                        format!(" {mark} {:10}", format!("[{}]", r.status)).fg(c),
                        format!(" {name:12.12} {}", r.amount).into(),
                    ])]
                })
                .collect();
            records(f, area, &mut app.right_scroll[0], items);
        }
    }
    f.render_widget(compute_routing_advice(&app.snap).fg(TEAL), row(a, a.height - 2));
    let footer = if let Some((msg, _)) = app.toast.as_ref().filter(|(_, until)| *until > std::time::Instant::now()) {
        msg.clone().fg(GOLD)
    } else if app.search_mode || !app.search.is_empty() {
        format!(" / {} ", app.search).bg(CYAN).fg(BG)
    } else {
        match a.width {
            0..=25 => "[Q] Quit  [X] BG/FX",
            26..=63 => "[Q] Quit  [X] BG/FX  [?] Help",
            64..=94 => " [X] BG/FX  [?] Help  [Ctrl+P] Palette  [Tab] Focus  [Q] Quit",
            _ => " [X] BG/FX   [?] Help   [Ctrl+P] Palette   [Tab] Focus   [Q] Quit   [T] Horizon   [R] Refresh",
        }.fg(MUTED)
    };
    f.render_widget(footer, row(a, a.height - 1));
    app.motion.shade(f, a, conflict || app.snap.locked());
    crate::overlays::draw(f, app);
}

fn header(f: &mut Frame, a: Rect, app: &mut App) {
    let mut end = a.width;
    for (i, name) in ["Cockpit", "FreePool", "Pipelines", "Calibration"].iter().enumerate().rev() {
        let label = if a.width >= 88 { format!(" [{}] {name}", i + 1) } else { format!(" [{}]", i + 1) };
        let width = label.len() as u16;
        end -= width;
        let hit = Rect::new(end, 0, width, 1);
        app.tabs.insert(0, hit);
        f.render_widget(if i == app.tab { label.bg(CYAN).fg(BG).bold() } else { label.fg(MUTED) }, hit);
    }
    let s = &app.snap;
    let status = match &app.state {
        ConnectionState::Live => {
            format!(" ● LIVE {:.0}s", s.daemon.age_s.unwrap_or_default() + app.received.elapsed().as_secs_f64())
                .fg(EMERALD)
        }
        ConnectionState::CachedOffline => " ◐ CACHED".fg(AMBER),
        ConnectionState::Reconnecting(_) => " ○ OFFLINE".fg(CORAL),
    };
    let tags = format!(" BIFROST :8080 · 9070 XT {} · HERMES · HERDR", gpu_label(s));
    let mut line = Line::from(vec!["◆ PROVIDER ROUTER ".fg(CYAN).bold(), " v3.1 ".bg(VIOLET).fg(BG), status]);
    if end >= 65 {
        line.push_span(tags.fg(MUTED));
    }
    f.render_widget(line, Rect::new(0, 0, end, 1));
}

fn quota(f: &mut Frame, a: Rect, app: &App, p: &PaidPool, active: bool) {
    if active {
        tint(f, a);
    }
    let color = provider_color(&p.pool);
    let mark = if active { "▸" } else { " " };
    let cached = if p.source.as_deref() == Some("cached") { " ~cached" } else { "" };
    let plan = p.plan.as_deref().unwrap_or_default();
    let plan_tag = if !plan.is_empty() && !p.name().to_lowercase().contains(&plan.to_lowercase()) {
        format!(" {plan}")
    } else {
        String::new()
    };
    let title = format!("{mark} {:.16}{plan_tag}{cached} ", p.name());
    let Some(b) = p.primary() else {
        f.render_widget(format!("{title} unavailable").fg(MUTED), row(a, 0));
        return;
    };
    let pace = app.snap.pace.get(&format!("{}|{}", p.pool, b.window));
    let status = pace.and_then(|m| m.pace_status.as_deref()).unwrap_or("—");
    let reset = |bucket: &Bucket| {
        let age = app.snap.daemon.age_s.unwrap_or_default()
            + if app.motion.fx_enabled { app.received.elapsed().as_secs_f64() } else { 0. };
        let remaining = app.snap.pace.get(&format!("{}|{}", p.pool, bucket.window))
            .and_then(|m| m.remaining_s).or_else(|| {
                Some((epoch(bucket.reset_utc.as_deref()?)? - epoch(app.snap.observed_utc.as_deref()?)?) as f64)
            });
        fmt_reset(remaining.map(|n| n - age))
    };
    let rst = reset(b);
    let unit = match b.window.as_str() {
        "weekly" => "WK",
        "monthly" => "MO",
        _ => "5H",
    };
    let pct = b.pct().unwrap_or_default();
    let motion = &app.motion;
    let value = motion.value(&p.pool, pct, false);
    let eq = p.eq().map(|n| {
        if (1e6..1e9).contains(&n) {
            format!(" {:.1}M eq", n / 1e6)
        } else {
            format!(" {} eq", fmt_tokens(&Value::from(n)))
        }
    }).unwrap_or_default();
    let number = if b.pct().is_some() { format!("{value:.0}% {unit} ") } else { format!("— {unit} ") };
    f.render_widget(
        Line::from(vec![title.fg(color), number.fg(color).bold(), pace_badge(status), format!(" {rst}{eq}").fg(TEXT)]),
        row(a, 0),
    );
    let phantom = |v: &Bucket| {
        v.phantom_pct.unwrap_or_else(|| (v.remaining_pct.unwrap_or_default() - v.pct().unwrap_or_default()).max(0.))
    };
    render_hue_bar(
        f,
        row(a, 1),
        motion.value(&p.pool, pct, true),
        color,
        pace.and_then(|m| m.window_elapsed_pct),
        phantom(b),
        status.eq_ignore_ascii_case("over"),
        pct <= 10.,
        motion.sec(),
        motion.on(),
    );
    let detail = inset(row(a, 2), 2);
    if let Some(v) = p.burst_5h() {
        let n = v.pct().unwrap_or_default();
        let label = if phantom(v) > 0. {
            format!("5H eff {n:.1}% · wk-cap")
        } else {
            format!("5H {n:.1}% · rst {}", reset(v))
        };
        f.render_widget(label.fg(EMERALD), detail);
        render_hue_bar(
            f,
            inset(detail, 25),
            motion.value(&format!("5h:{}", p.pool), n, true),
            EMERALD,
            None,
            phantom(v),
            false,
            false,
            motion.sec(),
            motion.on(),
        );
    } else {
        let text = if unit == "WK" {
            let cap = rows(&app.snap.calibration_matrix)
                .iter()
                .find(|v| text(&v["pool"]) == p.pool)
                .map(|v| fmt_tokens(&v["weekly_norm"]["cap_wk_eq"]))
                .unwrap_or_default();
            let kind = if p.buckets.iter().any(|b| b.window == "5h") { "5H stale" } else { "weekly-only" };
            if cap.is_empty() || cap == "–" { kind.into() } else { format!("{kind} · cap {cap} · optimal burn velocity") }
        } else {
            format!("{} · resets {rst}{cached}", b.window)
        };
        f.render_widget(text.fg(MUTED), detail);
    }
}
