use crate::{
    app::{App, Run},
    fx::*,
    model::*,
    theme::*,
    widgets::*,
};
use ratatui::prelude::*;

fn pulse(sec: f64) -> Color {
    mix_rgb(CYAN, TEXT, 0.5 + 0.45 * (sec * 5.).sin())
}

// Coordinates are in half-columns and quarter-rows, measured from the bottom.
fn dot(f: &mut Frame, a: Rect, x: u16, y: u16, color: Color) {
    if x / 2 >= a.width || y / 4 >= a.height {
        return;
    }
    let c = &mut f.buffer_mut()[(a.x + x / 2, a.bottom() - 1 - y / 4)];
    let prior = c.symbol().chars().next().unwrap_or(' ') as u32;
    let mask = [[64, 4, 2, 1], [128, 32, 16, 8]][x as usize % 2][y as usize % 4];
    let code = if (0x2800..0x2900).contains(&prior) { prior } else { 0x2800 };
    c.set_char(char::from_u32(code | mask).unwrap()).set_fg(color);
}

pub fn render_filled_burn_trajectory(f: &mut Frame, a: Rect, app: &App) {
    let Some(p) = app.snap.paid.get(app.pool) else { return };
    let Some(b) = p.primary() else { return };
    if a.height < 2 || a.width < 10 {
        return;
    }
    let mut plot = inset(a, 5);
    plot.height -= 1;
    let horizon = if app.hours == 168 { "7d".into() } else { format!("{}h", app.hours) };
    f.render_widget("100%".fg(MUTED), row(a, 0));
    f.render_widget(
        Line::from(format!("  0% -{horizon}{:>width$}", "now", width = a.width as usize - 6 - horizon.len())).fg(MUTED),
        row(a, a.height - 1),
    );
    let end = app
        .history
        .observed_utc
        .as_deref()
        .and_then(epoch)
        .or_else(|| app.snap.observed_utc.as_deref().and_then(epoch))
        .or_else(|| app.history.series.values().flatten().filter_map(|v| epoch(v.ts_utc.as_deref()?)).max());
    let Some(end) = end else { return };
    let span = app.hours as f64 * 3600.;
    let w = plot.width * 2 - 1;
    let h = plot.height * 4 - 1;
    let reveal = if app.motion.on() { (app.motion.curve_reset.elapsed().as_secs_f64() * 2.5).min(1.) } else { 1. };
    let mut tip = None;
    for bucket in std::iter::once(b).chain(p.burst_5h()) {
        let main = bucket.window == b.window;
        let Some(series) = app.history.series.get(&format!("{}|{}", p.pool, bucket.window)) else { continue };
        let mut pts: Vec<_> = series
            .iter()
            .filter_map(|v| {
                let age = (end - epoch(v.ts_utc.as_deref()?)?) as f64;
                if !(0.0..=span).contains(&age) {
                    return None;
                }
                Some((
                    ((1. - age / span) * w as f64).round() as u16,
                    (v.remaining_pct?.clamp(0., 100.) * h as f64 / 100.).round() as u16,
                ))
            })
            .collect();
        pts.sort_by_key(|p| p.0);
        for (i, &(x, y)) in pts.iter().enumerate() {
            let (u, v) = pts[i.saturating_sub(1)];
            let n = (x - u).max(y.abs_diff(v)).max(1);
            for j in 0..=n {
                let t = j as f64 / n as f64;
                let xx = (u as f64 + (x - u) as f64 * t).round() as u16;
                let yy = (v as f64 + (y as f64 - v as f64) * t).round() as u16;
                if xx as f64 > reveal * w as f64 {
                    break;
                }
                if main {
                    for k in (0..yy / 4).rev() {
                        let shade = mix_rgb(Color::Rgb(9, 36, 43), CYAN, 0.48 * k as f64 / plot.height as f64);
                        dot(f, plot, xx, k * 4 + (xx + k) % 4, shade);
                    }
                    tip = Some((plot.x + xx / 2, plot.bottom() - 1 - yy / 4));
                }
                dot(f, plot, xx, yy, if main { CYAN } else { EMERALD });
            }
        }
    }
    if let Some(pos) = tip {
        f.buffer_mut()[pos].set_char('◉').set_fg(pulse(app.motion.sec()));
    }
}

pub fn gpu_label(s: &Snapshot) -> &str {
    if gpu_state(s) == "LOADED" {
        if let Some(m) = s.gpu()["loaded_models"][0].as_str() {
            return m;
        }
    }
    gpu_state(s)
}
fn compact(v: &Value) -> String {
    let Some(n) = v.as_f64() else { return "—".into() };
    for (scale, suffix) in [(1e9, "B"), (1e6, "M"), (1e3, "k")] {
        if n >= scale {
            return format!("{:.2}{suffix}", n / scale);
        }
    }
    n.to_string()
}
pub fn render_routing_conduit(f: &mut Frame, a: Rect, app: &App) {
    let s = &app.snap;
    let m = &app.motion;
    let sec = m.sec();
    let traffic = s.gateway_deltas["tok_per_s"].as_f64().unwrap_or_default() > 0.;
    let link = |active: bool| {
        if active && m.on() {
            ["━▸─", "─━▸", "──▸"][(sec * 6.) as usize % 3]
        } else {
            "──▸"
        }
    };
    let count = rows(&s.free).iter().filter(|v| v["archived"] != true).count();
    let (route, indent) = if a.width < 43 {
        (format!("AGENTS{}BIFROST{}FREE-POOL ({count})", link(traffic), link(traffic && s.online())), "      ")
    } else {
        (format!("AGENTS {} BIFROST :8080 {} FREE-POOL ({count})", link(traffic), link(traffic && s.online())), "             ")
    };
    f.render_widget(route.fg(if s.online() { CYAN } else { MUTED }), row(a, 0));
    let gpu_hot = !matches!(gpu_state(s), "IDLE" | "OFFLINE" | "503 LOCK");
    let branch = if s.locked() { "╌ ✕ ╌" } else { link(gpu_hot) };
    f.render_widget(
        format!("{indent}╰{branch} RX 9070 XT · {}", gpu_label(s)).fg(if s.locked() { CORAL } else { EMERALD }),
        row(a, 1),
    );
    let totals = s.gateway_deltas.get("inference_totals")
        .unwrap_or(&s.gateway["inference_totals"]);
    let label = if a.width < 42 { "Inf" } else { "Inference" };
    f.render_widget(
        format!(
            "{label} {} OK · In {} / Out {}",
            compact(&totals["success"]),
            compact(&totals["input_tokens"]),
            compact(&totals["output_tokens"])
        ),
        row(a, 2),
    );
    let mut rest = below(a, 3);
    if let Some((_, ttl, start)) = &m.ttl_track {
        let age = if m.fx_enabled { start.elapsed().as_secs_f64() } else { 0. };
        let left = (*ttl as f64 - age).max(0.);
        f.render_widget(format!("TTL {:.0}s", left.ceil()).fg(TEAL), row(rest, 0));
        render_hue_bar(
            f,
            inset(row(rest, 0), 12),
            left * 100. / (*ttl).max(1) as f64,
            TEAL,
            None,
            0.,
            false,
            false,
            sec,
            m.on(),
        );
        rest = below(rest, 1);
    }
    render_dot_waveform(f, rest, app);
}
fn render_dot_waveform(f: &mut Frame, a: Rect, app: &App) {
    let samples = &app.motion.tok_history;
    if a.is_empty() || samples.is_empty() {
        return;
    }
    let max = samples.iter().copied().fold(1., f64::max);
    for (i, v) in samples.iter().rev().enumerate() {
        let x = (a.width * 2 - 1).saturating_sub(i as u16 * 2);
        let y = (v / max * (a.height * 4 - 1) as f64) as u16;
        for k in (0..y).step_by(4) {
            dot(f, a, x, k, hue_track(TEAL));
        }
        dot(f, a, x, y, TEAL);
        if x < 2 {
            break;
        }
    }
    f.render_widget(format!("{:.1} tok/s", samples.back().unwrap()).fg(TEAL), row(a, 0));
}

pub fn tier(v: &Value) -> (&str, char, Color) {
    match v["eval_tier"].as_str().or(v["tier"].as_str()).unwrap_or_default().to_ascii_uppercase().as_str() {
        "S" => ("S", '★', GOLD),
        "A" => ("A", '◆', EMERALD),
        "B" => ("B", '●', CYAN),
        "DROP" => ("Drop", '×', CORAL),
        _ => ("—", '·', MUTED),
    }
}
pub fn render_pareto_frontier(f: &mut Frame, a: Rect, models: &[&Value], selected: usize, sec: f64) {
    if a.height < 2 || a.width < 10 {
        return;
    }
    let mut plot = inset(a, 6);
    plot.height -= 1;
    plot.width -= 1;
    let mut points: Vec<_> = models
        .iter()
        .enumerate()
        .filter_map(|(i, v)| Some((v["tok_per_s"].as_f64()?.max(0.), v["eval_cap_pct"].as_f64()?.clamp(0., 100.), i)))
        .collect();
    points.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.total_cmp(&a.1)));
    let max = points.first().map_or(1., |p| p.0.max(1.));
    let pos = |x: f64, y: f64| {
        ((x / max * (plot.width - 1) as f64).round() as u16, (y / 100. * (plot.height - 1) as f64).round() as u16)
    };
    let mut prev = None;
    let mut best = -1.;
    for &(x, y, _) in &points {
        if y <= best {
            continue;
        }
        best = y;
        let (u, v) = pos(x, y);
        if let Some((r, s)) = prev {
            for k in u..r {
                dot(f, plot, 2 * k, 1 + 4 * v - 4 * (v - s) * (k - u) / (r - u), CYAN);
            }
        }
        prev = Some((u, v));
    }
    f.render_widget("100%".fg(MUTED), row(a, 0));
    f.render_widget("CAP %".fg(MUTED), row(a, plot.height / 2));
    points.sort_by_key(|p| p.2 == selected);
    for (x, y, i) in points {
        let (u, v) = pos(x, y);
        let (_, mark, c) = tier(models[i]);
        let cell = (plot.x + u, plot.bottom() - 1 - v);
        if i == selected {
            f.buffer_mut()[cell].set_char('◎').set_fg(pulse(sec));
            f.buffer_mut()[(cell.0 + 1, cell.1)].set_char(mark).set_fg(c);
            f.render_widget(
                format!("  0%  ◎ {} · {y:.0}% · {x:.1} tok/s   → {max:.0} tok/s", text(&models[i]["model"])).fg(c),
                row(a, a.height - 1),
            );
        } else {
            f.buffer_mut()[cell].set_char(mark).set_fg(c);
        }
    }
}

pub fn render_dual_activity_waveform(f: &mut Frame, a: Rect, runs: &[Run<'_>], sec: f64) {
    if a.height < 3 || a.width < 2 {
        return;
    }
    let mid = a.height / 2;
    f.render_widget("─".repeat(a.width as usize).fg(HAIRLINE), row(a, mid));
    let end = runs.iter().filter_map(|r| epoch(r.time)).max();
    for hermes in [true, false] {
        let mut bins = vec![0u16; a.width as usize];
        for r in runs.iter().filter(|r| r.hermes == hermes) {
            let age = match (end, epoch(r.time)) {
                (Some(t), Some(v)) => t - v,
                _ if r.status == "RUNNING" => 0,
                _ => continue,
            };
            if age <= 86400 {
                bins[((1. - age as f64 / 86400.) * (a.width - 1) as f64) as usize] += 1;
            }
        }
        let max = (*bins.iter().max().unwrap()).max(1);
        let plot = if hermes { Rect { height: mid, ..a } } else { below(a, mid + 1) };
        for (i, n) in bins.into_iter().enumerate() {
            let h = plot.height * 4;
            for j in 0..(h as f64 * n as f64 / max as f64).ceil() as u16 {
                dot(
                    f,
                    plot,
                    i as u16 * 2 + j % 2,
                    if hermes { j } else { h - 1 - j },
                    if hermes { CYAN } else { VIOLET },
                );
            }
        }
    }
    f.buffer_mut()[(a.right() - 1, a.y + mid)].set_char('◉').set_fg(pulse(sec));
}

pub fn render_nnls_cost_inspector(f: &mut Frame, a: Rect, v: &Value, sec: f64) {
    if a.is_empty() {
        return;
    }
    let model = &v["cost_model"];
    let costs = &model["pct_per_1m"];
    let base = costs["in"].as_f64().filter(|x| *x > 0.);
    let channels = [
        ("Input", "in", CYAN, 1.),
        ("Cache Read", "cache_read", EMERALD, 0.25),
        ("Output", "out", AMBER, 4.),
        ("Reasoning", "reasoning", CORAL, 4.),
    ];
    let weights = channels.map(|(name, key, c, default)| {
        let value = model["ratios_vs_in"][key].as_f64().or_else(|| Some(costs[key].as_f64()? / base?));
        (name, c, value.unwrap_or(default), if value.is_some() { "" } else { "est" })
    });
    let max = weights.iter().map(|w| w.2).fold(1., f64::max);
    let cols = if a.height < 5 { 2 } else { 1 };
    let width = a.width / cols;
    for (i, (name, c, n, est)) in weights.into_iter().enumerate() {
        let mut line = inset(row(a, i as u16 / cols), i as u16 % cols * width);
        line.width = width;
        f.render_widget(format!("{name:<10} {n:5.2}x {est}").fg(c), line);
        render_hue_bar(f, inset(line, 22), 100. * n / max, c, None, 0., false, false, sec, false);
    }
    let mut graph = below(a, 4 / cols);
    if graph.is_empty() {
        return;
    }
    graph.height -= 1;
    // The daemon publishes R², not sample pairs. Label the schematic explicitly.
    if model["r2"].is_number() && !graph.is_empty() {
        let pairs: Vec<_> = model["samples"].as_array().into_iter().flatten()
            .filter_map(|p| Some((p["actual"].as_f64()?, p["predicted"].as_f64()?))).collect();
        let scale = pairs.iter().fold(f64::EPSILON, |m, &(x,y)| m.max(x).max(y));
        let w = f64::from(graph.width) * 2. - 1.;
        let h = f64::from(graph.height) * 4. - 1.;
        for x in 0..graph.width {
            dot(f, graph, x * 2, (h * f64::from(x) * 2. / w) as u16, pulse(sec));
        }
        let title = if pairs.is_empty() { "Ideal fit · no samples" } else { "Actual vs predicted" };
        for (x,y) in pairs {
            dot(f, graph, (w * (x / scale)) as u16, (h * (y / scale)) as u16, TEAL);
        }
        f.render_widget(title.fg(MUTED), row(graph, 0));
    }
    f.render_widget(
        format!(
            "R² {} · Cache Hit {}% · IQR {}%",
            scalar(&model["r2"]),
            decimal(&v["cache_hit_pct"]),
            decimal(&v["iqr_pct"])
        )
        .fg(CYAN),
        row(a, a.height - 1),
    );
}
