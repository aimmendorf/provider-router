use crate::{model::*, theme::*};
use ratatui::prelude::*;

pub fn row(a: Rect, n: u16) -> Rect {
    Rect::new(a.x, a.y + n.min(a.height), a.width, u16::from(n < a.height))
}
pub fn below(a: Rect, n: u16) -> Rect {
    Rect::new(a.x, a.y + n.min(a.height), a.width, a.height.saturating_sub(n))
}
pub fn inset(a: Rect, n: u16) -> Rect {
    Rect::new(a.x + n.min(a.width), a.y, a.width.saturating_sub(n), a.height)
}
pub fn divide(f: &mut Frame, a: Rect, vertical: bool, at: u16) -> [Rect; 2] {
    if vertical {
        let n = at.min(a.width.saturating_sub(1));
        for y in a.top()..a.bottom() {
            f.buffer_mut()[(a.x + n, y)].set_char('│').set_fg(HAIRLINE);
        }
        [Rect { width: n, ..a }, inset(a, n + 1)]
    } else {
        let n = at.min(a.height.saturating_sub(1));
        f.render_widget("─".repeat(a.width as usize).fg(HAIRLINE), row(a, n));
        [Rect { height: n, ..a }, below(a, n + 1)]
    }
}
pub fn split(f: &mut Frame, a: Rect, pct: u16, stacked: u16) -> [Rect; 2] {
    let wide = a.width >= 96;
    divide(f, a, wide, if wide { (a.width as u32 * pct as u32 / 100) as u16 } else { stacked })
}
pub fn section(f: &mut Frame, a: Rect, label: &str, focus: bool) -> Rect {
    f.render_widget(format!(" {label}").bold().fg(if focus { CYAN } else { MUTED }), row(a, 0));
    below(a, 1)
}
pub fn selected(pos: &mut usize, len: usize, count: usize) -> usize {
    *pos = (*pos).min(len.saturating_sub(1));
    (*pos + 1).saturating_sub(count)
}
pub fn tint(f: &mut Frame, a: Rect) {
    f.buffer_mut().set_style(a, Style::new().bg(ROW_SEL));
}
pub fn records<const N: usize>(f: &mut Frame, a: Rect, pos: &mut usize, items: Vec<[Line<'_>; N]>) {
    let count = a.height as usize / N;
    let start = selected(pos, items.len(), count);
    if items.is_empty() {
        f.render_widget(" No matching rows".fg(MUTED), row(a, 0));
    }
    for (i, lines) in items.into_iter().enumerate().skip(start).take(count) {
        for (j, line) in lines.into_iter().enumerate() {
            let r = row(a, ((i - start) * N + j) as u16);
            if i == *pos {
                tint(f, r);
            }
            f.render_widget(line, r);
        }
    }
}
pub fn matches_fields(v: &Value, fields: &[&str], q: &str) -> bool {
    q.is_empty() || fields.iter().any(|k| scalar(&v[*k]).to_lowercase().contains(&q.to_lowercase()))
}
pub fn scalar(v: &Value) -> String {
    if v.is_f64() {
        return format!("{:.2}", v.as_f64().unwrap_or_default()).trim_end_matches('0').trim_end_matches('.').to_owned();
    }
    if v.is_null() {
        "–".into()
    } else {
        v.as_str().map(str::to_owned).unwrap_or_else(|| v.to_string())
    }
}
pub fn decimal(v: &Value) -> String {
    v.as_f64().map_or_else(|| "–".into(), |n| format!("{n:.0}"))
}
pub fn fmt_tokens(v: &Value) -> String {
    let Some(n) = v.as_f64() else { return "–".into() };
    for (scale, unit) in [(1e9, "B"), (1e6, "M"), (1e3, "k")] {
        if n.abs() >= scale {
            let s = format!("{:.1}", n / scale);
            return format!("{}{unit}", s.trim_end_matches(".0"));
        }
    }
    format!("{n:.0}")
}
pub fn fmt_reset(seconds: Option<f64>) -> String {
    let Some(s) = seconds else { return "–".into() };
    let m = s as u64 / 60;
    match m {
        0..=59 => format!("{m}m"),
        60..=1439 => format!("{}h{:02}m", m / 60, m % 60),
        _ => format!("{}d{:02}h", m / 1440, m / 60 % 24),
    }
}
pub fn mini(pct: Option<f64>, width: usize, color: Color) -> [Span<'static>; 2] {
    let n = (pct.unwrap_or_default().clamp(0., 100.) * width as f64 / 100.).round() as usize;
    ["█".repeat(n).fg(color), "░".repeat(width - n).fg(hue_track(color))]
}
pub fn gpu_state(s: &Snapshot) -> &str {
    let gpu = s.gpu();
    if s.locked() {
        return "503 LOCK";
    }
    if let Some(m) = rows(&gpu["loaded_models"]).first() {
        return m.as_str().or_else(|| m["name"].as_str()).unwrap_or("LOADED");
    }
    match text(&gpu["status"]) {
        "loaded" => "LOADED",
        "idle" => "IDLE",
        _ => "OFFLINE",
    }
}
pub fn compute_routing_advice(s: &Snapshot) -> String {
    let best = |critic: bool| {
        s.paid
            .iter()
            .filter_map(|p| {
                let name = format!("{} {}", p.pool, p.name()).to_lowercase();
                if name.contains("claude") != critic || p.source.as_deref() == Some("unavailable") {
                    return None;
                }
                let b = p.hero_bucket()?;
                let pct = b.pct()?;
                if pct <= 0. {
                    return None;
                }
                let codex = name.contains("codex");
                let label = if codex {
                    "Codex"
                } else if critic && name.contains("agy:") {
                    "AGY Claude"
                } else {
                    p.name()
                };
                let plan = p.plan.as_ref().filter(|x| !x.trim().is_empty()).map_or(String::new(), |x| format!(" ({x:.10})"));
                let unit = match b.window.as_str() {
                    "weekly" => "wk",
                    "monthly" => "mo",
                    _ => "5h",
                };
                let mark = if p.source.as_deref() == Some("cached") { "~" } else { "" };
                Some((codex, pct, format!("{label:.15}{plan} {pct:.0}% {unit}{mark}")))
            })
            .max_by(|a, b| a.1.total_cmp(&b.1).then(a.0.cmp(&b.0)))
            .map_or_else(|| "–".into(), |x| x.2)
    };
    let aliases = rows(&s.gateway["configured_routes"]["free_aliases"]["free-structured"]);
    let free = if !s.online() || aliases.is_empty() {
        ""
    } else if aliases.iter().any(|a| text(a).to_lowercase().contains("qwen")) {
        " · Free Qwen [S]"
    } else {
        " · Free [S]"
    };
    format!("BUILD: {} │ CRITIC: {}{free} │ GPU: {}", best(false), best(true), gpu_state(s))
}
#[test]
fn weekly_advice() {
    let s: Snapshot = serde_json::from_str(
        r#"{"paid":{
        "codex":{"source":"log","plan":"Prolite","buckets":{"5h":{"remaining_pct":12},"weekly":{"remaining_pct":96}}},
        "Claude":{"source":"cached","buckets":{"monthly":{"remaining_pct":33}}}
    }}"#,
    )
    .unwrap();
    let advice = compute_routing_advice(&s);
    assert!(advice.contains("BUILD: Codex (Prolite) 96% wk"), "{advice}");
    assert!(advice.contains("33%") && advice.contains('~'), "{advice}");
    let p = s.paid.iter().find(|p| p.pool == "codex").unwrap();
    assert_eq!(p.primary().unwrap().window, "weekly");
    assert_eq!(p.burst_5h().unwrap().pct(), Some(12.));
}
#[test]
fn advice() {
    let mut s: Snapshot = serde_json::from_str(r#"{"gateway":{"status":"online","configured_routes":{"free_aliases":{"free-structured":["x/qwen"]}}},"paid":{"codex":{"buckets":{"weekly":{"remaining_pct":95}}},"agy:Claude":{"buckets":{"5h":{"remaining_pct":0}}}}}"#).unwrap();
    let a = compute_routing_advice(&s);
    assert!(a.contains("Codex 95% wk") && a.contains("Free Qwen") && !a.contains("Claude"));
    s.gateway = Value::Null;
    assert!(!compute_routing_advice(&s).contains("Free"));
}
