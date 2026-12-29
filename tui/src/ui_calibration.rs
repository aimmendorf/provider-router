use crate::{app::App, model::*, theme::*, widgets::*};
use ratatui::prelude::*;

const METRICS: [(&str, &str); 4] = [
    ("eq", "Weighted EQ"),
    ("tot", "Total"),
    ("io", "In+Out"),
    ("out", "Output"),
];

pub fn draw(f: &mut Frame, area: Rect, app: &mut App) {
    let (key, label) = METRICS[app.metric];
    let bar = Line::from(vec![
        pill(format!("[M] {key} · {label}"), BG, VIOLET),
        filter_pill(app),
        "  █ Usable now".fg(TEAL),
        "  █ Weekly capacity".fg(CYAN),
    ]);
    f.render_widget(bar, row(area, 0));
    let [top, bottom] =
        Layout::vertical([Constraint::Percentage(42), Constraint::Fill(1)]).areas(below(area, 1));
    let q = app.search.to_lowercase();
    let bills = rows(&app.snap.subscription_rollups);
    let title = "Subscription Bill Economics (Weekly Capacity & Usable Now)";
    app.panes = [top, bottom];
    let a = card(f, top, title, app.pane == 0);
    let max = bills
        .iter()
        .filter_map(|b| b["cap_wk"][key].as_f64())
        .fold(1., f64::max);
    let items = bills
        .iter()
        .filter(|b| {
            matches_fields(b, &q, &["title"])
                || rows(&b["components"])
                    .iter()
                    .any(|v| text(v).to_lowercase().contains(&q))
        })
        .map(|b| bill(b, key, max, a.width))
        .collect();
    records(f, a, &mut app.scroll[3], items);

    let a = card(
        f,
        bottom,
        "Calibration Matrix (Weekly-Normalized)",
        app.pane == 1,
    );
    let header = columns(["1%", "100% wk", "Usable", "Cache%", "k", "R²", "IQR%"]);
    f.render_widget(header.fg(CYAN), row(a, 0));
    let matrix = rows(&app.snap.calibration_matrix)
        .iter()
        .filter(|v| matches_fields(v, &q, &["pool_title", "model", "confidence"]))
        .map(|v| entry(v, key))
        .collect();
    records(f, below(a, 1), &mut app.right_scroll[3], matrix);
}

fn bill(b: &Value, key: &str, max: f64, width: u16) -> [Line<'static>; 2] {
    let cap = &b["cap_wk"][key];
    let now = &b["usable_now"][key];
    let n = width.saturating_sub(56) as usize;
    let scale = |v: &Value| {
        ((v.as_f64().unwrap_or_default() / max).clamp(0., 1.) * n as f64).round() as usize
    };
    let full = scale(cap);
    let used = scale(now).min(full);
    let components = rows(&b["components"])
        .iter()
        .map(text)
        .collect::<Vec<_>>()
        .join(" · ");
    let line = Line::from(vec![
        format!(" {:<18.18} ", scalar(&b["title"])).bold(),
        "█".repeat(used).fg(TEAL),
        "█".repeat(full - used).fg(CYAN),
        "─".repeat(n - full).fg(BORDER),
        format!(" {:>6}/wk ", fmt_tokens(cap)).fg(CYAN),
        format!("{:>6} now ", fmt_tokens(now)).fg(TEAL),
        pill(
            format!("{}x", decimal(&b["ratio_vs_plus"][key], 2)),
            GOLD,
            SURFACE,
        ),
    ]);
    [line, Line::from(format!("   {components}")).fg(MUTED)]
}

fn columns([one, week, now, cache, k, r2, iqr]: [&str; 7]) -> String {
    format!(" {one:>9}  {week:>10}  {now:>10}  {cache:>7}  {k:>7}  {r2:>7}  {iqr:>7}")
}

fn entry(v: &Value, key: &str) -> [Line<'static>; 2] {
    let norm = &v["weekly_norm"];
    let confidence = scalar(&v["confidence"]).to_uppercase();
    let color = match confidence.as_str() {
        "HIGH" => EMERALD,
        "MED" => AMBER,
        _ => MUTED,
    };
    let mut name = vec![pill(confidence, color, SURFACE)];
    if norm["subdivided_month"] == true {
        name.push(pill("mo/4.35", VIOLET, SURFACE));
    }
    name.push(format!(" {} · {}", scalar(&v["pool_title"]), scalar(&v["model"])).bold());
    let data = columns([
        &fmt_tokens(&norm[format!("per_1pct_wk_{key}")]),
        &fmt_tokens(&norm[format!("cap_wk_{key}")]),
        &fmt_tokens(&v["remaining_est"]["usable_now"][key]),
        &decimal(&v["cache_hit_pct"], 1),
        &decimal(&v["ratio_5h_to_wk"], 2),
        &decimal(&v["cost_model"]["r2"], 2),
        &decimal(&v["iqr_pct"], 1),
    ]);
    [Line::from(name), Line::from(data).fg(TEXT)]
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::pipelines;
    use crossterm::event::KeyCode as K;
    use serde_json::json;

    #[test]
    fn owner_counts_runs_not_project_labels() {
        let mut s = Snapshot {
            teammates: json!({"totals":{"running":2},"active_projects":["alpha"],"active_runs":[{"project":"alpha"}]}),
            ..Default::default()
        };
        assert_eq!(pipelines(&s).1, "Repo unknown");
        s.teammates["totals"]["running"] = json!(1);
        assert_eq!(pipelines(&s).1, "CLEAN");
        s.herdr = json!({"active_projects":["ALPHA"]});
        assert_eq!(pipelines(&s).1, "CONFLICT: alpha");
    }

    #[test]
    fn focus_and_layout_boundaries() {
        let mut a = App::default();
        let (tx, _rx) = std::sync::mpsc::channel();
        a.shortcut(K::Char('l'), &tx);
        assert!(a.toast.is_none());
        a.shortcut(K::Char('/'), &tx);
        assert!(!a.search_mode);
        for tab in ['2', '3'] {
            a.shortcut(K::Char(tab), &tx);
            for w in [95, 96] {
                crate::screen(&mut a, w, 26).unwrap();
                assert_eq!(a.panes[0].y == a.panes[1].y, w >= 96);
            }
        }
    }

    #[test]
    fn scroll_bills_at_small_size() {
        let mut a = App::default();
        let (tx, _rx) = std::sync::mpsc::channel();
        a.snap.subscription_rollups =
            json!([{"title":"A"},{"title":"B"},{"title":"C"},{"title":"D"},{"title":"Last"}]);
        a.shortcut(K::Char('4'), &tx);
        a.shortcut(K::Left, &tx);
        for _ in 0..4 {
            a.shortcut(K::Down, &tx);
        }
        assert!(crate::screen(&mut a, 88, 26).unwrap().contains("Last"));
    }
}
