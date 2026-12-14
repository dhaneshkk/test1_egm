//! Read-only access to a project's checkout: the design doc and its git history, the goldfish
//! reviews and the evidence record egm-dsh wrote under `.egm-dsh/`. The audit log holds only
//! hashes and verdicts; the words people read come from here.
//!
//! Every path is built from a validated feature slug or a doc path checked to stay inside the
//! checkout, and git runs with fixed arguments (no shell).

use crate::config::valid_name;
use serde_json::Value;
use std::path::{Component, Path, PathBuf};
use std::process::Command;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Revision {
    pub commit: String,
    pub date: String,
    pub author: String,
    pub subject: String,
}

/// `doc` must be a plain relative path inside the checkout.
pub fn doc_path(checkout: &Path, doc: &str) -> Option<PathBuf> {
    let p = Path::new(doc);
    if doc.is_empty() || p.is_absolute() || !p.components().all(|c| matches!(c, Component::Normal(_))) {
        return None;
    }
    Some(checkout.join(p))
}

pub fn read_doc(checkout: &Path, doc: &str) -> Option<String> {
    std::fs::read_to_string(doc_path(checkout, doc)?).ok()
}

fn git(checkout: &Path, args: &[&str]) -> Option<String> {
    let out = Command::new("git").arg("-C").arg(checkout).args(args).env("GIT_CONFIG_NOSYSTEM", "1").output().ok()?;
    out.status.success().then(|| String::from_utf8_lossy(&out.stdout).into_owned())
}

/// The doc's commits, newest first (at most 50).
pub fn revisions(checkout: &Path, doc: &str) -> Vec<Revision> {
    if doc_path(checkout, doc).is_none() {
        return vec![];
    }
    let Some(out) = git(checkout, &["log", "-n", "50", "--format=%H%x09%cI%x09%an%x09%s", "--", doc]) else { return vec![] };
    out.lines()
        .filter_map(|l| {
            let mut it = l.splitn(4, '\t');
            Some(Revision { commit: it.next()?.into(), date: it.next()?.into(), author: it.next()?.into(), subject: it.next().unwrap_or_default().into() })
        })
        .collect()
}

pub fn valid_commit(c: &str) -> bool {
    (7..=40).contains(&c.len()) && c.bytes().all(|b| b.is_ascii_hexdigit())
}

/// The doc as it was at `commit`.
pub fn doc_at(checkout: &Path, doc: &str, commit: &str) -> Option<String> {
    if !valid_commit(commit) || doc_path(checkout, doc).is_none() {
        return None;
    }
    git(checkout, &["show", &format!("{commit}:{doc}")])
}

/// The goldfish reviews of a feature, oldest first: `(round, review JSON)`.
pub fn reviews(checkout: &Path, slug: &str) -> Vec<(u32, Value)> {
    if !valid_name(slug) {
        return vec![];
    }
    let dir = checkout.join(".egm-dsh").join("reviews");
    let Ok(rd) = std::fs::read_dir(&dir) else { return vec![] };
    let mut out: Vec<(u32, Value)> = rd
        .filter_map(|e| {
            let name = e.ok()?.file_name().into_string().ok()?;
            let n: u32 = name.strip_prefix(&format!("{slug}-"))?.strip_suffix(".json")?.parse().ok()?;
            let v = serde_json::from_str(&std::fs::read_to_string(dir.join(&name)).ok()?).ok()?;
            Some((n, v))
        })
        .collect();
    out.sort_by_key(|(n, _)| *n);
    out
}

/// A stepped goldfish review (`egm-dsh goldfish --step`) as the run panel shows it.
#[derive(Debug, Clone, PartialEq)]
pub struct StepProgress {
    /// The stages a stepped review runs here, in order, with whether each was shown.
    pub stages: Vec<(&'static str, bool)>,
    /// The project reviews in one combined session, so it cannot step.
    pub combined: bool,
}

impl StepProgress {
    pub fn started(&self) -> bool {
        self.stages.iter().any(|(_, shown)| *shown)
    }

    /// The stage the next step runs; `None` once every stage was shown (the next step decides).
    pub fn next(&self) -> Option<&'static str> {
        self.stages.iter().find(|(_, shown)| !shown).map(|(n, _)| *n)
    }
}

/// Read from the checkout: the project's config (which stages are on) and the stepped
/// review in progress, if any. Anything unreadable reads as the defaults, nothing shown.
pub fn step_progress(checkout: &Path, slug: &str) -> StepProgress {
    use egm_core::goldfish::{stage_name, step_order, StepState};
    let egm = checkout.join(".egm-dsh");
    let config: egm_core::project::Config =
        std::fs::read_to_string(egm.join("config.json")).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default();
    let state: StepState = if valid_name(slug) {
        std::fs::read_to_string(egm.join("steps").join(format!("{slug}.json"))).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default()
    } else {
        StepState::default()
    };
    StepProgress {
        stages: step_order(&config.off_stages()).into_iter().map(|s| (stage_name(s), state.shown.contains(&s))).collect(),
        combined: config.goldfish_mode == egm_core::project::GoldfishMode::Combined,
    }
}

/// The evidence record `egm-dsh gate` wrote, if any.
pub fn evidence(checkout: &Path, slug: &str) -> Option<Value> {
    if !valid_name(slug) {
        return None;
    }
    serde_json::from_str(&std::fs::read_to_string(checkout.join(".egm-dsh").join("evidence").join(format!("{slug}.json"))).ok()?).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_stay_inside_the_checkout() {
        let c = Path::new("/srv/jot");
        assert_eq!(doc_path(c, "docs/a.md"), Some(PathBuf::from("/srv/jot/docs/a.md")));
        for bad in ["", "/etc/passwd", "../x", "docs/../../x", "./a.md"] {
            assert_eq!(doc_path(c, bad), None, "{bad}");
        }
        assert!(valid_commit("abc1234") && !valid_commit("abc") && !valid_commit("--help") && !valid_commit("HEAD~1"));
    }

    #[test]
    fn step_progress_follows_the_config_and_the_stepped_review() {
        let dir = std::env::temp_dir().join(format!("egm-web-steps-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join(".egm-dsh/steps")).unwrap();
        // no config, nothing started: the default stages, nothing shown
        let none = step_progress(&dir, "f");
        assert_eq!(none.stages.iter().map(|s| s.0).collect::<Vec<_>>(), ["zoom-out", "comprehension", "critic", "readiness"]);
        assert!(!none.started() && none.next() == Some("zoom-out") && !none.combined);
        // codebase-details on, two stages shown
        let mut cfg = egm_core::project::Config { codebase_details_stage: true, ..Default::default() };
        std::fs::write(dir.join(".egm-dsh/config.json"), serde_json::to_string(&cfg).unwrap()).unwrap();
        std::fs::write(dir.join(".egm-dsh/steps/f.json"), r#"{"shown": ["zoom-out", "comprehension"]}"#).unwrap();
        let s = step_progress(&dir, "f");
        assert_eq!(s.stages, [("zoom-out", true), ("comprehension", true), ("critic", false), ("codebase-details", false), ("readiness", false)]);
        assert_eq!((s.started(), s.next()), (true, Some("critic")));
        // every stage shown: the next click decides
        std::fs::write(dir.join(".egm-dsh/steps/f.json"), r#"{"shown": ["zoom-out", "comprehension", "critic", "codebase-details", "readiness"]}"#).unwrap();
        assert_eq!(step_progress(&dir, "f").next(), None);
        // a bad name never reads a path; combined mode cannot step
        assert!(!step_progress(&dir, "../f").started());
        cfg.goldfish_mode = egm_core::project::GoldfishMode::Combined;
        std::fs::write(dir.join(".egm-dsh/config.json"), serde_json::to_string(&cfg).unwrap()).unwrap();
        assert!(step_progress(&dir, "f").combined);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn reads_reviews_and_history_from_a_repo() {
        let dir = std::env::temp_dir().join(format!("egm-web-co-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join(".egm-dsh/reviews")).unwrap();
        std::fs::create_dir_all(dir.join("docs")).unwrap();
        let g = |args: &[&str]| assert!(Command::new("git").arg("-C").arg(&dir).args(args).status().unwrap().success());
        g(&["init", "-q"]);
        g(&["config", "user.email", "t@example.com"]);
        g(&["config", "user.name", "T"]);
        std::fs::write(dir.join("docs/f.md"), "one\n").unwrap();
        g(&["add", "."]);
        g(&["commit", "-qm", "first"]);
        std::fs::write(dir.join("docs/f.md"), "two\n").unwrap();
        g(&["commit", "-qam", "second"]);
        let revs = revisions(&dir, "docs/f.md");
        assert_eq!(revs.iter().map(|r| r.subject.as_str()).collect::<Vec<_>>(), ["second", "first"]);
        assert_eq!(doc_at(&dir, "docs/f.md", &revs[1].commit).as_deref(), Some("one\n"));
        assert_eq!(read_doc(&dir, "docs/f.md").as_deref(), Some("two\n"));
        std::fs::write(dir.join(".egm-dsh/reviews/f-2.json"), r#"{"verdict":"ready"}"#).unwrap();
        std::fs::write(dir.join(".egm-dsh/reviews/f-1.json"), r#"{"verdict":"not-ready"}"#).unwrap();
        std::fs::write(dir.join(".egm-dsh/reviews/fx-1.json"), r#"{}"#).unwrap();
        let r = reviews(&dir, "f");
        assert_eq!(r.iter().map(|(n, v)| (*n, v["verdict"].as_str().unwrap())).collect::<Vec<_>>(), [(1, "not-ready"), (2, "ready")]);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
