use super::*;
use crate::{fx::*, theme::*};
use crossterm::event::KeyCode as K;
use ratatui::{buffer::Buffer, layout::Rect, style::Style};
use serde_json::json;

#[test]
#[allow(clippy::field_reassign_with_default)]
fn owner_counts_runs_not_project_labels() {
    let mut s = model::Snapshot::default();
    s.teammates = json!({"totals":{"running":2},"active_projects":["alpha"],"active_runs":[{"project":"alpha","status":"running"}]});
    assert_eq!(app::pipelines(&s).1, "Repo unknown");
    s.teammates["totals"]["running"] = json!(1);
    assert_eq!(app::pipelines(&s).1, "CLEAN");
    s.herdr = json!({"active_projects":["ALPHA"]});
    assert_eq!(app::pipelines(&s).1, "CONFLICT: alpha");
}

#[test]
fn focus_and_layout_boundaries() {
    let mut a = App::default();
    let (tx, _rx) = std::sync::mpsc::channel();
    a.shortcut(K::Char('l'), &tx);
    assert!(a.toast.is_none());
    a.shortcut(K::Char('/'), &tx);
    assert!(!a.search_mode);
    assert_eq!(a.toast.as_ref().unwrap().0, "Filter is available on tabs 2–4");
    for tab in [1, 2] {
        a.tab = tab;
        for w in [95, 96] {
            screen(&mut a, w, 26).unwrap();
            assert_eq!(a.panes[0].y == a.panes[1].y, w == 96);
        }
    }
}

#[test]
fn scroll_bills_at_small_size() {
    let mut a = App::default();
    a.snap.subscription_rollups = json!([{"title":"A"},{"title":"B"},{"title":"C"},{"title":"D"},{"title":"Last"}]);
    let (tx, _rx) = std::sync::mpsc::channel();
    for key in [K::Char('4'), K::Left, K::Down, K::Down, K::Down, K::Down] {
        a.shortcut(key, &tx);
    }
    assert!(screen(&mut a, 88, 26).unwrap().contains("Last"));
}

#[test]
fn motion_and_mask() {
    let mut a = App::default();
    assert_eq!(a.hours, 168);
    let (tx, _rx) = std::sync::mpsc::channel();
    for mode in [BgMode::HorizonFlow, BgMode::TelemetryGrid, BgMode::Off, BgMode::ContourDrift] {
        a.shortcut(K::Char('x'), &tx);
        assert_eq!(a.motion.bg_mode, mode);
        let r = Rect::new(0, 0, 80, 32);
        let mut b = Buffer::empty(r);
        b.set_style(r, Style::default().bg(BG));
        for (i, c) in b.content.iter_mut().enumerate() {
            if i % 2 == 0 {
                c.set_char('Z');
            } else if i % 3 == 0 {
                c.set_bg(ROW_SEL);
            }
        }
        apply_ambient_background(&mut b, r, mode, 1., true, 1., Some(0.3));
        apply_coalesce_sweep(&mut b, r, 150., 300.);
        for (i, c) in b.content.iter().enumerate() {
            if i % 2 == 0 {
                assert_eq!(c.symbol(), "Z");
            } else if i % 3 == 0 {
                assert_eq!(c.symbol(), " ");
            }
        }
    }
    a.snap.gateway_deltas = json!({"tok_per_s":42});
    a.snap.llama_swap = json!({"detail":"model TTL 90s"});
    for _ in 0..60 {
        a.motion.ingest(&a.snap);
    }
    assert_eq!(a.motion.tok_history.len(), 48);
    assert_eq!(a.motion.ttl_track.unwrap().1, 90);
}

#[test]
fn live_countdown() {
    let mut a = fixture(br#"{"observed_utc":"2026-12-28T00:00:00Z","paid":{"codex":{"buckets":{"weekly":{"remaining_pct":96,"reset_utc":"2026-12-31T00:00:00Z"}}}},"pace":{"codex|weekly":{"remaining_s":7350}}}"#).unwrap();
    a.motion.fx_enabled = true;
    a.received -= std::time::Duration::from_secs(3600);
    a.tick();
    let out = screen(&mut a, 96, 26).unwrap();
    assert!(out.contains(&widgets::fmt_reset(Some(3750.))) && out.contains("FREE-POOL (0)"), "{out}");
}

#[test]
fn open_canvas() {
    let mut a = fixture(br#"{
        "observed_utc":"2026-12-28T00:00:00Z",
        "paid":{"codex":{"source":"log","buckets":{"weekly":{"remaining_pct":96},"5h":{"remaining_pct":90,"effective_pct":45,"phantom_pct":45}}}},
        "history":{"hours":168,"series":{"codex|weekly":[{"ts_utc":"2026-12-22T00:00:00Z","remaining_pct":80},{"ts_utc":"2026-12-28T00:00:00Z","remaining_pct":96}]}},
        "llama_swap":{"paused":true},"model_performance":[{"model":"Nova","eval_tier":"S","eval_cap_pct":90,"tok_per_s":75}],
        "teammates":{"active_runs":[{"status":"running","project":"one","tokens_total":10}]},
        "herdr":{"active_runs":[{"phase":"reviewing","project":"two","net_lines":42}]},
        "subscription_rollups":[{"title":"Google AI Ultra","components":["agy:Gem:a","agy:Cla:b","Ultra(mo/4.35):a"],"cap_wk":{"eq":120},"usable_now":{"eq":72}}],
        "calibration_matrix":[{"pool":"agy:Gemini Models","model":"a","weekly_norm":{"cap_wk_eq":40},"cache_hit_pct":72,"cost_model":{"r2":0.9}},{"pool":"agy:Claude and GPT models","model":"b","weekly_norm":{"cap_wk_eq":40}},{"pool":"google-ai-ultra","model":"a","weekly_norm":{"cap_wk_eq":40}}]
    }"#).unwrap();
    let p = &a.snap.paid[0];
    assert_eq!(p.hero_bucket().unwrap().window, "weekly");
    assert_eq!(p.burst_5h().unwrap().window, "5h");
    for (tab, labels) in [
        vec!["96% WK", "wk-cap", "▒", "ROUTING CONDUIT", "503 LOCK", "✕"],
        vec!["FRONTIER", "◎"],
        vec!["BLIND REVIEW", "AWAITING HQ", "◉"],
        vec!["NNLS COST", "Cache Read", "┃", "R²", "█", "Ideal fit · no samples"],
    ]
    .into_iter()
    .enumerate()
    {
        a.tab = tab;
        for (w, h) in [(120, 36), (96, 26), (88, 26), (64, 23), (1, 1)] {
            let out = screen(&mut a, w, h).unwrap();
            assert!(!out.contains(['╭', '╮', '┌', '┐', '└', '┘']));
            assert_eq!(out, screen(&mut a, w, h).unwrap());
            if w == 120 {
                for label in &labels {
                    assert!(out.contains(label), "{label}\n{out}");
                }
                if tab == 0 || tab == 2 {
                    assert!(out.chars().any(|c| ('\u{2801}'..='\u{28ff}').contains(&c)));
                }
                if tab == 3 {
                    let mut t = Terminal::new(TestBackend::new(w, h)).unwrap();
                    t.draw(|f| ui_cockpit::draw(f, &mut a)).unwrap();
                    for color in [CYAN, VIOLET, GOLD] {
                        assert!(t.backend().buffer().content.iter().any(|c| c.fg == color && c.symbol() == "█"));
                    }
                }
            }
        }
    }
}
