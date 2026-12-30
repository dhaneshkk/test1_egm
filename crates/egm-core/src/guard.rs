//! egm-dsh's own state, held out of a writing agent's reach.
//!
//! A tester or builder session can write anywhere in the workspace, and `.egm-dsh/` is in
//! the workspace: the gate's thresholds, the feature records and the frozen copies of the
//! tests. dsh cannot make a folder read-only inside a writable workspace, so egm-dsh takes
//! a copy before the session and compares after it. Whatever the session changed there is
//! put back, and the caller rejects the session's work.
//!
//! Everything under `.egm-dsh/` is guarded except what egm-dsh and dsh themselves write
//! while a session runs ([`LIVE`]). A new kind of state is therefore guarded by default.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

/// Written by egm-dsh or dsh during a session, so a change there proves nothing.
const LIVE: [&str; 6] = ["lock", "sessions.json", "spent", "sessions", "mock-sessions", "dsh"];

#[derive(Clone, Debug, PartialEq, Eq)]
enum Entry {
    File(Vec<u8>),
    Link(PathBuf),
}

/// The guarded state as it was before a session.
pub struct Snapshot {
    dir: PathBuf,
    entries: BTreeMap<String, Entry>,
}

fn scan(root: &Path, dir: &Path, out: &mut BTreeMap<String, Entry>) -> std::io::Result<()> {
    for e in std::fs::read_dir(dir)? {
        let path = e?.path();
        let rel = path.strip_prefix(root).unwrap_or(&path).to_string_lossy().replace('\\', "/");
        if LIVE.contains(&rel.as_str()) {
            continue;
        }
        let kind = std::fs::symlink_metadata(&path)?.file_type();
        if kind.is_symlink() {
            out.insert(rel, Entry::Link(std::fs::read_link(&path)?));
        } else if kind.is_dir() {
            scan(root, &path, out)?;
        } else if kind.is_file() {
            out.insert(rel, Entry::File(std::fs::read(&path)?));
        }
    }
    Ok(())
}

fn is_real_dir(p: &Path) -> bool {
    std::fs::symlink_metadata(p).is_ok_and(|m| m.is_dir())
}

/// Remove whatever is at `p`, without following a link.
fn remove(p: &Path) -> std::io::Result<()> {
    match std::fs::symlink_metadata(p) {
        Ok(m) if m.is_dir() => std::fs::remove_dir_all(p),
        Ok(_) => std::fs::remove_file(p),
        Err(_) => Ok(()),
    }
}

impl Snapshot {
    pub fn take(egm_dir: &Path) -> std::io::Result<Snapshot> {
        let mut entries = BTreeMap::new();
        scan(egm_dir, egm_dir, &mut entries)?;
        Ok(Snapshot { dir: egm_dir.to_path_buf(), entries })
    }

    /// Put back everything that differs; returns the paths that did (relative to `.egm-dsh/`).
    pub fn restore(&self) -> std::io::Result<Vec<String>> {
        if !is_real_dir(&self.dir) {
            remove(&self.dir)?;
            std::fs::create_dir_all(&self.dir)?;
        }
        let mut now = BTreeMap::new();
        scan(&self.dir, &self.dir, &mut now)?;
        let mut changed: Vec<String> = Vec::new();
        // what the session added goes first: an added link may stand where a folder was
        for rel in now.keys().filter(|r| !self.entries.contains_key(*r)) {
            remove(&self.dir.join(rel))?;
            changed.push(rel.clone());
        }
        for (rel, want) in &self.entries {
            if now.get(rel) == Some(want) {
                continue;
            }
            let path = self.dir.join(rel);
            remove(&path)?;
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent)?;
            }
            match want {
                Entry::File(bytes) => std::fs::write(&path, bytes)?,
                #[cfg(unix)]
                Entry::Link(to) => std::os::unix::fs::symlink(to, &path)?,
                #[cfg(not(unix))]
                Entry::Link(_) => {}
            }
            changed.push(rel.clone());
        }
        changed.sort();
        Ok(changed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn state() -> PathBuf {
        let d = crate::safety::scratch_dir("guard");
        for (f, t) in [("config.json", "{\"min\": 60}"), ("features/x.json", "{}"), ("frozen/x/tests/t.py", "assert add(1) == 2"), ("lock", "1"), ("spent/x.json", "1")] {
            std::fs::create_dir_all(d.join(f).parent().unwrap()).unwrap();
            std::fs::write(d.join(f), t).unwrap();
        }
        d
    }

    #[test]
    fn a_session_cannot_change_the_rules_records_or_frozen_copies() {
        let d = state();
        let s = Snapshot::take(&d).unwrap();
        std::fs::write(d.join("config.json"), "{\"min\": 0}").unwrap();
        std::fs::write(d.join("frozen/x/tests/t.py"), "assert True").unwrap();
        std::fs::remove_file(d.join("features/x.json")).unwrap();
        std::fs::create_dir_all(d.join("evidence")).unwrap();
        std::fs::write(d.join("evidence/x.json"), "{\"passed\": true}").unwrap();
        assert_eq!(s.restore().unwrap(), ["config.json", "evidence/x.json", "features/x.json", "frozen/x/tests/t.py"]);
        assert_eq!(std::fs::read_to_string(d.join("config.json")).unwrap(), "{\"min\": 60}");
        assert_eq!(std::fs::read_to_string(d.join("frozen/x/tests/t.py")).unwrap(), "assert add(1) == 2");
        assert!(d.join("features/x.json").is_file() && !d.join("evidence/x.json").exists());
        assert!(s.restore().unwrap().is_empty(), "restored exactly");
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn what_egm_writes_during_a_session_is_not_a_change() {
        let d = state();
        let s = Snapshot::take(&d).unwrap();
        for f in ["lock", "sessions.json", "spent/x.json", "dsh/builder.patch.yml", "sessions/a.json"] {
            std::fs::create_dir_all(d.join(f).parent().unwrap()).unwrap();
            std::fs::write(d.join(f), "2").unwrap();
        }
        assert!(s.restore().unwrap().is_empty());
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn links_are_replaced_never_followed() {
        let d = state();
        let outside = state();
        let s = Snapshot::take(&d).unwrap();
        std::fs::remove_dir_all(d.join("frozen")).unwrap();
        std::os::unix::fs::symlink(outside.join("frozen"), d.join("frozen")).unwrap();
        std::fs::write(outside.join("frozen/x/tests/t.py"), "outside").unwrap();
        assert!(s.restore().unwrap().contains(&"frozen/x/tests/t.py".to_string()));
        assert!(is_real_dir(&d.join("frozen")));
        assert_eq!(std::fs::read_to_string(outside.join("frozen/x/tests/t.py")).unwrap(), "outside", "the link's target is untouched");
        // the whole folder swapped for a link
        std::fs::remove_dir_all(&d).unwrap();
        std::os::unix::fs::symlink(&outside, &d).unwrap();
        assert!(!s.restore().unwrap().is_empty());
        assert!(is_real_dir(&d));
        assert_eq!(std::fs::read_to_string(d.join("config.json")).unwrap(), "{\"min\": 60}");
        std::fs::remove_dir_all(&d).unwrap();
        std::fs::remove_dir_all(&outside).unwrap();
    }
}
