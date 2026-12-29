use crate::{
    app::{pipelines, App},
    model::*,
    theme::*,
    widgets::*,
};
use ratatui::prelude::*;
use std::collections::HashMap;

pub fn draw(f: &mut Frame, area: Rect, app: &mut App) {
    let (feed, banner) = pipelines(&app.snap);
    let color = match banner.as_str() {
        "CLEAN" => TEAL,
        "Repo unknown" => AMBER,
        _ => CORAL,
    };
    let owner = Line::from(vec![
        " One-Owner-Per-Repo  ".bold(),
        pill(banner, BG, color),
        filter_pill(app),
    ]);
    f.render_widget(owner, row(area, 0));
    let t = &app.snap.teammates;
    let h = &app.snap.herdr;
    let total = |v: &Value, k: &str| scalar(v["totals"].get(k).unwrap_or(&v[k]));
    let totals = Line::from(vec![
        format!(
            " Hermes {} · {} live {} ok {} fail {}t",
            total(t, "total"),
            total(t, "running"),
            total(t, "succeeded"),
            total(t, "failed"),
            fmt_tokens(&t["totals"]["tokens_total"])
        )
        .fg(CYAN),
        format!(
            "  Herdr {} · {} live {} verified {} open",
            total(h, "total"),
            total(h, "active"),
            total(h, "verified"),
            total(h, "open")
        )
        .fg(VIOLET),
    ]);
    f.render_widget(totals, row(area, 1));
    app.panes = split(below(area, 2));
    let q = app.search.to_lowercase();
    let left = card(f, app.panes[0], "Hermes Teammates", app.pane == 0);
    let body = roles(f, left, t, &q);
    let runs = combined(t, &q).iter().map(hermes).collect();
    records(f, body, &mut app.scroll[2], runs);

    let right = card(
        f,
        app.panes[1],
        "Herdr-HQ · Air-Gapped Codex",
        app.pane == 1,
    );
    if h["available"] != true {
        f.render_widget(
            " herdr_dir not configured in local-hosts.json".fg(MUTED),
            row(right, 0),
        );
        return;
    }
    let projects = rows(&h["active_projects"])
        .iter()
        .map(text)
        .map(|p| {
            let repo = p
                .trim_end_matches(['/', '\\'])
                .rsplit(['/', '\\'])
                .next()
                .unwrap_or_default();
            let conflict = feed
                .iter()
                .any(|r| r.hermes && r.status == "RUNNING" && r.repo.eq_ignore_ascii_case(repo));
            pill(p, BG, if conflict { CORAL } else { VIOLET })
        })
        .collect::<Vec<_>>();
    f.render_widget(Line::from(projects), row(right, 0));
    let runs = combined(h, &q).iter().map(herdr).collect();
    records(f, below(right, 1), &mut app.right_scroll[2], runs);
}

fn roles(f: &mut Frame, a: Rect, t: &Value, q: &str) -> Rect {
    let roles = t["by_teammate"]
        .as_array()
        .map_or_else(|| rows(&t["by_role"]), Vec::as_slice);
    let limit = (a.height / 3).min(a.height.saturating_sub(4));
    f.render_widget(
        " By Role       Route     Runs  OK/Fail  Tokens   Avg".fg(CYAN),
        row(a, 0),
    );
    let mut i = 1;
    for v in roles
        .iter()
        .filter(|v| matches_fields(v, q, &["teammate", "role", "route"]))
        .take(limit as usize)
    {
        let line = format!(
            " {:<13.13} {:<9.9} {:>4} {:>3}/{:<3} {:>7} {:>5}s",
            scalar(v.get("teammate").unwrap_or(&v["role"])),
            scalar(&v["route"]),
            scalar(&v["runs"]),
            scalar(&v["succeeded"]),
            scalar(&v["failed"]),
            fmt_tokens(&v["tokens_total"]),
            decimal(&v["avg_duration_s"], 0)
        );
        f.render_widget(line, row(a, i));
        i += 1;
    }
    f.render_widget(" Recent & Active Runs".fg(CYAN), row(a, i));
    below(a, i + 1)
}

// The active feed is sparse; retain recent metadata when a run appears in both.
fn combined(source: &Value, q: &str) -> Vec<Value> {
    let recent = source["recent_runs"]
        .as_array()
        .map_or_else(|| rows(&source["recent"]), Vec::as_slice);
    let mut ids = HashMap::new();
    let mut out = Vec::new();
    for v in rows(&source["active_runs"]).iter().chain(recent) {
        let id = text(&v["run_id"]);
        if !id.is_empty() {
            if let Some(&index) = ids.get(id) {
                let active: &mut Value = &mut out[index];
                if let (Some(dst), Some(src)) = (active.as_object_mut(), v.as_object()) {
                    for (k, val) in src {
                        dst.entry(k).or_insert_with(|| val.clone());
                    }
                }
                continue;
            }
            ids.insert(id, out.len());
        }
        out.push(v.clone());
    }
    for v in out.iter_mut().take(rows(&source["active_runs"]).len()) {
        if let Some(obj) = v.as_object_mut() {
            obj.entry("status").or_insert("running".into());
        }
    }
    out.retain(|v| {
        v.as_object()
            .is_some_and(|o| o.values().any(|x| scalar(x).to_lowercase().contains(q)))
    });
    out
}

fn status(v: &Value) -> Span<'static> {
    let label = ["display_status", "phase", "status"]
        .iter()
        .map(|k| text(&v[*k]))
        .find(|s| !s.is_empty())
        .unwrap_or("--");
    let color = match label.to_lowercase().as_str() {
        "failed" | "error" => CORAL,
        "succeeded" | "verified" => EMERALD,
        "running" | "active" | "building" => CYAN,
        _ => AMBER,
    };
    pill(label, BG, color)
}

fn time(v: &Value) -> &str {
    ["updated_utc", "created_utc", "started_utc"]
        .iter()
        .find_map(|k| text(&v[*k]).get(11..16))
        .unwrap_or("--:--")
}

fn hermes(v: &Value) -> [Line<'static>; 2] {
    let duration = v.get("elapsed_s").unwrap_or(&v["duration_s"]);
    let title = format!(" {} · {}", scalar(&v["teammate"]), scalar(&v["model"]));
    let body = format!(
        "  {}  {}t  {}s  {}",
        scalar(&v["route"]),
        fmt_tokens(&v["tokens_total"]),
        decimal(duration, 0),
        time(v)
    );
    [
        Line::from(vec![status(v), title.bold()]),
        Line::from(body).fg(MUTED),
    ]
}

fn herdr(v: &Value) -> [Line<'static>; 2] {
    let id = format!(" {:.10} ", scalar(&v["run_id"]));
    let delta = v["net_lines"]
        .as_i64()
        .map_or_else(|| "--".into(), |n| format!("{n:+}L"));
    let body = format!(
        "  {}  {delta}  {} findings  {}",
        scalar(&v["verdict"]),
        scalar(&v["findings_count"]),
        time(v)
    );
    [
        Line::from(vec![
            id.fg(MUTED),
            status(v),
            format!(" {}", scalar(&v["project"])).bold(),
        ]),
        Line::from(body).fg(TEXT),
    ]
}
