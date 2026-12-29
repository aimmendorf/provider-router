use crate::{model::*, theme::*};
use ratatui::{
    prelude::*,
    widgets::{Axis, Chart, Dataset, GraphType},
};

pub fn render_pace_bar(f: &mut Frame, a: Rect, b: &Bucket, elapsed: Option<f64>) {
    let Some(p) = b.pct() else { return };
    let width = a.width as f64;
    let fill = p * width / 100.;
    let phantom = b.phantom_pct.unwrap_or_else(|| b.remaining_pct.unwrap_or(p) - p).max(0.);
    let tick = elapsed.map(|e| ((100. - e.clamp(0., 100.)) * (width - 1.) / 100.).round() as u16);
    let cells = (0..a.width)
        .map(|i| {
            let x = i as f64;
            if Some(i) == tick {
                "┃".white().bold()
            } else if x + 1. <= fill {
                "█".fg(health_color(p))
            } else if x + 0.5 <= fill {
                "▌".fg(health_color(p))
            } else if x + 0.5 <= fill + phantom * width / 100. {
                "▒".fg(VIOLET)
            } else {
                "░".fg(MUTED)
            }
        })
        .collect::<Vec<_>>();
    f.render_widget(Line::from(cells), a)
}
pub fn render_burn_chart(f: &mut Frame, a: Rect, h: &HistoryResponse, pool: &str, hours: u32) {
    if a.width < 16 || a.height < 2 {
        return;
    }
    let series = ["weekly", "monthly", "5h"].map(|w| {
        h.series
            .get(&format!("{pool}|{w}"))
            .into_iter()
            .flatten()
            .filter_map(|p| Some((epoch(p.ts_utc.as_deref()?)?, p.remaining_pct?.clamp(0., 100.))))
            .collect::<Vec<_>>()
    });
    let now = h
        .observed_utc
        .as_deref()
        .and_then(epoch)
        .or_else(|| series.iter().flatten().map(|p| p.0).max())
        .unwrap_or_default();
    let points = series.map(|s| s.into_iter().map(|(t, y)| ((t - now) as f64 / 3600., y)).collect::<Vec<_>>());
    let sets = points
        .iter()
        .enumerate()
        .filter(|(_, p)| p.len() >= 2)
        .map(|(i, p)| {
            Dataset::default()
                .marker(symbols::Marker::Braille)
                .graph_type(GraphType::Line)
                .style(if i == 2 { EMERALD } else { CYAN })
                .data(p)
        })
        .collect::<Vec<_>>();
    if sets.is_empty() {
        f.render_widget(Line::from(" Waiting for two quota samples").fg(MUTED), a);
        return;
    }
    let x = Axis::default()
        .bounds([-(hours as f64), 0.])
        .style(BORDER)
        .labels([format!("-{hours}h").fg(MUTED), "now".fg(MUTED)]);
    let mut y = Axis::default().bounds([0., 100.]).style(BORDER).labels(["0%".fg(MUTED), "100%".fg(MUTED)]);
    if a.height < 5 {
        y = Axis::default().bounds([0., 100.]).style(BORDER)
    }
    let chart = Chart::new(sets).y_axis(y).bg(SURFACE);
    f.render_widget(
        if a.height >= 5 { chart.x_axis(x) } else { chart.x_axis(Axis::default().bounds([-(hours as f64), 0.])) },
        a,
    )
}
pub fn gpu_state(s: &Snapshot) -> &'static str {
    if s.locked() {
        "503 LOCK"
    } else if !rows(&s.gpu()["loaded_models"]).is_empty() || s.gpu()["status"] == "loaded" {
        "LOADED"
    } else if s.gpu()["status"] == "idle" {
        "IDLE"
    } else {
        "OFFLINE"
    }
}
pub fn compute_routing_advice(s: &Snapshot) -> String {
    let pick = |critic: bool| {
        s.paid
            .iter()
            .filter_map(|p| {
                let name = format!("{} {}", p.pool, p.name()).to_lowercase();
                if name.contains("claude") != critic
                    || matches!(p.source.as_deref(), Some("unavailable" | "cached" | "log"))
                {
                    return None;
                }
                let b = p.primary()?;
                let pct = b.pct()?;
                if pct <= 0. {
                    return None;
                }
                let label = if name.contains("codex") {
                    "Codex"
                } else if name.contains("agy") && critic {
                    "AGY Claude"
                } else {
                    p.name()
                };
                let plan =
                    p.plan.as_deref().filter(|x| !x.is_empty()).map(|x| format!(" ({x:.10})")).unwrap_or_default();
                let window = match b.window.as_str() {
                    "weekly" => "wk",
                    "monthly" => "mo",
                    other => other,
                };
                Some((pct, format!("{label:.15}{plan} {pct}% {window:.5}")))
            })
            .max_by(|a, b| a.0.total_cmp(&b.0))
            .map_or_else(|| "--".into(), |p| p.1)
    };
    let route = &s.gateway["configured_routes"]["free_aliases"]["free-structured"];
    let free = if s.online() && !rows(route).is_empty() {
        if text(&route[0]).to_lowercase().contains("qwen") {
            " · Free Qwen [S]"
        } else {
            " · Free [S]"
        }
    } else {
        ""
    };
    format!(" BUILD: {} │ CRITIC: {}{} │ GPU: {}", pick(false), pick(true), free, gpu_state(s))
}
#[test]
fn advice() {
    let mut s:Snapshot=serde_json::from_str(r#"{"gateway":{"status":"online","configured_routes":{"free_aliases":{"free-structured":["x/qwen"]}}},"paid":{"codex":{"buckets":{"weekly":{"remaining_pct":95}}},"agy:Claude":{"buckets":{"5h":{"remaining_pct":0}}}}}"#).unwrap();
    let a = compute_routing_advice(&s);
    assert!(a.contains("Codex 95% wk") && a.contains("Free Qwen") && !a.contains("Claude"));
    s.gateway = Value::Null;
    assert!(!compute_routing_advice(&s).contains("Free"));
}
