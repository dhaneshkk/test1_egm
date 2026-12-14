"""End-to-end test of `goldfish --step` and the reviewers' `detail` field, on the real
DeepSeek Harness binary (model faked by fake_deepseek.py, full request bodies captured).
Balanced preset, one readiness reader, verifier on.

The delete design doc (corpus `delete-stable-ids`) is reviewed one stage per call:

  1. zoom-out     — a Major with a long `detail`, shown under it
  2. comprehension
     (the person edits the doc)
  2. comprehension again, on the new doc
  3. critic       — a Blocker with a `detail`
  4. readiness    — ready
  5. the verdict  — zoom-out read the old doc, so only it runs again; the verifier
                    confirms the Blocker without being shown its `detail`: NOT READY.

Then `escalate` hands the Blocker's `detail` to the elephant; `--step --restart` starts
over; combined mode is refused.

usage: python3 run_step_e2e.py EGM_BINARY DSH_COMMAND...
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
BODY = (CORPUS / "delete-stable-ids.md").read_text()
QUOTE = "removes the note whose `id` equals ID"
assert QUOTE in BODY, "the corpus doc changed; update this test"
ZOOM, COMP, CRITIC, READY, VERIFY, ESC = ("Zoom out and judge", "In your own words", "Act as an expert reviewer",
                                          "engineer who must implement", "You are verifying alarms", "A memoryless goldfish reviewer read only")
ZOOM_ISSUE = "Reuse the id parsing that `show` already does."
ZOOM_DETAIL = "Two commands already parse an id from argv in jot/cli.py; a shared helper keeps their error messages identical, which the acceptance criteria compare word for word."
CRITIC_ISSUE = "Concurrent deletes can resurrect a note."
CRITIC_DETAIL = "If two deletes run at once each loads notes.json, removes its note and saves; the second save writes back the note the first one removed. The plan never says whether that matters for a single-user CLI."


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


def rules():
    read = {"tool": "read", "args": {"file_path": DOC}}
    zoom = {"findings": [{"severity": "Major", "issue": ZOOM_ISSUE, "cites": "Technical plan", "quote": "", "search_terms": [], "detail": ZOOM_DETAIL}]}
    comp = {"problem": "Mistyped notes stay forever.", "current_mechanism": "Notes are a JSON list.", "proposed_change": "A delete command.", "unclear": []}
    critic = {"findings": [{"severity": "Blocker", "issue": CRITIC_ISSUE, "cites": "Technical plan", "quote": QUOTE, "search_terms": [], "detail": CRITIC_DETAIL}]}
    out = [{"match": "Idea: Let people delete", "text": "Understood. Draft it."},
           {"match": "Draft the whole design doc", "text": BODY}]
    # zoom-out runs in dsh (read, then answer) three times: step 1, the verdict re-run, after --restart
    for _ in range(3):
        out += [{"match": ZOOM, **read}, {"match": ZOOM, "text": json.dumps(zoom)}]
    out += [{"match": COMP, "text": json.dumps(comp)}] * 2
    out += [{"match": CRITIC, "text": json.dumps(critic)}, {"match": READY, "text": json.dumps({"ready": True, "blocking_questions": []})}]
    out += [{"match": VERIFY, **read}, {"match": VERIFY, "text": json.dumps({"items": [{"id": 1, "verdict": "confirmed", "reason": "real race"}]})}]
    out += [{"match": ESC, **read}, {"match": ESC, "text": json.dumps({"items": [{"alarm": 1, "question": "Must concurrent deletes be safe?", "why": "the repo has no locking",
            "options": [{"label": "No, single user", "consequence": "document it"}, {"label": "Yes, lock the file", "consequence": "add a lock"}], "recommend": 1}]})}]
    return out


def main():
    work = Path(tempfile.mkdtemp(prefix="egm-step-"))
    (work / "rules.json").write_text(json.dumps(rules()))
    (work / "DUMP").write_text("")
    port = free_port()
    server = subprocess.Popen([sys.executable, "-I", str(HERE / "fake_deepseek.py"), str(port), str(work / "rules.json"), str(work)])
    wait_port(port)
    env = dict(os.environ, DEEPSEEK_API_KEY="fake", DEEPSEEK_BASE_URL=f"http://127.0.0.1:{port}", NO_COLOR="1")
    proj = work / "proj"
    shutil.copytree(SAMPLE / "before", proj, ignore=shutil.ignore_patterns("__pycache__"))

    def egm(*args):
        p = subprocess.run([EGM, *args], cwd=proj, env=env, text=True, capture_output=True, timeout=600)
        out = (p.stdout + p.stderr).rstrip()
        print(f"$ egm-dsh {' '.join(args)}\n{out[-3000:]}\n", flush=True)
        # wrapped lines joined, so a phrase split by the terminal layout still matches
        flat = " ".join(w for w in out.split() if w != "↳")
        return p.returncode, flat + ("  ↳" if "↳" in out else "")

    def bodies():
        f = work / "bodies.jsonl"
        return [json.dumps(json.loads(l)) for l in f.read_text().splitlines()] if f.exists() else []

    def step(*extra):
        n0 = len(bodies())
        rc, out = egm("goldfish", "delete", "--step", *extra)
        return rc, out, bodies()[n0:]

    def count(reqs, marker):
        return sum(marker in b for b in reqs)

    reviews = lambda: sorted((proj / ".egm-dsh" / "reviews").glob("delete-*.json"))
    try:
        egm("init", "--agent", "dsh", "--preset", "balanced", "--dsh-command", *DSH)
        egm("set-review", "--votes", "1")
        egm("elephant", "delete", "--idea", "Let people delete a mistyped note by id.")
        egm("draft", "delete")
        s1 = step()
        s2 = step()
        doc = proj / DOC
        doc.write_text(doc.read_text().replace("## Risks and mitigations", "Deleting the last note leaves an empty list, not a missing file.\n\n## Risks and mitigations"))
        s2b = step()
        s3 = step()
        s4 = step()
        no_review_yet = not reviews()
        s5 = step()
        review = json.loads(reviews()[-1].read_text()) if reviews() else {}
        n0 = len(bodies())
        egm("escalate", "delete")
        esc = bodies()[n0:]
        r1 = step()
        rr = step("--restart")
        rc_comb, comb = egm("goldfish", "delete", "--step", "--mode", "combined")
    finally:
        server.terminate()

    crit = [a for a in review.get("alarms", []) if a.get("source") == "critic"]
    checks = {
        "step 1 is zoom-out alone: one zoom-out request, no other reviewer": "step 1 of 4: zoom-out" in s1[1]
            and count(s1[2], ZOOM) >= 1 and not any(count(s1[2], m) for m in (COMP, CRITIC, READY, VERIFY)),
        "the Major's detail is shown under it, and the next stage is named": "↳" in s1[1] and "shared helper keeps their error" in s1[1]
            and "runs comprehension (2 of 4)" in s1[1],
        "step 2 is comprehension alone": "step 2 of 4: comprehension" in s2[1] and count(s2[2], COMP) == 1 and count(s2[2], ZOOM) == 0,
        "after an edit, comprehension runs again on the new doc": "comprehension, again" in s2b[1] and count(s2b[2], COMP) == 1
            and any("leaves an empty list" in b for b in s2b[2] if COMP in b),
        "step 3 is the critic; its Blocker and detail are shown as a preview": "step 3 of 4: critic" in s3[1] and CRITIC_ISSUE in s3[1]
            and "second save writes back" in s3[1] and "a preview" in s3[1],
        "step 4 is readiness, then every stage has been shown": "step 4 of 4: readiness" in s4[1] and "every stage has been shown" in s4[1],
        "no review, no verdict until every stage was shown": no_review_yet and not any("verdict:" in o[1] for o in (s1, s2, s2b, s3, s4)),
        "the verdict step re-runs only zoom-out (it read the old doc), then the verifier": count(s5[2], ZOOM) >= 1
            and not any(count(s5[2], m) for m in (COMP, CRITIC, READY)) and count(s5[2], VERIFY) >= 1,
        "verdict NOT READY: the confirmed Blocker, its detail kept with the review": "verdict: NOT READY" in s5[1]
            and [(a["status"], a.get("detail")) for a in crit] == [("confirmed", CRITIC_DETAIL)] and review.get("stepped") is True,
        "the verifier never saw the detail": not any("second save writes back" in b for b in s5[2] if VERIFY in b),
        "the review's calls include every step (one zoom-out per run of it)": sum(c["stage"] == "zoom_out" for c in review.get("calls", [])) == 2
            and sum(c["stage"] == "comprehension" for c in review.get("calls", [])) == 2,
        "escalate hands the detail to the elephant": any("The reviewer's reasoning:" in b and "second save writes back" in b for b in esc),
        "--restart starts over at step 1": "step 1 of 4: zoom-out" in r1[1] and "step 1 of 4: zoom-out" in rr[1],
        "combined mode is refused": rc_comb != 0 and "one combined session" in comb,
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
