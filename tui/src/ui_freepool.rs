use crate::{app::App, model::*, theme::*, widgets::*};
use ratatui::prelude::*;

fn provider(v: &Value) -> [Line<'static>; 2] {
    let color = match text(&v["health"]) {
        "ready" => EMERALD,
        "degraded" => AMBER,
        "blocked" | "suspended" => CORAL,
        _ => MUTED,
    };
    let mut tags = vec![pill(scalar(&v["health"]), BG, color)];
    if v["bifrost_wired"] == true {
        tags.push(pill("[W]", TEAL, SURFACE_ALT));
    }
    if v["archived"] == true {
        tags.push(pill("[ARCH]", MUTED, SURFACE_ALT));
    }
    let name = v["title"].as_str().unwrap_or(text(&v["id"]));
    tags.push(format!(" {name}").fg(TEXT));
    let stats = format!(
        "  {} · {} tok/s · {} today · {}",
        fmt_ms(&v["p50_ms"]),
        decimal(&v["avg_tok_per_s"], 1),
        scalar(&v["used_today"]),
        scalar(&v["congestion_level"])
    );
    [Line::from(tags), Line::from(stats).fg(MUTED)]
}

fn tier(v: &Value) -> (&'static str, Color) {
    let tier = v["eval_tier"].as_str().unwrap_or(text(&v["tier"]));
    match tier.to_ascii_uppercase().as_str() {
        "S" => ("[S]", GOLD),
        "A" => ("[A]", EMERALD),
        "B" => ("[B]", CYAN),
        "C" => ("[C]", AMBER),
        "DROP" => ("[Drop]", CORAL),
        _ => ("[--]", MUTED),
    }
}

fn evaluation(v: &Value) -> [Line<'static>; 2] {
    let (rank, color) = tier(v);
    let (suffix, tint) = if v["eval_quick"] == true {
        (" quick", AMBER)
    } else {
        ("", CYAN)
    };
    let badge = format!("{}c{suffix}", scalar(&v["eval_cases"]));
    let work = &v["work"];
    let stats = format!(
        "  ✓{} {}% · {} · {} tok/s · {} err",
        scalar(&work["accepted"]),
        decimal(&work["accept_rate"], 0),
        fmt_ms(&v["p50_ms"]),
        decimal(&v["tok_per_s"], 1),
        scalar(&v["server_errs"])
    );
    [
        Line::from(vec![
            pill(rank, BG, color),
            format!(" {}% ", decimal(&v["eval_cap_pct"], 0)).fg(TEXT),
            pill(badge, tint, SURFACE_ALT),
            format!(" {}", text(&v["model"])).fg(TEXT),
            format!(" · {}", text(&v["provider"])).fg(MUTED),
        ]),
        Line::from(stats).fg(MUTED),
    ]
}

pub fn draw(f: &mut Frame, area: Rect, app: &mut App) {
    let q = app.search.to_lowercase();
    let all = rows(&app.snap.free);
    let archived = all.iter().filter(|v| v["archived"] == true).count();
    let providers: Vec<_> = all
        .iter()
        .filter(|v| app.show_archived || v["archived"] != true)
        .filter(|v| {
            matches_fields(
                v,
                &q,
                &["id", "title", "health", "est_usage_left", "next_action"],
            )
        })
        .collect();
    let models: Vec<_> = rows(&app.snap.model_performance)
        .iter()
        .filter(|v| matches_fields(v, &q, &["provider", "model", "tier", "eval_tier"]))
        .collect();
    let ready = providers.iter().filter(|v| v["health"] == "ready").count();
    let wired = providers
        .iter()
        .filter(|v| v["bifrost_wired"] == true)
        .count();
    let top = models
        .iter()
        .filter(|v| matches!(tier(v).0, "[S]" | "[A]"))
        .count();
    let toggle = if app.show_archived {
        format!("[A] +{archived} archived")
    } else {
        "[A] Active only".into()
    };
    let bar = Line::from(vec![
        filter_pill(app),
        pill(toggle, CYAN, SURFACE),
        format!("  {ready} ready").fg(EMERALD),
        format!("  {wired} wired").fg(TEAL),
        format!("  {top} S/A").fg(GOLD),
    ]);
    f.render_widget(bar, row(area, 0));
    app.panes = split(below(area, 1));
    let mut left = card(f, app.panes[0], "FreePool Providers", app.pane == 0);
    let right = card(f, app.panes[1], "Model Performance & Evals", app.pane == 1);
    let detail = row(left, left.height - 1);
    left.height -= 1;
    let pos = &mut app.scroll[1];
    records(
        f,
        left,
        pos,
        providers.iter().map(|v| provider(v)).collect(),
    );
    if let Some(v) = providers.get(*pos) {
        let line = Line::from(vec![
            format!(" Left: {}", scalar(&v["est_usage_left"])).fg(TEAL),
            format!("  › {}", scalar(&v["next_action"])).fg(AMBER),
        ]);
        f.render_widget(line, detail);
    }
    records(
        f,
        right,
        &mut app.right_scroll[1],
        models.iter().map(|v| evaluation(v)).collect(),
    );
}
