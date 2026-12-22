"""Advice evaluation: generation, code checks, the blind page and the vote
count. All offline: Ollama is faked."""

import json

import pytest

from best_of_sno import advice_eval as E
from best_of_sno.tests.test_advice import GOOD, _story

BASE, TUNED = E.MODELS


class FakeOllama:
    def __init__(self, content=GOOD, **reply):
        self.calls, self.content, self.reply = [], content, reply

    def __call__(self, url, json, timeout):
        self.calls.append(json)
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return {"message": {"content": self.content}, "prompt_eval_count": 900,
                "eval_count": 300, "done_reason": "stop", **self.reply}


def _stories(n=4):
    return {f"id{i}": _story(id=f"id{i}", title=f"Title {i}") for i in range(n)}


def _outputs(stories):
    return {m: {i: {"id": i, "advice": f"{who} on {i}"} for i in stories}
            for m, who in ((BASE, "ALPHA"), (TUNED, "BETA"))}


# ---------- generate ----------

def test_both_models_get_the_same_prompt_and_pinned_settings(tmp_path):
    post, stories = FakeOllama(), _stories(1)
    for m in E.MODELS:
        E.run(str(tmp_path), m, stories, post=post, log=lambda *_: None)
    a, b = post.calls
    assert (a.pop("model"), b.pop("model")) == E.MODELS
    assert a == b
    assert a["think"] is False
    assert (a["options"]["temperature"], a["options"]["seed"]) == (0, 0)


def test_run_resumes_but_redoes_changed_prompts_and_weights(tmp_path):
    d, stories, post = str(tmp_path), _stories(3), FakeOllama()
    go = lambda digest="v1": E.run(d, TUNED, stories, digest=digest, post=post, log=lambda *_: None)
    assert go()["written"] == 3
    assert go()["written"] == 0
    stories["id0"]["title"] = "Changed"
    assert "id0" not in E.load_outputs(d, TUNED, stories)
    assert go()["written"] == 1
    assert go("v2")["written"] == 3


@pytest.mark.parametrize("reply, why", [
    ({"done_reason": "length"}, "cut off"), ({"prompt_eval_count": 8192}, "context window"), ({"content": " "}, "empty")])
def test_broken_replies_are_errors_not_advice(reply, why):
    rec = E.generate(BASE, _story(), post=FakeOllama(**reply))
    assert why in rec["error"] and "advice" not in rec


def test_models_must_be_installed_and_unfair_pairs_warn():
    q4 = {"digest": "", "size": "11.9B", "quant": "Q4_K_M"}
    assert E.check_models(list(E.MODELS), {BASE: q4, TUNED: q4}) == []
    assert "quantizations" in E.check_models(list(E.MODELS), {BASE: q4, TUNED: dict(q4, quant="Q8_0")})[0]
    with pytest.raises(SystemExit, match=TUNED):
        E.check_models(list(E.MODELS), {BASE: q4})


def test_heldout_stories_refuses_missing_data(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="held-out"):
        E.heldout_stories(str(tmp_path))
    monkeypatch.setattr(E, "heldout_ids", lambda d: {"id0", "gone"})
    monkeypatch.setattr(E, "load_stories", lambda d: _stories(2))
    with pytest.raises(SystemExit, match="gone"):
        E.heldout_stories(str(tmp_path))


# ---------- code checks ----------

def test_missing_and_failed_replies_count_as_fails():
    r = E.check_model(_stories(4), {"id0": {"advice": GOOD}, "id1": {"advice": "nope"}, "id2": {"error": "empty reply"}})
    assert r["passed"] == {"id0": True, "id1": False, "id2": False, "id3": False}
    assert r["reasons"]["empty reply"] == 1 and r["reasons"]["no advice written yet"] == 1


def test_check_report_counts_out_of_all_stories():
    stories = _stories(4)
    text = "\n".join(E.check_lines(stories, {BASE: {}, TUNED: {i: {"advice": GOOD} for i in stories}}))
    assert f"| `{BASE}` | 0 of 4 | 0% |" in text
    assert f"| `{TUNED}` | 4 of 4 | 100% |" in text


def test_reasons_never_carry_story_text():
    assert E._reason("fix 2: quote not in the draft: 'secret words'") == "quote not in the draft"
    assert E._reason("strength: quote is 31 words (limit 25)") == "quote is too long"


def test_sign_test():
    assert E.sign_test(0, 0) == 1.0
    assert E.sign_test(5, 5) == 1.0
    assert E.sign_test(10, 0) == pytest.approx(2 / 1024)
    assert E.sign_test(3, 9) == E.sign_test(9, 3)


# ---------- the blind page ----------

def test_sides_are_balanced_and_the_key_is_right():
    stories = _stories(10)
    outputs = _outputs(stories)
    cards, key = E.build_ballot(stories, outputs)
    assert len(cards) == 10
    assert sum(k["a"] == BASE for k in key["cards"].values()) == 5
    for c in cards:
        k = key["cards"][c["card"]]
        assert c["a"] == outputs[k["a"]][k["id"]]["advice"]
        assert c["b"] == outputs[k["b"]][k["id"]]["advice"]
    assert E.build_ballot(stories, outputs) == (cards, key)


def test_page_hides_models_and_ids_and_escapes_scripts(tmp_path):
    stories = _stories(2)
    stories["id0"]["body"] = "</script><script>alert(1)</script>"
    E.vote_page(str(tmp_path), stories, _outputs(stories))
    html = (tmp_path / "data/advice/eval/vote.html").read_text(encoding="utf-8")
    for secret in (BASE, TUNED, "gemma", "sno-advisor", "winner", '"id0"'):
        assert secret not in html
    assert html.count("</script>") == 1
    assert "__CARDS__" not in html and "__BALLOT__" not in html


def test_page_waits_for_both_models_and_leaves_out_failed_replies(tmp_path):
    stories = _stories(3)
    outputs = _outputs(stories)
    outputs[BASE]["id1"] = {"id": "id1", "error": "empty reply"}
    assert E.vote_page(str(tmp_path), stories, outputs)["left_out"] == 1
    del outputs[TUNED]["id2"]
    with pytest.raises(SystemExit, match="1 left"):
        E.vote_page(str(tmp_path), stories, outputs)


# ---------- votes ----------

def _votes(key, prefer):
    """Votes for the model ``prefer(card)`` names, whichever side it's on."""
    out = {}
    for card, k in key["cards"].items():
        want = prefer(card)
        if want:
            out[card] = "tie" if want == "tie" else "a" if k["a"] == want else "b"
    return out


def test_tally_unblinds_and_counts_each_story_once():
    stories = _stories(4)
    _, key = E.build_ballot(stories, _outputs(stories))
    t = E.tally({"x": _votes(key, lambda c: TUNED), "y": _votes(key, lambda c: TUNED if c != "s1" else BASE),
                 "z": _votes(key, lambda c: "tie" if c == "s2" else None)}, key)
    assert t["stories"] == {BASE: 0, TUNED: 3, "tie": 1}      # s1 split 1-1
    assert t["per_voter"]["x"][TUNED] == 4
    assert (t["judged"], t["shared"], t["unanimous"]) == (4, 4, 2)


def test_bad_vote_files_are_refused(tmp_path):
    stories = _stories(2)
    _, key = E.build_ballot(stories, _outputs(stories))
    def f(name, **data):
        p = tmp_path / name
        p.write_text(json.dumps({"ballot": key["ballot"], "voter": "Ann", "votes": {"s1": "a"}, **data}))
        return str(p)
    assert E.load_votes([f("ok.json")], key) == {"Ann": {"s1": "a"}}
    for paths, why in (([f("1.json", ballot="old")], "different voting page"), ([f("2.json", voter=" ")], "no voter name"),
                       ([f("3.json", votes={"s9": "a"})], "unreadable"), ([f("4.json"), f("5.json", voter="ann")], "already voted")):
        with pytest.raises(SystemExit, match=why):
            E.load_votes(paths, key)


def test_all_then_report_end_to_end(tmp_path, monkeypatch, capsys):
    stories = _stories(4)
    monkeypatch.setattr(E, "heldout_stories", lambda d: stories)
    monkeypatch.setattr(E, "installed_models", lambda: {m: {"digest": m, "size": "", "quant": ""} for m in E.MODELS})
    real, post = E.run, FakeOllama()
    monkeypatch.setattr(E, "run", lambda *a, **k: real(*a, **k, post=post, log=lambda *_: None))
    E.main(["--data-dir", str(tmp_path), "all"])
    folder = tmp_path / "data/advice/eval"
    assert (folder / "vote.html").exists()
    key = json.loads((folder / "key.json").read_text())
    votes = tmp_path / "votes_ann.json"
    votes.write_text(json.dumps({"ballot": key["ballot"], "voter": "Ann", "votes": _votes(key, lambda c: TUNED)}))
    E.main(["--data-dir", str(tmp_path), "report", str(tmp_path / "votes_*.json")])   # unexpanded, as on Windows
    report = (folder / "report.md").read_text(encoding="utf-8")
    assert "4 of 4" in report and "| **0** | **4** | **0** |" in report
    assert "Ann" not in report
