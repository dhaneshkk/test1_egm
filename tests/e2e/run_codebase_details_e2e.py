"""End-to-end test of the opt-in codebase-details stage (upstream EGM's Codebase
Details Goldfish), on the real DeepSeek Harness binary (model faked by
fake_deepseek.py, full request bodies captured). Balanced preset, one readiness reader.

The delete design doc (corpus `delete-stable-ids`) is reviewed in four projects:

  * OFF:   the default config. The doc wrongly says `add` already never reuses ids;
           the scripted standard reviewers miss it. READY, and no codebase-details
           request is ever made (the stage is off).
  * WRONG: `set-review --codebase-details`, same doc. The stage quotes the false
           claim and cites `jot/cli.py`; grounding finds the quote, the verifier
           confirms it: NOT READY. Its request carried the persona, the doc and the
           linked `jot/cli.py`, and nothing the doc does not link.
  * MAJOR: the correct doc; the stage reports only a Major: READY, Major shown.
  * FAKE:  the correct doc; the stage claims a Blocker quoting words the doc does
           not contain: grounding drops it, READY.

usage: python3 run_codebase_details_e2e.py EGM_BINARY DSH_COMMAND...
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SAMPLE = HERE.parent.parent / "sample"
CORPUS = HERE.parent.parent / "bench" / "corpus"
EGM, DSH = str(Path(sys.argv[1]).resolve()), sys.argv[2:]
DOC = "docs/designs/delete.md"
RIGHT = (CORPUS / "delete-stable-ids.md").read_text()
TRUE_CLAIM = ("Because `add` assigns `len(notes) + 1`, deleting would let a new note reuse a live id; "
              "`add` changes to `max((n[\"id\"] for n in notes), default=0) + 1`, which gives the same ids as today for files that never had a deletion.")
FALSE_CLAIM = "Today `add` already assigns `max(id) + 1`, so ids are never reused and `add` needs no change."
assert TRUE_CLAIM in RIGHT, "the corpus doc changed; update this test"
WRONG = RIGHT.replace(TRUE_CLAIM, FALSE_CLAIM)
CONTRADICTION = "The doc says ids are never reused, but `add` in jot/cli.py assigns `len(notes) + 1`, so a deletion frees an id."
MAJOR = "Link the file that saves notes.json so readers can check the save path."
FAKE = "The doc says delete also archives the note, but jot/cli.py has no archive."
PERSONA = "Codebase Details Goldfish"
MARKER = "how the existing code works today"   # the stage's task text (goldfish.rs SCHEMAS)
UNLINKED = "UNLINKED-FILE-MARKER-7f3a"
CASES = ("OFF", "WRONG", "MAJOR", "FAKE")


def wait_port(port, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"the local server on port {port} did not start within {timeout}s")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def rules_for(case):
    read = {"tool": "read", "args": {"file_path": DOC}}
    answers = {
        "In your own words": {"problem": "Mistyped notes stay forever.", "current_mechanism": "Notes are a JSON list.",
                              "proposed_change": "A delete command.", "unclear": []},
        "Act as an expert reviewer": {"findings": []},
        "Zoom out and judge": {"findings": []},
        "engineer who must implement": {"ready": True, "blocking_questions": []},
    }
    cd = {
        "WRONG": [{"severity": "Blocker", "issue": CONTRADICTION, "cites": "jot/cli.py", "quote": "so ids are never reused", "search_terms": []}],
        "MAJOR": [{"severity": "Major", "issue": MAJOR, "cites": "Technical plan", "quote": "", "search_terms": []}],
        "FAKE": [{"severity": "Blocker", "issue": FAKE, "cites": "jot/cli.py", "quote": "delete also archives the note", "search_terms": []}],
    }
    if case in cd:
        answers[MARKER] = {"findings": cd[case]}
    out = [{"match": "Idea: Let people delete", "text": "Understood. Draft it."},
           {"match": "Draft the whole design doc", "text": WRONG if case in ("OFF", "WRONG") else RIGHT}]
    for marker, a in answers.items():
        out += [{"match": marker, **read}, {"match": marker, "text": json.dumps(a)}]
    if case == "WRONG":
        out += [{"match": "You are verifying alarms", **read},
                {"match": "You are verifying alarms", "text": json.dumps({"items": [{"id": 1, "verdict": "confirmed", "reason": "cli.py assigns len(notes) + 1"}]})}]
    return out


def main():
    work = Path(tempfile.mkdtemp(prefix="egm-codebase-details-"))
    rules = [r for case in CASES for r in rules_for(case)]
    (work / "rules.json").write_text(json.dumps(rules))
    (work / "DUMP").write_text("")   # the fake model saves every request body
    port = free_port()
    server = subprocess.Popen([sys.executable, "-I", str(HERE / "fake_deepseek.py"), str(port), str(work / "rules.json"), str(work)])
    wait_port(port)
    env = dict(os.environ, DEEPSEEK_API_KEY="fake", DEEPSEEK_BASE_URL=f"http://127.0.0.1:{port}", NO_COLOR="1")

    def egm(proj, *args):
        p = subprocess.run([EGM, *args], cwd=proj, env=env, text=True, capture_output=True, timeout=600)
        out = (p.stdout + p.stderr).rstrip()
        print(f"$ egm-dsh {' '.join(args)}\n{out[-2500:]}\n", flush=True)
        return p.returncode, out

    def bodies():
        f = work / "bodies.jsonl"
        return [json.dumps(json.loads(l)) for l in f.read_text().splitlines()] if f.exists() else []

    res, outs, sent, setreview = {}, {}, {}, ""
    try:
        for case in CASES:
            proj = work / case
            shutil.copytree(SAMPLE / "before", proj, ignore=shutil.ignore_patterns("__pycache__"))
            (proj / "NOTES_ON_THE_SIDE.md").write_text(f"Not linked from any doc: {UNLINKED}\n")
            egm(proj, "init", "--agent", "dsh", "--preset", "balanced", "--dsh-command", *DSH)
            args = ["set-review", "--votes", "1"] + ([] if case == "OFF" else ["--codebase-details"])
            _, o = egm(proj, *args)
            if case == "WRONG":
                setreview = o
            egm(proj, "elephant", "delete", "--idea", "Let people delete a mistyped note by id.")
            egm(proj, "draft", "delete")
            n0 = len(bodies())
            outs[case] = egm(proj, "goldfish", "delete")
            sent[case] = bodies()[n0:]
            reviews = sorted((proj / ".egm-dsh" / "reviews").glob("delete-*.json"))
            res[case] = json.loads(reviews[-1].read_text()) if reviews else {"verdict": "missing", "alarms": [], "calls": []}
    finally:
        server.terminate()

    cd_reqs = {c: [b for b in sent[c] if PERSONA in b] for c in CASES}
    cd_alarms = {c: [a for a in res[c]["alarms"] if a["source"] == "codebase-details"] for c in CASES}
    wrong = cd_reqs["WRONG"][0] if cd_reqs["WRONG"] else ""
    checks = {
        "OFF: READY (the standard reviewers, as scripted, miss the false claim)": res["OFF"]["verdict"] == "ready",
        "OFF: the stage is off by default: no codebase-details request, no answer, no call": not cd_reqs["OFF"]
            and res["OFF"].get("codebase_details") is None and not any(c["stage"] == "codebase_details" for c in res["OFF"]["calls"]),
        "set-review --codebase-details reports the stage on": "codebase-details stage on" in setreview,
        "WRONG: the contradiction blocks: NOT READY": res["WRONG"]["verdict"] == "not-ready",
        "WRONG: one blocking alarm, its quote found in the doc, confirmed by the verifier":
            [(a["kind"], a["grounding"], a["status"], a["section"]) for a in cd_alarms["WRONG"]] == [("blocking", "quote-found", "confirmed", "jot/cli.py")],
        "WRONG: the goldfish output names it": CONTRADICTION[:40] in outs["WRONG"][1],
        "WRONG: exactly one codebase-details request, as the critic role": len(cd_reqs["WRONG"]) == 1
            and [c["role"] for c in res["WRONG"]["calls"] if c["stage"] == "codebase_details"] == ["goldfish-critic"],
        "WRONG: its request carried the doc, the linked jot/cli.py and the readiness standard": "so ids are never reused" in wrong
            and "len(notes) + 1" in wrong and "Zero-Decision Rule" in wrong,
        "no reviewer ever saw a file the doc does not link": not any(UNLINKED in b for c in CASES for b in sent[c]),
        "MAJOR: READY; the Major is shown and kept with the review": res["MAJOR"]["verdict"] == "ready" and not cd_alarms["MAJOR"]
            and "codebase-details [Major]" in outs["MAJOR"][1]
            and [f["severity"] for f in (res["MAJOR"].get("codebase_details") or {}).get("findings", [])] == ["Major"],
        "FAKE: a Blocker quoting words the doc lacks is dropped by grounding: READY": res["FAKE"]["verdict"] == "ready"
            and [(a["status"], a.get("dropped_by")) for a in cd_alarms["FAKE"]] == [("dropped", "grounding")],
    }
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + name)
    print("SUMMARY " + json.dumps({"passed": sum(map(bool, checks.values())), "failed": sum(not v for v in checks.values())}))
    if not all(checks.values()):
        print("work dir:", work)
        sys.exit(1)
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
