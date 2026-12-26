//! The picture of the Inbox count for the Windows taskbar button, whose
//! overlay takes pixels rather than a number (see `set_inbox_count`): a deep
//! green disc with the digits in light ink, "9+" above nine.

/// The dev product tile's green and the dark theme's ink (styles.css).
const GREEN: [u8; 3] = [0x12, 0x3c, 0x2d];
const INK: [u8; 3] = [0xd3, 0xda, 0xd6];

/// 5x7 digits 0-9 and then "+", a row each, the leftmost of five bits first.
const GLYPHS: [[u8; 7]; 11] = [
    [0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110],
    [0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110],
    [0b01110, 0b10001, 0b00001, 0b00010, 0b00100, 0b01000, 0b11111],
    [0b11110, 0b00001, 0b00001, 0b01110, 0b00001, 0b00001, 0b11110],
    [0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010],
    [0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110],
    [0b00110, 0b01000, 0b10000, 0b11110, 0b10001, 0b10001, 0b01110],
    [0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000],
    [0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110],
    [0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00010, 0b01100],
    [0b00000, 0b00100, 0b00100, 0b11111, 0b00100, 0b00100, 0b00000],
];
const PLUS: usize = 10;

/// The badge for `count` as `size` x `size` RGBA, rows from the top; none at
/// 0. `size` is a multiple of 16: the glyphs grow by whole pixels.
pub fn draw(count: u32, size: u32) -> Option<Vec<u8>> {
    let glyphs = match count {
        0 => return None,
        1..=9 => vec![count as usize],
        _ => vec![9, PLUS],
    };
    let scale = size / 16;
    // Five columns a glyph, one between two.
    let width = (glyphs.len() as u32 * 6 - 1) * scale;
    let (left, top) = ((size - width) / 2, (size - 7 * scale) / 2);
    let inked = |x: u32, y: u32| {
        let (Some(x), Some(y)) = (x.checked_sub(left), y.checked_sub(top)) else {
            return false;
        };
        if x >= width || y >= 7 * scale {
            return false;
        }
        let (column, row) = (x / scale, (y / scale) as usize);
        column % 6 < 5 && GLYPHS[glyphs[(column / 6) as usize]][row] & (0b10000 >> (column % 6)) != 0
    };
    let radius = size as f32 / 2.0;
    let mut rgba = Vec::with_capacity((size * size * 4) as usize);
    for y in 0..size {
        for x in 0..size {
            let from_centre = (x as f32 + 0.5 - radius).hypot(y as f32 + 0.5 - radius);
            // The disc's edge fades over one pixel.
            let cover = (radius - from_centre + 0.5).clamp(0.0, 1.0);
            let (colour, alpha) = if inked(x, y) {
                (INK, 255)
            } else {
                (GREEN, (cover * 255.0) as u8)
            };
            rgba.extend_from_slice(&colour);
            rgba.push(alpha);
        }
    }
    Some(rgba)
}

#[cfg(test)]
mod tests {
    use super::draw;

    #[test]
    fn each_count_has_its_own_badge_up_to_nine_plus() {
        for size in [16, 32] {
            assert_eq!(draw(0, size), None);
            let badges: Vec<_> = (1..=10).map(|n| draw(n, size).unwrap()).collect();
            for (i, badge) in badges.iter().enumerate() {
                assert_eq!(badge.len(), (size * size * 4) as usize);
                assert!(badge.chunks(4).any(|pixel| pixel[3] > 0));
                assert!(!badges[..i].contains(badge));
            }
            assert_eq!(draw(200, size).unwrap(), badges[9]);
        }
    }
}
