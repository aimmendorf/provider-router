use crate::{app::App, client, client::ClientCommand, theme::*, widgets::*};
use crossterm::event::{KeyCode as K, KeyEvent, KeyModifiers};
use ratatui::{prelude::*, widgets::Clear};
use std::{io, sync::mpsc::Sender};

pub fn validate_loopback_url(url: &str) -> Option<String> {
    let port = url.rsplit_once(':')?.1;
    port.parse::<u16>().ok()?;
    client::address(url).map(|addr| format!("http://{addr}"))
}

pub fn open_loopback_browser(url: &str) -> io::Result<()> {
    let target = validate_loopback_url(url).ok_or(io::ErrorKind::InvalidInput)?;
    launch(&target)
}

#[cfg(all(windows, not(test)))]
fn launch(target: &str) -> io::Result<()> {
    use std::{
        env,
        path::PathBuf,
        process::{Command, Stdio},
    };
    let spawn = |path: PathBuf| {
        Command::new(path)
            .arg(target)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map(|_| ())
    };
    let installed = ["ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"]
        .into_iter()
        .filter_map(env::var_os)
        .map(|root| PathBuf::from(root).join(r"BraveSoftware\Brave-Browser\Application\brave.exe"));
    let path = env::var_os("PATH").unwrap_or_default();
    let on_path = env::split_paths(&path).map(|dir| dir.join("brave.exe"));
    for exe in installed.chain(on_path) {
        if exe.is_absolute() && exe.is_file() && spawn(exe).is_ok() {
            return Ok(());
        }
    }
    let root = env::var_os("SystemRoot").ok_or(io::ErrorKind::NotFound)?;
    spawn(PathBuf::from(root).join("explorer.exe"))
}

#[cfg(any(not(windows), test))]
fn launch(_: &str) -> io::Result<()> {
    Err(io::ErrorKind::Unsupported.into())
}

#[derive(Clone, Copy)]
enum Action {
    Key(char),
    Cooldown(&'static str),
}
use Action::*;
const ACTIONS: &[(&str, Action)] = &[
    ("Force Full Refresh", Key('r')),
    ("Cycle Background / Motion FX", Key('x')),
    ("Toggle GPU Gaming Lock", Key('g')),
    ("Unload All Local Models", Key('u')),
    ("Cycle Burn Horizon 6h / 24h / 7d", Key('t')),
    ("Cycle Calibration Metric eq / tot / io / out", Key('m')),
    ("Toggle Archived FreePool Providers", Key('a')),
    ("Open Bifrost Web UI in Brave [B]", Key('b')),
    ("Open llama-swap Web UI in Brave [L]", Key('L')),
    ("Clear Cooldown: agy", Cooldown("agy")),
    ("Clear Cooldown: codex", Cooldown("codex")),
    ("Clear Cooldown: google", Cooldown("google")),
    ("Jump to Tab 1 · Cockpit", Key('1')),
    ("Jump to Tab 2 · FreePool", Key('2')),
    ("Jump to Tab 3 · Pipelines", Key('3')),
    ("Jump to Tab 4 · Calibration", Key('4')),
];

fn actions(query: &str) -> impl Iterator<Item = (&'static str, Action)> {
    let q = query.to_lowercase();
    ACTIONS
        .iter()
        .copied()
        .filter(move |(label, _)| label.to_lowercase().contains(&q))
}

fn edit(query: &mut String, key: K) {
    match key {
        K::Char(c) if !c.is_control() => query.push(c),
        K::Backspace => {
            query.pop();
        }
        _ => {}
    }
}

fn palette(app: &mut App, key: K, tx: &Sender<ClientCommand>) {
    let mut choices = actions(&app.palette_query);
    match key {
        K::Esc => app.palette_open = false,
        K::Up => app.palette_idx = app.palette_idx.saturating_sub(1),
        K::Down => app.palette_idx = (app.palette_idx + 1).min(choices.count().saturating_sub(1)),
        K::Enter => {
            if let Some((label, action)) = choices.nth(app.palette_idx) {
                app.palette_open = false;
                app.notice(label.into());
                match action {
                    Key(c) => app.shortcut(K::Char(c), tx),
                    Cooldown(slug) => app.send(ClientCommand::ClearCooldown(slug.into()), tx),
                }
            }
        }
        K::Char(_) | K::Backspace => {
            edit(&mut app.palette_query, key);
            app.palette_idx = 0;
        }
        _ => {}
    }
}

pub fn handle(app: &mut App, key: KeyEvent, tx: &Sender<ClientCommand>) -> bool {
    if app.help_open {
        if matches!(key.code, K::Char('?') | K::Esc) {
            app.help_open = false;
        }
    } else if app.palette_open {
        palette(app, key.code, tx);
    } else if app.search_mode {
        match key.code {
            K::Esc => {
                app.search.clear();
                app.search_mode = false;
            }
            K::Enter => app.search_mode = false,
            _ => {
                edit(&mut app.search, key.code);
                app.scroll.fill(0);
                app.right_scroll.fill(0);
            }
        }
    } else if key.code == K::Char('?') {
        app.help_open = true;
    } else if key.code == K::Char(':')
        || (key.modifiers.contains(KeyModifiers::CONTROL) && matches!(key.code, K::Char('p' | 'P')))
    {
        app.palette_open = true;
        app.palette_query.clear();
        app.palette_idx = 0;
    } else {
        return false;
    }
    true
}

const HELP: &[(&str, &str)] = &[
    ("1–4 / Tab", "Jump to tab / next tab"),
    ("← → / h l", "Focus pane • or click its contents"),
    ("↑ ↓ / k j", "Select row • or use wheel"),
    ("/", "Filter tabs 2–4 • Enter keeps query"),
    ("Ctrl+P / :", "Commands • ↑ ↓ select • Enter runs"),
    ("A / M", "Archived providers / calibration metric"),
    ("T", "Burn horizon 6h → 24h → 7d"),
    ("R / G / U", "Refresh / gaming lock / unload all"),
    ("B / Shift+L", "Open Bifrost / llama-swap"),
    ("X", "Cycle background / motion FX"),
    ("?", "Toggle this help"),
    ("Esc / Q", "Close, clear filter, then quit / quit"),
];

pub fn draw(f: &mut Frame, app: &App) {
    if !app.help_open && !app.palette_open {
        return;
    }
    let screen = f.area();
    let (title, height) = if app.help_open {
        ("Help", 14)
    } else {
        ("Command Palette", 20)
    };
    let width = 60;
    let popup = Rect::new(
        (screen.width - width) / 2,
        (screen.height - height) / 2,
        width,
        height,
    );
    f.render_widget(Clear, popup);
    let overlay_block = crate::theme::overlay_block(title, true);
    let area = overlay_block.inner(popup);
    f.render_widget(overlay_block, popup);
    if app.help_open {
        for (i, (keys, desc)) in HELP.iter().enumerate() {
            let line = Line::from(vec![format!(" {keys:14}").fg(CYAN), (*desc).fg(TEXT)]);
            f.render_widget(line, row(area, i as u16));
        }
    } else {
        f.render_widget(format!(" > {}▏", app.palette_query).fg(GOLD), row(area, 0));
        let mut choices = actions(&app.palette_query).peekable();
        if choices.peek().is_none() {
            f.render_widget(" No matching commands".fg(MUTED), row(area, 1));
        }
        for (i, (name, _)) in choices.enumerate() {
            let line = if i == app.palette_idx {
                format!(" ▸ {name:53}").fg(BG).bg(CYAN).bold()
            } else {
                format!("   {name}").fg(TEXT)
            };
            f.render_widget(line, row(area, i as u16 + 1));
        }
        f.render_widget(
            " ↑↓ Select    Enter Run    Esc Close".fg(MUTED),
            row(area, 17),
        );
    }
}
