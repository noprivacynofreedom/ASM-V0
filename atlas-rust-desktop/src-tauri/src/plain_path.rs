//! Tauri's `resource_dir()` and `Path::canonicalize()` return `\\?\C:\...` paths on Windows.
//! Node (the Playwright driver), cmd.exe and git fail on that prefix. So each path that goes to a
//! child process passes through `plain_path` first.
use std::path::PathBuf;

/// Longest path the classic Windows API takes without the `\\?\` prefix.
const MAX_PATH: usize = 260;

/// Room that must stay free below a plain path: the longest file path inside the bundled runtime,
/// relative to its root, with the separator (158 + 1 on 2026-11-28, rounded up).
const ROOM_BELOW: usize = 160;

/// `\\?\C:\dir\file` becomes `C:\dir\file`. All other paths stay as they are: UNC and device paths,
/// paths with a part that only the prefixed form can name, and paths so long that a bundled file
/// below them would pass MAX_PATH. Such an install keeps the prefix, as it did before.
pub fn plain_path(path: PathBuf) -> PathBuf {
    let Some(rest) = path.to_str().and_then(|text| text.strip_prefix(r"\\?\")) else {
        return path;
    };
    let bytes = rest.as_bytes();
    let on_drive = bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && bytes[2] == b'\\';
    // Windows measures a path in UTF-16 units.
    let too_long = rest.encode_utf16().count() + ROOM_BELOW >= MAX_PATH;
    if !on_drive || too_long || rest[3..].split('\\').any(needs_prefix) {
        return path;
    }
    PathBuf::from(rest)
}

/// Without the prefix, Windows drops a final dot or space and treats device names as devices
/// (CON, PRN, AUX, NUL, COM0-9, LPT0-9 and COM/LPT with a superscript 1, 2 or 3, each with any extension).
fn needs_prefix(part: &str) -> bool {
    let stem = part.split('.').next().unwrap_or("").to_ascii_uppercase();
    let mut letters = stem.chars();
    let name: String = letters.by_ref().take(3).collect();
    let numbered = matches!(name.as_str(), "COM" | "LPT")
        && matches!(letters.next(), Some('0'..='9' | '\u{b9}' | '\u{b2}' | '\u{b3}'))
        && letters.next().is_none();
    part.ends_with('.')
        || part.ends_with(' ')
        || matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || numbered
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plain(text: &str) -> String {
        plain_path(PathBuf::from(text))
            .to_str()
            .unwrap()
            .to_owned()
    }

    #[test]
    fn drive_path_loses_the_prefix() {
        assert_eq!(
            plain(r"\\?\C:\Users\me\AppData\Local\atlas-chat\app\atlas"),
            r"C:\Users\me\AppData\Local\atlas-chat\app\atlas"
        );
        assert_eq!(plain(r"\\?\d:\app"), r"d:\app");
    }

    #[test]
    fn path_without_prefix_is_unchanged() {
        assert_eq!(plain(r"C:\Users\me\app"), r"C:\Users\me\app");
        assert_eq!(plain("/opt/atlas/app"), "/opt/atlas/app");
    }

    #[test]
    fn unc_and_device_paths_keep_the_prefix() {
        assert_eq!(plain(r"\\?\UNC\server\share\app"), r"\\?\UNC\server\share\app");
        assert_eq!(plain(r"\\?\Volume{1234}\app"), r"\\?\Volume{1234}\app");
    }

    #[test]
    fn too_long_path_keeps_the_prefix() {
        let long = format!(r"\\?\C:\{}", "a".repeat(MAX_PATH));
        assert_eq!(plain(&long), long);
    }

    /// A root that leaves no room for the longest bundled file stays as it was before: with the
    /// prefix the backend can still open that file, without it the file is past MAX_PATH.
    #[test]
    fn prefix_goes_only_when_bundled_files_still_fit() {
        let longest_plain = MAX_PATH - ROOM_BELOW - 1;
        let fits = format!(r"C:\{}", "a".repeat(longest_plain - 3));
        assert_eq!(plain(&format!(r"\\?\{fits}")), fits);
        let too_deep = format!(r"\\?\C:\{}", "a".repeat(longest_plain - 2));
        assert_eq!(plain(&too_deep), too_deep);
    }

    /// Windows counts UTF-16 units, not UTF-8 bytes: 90 CJK letters are 90 units but 270 bytes.
    #[test]
    fn length_is_counted_in_utf16_units() {
        let short = format!(r"C:\{}\atlas", "\u{754c}".repeat(90));
        assert!(short.len() >= MAX_PATH);
        assert_eq!(plain(&format!(r"\\?\{short}")), short);
    }

    #[test]
    fn part_that_needs_the_prefix_keeps_it() {
        assert_eq!(plain(r"\\?\C:\data\aux\file"), r"\\?\C:\data\aux\file");
        assert_eq!(plain(r"\\?\C:\data\NUL.txt"), r"\\?\C:\data\NUL.txt");
        assert_eq!(plain(r"\\?\C:\data\name.\file"), r"\\?\C:\data\name.\file");
        assert_eq!(plain(r"\\?\C:\data\name \file"), r"\\?\C:\data\name \file");
        for device in ["com0", "COM9", "COM\u{b9}", "lpt\u{b2}.log", "LPT\u{b3}"] {
            let path = format!(r"\\?\C:\data\{device}\file");
            assert_eq!(plain(&path), path, "{device}");
        }
        assert_eq!(plain(r"\\?\C:\data\COM10\file"), r"C:\data\COM10\file");
        assert_eq!(plain(r"\\?\C:\data\common\file"), r"C:\data\common\file");
    }
}
