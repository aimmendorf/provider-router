use crate::{app::App, charts::render_nnls_cost_inspector, fx::render_hue_bar, model::*, theme::*, widgets::*};
use ratatui::prelude::*;

pub const METRICS: [(&str, &str); 4] = [("eq", "Weighted EQ"), ("tot", "Total"), ("io", "In+Out"), ("out", "Output")];

fn segments<'a>(bill: &'a Value, matrix: &[Value], key: &str) -> Vec<(&'a str, Color, f64)> {
    rows(&bill["components"])
        .iter()
        .filter_map(|v| {
            let (tag, model) = text(v).rsplit_once(':')?;
            let (pool, color) = match tag {
                "agy:Gem" => ("agy:Gemini Models", CYAN),
                "agy:Cla" => ("agy:Claude and GPT models", VIOLET),
                "Ultra(mo/4.35)" => ("google-ai-ultra", GOLD),
                _ => return None,
            };
            let r = matrix.iter().find(|r| text(&r["pool"]) == pool && text(&r["model"]) == model)?;
            Some((tag, color, r["weekly_norm"][format!("cap_wk_{key}")].as_f64()?))
        })
        .collect()
}

fn bills(f: &mut Frame, a: Rect, app: &mut App, key: &str) {
    let bills: Vec<_> = rows(&app.snap.subscription_rollups)
        .iter()
        .filter(|v| matches_fields(v, &["title", "components"], &app.search))
        .collect();
    let stride = if a.height >= 3 { 3 } else { 2 };
    let count = usize::from(a.height / stride).max(1);
    let start = selected(&mut app.scroll[3], bills.len(), count);
    let max = bills.iter().filter_map(|v| v["cap_wk"][key].as_f64()).fold(1., f64::max);
    for (i, v) in bills.iter().enumerate().skip(start).take(count) {
        let y = (i - start) as u16 * stride;
        let title = text(&v["title"]);
        let cap = &v["cap_wk"][key];
        let usable = &v["usable_now"][key];
        let capacity = app.motion.value(title, cap.as_f64().unwrap_or_default(), false);
        let now = app.motion.value(title, usable.as_f64().unwrap_or_default(), true);
        let ratio = v["ratio_vs_plus"][key].as_f64().map(|n| format!(" [{n:.2}x]")).unwrap_or_default();
        let color = provider_color(title);
        if i == app.scroll[3] {
            tint(f, row(a, y));
        }
        let amount = if cap.is_number() { fmt_tokens(&Value::from(capacity)) } else { "—".into() };
        f.render_widget(
            Line::from(vec![
                format!(" {title:.29} ").fg(color).bold(),
                format!("{amount}/wk").fg(TEXT),
                ratio.fg(GOLD),
                format!(" · {} now", fmt_tokens(usable)).fg(MUTED),
            ]),
            row(a, y),
        );
        let mut bar = row(a, y + 1);
        bar.width = (f64::from(bar.width) * (capacity / max).clamp(0., 1.)).round() as u16;
        if bar.is_empty() {
            continue;
        }
        let parts = segments(v, rows(&app.snap.calibration_matrix), key);
        let total = parts.iter().map(|p| p.2).sum::<f64>();
        let pct = (now / capacity).clamp(0., 1.);
        if parts.len() > 1 && parts.len() == rows(&v["components"]).len() && total > 0. {
            let mut legend = Vec::new();
            let mut cumulative = 0.;
            let mut x = 0;
            for (tag, c, weight) in parts {
                cumulative += weight;
                let end = (f64::from(bar.width) * cumulative / total).round() as u16;
                while x < end {
                    f.buffer_mut()[(bar.x + x, bar.y)].set_char('█').set_fg(c);
                    x += 1;
                }
                legend.push(format!(" ● {}", tag.replace("(mo/4.35)", " mo/4.35")).fg(c));
            }
            if usable.is_number() {
                let x = (f64::from(bar.width - 1) * pct).round() as u16;
                f.buffer_mut()[(bar.x + x, bar.y)].set_char('┃').set_fg(Color::White);
            }
            legend.push("  ┃ usable now".fg(TEXT));
            if stride == 3 {
                f.render_widget(Line::from(legend), row(a, y + 2));
            }
        } else {
            render_hue_bar(f, bar, pct * 100., color, None, 0., false, false, 0., false);
        }
    }
}

fn matrix_row(v: &Value, key: &str, width: u16) -> Line<'static> {
    let weekly = &v["weekly_norm"];
    let pool = text(&v["pool"]);
    let model = text(&v["model"]);
    let c = provider_color(&format!("{pool} {} {model}", text(&v["pool_title"])));
    let monthly = if weekly["subdivided_month"] == true { "[mo/4.35]" } else { "" };
    let mut spans = vec![" ● ".fg(c), format!("{model:<18.18} {monthly:<9} ").fg(TEXT)];
    let one = fmt_tokens(&weekly[format!("per_1pct_wk_{key}")]);
    let full = fmt_tokens(&weekly[format!("cap_wk_{key}")]);
    let usable = fmt_tokens(&v["remaining_est"]["usable_now"][key]);
    let cache = &v["cache_hit_pct"];
    let r = v["cost_model"]["r2"].as_f64();
    if width >= 82 {
        spans.push(format!("{one:>7} ").fg(MUTED));
    }
    spans.push(format!("{full:>8} {usable:>8} ").fg(TEXT));
    let conf = text(&v["confidence"]).to_uppercase();
    if width >= 82 {
        spans.push(format!("{:>3} ", decimal(cache)).fg(CYAN));
        spans.extend(mini(cache.as_f64(), 4, CYAN));
        spans.push(format!(" {:>4} ", r.map(|x| format!("{x:.2}")).unwrap_or_else(|| "—".into())).fg(CYAN));
        spans.extend(mini(r.map(|x| 100. * x), 4, if r.unwrap_or_default() >= 0.8 { EMERALD } else { AMBER }));
        if width >= 96 {
            spans.push(format!(" {:>4} {:>4}", scalar(&v["ratio_5h_to_wk"]), decimal(&v["iqr_pct"])).fg(MUTED));
        }
    }
    if !conf.is_empty() {
        spans.push(format!(" [{conf}]").fg(if conf == "HIGH" { EMERALD } else { AMBER }));
    }
    Line::from(spans)
}

pub fn draw(f: &mut Frame, a: Rect, app: &mut App) {
    let (key, label) = METRICS[app.metric];
    let mut legend = vec![format!(" [M] {key} · {label}  ·  [/] Filter  · ").fg(TEXT)];
    for name in ["Codex", "Gemini", "Claude", "Ultra"] {
        legend.push(format!(" ● {name}").fg(provider_color(name)));
    }
    f.render_widget(Line::from(legend), row(a, 0));
    let body = below(a, 1);
    let height = if a.width < 96 { 13 } else { body.height * 46 / 100 };
    let [top, bottom] = divide(f, body, false, height);
    app.panes = [top, bottom];
    let [left, right] = split(f, top, 58, 7);
    let left = section(f, left, "SUBSCRIPTION BILL SEGMENTED CAPACITY · 1 BILL vs 1 BILL", app.pane == 0);
    bills(f, left, app, key);
    let right = section(f, right, "NNLS COST PHYSICS · SELECTED MODEL", app.pane == 1);
    let matrix: Vec<_> = rows(&app.snap.calibration_matrix)
        .iter()
        .filter(|v| matches_fields(v, &["pool_title", "pool", "model", "confidence"], &app.search))
        .collect();
    let table = section(f, bottom, "CALIBRATION MATRIX · WEEKLY-NORMALIZED", app.pane == 1);
    let label = if a.width >= 82 {
        "   MODEL                             1%  100% WK   USABLE  CACHE%      R²        k IQR%"
    } else {
        "   MODEL                         100% WK   USABLE"
    };
    f.render_widget(label.fg(MUTED), row(table, 0));
    let items = matrix.iter().map(|v| [matrix_row(v, key, a.width)]).collect();
    records(f, below(table, 1), &mut app.right_scroll[3], items);
    if let Some(v) = matrix.get(app.right_scroll[3]) {
        render_nnls_cost_inspector(f, right, v, app.motion.sec());
    }
}
