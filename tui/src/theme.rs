use ratatui::{
    style::{Color, Stylize},
    text::Span,
    widgets::{Block, BorderType},
};
use Color::Rgb;
pub const BG: Color = Rgb(9, 13, 20);
pub const HAIRLINE: Color = Rgb(30, 41, 59);
pub const ROW_SEL: Color = Rgb(22, 32, 46);

pub fn provider_color(name: &str) -> Color {
    let name = name.to_lowercase();
    for (tag, color) in [("ultra", GOLD), ("codex", EMERALD), ("cla", VIOLET),
        ("anthropic", VIOLET), ("crit", CORAL), ("alert", CORAL), ("over", AMBER), ("quick", AMBER)] {
        if name.contains(tag) { return color; }
    }
    CYAN
}

pub fn mix_rgb(a: Color, b: Color, t: f64) -> Color {
    let blend = |x: u8, y: u8| (x as f64 + (y as f64 - x as f64) * t.clamp(0., 1.)).round() as u8;
    match (a, b) {
        (Rgb(r,g,b), Rgb(x,y,z)) => Rgb(blend(r,x), blend(g,y), blend(b,z)),
        _ => b,
    }
}

pub fn hue_track(c: Color) -> Color { mix_rgb(BG, c, 0.2) }
pub const SURFACE: Color = Rgb(21, 27, 35);
pub const SURFACE_ALT: Color = Rgb(28, 36, 48);
pub const BORDER: Color = Rgb(44, 54, 72);
pub const BORDER_FOCUS: Color = CYAN;
pub const TEXT: Color = Rgb(226, 232, 240);
pub const MUTED: Color = Rgb(125, 138, 158);
pub const CYAN: Color = Rgb(56, 189, 248);
pub const EMERALD: Color = Rgb(52, 211, 153);
pub const TEAL: Color = Rgb(45, 212, 191);
pub const AMBER: Color = Rgb(251, 191, 36);
pub const CORAL: Color = Rgb(251, 113, 133);
pub const VIOLET: Color = Rgb(167, 139, 250);
pub const GOLD: Color = Rgb(250, 204, 21);

pub fn health_color(p: f64) -> Color {
    if p <= 10. {
        CORAL
    } else if p < 30. {
        AMBER
    } else {
        EMERALD
    }
}
pub fn pill(label: impl Into<String>, fg: Color, bg: Color) -> Span<'static> {
    Span::styled(format!(" {} ", label.into()), fg).bg(bg).bold()
}
pub fn pace_badge(status: &str) -> Span<'static> {
    let (label, c) = match status {
        "critical" => ("[CRIT]", CORAL),
        "over" => ("[OVER]", AMBER),
        "on_pace" => ("[ON PACE]", CYAN),
        "under" => ("[UNDER]", EMERALD),
        _ => ("[--]", MUTED),
    };
    pill(label, c, SURFACE_ALT)
}
pub fn overlay_block(title: impl Into<String>, focused: bool) -> Block<'static> {
    Block::bordered()
        .border_type(BorderType::Rounded)
        .bg(SURFACE)
        .border_style(if focused { BORDER_FOCUS } else { BORDER })
        .title(Span::styled(format!(" {} ", title.into()), if focused { CYAN } else { TEXT }).bold())
}
