use crate::{app::App, charts::*, model::*, theme::*, widgets::*};
use ratatui::prelude::*;

pub fn draw(f: &mut Frame, a: Rect, app: &mut App) {
    let fleet: Vec<_> = rows(&app.snap.free)
        .iter()
        .filter(|v| {
            (app.show_archived || v["archived"] != true)
                && matches_fields(v, &["id", "title", "health", "est_usage_left", "next_action"], &app.search)
        })
        .collect();
    let mut models: Vec<_> = rows(&app.snap.model_performance)
        .iter()
        .filter(|v| matches_fields(v, &["provider", "model", "tier", "eval_tier"], &app.search))
        .collect();
    models.sort_by(|a, b| {
        let rank = |v: &Value| match tier(v).0 {
            "S" => 0,
            "A" => 1,
            "B" => 2,
            "Drop" => 4,
            _ if v["eval_cap_pct"].is_number() => 3,
            _ => 5,
        };
        rank(a)
            .cmp(&rank(b))
            .then_with(|| b["eval_cap_pct"].as_f64().unwrap_or(-1.).total_cmp(&a["eval_cap_pct"].as_f64().unwrap_or(-1.)))
    });
    let ready = fleet.iter().filter(|v| text(&v["health"]).eq_ignore_ascii_case("ready")).count();
    let wired = fleet.iter().filter(|v| v["bifrost_wired"] == true).count();
    let top = models.iter().filter(|v| matches!(tier(v).0, "S" | "A")).count();
    let mode = if app.show_archived { "All" } else { "Active only" };
    f.render_widget(format!("[/] Filter · [A] {mode} · {ready} ready · {wired} wired · {top} S/A").fg(TEAL), row(a, 0));
    let [left, right] = split(f, below(a, 1), 46, 7);
    app.panes = [left, right];
    let [plot, eval] = divide(f, right, false, right.height / 2);
    let chart = section(f, plot, "SPEED vs INTELLIGENCE FRONTIER", app.pane == 1);
    let results = section(f, eval, "MODEL EVALS", app.pane == 1);
    let idx = &mut app.right_scroll[1];
    *idx = (*idx).min(models.len().saturating_sub(1));
    render_pareto_frontier(f, chart, &models, *idx, app.motion.sec());
    let list = section(f, left, "FREEPOOL FLEET · SPEED & CONGESTION", app.pane == 0);
    if app.pane == 1 {
        if let Some(i) = models.get(*idx).and_then(|m| {
            fleet.iter().position(|p| {
                ["id", "title"].iter().any(|k| {
                    text(&p[*k]).eq_ignore_ascii_case(text(&m["provider"])) && !text(&m["provider"]).is_empty()
                })
            })
        }) {
            app.scroll[1] = i;
        }
    }
    let speed = |v: &Value| v["avg_tok_per_s"].as_f64().unwrap_or_default();
    let max = fleet.iter().map(|v| speed(v)).fold(1., f64::max);
    let items = fleet
        .iter()
        .map(|v| {
            let name = v["title"].as_str().unwrap_or(text(&v["id"]));
            let dot = if text(&v["health"]).eq_ignore_ascii_case("ready") { EMERALD } else { AMBER };
            let badge = if v["bifrost_wired"] == true { "[W]" } else { "   " };
            let (load, color) = match text(&v["congestion_level"]).to_uppercase().as_str() {
                "LOW" => ("▪▪▪▪ LOW", EMERALD),
                "MOD" | "MODERATE" | "MEDIUM" => ("▪▪▫▫ MOD", AMBER),
                "HIGH" => ("▪▫▫▫ HIGH", CORAL),
                "SEVERE" => ("▪▫▫▫ SEV ", CORAL),
                _ => ("▫▫▫▫ —", MUTED),
            };
            let mut line = Line::from(vec![
                "● ".fg(dot),
                format!("{name:12.12} ").into(),
                badge.fg(TEAL),
                format!(" {load} ").fg(color),
            ]);
            line.push_span(format!("{}ms", decimal(&v["p50_ms"])).fg(MUTED));
            let pct = speed(v) * 100. / max;
            let mut bar = Line::from(format!("  {:>4} tok/s  ", decimal(&v["avg_tok_per_s"])));
            bar.spans.extend(mini(Some(pct), usize::from(list.width.saturating_sub(16)), health_color(pct)));
            let detail = format!("  Left: {} · next: {}", scalar(&v["est_usage_left"]), scalar(&v["next_action"]));
            [line, bar, Line::from(detail.fg(MUTED))]
        })
        .collect();
    records(f, list, &mut app.scroll[1], items);
    let items = models
        .iter()
        .map(|v| {
            let (rank, _, color) = tier(v);
            let quick = v["eval_quick"] == true;
            let cases = format!("[{}c{}]", scalar(&v["eval_cases"]), if quick { " quick" } else { "" });
            let mut line = Line::from(vec![
                format!("{:6}", format!("[{rank}]")).fg(color),
                format!("{:12.12} ", text(&v["model"])).into(),
            ]);
            line.spans.extend(mini(
                v["eval_cap_pct"].as_f64(),
                usize::from(results.width.saturating_sub(52).min(10)),
                color,
            ));
            line.push_span(format!(" {cases:11}").fg(if quick { AMBER } else { CYAN }));
            let acc = v["work"]["accept_rate"]
                .as_f64()
                .map(|n| format!("{:.0}%", if n <= 1. { n * 100. } else { n }))
                .unwrap_or_else(|| "—".into());
            line.push_span(
                format!("{acc:>4} {:>4}ms {:>3}t/s", decimal(&v["p50_ms"]), decimal(&v["tok_per_s"])).fg(TEXT),
            );
            [line]
        })
        .collect();
    records(f, results, idx, items);
}
