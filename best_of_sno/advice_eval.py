"""Advice evaluation: does the fine-tuned model beat the Gemma it started from?

    python -m best_of_sno.advice_eval all                  # steps 1-3 (resumable)
    python -m best_of_sno.advice_eval run MODEL [MODEL..]  # 1. write advice for the held-out stories
    python -m best_of_sno.advice_eval check                # 2. code checks, pass rate per model
    python -m best_of_sno.advice_eval vote-page            # 3. blind A/B page for editors
    python -m best_of_sno.advice_eval report votes_*.json  # un-blind and count the votes

Every model gets the same pinned prompt and Ollama settings on the 60
held-out stories, which were never trained on. The voting page never holds a
model name; which side is which is kept in ``key.json``. Don't open that
file, or send it to a voter, before the votes are in.

Everything is written to best_of_sno/data/advice/eval/ (git-ignored),
because the outputs and the page hold story text.
Design: docs/superpowers/specs/2026-11-03-advice-model-design.md, "Evaluation".
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import random
import re
import time

import requests

from .advice import advice_dir, build_prompt, check_advice, heldout_ids, load_stories
from .layer3_trial import _js, load_scores
from .scorer import OLLAMA_OPTIONS, OLLAMA_URL

BASELINE = "gemma4:12b"
FINE_TUNED = "sno-advisor:r0"
MODELS = (BASELINE, FINE_TUNED)
OLLAMA_TAGS_URL = "http://localhost:11434/api/tags"
MAX_ADVICE_TOKENS = 1024      # training advice has a median of 315 tokens
OPTIONS = dict(OLLAMA_OPTIONS, num_predict=MAX_ADVICE_TOKENS)
SEED = 20261222
CHOICES = ("a", "b", "tie")


# ---------- loading ----------

def eval_dir(data_dir: str, *parts: str) -> str:
    return advice_dir(data_dir, "eval", *parts)


def output_path(data_dir: str, model: str) -> str:
    return eval_dir(data_dir, f"advice_{re.sub(r'[^A-Za-z0-9.-]', '_', model)}.jsonl")


def heldout_stories(data_dir: str) -> dict[str, dict]:
    """The held-out stories in a fixed order. Refuses to run on a partial
    set: silently dropping stories would change what "of 60" means."""
    held = heldout_ids(data_dir)
    if not held:
        raise SystemExit("No held-out stories here (data/layer3_trial/stories.csv is missing). "
                         "Run this on the computer that has best_of_sno/data/.")
    stories = load_stories(data_dir)
    missing = sorted(held - set(stories))
    if missing:
        raise SystemExit(f"{len(missing)} held-out stories have no scores, e.g. {missing[0]}. "
                         "Run `python -m best_of_sno.layer3 export gemma4:12b` first.")
    return {i: stories[i] for i in sorted(held)}


def prompt_sha(story: dict) -> str:
    return hashlib.sha256(build_prompt(story).encode("utf-8")).hexdigest()[:16]


def load_outputs(data_dir: str, model: str, stories: dict[str, dict]) -> dict[str, dict]:
    """Saved advice written from the current prompt. Records made before a
    prompt, score or story-text change are ignored, not compared."""
    recs = load_scores(output_path(data_dir, model))
    return {i: r for i, r in recs.items() if i in stories and r.get("prompt_sha") == prompt_sha(stories[i])}


# ---------- step 1: generate ----------

def installed_models(get=requests.get) -> dict[str, dict]:
    resp = get(OLLAMA_TAGS_URL, timeout=30)
    resp.raise_for_status()
    return {m["name"]: {"digest": m.get("digest", ""),
                        "size": m.get("details", {}).get("parameter_size", ""),
                        "quant": m.get("details", {}).get("quantization_level", "")}
            for m in resp.json()["models"]}


def check_models(models: list[str], installed: dict[str, dict]) -> list[str]:
    """Stop if a model isn't installed; warn if they aren't a fair match."""
    absent = [m for m in models if m not in installed]
    if absent:
        raise SystemExit(f"Not in Ollama: {', '.join(absent)}. Installed: {', '.join(sorted(installed)) or 'none'}")
    warnings = []
    for field, what in (("size", "sizes"), ("quant", "quantizations")):
        if len({installed[m][field] for m in models}) > 1:
            warnings.append(f"WARNING: different {what}, so this is not a fair comparison: "
                            + ", ".join(f"{m} = {installed[m][field] or '?'}" for m in models))
    return warnings


def generate(model: str, story: dict, post=requests.post) -> dict:
    """Advice for one story. A cut-off prompt or reply is an error, never
    a result."""
    payload = {"model": model, "stream": False, "think": False, "options": OPTIONS,
               "messages": [{"role": "user", "content": build_prompt(story)}]}
    start = time.time()
    resp = post(OLLAMA_URL, json=payload, timeout=1800)
    resp.raise_for_status()
    reply = resp.json()
    out = {"prompt_tokens": reply.get("prompt_eval_count"), "tokens": reply.get("eval_count"),
           "seconds": round(time.time() - start, 2)}
    text = reply["message"]["content"].strip()
    if (out["prompt_tokens"] or 0) >= OPTIONS["num_ctx"]:
        return dict(out, error="prompt filled the context window; story may be cut")
    if reply.get("done_reason") == "length":
        return dict(out, error="advice was cut off", raw=text[:2000])
    if not text:
        return dict(out, error="empty reply")
    return dict(out, advice=text)


def run(data_dir: str, model: str, stories: dict[str, dict], *, digest: str = "",
        post=requests.post, log=print) -> dict:
    """Write advice for every held-out story. Resumable: stories already
    done with this prompt and these model weights are skipped. Settings are
    deterministic, so an error is kept as the result, not retried."""
    path = output_path(data_dir, model)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    done = {i for i, r in load_outputs(data_dir, model, stories).items() if r.get("digest", "") == digest}
    todo = [i for i in stories if i not in done]
    errors = 0
    with open(path, "a", encoding="utf-8") as f:
        for n, sid in enumerate(todo, start=1):
            rec = generate(model, stories[sid], post)
            errors += "error" in rec
            f.write(json.dumps({"id": sid, "model": model, "digest": digest,
                                "prompt_sha": prompt_sha(stories[sid]), **rec}) + "\n")
            f.flush()
            log(f"{model}: {n}/{len(todo)} ({rec['seconds']} s)" + (f" ERROR {rec['error']}" if "error" in rec else ""))
    return {"model": model, "written": len(todo), "skipped": len(done), "errors": errors}


# ---------- step 2: code checks ----------

def _reason(problem: str) -> str:
    """Drop fix numbers and quoted text, so the same problem counts once."""
    p = re.sub(r"^fix \d+: ", "", problem)
    p = re.sub(r"^strength: ", "", p)
    if p.startswith("quote is "):
        return "quote is too long"
    return re.split(r": |\d", p)[0].strip()


def check_model(stories: dict[str, dict], outputs: dict[str, dict]) -> dict:
    """Pass or fail per story. A missing or failed reply counts as a fail,
    so a model can't score better by not answering."""
    passed, reasons = {}, {}
    for sid, story in stories.items():
        rec = outputs.get(sid)
        if rec is None:
            problems = ["no advice written yet"]
        elif "advice" not in rec:
            problems = [rec["error"]]
        else:
            problems = check_advice(rec["advice"], story)
        passed[sid] = not problems
        for r in {_reason(p) for p in problems}:
            reasons[r] = reasons.get(r, 0) + 1
    return {"passed": passed, "reasons": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])))}


def sign_test(wins: int, losses: int) -> float:
    """Two-sided chance of a split at least this uneven if neither side
    were really better (ties left out)."""
    n = wins + losses
    if not n:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(max(wins, losses), n + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _verdict(p: float) -> str:
    return (f"p = {p:.3f}: unlikely to be luck" if p < 0.05
            else f"p = {p:.3f}: could easily be luck, so don't claim a winner")


def check_lines(stories: dict[str, dict], outputs: dict[str, dict[str, dict]]) -> list[str]:
    results = {m: check_model(stories, recs) for m, recs in outputs.items()}
    n = len(stories)
    lines = [f"## Code checks ({n} held-out stories)", "", "| Model | Passed | Rate |", "|---|---|---|"]
    for m, r in results.items():
        k = sum(r["passed"].values())
        lines.append(f"| `{m}` | {k} of {n} | {k / n:.0%} |")
    if len(results) == 2:
        (a, ra), (b, rb) = results.items()
        only_a = sum(ra["passed"][i] and not rb["passed"][i] for i in stories)
        only_b = sum(rb["passed"][i] and not ra["passed"][i] for i in stories)
        lines += ["", f"Only `{a}` passed: {only_a}. Only `{b}` passed: {only_b}. "
                      f"{_verdict(sign_test(only_a, only_b))}."]
    for m, r in results.items():
        if r["reasons"]:
            lines += ["", f"Why `{m}` failed (stories): "
                          + "; ".join(f"{why} ({k})" for why, k in list(r["reasons"].items())[:6])]
    return lines


# ---------- step 3: the blind page ----------

def build_ballot(stories: dict[str, dict], outputs: dict[str, dict[str, dict]],
                 seed: int = SEED) -> tuple[list[dict], dict]:
    """``(cards for the page, key)``. Story order and sides are shuffled,
    with each model on side A for half the stories. Every voter gets the
    same order, so people who stop early still overlap."""
    m1, m2 = outputs
    ids = [i for i in stories if all("advice" in outputs[m].get(i, {}) for m in (m1, m2))]
    rng = random.Random(seed)
    rng.shuffle(ids)
    first = [k % 2 == 0 for k in range(len(ids))]
    rng.shuffle(first)
    cards, sides = [], {}
    for n, (sid, m1_is_a) in enumerate(zip(ids, first), start=1):
        a, b = (m1, m2) if m1_is_a else (m2, m1)
        card = f"s{n}"             # not the story id, which can say winner or not
        cards.append({"card": card, "title": stories[sid]["title"], "body": stories[sid]["body"],
                      "a": outputs[a][sid]["advice"], "b": outputs[b][sid]["advice"]})
        sides[card] = {"id": sid, "a": a, "b": b}
    ballot = hashlib.sha256(json.dumps([cards, seed]).encode("utf-8")).hexdigest()[:12]
    return cards, {"ballot": ballot, "models": [m1, m2], "stories": len(stories), "cards": sides}


def vote_page(data_dir: str, stories: dict[str, dict], outputs: dict[str, dict[str, dict]]) -> dict:
    if len(outputs) != 2:
        raise SystemExit("The voting page compares exactly two models.")
    unfinished = [f"{m} ({len(stories) - len(recs)} left)" for m, recs in outputs.items() if len(recs) < len(stories)]
    if unfinished:
        raise SystemExit("Finish `run` first: " + ", ".join(unfinished))
    cards, key = build_ballot(stories, outputs)
    os.makedirs(eval_dir(data_dir), exist_ok=True)
    page, key_path = eval_dir(data_dir, "vote.html"), eval_dir(data_dir, "key.json")
    with open(page, "w", encoding="utf-8") as f:
        f.write(_PAGE.replace("__BALLOT__", _js(key["ballot"])).replace("__CARDS__", _js(cards)))
    with open(key_path, "w", encoding="utf-8") as f:
        json.dump(key, f, indent=1)
    return {"page": page, "stories": len(cards), "left_out": len(stories) - len(cards)}


# ---------- counting the votes ----------

def load_votes(paths: list[str], key: dict) -> dict[str, dict[str, str]]:
    """``{voter: {card: choice}}``. Raises on votes from another page: the
    sides would be decoded wrongly."""
    voters: dict[str, dict[str, str]] = {}
    for path in paths:
        name = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("ballot") != key["ballot"]:
            raise SystemExit(f"{name}: these votes are for a different voting page")
        voter = str(data.get("voter", "")).strip()
        if not voter:
            raise SystemExit(f"{name}: no voter name")
        if voter.lower() in {v.lower() for v in voters}:
            raise SystemExit(f"{name}: {voter} already voted; pass one file per person")
        votes = data.get("votes") or {}
        bad = [c for c, v in votes.items() if c not in key["cards"] or v not in CHOICES]
        if bad:
            raise SystemExit(f"{name}: unreadable vote for {bad[0]}")
        voters[voter] = votes
    return voters


def tally(voters: dict[str, dict[str, str]], key: dict) -> dict:
    """Un-blind. Each story counts once, by majority of its voters, so one
    story judged by three people isn't three pieces of evidence."""
    m1, m2 = key["models"]
    def winner(card, choice):
        return "tie" if choice == "tie" else key["cards"][card][choice]
    per_voter = {v: {m: 0 for m in (m1, m2, "tie")} for v in voters}
    by_card: dict[str, list[str]] = {}
    for v, votes in voters.items():
        for card, choice in votes.items():
            w = winner(card, choice)
            per_voter[v][w] += 1
            by_card.setdefault(card, []).append(w)
    totals = {m1: 0, m2: 0, "tie": 0}
    for ws in by_card.values():
        diff = ws.count(m1) - ws.count(m2)
        totals[m1 if diff > 0 else m2 if diff < 0 else "tie"] += 1
    shared = [ws for ws in by_card.values() if len(ws) > 1]
    return {"per_voter": per_voter, "stories": totals, "judged": len(by_card), "shared": len(shared),
            "unanimous": sum(len(set(ws)) == 1 for ws in shared), "p": sign_test(totals[m1], totals[m2])}


def vote_lines(voters: dict[str, dict[str, str]], key: dict) -> list[str]:
    t = tally(voters, key)
    m1, m2 = key["models"]
    s = t["stories"]
    lines = [f"## Blind votes ({len(voters)} voter{'s' if len(voters) != 1 else ''}, {t['judged']} stories judged)", "",
             f"| | `{m1}` | `{m2}` | Tie |", "|---|---|---|---|",
             f"| **Stories won (majority)** | **{s[m1]}** | **{s[m2]}** | **{s['tie']}** |"]
    lines += [f"| Voter {n} | {c[m1]} | {c[m2]} | {c['tie']} |"
              for n, c in enumerate(t["per_voter"].values(), start=1)]
    lines += ["", _verdict(t["p"]) + "."]
    if t["shared"]:
        lines.append(f"Voters all agreed on {t['unanimous']} of the {t['shared']} stories that more than one person judged.")
    return lines


# ---------- command line ----------

def _outputs(data_dir: str, models: list[str], stories: dict[str, dict]) -> dict[str, dict[str, dict]]:
    return {m: load_outputs(data_dir, m, stories) for m in models}


def _run_all(data_dir: str, models: list[str], stories: dict[str, dict]) -> None:
    installed = installed_models()
    for w in check_models(models, installed):
        print(w)
    for m in models:
        print(run(data_dir, m, stories, digest=installed[m]["digest"]))


def _save_report(data_dir: str, lines: list[str]) -> None:
    os.makedirs(eval_dir(data_dir), exist_ok=True)
    text = "\n".join(lines)
    with open(eval_dir(data_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text + f"\n\nSaved to {eval_dir(data_dir, 'report.md')}")


def _two_models(p: argparse.ArgumentParser) -> None:
    p.add_argument("--models", nargs=2, default=list(MODELS), metavar=("BASELINE", "FINE_TUNED"))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--data-dir", default=os.path.dirname(os.path.abspath(__file__)))
    sub = p.add_subparsers(dest="cmd", required=True)
    _two_models(sub.add_parser("all"))
    sub.add_parser("run").add_argument("models", nargs="+")
    _two_models(sub.add_parser("check"))
    _two_models(sub.add_parser("vote-page"))
    sub.add_parser("report").add_argument("votes", nargs="+")
    a = p.parse_args(argv)
    if a.cmd != "report" and len(set(a.models)) != len(a.models):
        p.error("name each model once")
    if a.cmd == "report":
        try:
            with open(eval_dir(a.data_dir, "key.json"), encoding="utf-8") as f:
                key = json.load(f)
        except FileNotFoundError:
            raise SystemExit("No key.json: make the page with `vote-page` first.") from None
        # PowerShell and cmd pass votes_*.json through unexpanded.
        paths = [p for v in a.votes for p in (sorted(glob.glob(v)) or [v])]
        voters = load_votes(paths, key)
        stories = heldout_stories(a.data_dir)
        _save_report(a.data_dir, check_lines(stories, _outputs(a.data_dir, key["models"], stories))
                     + [""] + vote_lines(voters, key))
        return
    stories = heldout_stories(a.data_dir)
    if a.cmd in ("run", "all"):
        _run_all(a.data_dir, a.models, stories)
    if a.cmd in ("check", "all"):
        _save_report(a.data_dir, check_lines(stories, _outputs(a.data_dir, a.models, stories)))
    if a.cmd in ("vote-page", "all"):
        res = vote_page(a.data_dir, stories, _outputs(a.data_dir, a.models, stories))
        print(f"\nVoting page: {res['page']} ({res['stories']} stories, {res['left_out']} left out)\n"
              "Send that one file to your voters privately: it holds full story text.\n"
              "Keep key.json to yourself until the votes are in.")


_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Which advice is better?</title>
<style>
:root { --bg:#f7f5f0; --card:#fff; --ink:#22252b; --soft:#626771; --line:#d9d5ca; --pick:#1f5fa8; --pickbg:#e8f0fa; }
@media (prefers-color-scheme: dark) { :root { --bg:#17191d; --card:#212429; --ink:#eceae4; --soft:#a5a9b1; --line:#3a3e46; --pick:#8dbdf2; --pickbg:#243447; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.55 system-ui,sans-serif; }
main, header { max-width:1100px; margin:0 auto; padding:20px 16px; }
main { padding-bottom:120px; }
h1 { font-size:24px; margin:0 0 6px; } h2 { font:600 23px/1.3 Georgia,serif; margin:4px 0 12px; }
p { margin:0 0 10px; } .soft { color:var(--soft); }
input { font:inherit; color:inherit; background:var(--card); border:1px solid var(--line); border-radius:6px; padding:8px 10px; }
details { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:12px 16px; margin-bottom:16px; }
summary { cursor:pointer; font-weight:600; }
.story { white-space:pre-wrap; max-width:70ch; max-height:50vh; overflow:auto; margin-top:12px; font-family:Georgia,serif; }
.pair { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
.advice { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:16px; min-width:0; }
.advice h3 { margin:0 0 8px; font-size:17px; } .advice div { white-space:pre-wrap; overflow-wrap:anywhere; }
.votes { display:flex; flex-wrap:wrap; gap:10px; margin:18px 0; }
button { font:inherit; color:inherit; background:var(--card); border:1px solid var(--line); border-radius:8px; padding:10px 16px; cursor:pointer; }
button[aria-pressed=true] { border-color:var(--pick); background:var(--pickbg); font-weight:600; }
button:focus-visible, summary:focus-visible, input:focus-visible { outline:3px solid var(--pick); outline-offset:2px; }
button:disabled { opacity:.45; cursor:default; }
.bar { position:fixed; inset:auto 0 0 0; background:var(--card); border-top:1px solid var(--line); padding:10px 16px;
  display:flex; flex-wrap:wrap; gap:10px; align-items:center; justify-content:center; }
@media (max-width:720px) { .pair { grid-template-columns:1fr; } }
</style></head><body>
<header><h1>Which advice is better?</h1>
<p>Two AI models read the same student draft and gave the writer advice. Pick the advice that would help this writer more.</p>
<p class="soft">Better means it is about this draft, it is true, and the writer would know what to change. Longer is not better.
You can stop at any point and download what you have. Go in order, and please don't discuss votes until everyone is done.</p>
<label>Your name <input id="name" autocomplete="name"></label></header>
<main id="main"></main>
<div class="bar"><button id="prev">Back</button><span id="status" role="status"></span><button id="next">Next</button>
<button id="dl">Download my votes</button></div>
<script>
const BALLOT = __BALLOT__;
const CARDS = __CARDS__;
const KEY = "advice-vote-" + BALLOT;
let state = { voter: "", votes: {}, at: 0 };
try { state = Object.assign(state, JSON.parse(localStorage.getItem(KEY))); } catch (e) {}
const save = () => { try { localStorage.setItem(KEY, JSON.stringify(state)); } catch (e) {} };
const $ = id => document.getElementById(id);
const el = (tag, text, cls) => { const e = document.createElement(tag); if (text) e.textContent = text; if (cls) e.className = cls; return e; };
function status() {
  $("status").textContent = "Story " + (state.at + 1) + " of " + CARDS.length + " · " + Object.keys(state.votes).length + " voted";
  $("prev").disabled = state.at === 0; $("next").disabled = state.at >= CARDS.length - 1;
}
function render() {
  const c = CARDS[state.at], m = $("main"); m.innerHTML = "";
  if (!c) { m.append(el("p", "There are no stories to vote on.")); return; }
  m.append(el("h2", c.title));
  const d = el("details"); d.open = true; d.append(el("summary", "The draft"), el("div", c.body, "story")); m.append(d);
  const pair = el("div", "", "pair");
  [["Advice A", c.a], ["Advice B", c.b]].forEach(([t, text]) => { const s = el("section", "", "advice"); s.append(el("h3", t), el("div", text)); pair.append(s); });
  m.append(pair);
  const row = el("div", "", "votes");
  [["a", "A is better"], ["tie", "About the same"], ["b", "B is better"]].forEach(([v, t]) => {
    const b = el("button", t); b.dataset.vote = v; b.setAttribute("aria-pressed", state.votes[c.card] === v);
    b.onclick = () => { state.votes[c.card] = v; save(); status();
      row.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", x === b)); };
    row.append(b); });
  m.append(row); status();
}
const go = n => { state.at = Math.max(0, Math.min(CARDS.length - 1, state.at + n)); save(); render(); scrollTo(0, 0); };
$("prev").onclick = () => go(-1); $("next").onclick = () => go(1);
$("name").value = state.voter; $("name").oninput = e => { state.voter = e.target.value; save(); };
$("dl").onclick = () => {
  const voter = state.voter.trim();
  if (!voter) { alert("Add your name at the top first."); $("name").focus(); return; }
  if (!Object.keys(state.votes).length) { alert("You haven't voted on any stories yet."); return; }
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify({ ballot: BALLOT, voter, votes: state.votes }, null, 1)], { type: "application/json" }));
  a.download = "votes_" + voter.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "_") + ".json"; a.click();
};
render();
</script></body></html>
"""


if __name__ == "__main__":
    main()
