use crate::{
    app::{pipelines, App, Run},
    charts::render_dual_activity_waveform,
    fx::braille_spinner,
    model::*,
    theme::*,
    widgets::*,
};
use ratatui::prelude::*;

pub fn draw(f: &mut Frame, a: Rect, app: &mut App) {
    let (runs, banner) = pipelines(&app.snap);
    let sec = app.motion.sec();
    let [pulse, body] = divide(f, a, false, (a.height / 4).max(5));
    let wave = section(f, pulse, "DUAL-ENGINE EXECUTION PULSE", true);
    let owners = |hermes: bool, source: &Value| {
        let mut names: Vec<_> = rows(&source["active_projects"]).iter().map(text).collect();
        names.extend(runs.iter().filter(|r| r.hermes == hermes && r.status == "RUNNING").map(|r| r.repo));
        names.sort_unstable();
        names.dedup();
        if names.is_empty() {
            "—".to_string()
        } else {
            names.join(", ")
        }
    };
    let clean = banner == "CLEAN";
    let label = if clean { "AIR-GAP CLEAN" } else { &banner };
    let color = if clean {
        TEAL
    } else if banner.contains("CONFLICT") {
        mix_rgb(CORAL, TEXT, 0.2 + 0.2 * (sec * 5.).sin())
    } else {
        AMBER
    };
    let n = usize::from(a.width.saturating_sub(46)) / 2;
    f.render_widget(
        Line::from(vec![
            format!(" HERMES OWNS: {:.n$}", owners(true, &app.snap.teammates)).fg(CYAN),
            format!(" ── [{label}] ── ").fg(color).bold(),
            format!("HERDR OWNS: {:.n$}", owners(false, &app.snap.herdr)).fg(VIOLET),
        ]),
        row(wave, 0),
    );
    render_dual_activity_waveform(f, below(wave, 1), &runs, sec);
    let [left, right] = split(f, body, 50, body.height / 2);
    app.panes = [left, right];
    let left = section(f, left, "HERMES TEAMMATES · CYAN ENGINE", app.pane == 0);
    let right = section(f, right, "HERDR-HQ · AIR-GAPPED CODEX · VIOLET ENGINE", app.pane == 1);
    let t = &app.snap.teammates;
    let roles = t.get("by_teammate").unwrap_or(&t["by_role"]);
    let entries: Vec<_> = roles
        .as_object()
        .into_iter()
        .flatten()
        .map(|(k, v)| (k.as_str(), v))
        .chain(rows(roles).iter().map(|v| (text(v.get("teammate").unwrap_or(&v["role"])), v)))
        .collect();
    let total = entries.iter().filter_map(|(_, v)| v["tokens_total"].as_f64()).sum::<f64>().max(1.);
    f.render_widget(" BY ROLE                  OK/Fail   Tokens".fg(MUTED), row(left, 0));
    let mut y = 1;
    for (name, v) in entries {
        if y >= left.height / 2 || !name.to_lowercase().contains(&app.search.to_lowercase()) {
            continue;
        }
        let tokens = &v["tokens_total"];
        let mut spans = vec![format!(" {name:<14.14} ").fg(CYAN)];
        spans.extend(mini(tokens.as_f64().map(|x| 100. * x / total), 9, EMERALD));
        spans.push(
            format!(" {:>3}/{:<4} {}", scalar(&v["succeeded"]), scalar(&v["failed"]), fmt_tokens(tokens)).fg(TEXT),
        );
        f.render_widget(Line::from(spans), row(left, y));
        y += 1;
    }
    let ledger = section(f, below(left, y), "RECENT & ACTIVE RUNS", app.pane == 0);
    let visible = |r: &&Run<'_>| {
        matches_fields(
            r.raw,
            &["repo", "project", "phase", "status", "teammate", "model", "route", "verdict", "source_root"],
            &app.search,
        )
    };
    let items = runs
        .iter()
        .filter(visible)
        .filter(|r| r.hermes)
        .map(|r| {
            let (badge, c) = match r.status {
                "RUNNING" => (format!("{} [ACTIVE]", braille_spinner(sec)), CYAN),
                "VERIFIED" => ("✓ [VERIFIED]".into(), EMERALD),
                "FAILED" => ("✕ [FAILED]".into(), CORAL),
                _ => ("○ [OPEN]".into(), MUTED),
            };
            [Line::from(vec![
                format!(" {badge:<12} ").fg(c),
                format!("{:<10.10} {:<10.10} {} {}", r.role, r.repo, r.amount, text(&r.raw["model"])).fg(TEXT),
            ])]
        })
        .collect();
    records(f, ledger, &mut app.scroll[2], items);
    let h: Vec<_> = runs.iter().filter(visible).filter(|r| !r.hermes).collect();
    let pos = &mut app.right_scroll[2];
    *pos = (*pos).min(h.len().saturating_sub(1));
    let phase = h.get(*pos).map(|r| text(&r.raw["phase"])).unwrap_or_default();
    let stage = ["building", "testing", "reviewing", "awaiting_hq"].iter().position(|&p| p == phase);
    let mut track = Vec::new();
    for (i, name) in ["BUILD", "TEST", "BLIND REVIEW", "AWAITING HQ"].iter().enumerate() {
        if i > 0 {
            track.push(if right.width >= 54 { " ──▸ " } else { " ▸ " }.fg(MUTED));
        }
        let (mark, c) = match stage {
            Some(s) if i < s => ('✓', EMERALD),
            Some(s) if i == s => ('◉', VIOLET),
            _ => ('○', MUTED),
        };
        track.push(format!("{mark} {name}").fg(c));
    }
    f.render_widget(Line::from(track), row(right, 0));
    let ledger = section(f, below(right, 1), "RUN LEDGER", app.pane == 1);
    let peak = h.iter().filter_map(|r| r.raw["net_lines"].as_f64()).map(f64::abs).fold(1., f64::max);
    let items = h
        .iter()
        .map(|r| {
            let loc = r.raw["net_lines"].as_f64();
            let color = if loc.unwrap_or_default() < 0. { VIOLET } else { EMERALD };
            let mut spans = vec![format!(" {:<12.12} ", r.repo).fg(TEXT), format!("{:>7} ", r.amount).fg(color)];
            spans.extend(mini(loc.map(|n| n.abs() * 100. / peak), 6, color));
            let time = r.time.get(11..16).unwrap_or("—");
            spans.push(format!(" [{}f] {time} {}", scalar(&r.raw["findings_count"]), r.status).fg(MUTED));
            [Line::from(spans)]
        })
        .collect();
    records(f, ledger, pos, items);
}
