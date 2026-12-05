"""
BQR link — binding a session to a bid in Presales.AI.

The whole point of this feature is that the link is two-way: the dashboard
knows which bid a session is working, and the tracker knows which session is
working the bid. So most of what is worth testing is what happens to the far
side — on link, on unlink, on a /clear rekey, and when the tracker is down.

Presales.AI is never contacted here. `bqr._call` is the single door to it, so
one fake stands in for the whole tracker: a list of opportunities plus a record
of the writes, which is exactly what the assertions need.
"""

import json

import pytest
from fastapi.testclient import TestClient

from server import bqr, pins, tasks
from server.app import app

SID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
REF = "BID-2026-0302"
OPP_ID = "6aaa0533e06f8839f83d8b5b"


class FakeTracker:
    """Presales.AI, reduced to the three calls this module makes."""

    def __init__(self, rows=None, down=False):
        self.rows = rows if rows is not None else [{
            "id": OPP_ID, "bqrRef": REF, "tenderName": "Prolonged DR",
            "customerName": "Sparc", "status": "New", "revenue": 120000.0,
            "sessionId": "", "knowledgeBase": [{"id": "k1"}, {"id": "k2"}],
        }]
        self.down = down
        self.writes = []          # (path, body) in order
        self.reads = []           # GET paths, in order
        self.notes = []           # (path, body) of every note posted

    ROSTER = [
        {"id": "m-alice", "name": "Alice Tan", "type": "Sales"},
        {"id": "m-bob", "name": "Bob Lim", "type": "Presales"},
        {"id": "m-lee1", "name": "Lee Mei Ling", "type": "Presales"},
        {"id": "m-lee2", "name": "Lee Kok Wah", "type": "PS"},
    ]

    def __call__(self, method, path, body=None, _open=None):
        if self.down:
            raise bqr.PresalesUnavailable("tracker unreachable")
        if method == "GET" and path == "/team-members/":
            return self.ROSTER
        if method == "GET" and path == "/opportunities/":
            return self.rows
        if method == "GET" and path == "/health":
            return {"status": "ok"}
        if method == "GET":
            self.reads.append(path)
            return self._row(path.rsplit("/", 1)[-1])
        if method == "PUT":
            self.writes.append((path, body))
            row = self._row(path.rsplit("/", 1)[-1])
            row.update(body or {})
            return row
        if method == "POST" and path.endswith("/notes"):
            self.notes.append((path, body))
            return {"id": f"n{len(self.notes)}", "text": (body or {}).get("text")}
        raise AssertionError(f"unexpected {method} {path}")

    def _row(self, opp_id):
        for r in self.rows:
            if r["id"] == opp_id:
                return r
        raise bqr.UnknownBqr(opp_id)


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    """Own store file, cold list cache — the real state under server/ and any
    ref cached by an earlier test must never leak into one of these.

    Pins and tasks are redirected too: pinning through the endpoint writes both,
    and this file's session ids are made up, so the real .pins.json would end up
    carrying them."""
    monkeypatch.setattr(bqr, "_PATH", str(tmp_path / "bqr.json"))
    monkeypatch.setattr(bqr, "_list_cache", {"at": 0.0, "rows": []})
    monkeypatch.setattr(pins, "_PATH", str(tmp_path / "pins.json"))
    monkeypatch.setattr(tasks, "_PATH", str(tmp_path / "tasks.json"))


async def _no_summary(text, kind="assistant"):
    """The real summarizer shells out to `claude`. These tests are about the
    note, not the task it is queued beside."""
    return None


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    """Pinning now calls the model twice — once for the task, once for the
    note's headline. Neither may run `claude` from a test, and a test that
    wants a headline patches this one back."""
    monkeypatch.setattr("server.summarizer.as_pin_task", _no_summary)
    monkeypatch.setattr("server.summarizer.as_note_headline", _no_summary)


@pytest.fixture
def tracker(monkeypatch):
    fake = FakeTracker()
    monkeypatch.setattr(bqr, "_call", fake)
    return fake


@pytest.fixture
def client(monkeypatch):
    # Every session id in these tests is made up; the endpoints only care that
    # the session exists, which is a transcript lookup we are not testing here.
    monkeypatch.setattr("server.app._session_exists", lambda sid: True)
    return TestClient(app)


# ---- auth ------------------------------------------------------------------

class _Resp:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b'{"status": "ok"}'


@pytest.mark.parametrize("token, expected", [("psa_abc", "Bearer psa_abc"), ("", None)])
def test_call_sends_bearer_token_only_when_set(monkeypatch, token, expected):
    monkeypatch.setattr(bqr, "TOKEN", token)
    sent = []

    def opener(req, timeout):
        sent.append(req)
        return _Resp()

    assert bqr._call("GET", "/health", _open=opener) == {"status": "ok"}
    assert sent[0].get_header("Authorization") == expected


def test_token_env_wins_over_file(tmp_path, monkeypatch):
    path = tmp_path / ".presales_token"
    monkeypatch.setattr(bqr, "_TOKEN_PATH", str(path))
    monkeypatch.delenv("PRESALES_API_TOKEN", raising=False)
    assert bqr._read_token() == ""
    path.write_text("psa_file\n")
    assert bqr._read_token() == "psa_file"
    monkeypatch.setenv("PRESALES_API_TOKEN", "psa_env")
    assert bqr._read_token() == "psa_env"


# ---- resolving a ref -------------------------------------------------------

def test_resolve_is_case_and_space_insensitive(tracker):
    assert bqr.resolve("  bid-2026-0302 ")["id"] == OPP_ID


def test_resolve_unknown_ref_is_none(tracker):
    assert bqr.resolve("BID-2026-9999") is None


def test_a_bid_raised_seconds_ago_is_found_despite_the_cache(tracker):
    """The cached pass misses, the forced pass must not — otherwise linking a
    brand-new bid would fail for as long as the TTL."""
    bqr.refs()                                        # warm the cache
    tracker.rows.append({"id": "new1", "bqrRef": "BID-2026-0400",
                         "tenderName": "Fresh", "sessionId": ""})
    assert bqr.resolve("BID-2026-0400")["id"] == "new1"


def test_refs_are_newest_first(tracker):
    tracker.rows.append({"id": "n", "bqrRef": "BID-2026-0400", "sessionId": ""})
    assert [r["ref"] for r in bqr.refs()] == ["BID-2026-0400", REF]


# ---- linking ---------------------------------------------------------------

def test_link_writes_both_sides(tracker):
    rec = bqr.link(SID, "bid-2026-0302")
    assert rec["ref"] == REF and rec["opportunity_id"] == OPP_ID
    assert rec["remote_error"] is None
    assert bqr.get(SID)["ref"] == REF                 # our side
    assert tracker.writes == [(f"/opportunities/{OPP_ID}", {"sessionId": SID})]
    assert tracker.rows[0]["sessionId"] == SID        # their side


def test_link_to_an_unknown_ref_is_refused(tracker):
    with pytest.raises(bqr.UnknownBqr):
        bqr.link(SID, "BID-2026-9999")
    assert bqr.get(SID) is None                       # nothing half-written


def test_link_survives_a_tracker_that_rejects_the_write(monkeypatch, tracker):
    """A failed far-side write must not cost you the link — it is reported,
    not raised, or the button would appear to do nothing."""
    rows = tracker.rows

    def flaky(method, path, body=None, _open=None):
        if method == "PUT":
            raise bqr.PresalesUnavailable("tracker said no")
        return tracker(method, path, body)

    monkeypatch.setattr(bqr, "_call", flaky)
    rec = bqr.link(SID, REF)
    assert "tracker said no" in rec["remote_error"]
    assert bqr.get(SID)["ref"] == REF
    assert rows[0]["sessionId"] == ""                 # far side genuinely unset


# ---- unlinking -------------------------------------------------------------

def test_unlink_clears_both_sides(tracker):
    bqr.link(SID, REF)
    tracker.writes.clear()
    assert bqr.unlink(SID)["ref"] == REF
    assert bqr.get(SID) is None
    assert tracker.rows[0]["sessionId"] == ""


def test_unlink_leaves_a_bid_another_session_has_claimed(tracker):
    bqr.link(SID, REF)
    tracker.rows[0]["sessionId"] = OTHER              # someone else took it
    bqr.unlink(SID)
    assert tracker.rows[0]["sessionId"] == OTHER


def test_unlink_when_nothing_was_linked(tracker):
    assert bqr.unlink(SID) is None


# ---- a /clear rekey --------------------------------------------------------

def test_rekey_moves_the_link_and_repoints_the_bid(tracker):
    bqr.link(SID, REF)
    bqr.rekey(SID, OTHER)
    assert bqr.get(SID) is None
    assert bqr.get(OTHER)["ref"] == REF
    assert tracker.rows[0]["sessionId"] == OTHER


# ---- refreshing the session id on the bid ---------------------------------

def test_resync_writes_the_current_session_id_onto_the_bid(tracker):
    bqr.link(SID, REF)
    tracker.rows[0]["sessionId"] = "stale-id"        # the bid drifted
    tracker.writes.clear()
    out = bqr.resync(SID)
    assert out["changed"] is True and out["was"] == "stale-id"
    assert tracker.rows[0]["sessionId"] == SID
    assert tracker.writes == [(f"/opportunities/{OPP_ID}", {"sessionId": SID})]


def test_resync_writes_nothing_when_the_bid_already_agrees(tracker):
    bqr.link(SID, REF)
    tracker.writes.clear()
    out = bqr.resync(SID)
    assert out["changed"] is False and out["was"] == SID
    assert tracker.writes == []


def test_resync_touches_no_other_field(tracker):
    bqr.link(SID, REF)
    tracker.rows[0]["sessionId"] = OTHER
    bqr.resync(SID)
    assert tracker.rows[0]["status"] == "New"
    assert tracker.rows[0]["revenue"] == 120000.0


def test_resync_needs_a_link(tracker):
    with pytest.raises(bqr.UnknownBqr):
        bqr.resync(SID)


def test_endpoint_resync_returns_the_bid_and_what_moved(client, tracker):
    client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    tracker.rows[0]["sessionId"] = OTHER
    r = client.post(f"/api/sessions/{SID}/bqr/session")
    assert r.status_code == 200
    body = r.json()
    assert body["changed"] is True and body["was"] == OTHER
    assert body["opportunity"]["sessionId"] == SID


def test_endpoint_resync_without_a_link_is_404(client, tracker):
    assert client.post(f"/api/sessions/{SID}/bqr/session").status_code == 404


def test_endpoint_resync_with_the_tracker_down_is_503(client, tracker, monkeypatch):
    client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    monkeypatch.setattr(bqr, "_call", FakeTracker(down=True))
    assert client.post(f"/api/sessions/{SID}/bqr/session").status_code == 503


# ---- reading through the link ---------------------------------------------

def test_detail_of_an_unlinked_session(tracker):
    d = bqr.detail(SID)
    assert d["linked"] is False and d["opportunity"] is None


def test_detail_drops_the_knowledge_bodies(tracker):
    bqr.link(SID, REF)
    o = bqr.detail(SID)["opportunity"]
    assert "knowledgeBase" not in o and o["knowledgeCount"] == 2


def test_detail_keeps_the_link_when_the_tracker_is_down(monkeypatch, tracker):
    bqr.link(SID, REF)
    monkeypatch.setattr(bqr, "_call", FakeTracker(down=True))
    d = bqr.detail(SID)
    assert d["linked"] is True and d["ref"] == REF
    assert d["opportunity"] is None and "unreachable" in d["error"]


def test_detail_says_so_when_the_bid_is_gone(tracker):
    bqr.link(SID, REF)
    tracker.rows.clear()
    assert "no longer exists" in bqr.detail(SID)["error"]


# ---- writing through the link ---------------------------------------------

def test_update_passes_editable_fields(tracker):
    bqr.link(SID, REF)
    tracker.writes.clear()
    out = bqr.update(SID, {"submission": "2026-09-30", "remarks": "sent 16 Sep"})
    assert out["updated"] == ["remarks", "submission"]
    assert tracker.writes == [(f"/opportunities/{OPP_ID}",
                               {"submission": "2026-09-30", "remarks": "sent 16 Sep"})]


def test_update_drops_fields_that_are_not_this_session_s_business(tracker):
    bqr.link(SID, REF)
    tracker.writes.clear()
    bqr.update(SID, {"remarks": "ok", "customerId": "x", "sessionId": OTHER})
    assert tracker.writes[0][1] == {"remarks": "ok"}


def test_update_with_nothing_editable_is_an_error(tracker):
    bqr.link(SID, REF)
    with pytest.raises(ValueError):
        bqr.update(SID, {"customerId": "x"})


def test_update_rejects_an_unknown_status(tracker):
    bqr.link(SID, REF)
    with pytest.raises(ValueError):
        bqr.update(SID, {"status": "Shortlisted"})


def test_update_needs_a_link(tracker):
    with pytest.raises(bqr.UnknownBqr):
        bqr.update(SID, {"remarks": "x"})


# ---- endpoints -------------------------------------------------------------

def test_endpoint_link_read_and_unlink(client, tracker):
    r = client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    assert r.status_code == 200
    assert r.json()["ref"] == REF and r.json()["remote_error"] is None

    r = client.get(f"/api/sessions/{SID}/bqr")
    assert r.json()["linked"] is True
    assert r.json()["opportunity"]["tenderName"] == "Prolonged DR"

    r = client.delete(f"/api/sessions/{SID}/bqr")
    assert r.json() == {"session_id": SID, "linked": False, "was": REF}
    assert client.get(f"/api/sessions/{SID}/bqr").json()["linked"] is False


def test_endpoint_unknown_ref_is_404(client, tracker):
    r = client.put(f"/api/sessions/{SID}/bqr", json={"ref": "BID-2026-9999"})
    assert r.status_code == 404


def test_endpoint_unknown_session_is_404(client, tracker, monkeypatch):
    monkeypatch.setattr("server.app._session_exists", lambda sid: False)
    r = client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    assert r.status_code == 404
    assert bqr.get(SID) is None


def test_endpoint_tracker_down_is_503_on_link(client, monkeypatch):
    monkeypatch.setattr(bqr, "_call", FakeTracker(down=True))
    assert client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF}).status_code == 503


def test_endpoint_patch_updates_the_bid(client, tracker):
    client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    r = client.patch(f"/api/sessions/{SID}/bqr",
                     json={"fields": {"status": "Proposal"}})
    assert r.status_code == 200
    assert tracker.rows[0]["status"] == "Proposal"
    assert r.json()["opportunity"]["status"] == "Proposal"


def test_endpoint_patch_bad_status_is_400(client, tracker):
    client.put(f"/api/sessions/{SID}/bqr", json={"ref": REF})
    r = client.patch(f"/api/sessions/{SID}/bqr",
                     json={"fields": {"status": "Nope"}})
    assert r.status_code == 400


def test_endpoint_refs_list(client, tracker):
    assert client.get("/api/bqr/refs").json()["refs"][0]["ref"] == REF


# ---- applying a written instruction ---------------------------------------
#
# The model that reads the sentence is stubbed everywhere below: what is worth
# testing is the guard rail in front of whatever it returns, and that guard has
# to hold for a wrong answer as much as a right one.

@pytest.fixture
def plan(monkeypatch):
    """Whatever the model is pretended to have answered."""
    box = {}

    async def fake_interpret(prompt):
        if isinstance(box["plan"], Exception):
            raise box["plan"]
        return box["plan"]

    monkeypatch.setattr(bqr, "interpret", fake_interpret)
    return box


@pytest.fixture
def linked(tracker):
    bqr.link(SID, REF)
    tracker.writes.clear()
    return tracker


def apply_(prompt="do it", fields=None):
    import asyncio
    return asyncio.run(bqr.apply_prompt(SID, prompt, fields or {}))


def test_apply_writes_the_fields_the_instruction_asked_for(linked, plan):
    plan["plan"] = {"fields": {"status": "Submitted", "submission": "2026-09-30"}}
    out = apply_("submitted, went in on 30 Sep")
    assert out["applied"] == {"status": "Submitted", "submission": "2026-09-30"}
    assert linked.rows[0]["status"] == "Submitted"


def test_apply_returns_the_bid_re_read_from_the_tracker(linked, plan):
    """The modal repaints from what comes back, so it has to be the tracker's
    answer after the write — not the patch, and not the pre-write body."""
    plan["plan"] = {"fields": {"status": "Won"}}
    out = apply_("we won it")
    assert out["opportunity"]["status"] == "Won"
    assert [m for m, _ in [(w[0], w[1]) for w in linked.writes]] == [
        f"/opportunities/{OPP_ID}"]
    assert linked.reads[-1] == f"/opportunities/{OPP_ID}"   # re-read last


def test_apply_never_clears_a_value(linked, plan):
    """The one rule this feature must not break, whatever the model returns."""
    linked.rows[0]["remarks"] = "waiting on pricing"
    plan["plan"] = {"fields": {"remarks": "", "tenderName": None}}
    out = apply_("drop the remarks")
    assert out["applied"] == {}
    assert linked.rows[0]["remarks"] == "waiting on pricing"
    assert any("would clear" in r for r in out["refused"])
    assert linked.writes == []              # nothing was even sent


def test_apply_refuses_a_field_outside_the_editable_set(linked, plan):
    plan["plan"] = {"fields": {"customerId": "someone-else", "sessionId": OTHER}}
    out = apply_("move it to another customer")
    assert out["applied"] == {}
    assert len(out["refused"]) == 2


def test_apply_refuses_an_invented_status(linked, plan):
    plan["plan"] = {"fields": {"status": "Shortlisted"}}
    assert "Shortlisted" in apply_()["refused"][0]


def test_apply_refuses_a_date_that_is_not_iso(linked, plan):
    plan["plan"] = {"fields": {"submission": "next Friday"}}
    assert "YYYY-MM-DD" in apply_()["refused"][0]


def test_apply_takes_revenue_as_a_number(linked, plan):
    plan["plan"] = {"fields": {"revenue": "180000"}}
    assert apply_()["applied"] == {"revenue": 180000.0}


def test_apply_refuses_revenue_that_is_not_a_number(linked, plan):
    plan["plan"] = {"fields": {"revenue": "a lot"}}
    assert "not a number" in apply_()["refused"][0]


def test_apply_skips_a_field_that_already_says_that(linked, plan):
    plan["plan"] = {"fields": {"status": "New"}}      # the bid is already New
    out = apply_()
    assert out["applied"] == {} and linked.writes == []


def test_apply_adds_a_person_by_name(linked, plan):
    plan["plan"] = {"people": [{"name": "Alice", "role": "Account Manager"}]}
    out = apply_("Alice is the Account Manager")
    assert out["applied"]["extraPeople"] == [{"memberId": "m-alice", "role": "Account Manager"}]


def test_apply_keeps_everyone_already_on_the_bid(linked, plan):
    """Naming one person must never replace the team."""
    linked.rows[0]["extraPeople"] = [{"memberId": "m-bob", "role": "Solution Lead"}]
    plan["plan"] = {"people": [{"name": "Alice Tan", "role": "Account Manager"}]}
    people = apply_()["applied"]["extraPeople"]
    assert {p["memberId"] for p in people} == {"m-bob", "m-alice"}


def test_apply_retitles_someone_already_on_the_bid(linked, plan):
    linked.rows[0]["extraPeople"] = [{"memberId": "m-alice", "role": "Sales"}]
    plan["plan"] = {"people": [{"name": "Alice", "role": "Account Manager"}]}
    assert apply_()["applied"]["extraPeople"] == [
        {"memberId": "m-alice", "role": "Account Manager"}]


def test_apply_will_not_guess_between_two_people(linked, plan):
    plan["plan"] = {"people": [{"name": "Lee", "role": "Account Manager"}]}
    out = apply_()
    assert out["applied"] == {}
    assert "Lee Mei Ling" in out["refused"][0] and "Lee Kok Wah" in out["refused"][0]


def test_apply_reports_a_name_nobody_matches(linked, plan):
    plan["plan"] = {"owner": "Bartholomew"}
    assert "no one matches" in apply_()["refused"][0]


def test_apply_sets_the_presales_owner(linked, plan):
    plan["plan"] = {"owner": "Bob"}
    assert apply_()["applied"] == {"presalesOwnerId": "m-bob"}


def test_apply_passes_on_what_it_could_not_express(linked, plan):
    plan["plan"] = {"fields": {}, "unsupported": "I don't know the current stage."}
    assert apply_()["note"] == "I don't know the current stage."


def test_posted_fields_go_through_the_same_guard(linked, plan):
    """A caller may post fields beside the sentence; they get no shortcut, and
    both halves land in one write."""
    plan["plan"] = {"fields": {"remarks": "priced"}}
    out = apply_("priced it", {"status": "Proposal", "customerId": "x"})
    assert out["applied"] == {"remarks": "priced", "status": "Proposal"}
    assert any("customerId" in r for r in out["refused"])
    assert len(linked.writes) == 1


def test_apply_needs_a_link(tracker, plan):
    plan["plan"] = {"fields": {"status": "Won"}}
    with pytest.raises(bqr.UnknownBqr):
        apply_()


def test_an_unreadable_instruction_leaves_the_bid_alone(linked, plan):
    plan["plan"] = ValueError("could not read the instruction: sorry?")
    with pytest.raises(ValueError):
        apply_()
    assert linked.writes == []


def test_endpoint_apply(client, linked, plan):
    plan["plan"] = {"fields": {"remarks": "kickoff done"}}
    r = client.post(f"/api/sessions/{SID}/bqr/apply",
                    json={"prompt": "kickoff done", "fields": {}})
    assert r.status_code == 200
    assert r.json()["applied"] == {"remarks": "kickoff done"}


def test_endpoint_apply_unreadable_is_400(client, linked, plan):
    plan["plan"] = ValueError("timed out reading the instruction")
    r = client.post(f"/api/sessions/{SID}/bqr/apply", json={"prompt": "?"})
    assert r.status_code == 400
    assert "timed out" in r.json()["detail"]


# ---- reading the model's answer -------------------------------------------

def test_interpret_survives_a_fenced_answer(monkeypatch):
    """"JSON only" is an instruction, not a guarantee — a fence or a lead-in
    sentence is recoverable and must not cost the user their typing."""
    async def fake_exec(*cmd, **kw):
        class P:
            async def communicate(self):
                payload = json.dumps({
                    "result": 'Sure!\n```json\n{"fields": {"status": "Won"}}\n```',
                    "session_id": "throwaway"})
                return payload.encode(), b""
        return P()

    monkeypatch.setattr(bqr.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(bqr, "_delete_throwaway", lambda sid: None)
    import asyncio
    assert asyncio.run(bqr.interpret("we won")) == {"fields": {"status": "Won"}}


def test_interpret_refuses_an_empty_instruction():
    import asyncio
    with pytest.raises(ValueError):
        asyncio.run(bqr.interpret("   "))


# ---- pinned messages become notes on the bid -------------------------------

TS = "2026-09-20T09:15:00+00:00"


def test_note_carries_the_message_unchanged(linked):
    bqr.add_note(SID, "  do not quote the licence uplift yet  ", "assistant", TS)
    (path, body), = linked.notes
    assert path == f"/opportunities/{OPP_ID}/notes"
    assert body["text"].endswith("do not quote the licence uplift yet")


def test_note_says_where_it_came_from(linked):
    """A bid's Notes tab is read months later by someone who was not in the
    session. Without the header the paragraph has no origin at all."""
    bqr.add_note(SID, "submission moved to 30 Sep", "user", TS)
    head = linked.notes[0][1]["text"].splitlines()[0]
    assert head.startswith("Pinned from Agent OS session")
    assert "YOU" in head                       # who said it
    assert "20 Sep 2026" in head               # when they said it
    assert f"session {SID[:8]}" in linked.notes[0][1]["text"]


def test_a_message_with_no_timestamp_still_makes_a_note(linked):
    bqr.add_note(SID, "whatever", "assistant", None)
    head = linked.notes[0][1]["text"].splitlines()[0]
    assert head == f"Pinned from Agent OS session — AGENT · session {SID[:8]}"


def test_the_headline_is_the_first_line(linked):
    """The tracker collapses a note to its opening sentence. With the
    provenance line on top every note on a bid reads the same, so the sentence
    that says what this one is about has to come first."""
    bqr.add_note(SID, "price holds to 30 Sep", "assistant", TS,
                 "The licence price is held until 30 September.")
    text = linked.notes[0][1]["text"]
    assert text.splitlines()[0] == "The licence price is held until 30 September."
    assert text.splitlines()[2].startswith("Pinned from Agent OS session")
    assert text.rstrip().endswith("price holds to 30 Sep")


def test_a_note_without_a_headline_keeps_its_old_shape(linked):
    """The model is best-effort. A note it could not describe is still a note."""
    bqr.add_note(SID, "price holds to 30 Sep", "assistant", TS, None)
    text = linked.notes[0][1]["text"]
    assert text.splitlines()[0].startswith("Pinned from Agent OS session")


def test_pinning_puts_the_models_sentence_on_the_note(client, linked, monkeypatch):
    async def headline(text, kind="assistant"):
        return "The bid holds its price to 30 September."

    monkeypatch.setattr("server.summarizer.as_note_headline", headline)
    r = client.post(f"/api/sessions/{SID}/pins",
                    json={"text": "price holds to 30 Sep", "kind": "assistant", "ts": TS})
    assert r.status_code == 200
    text = linked.notes[0][1]["text"]
    assert text.splitlines()[0] == "The bid holds its price to 30 September."
    assert "price holds to 30 Sep" in text


def test_note_on_an_unlinked_session_is_refused(tracker):
    with pytest.raises(bqr.UnknownBqr):
        bqr.add_note(OTHER, "nowhere to put this")
    assert tracker.notes == []


def test_pinning_a_linked_session_writes_the_note(client, linked, monkeypatch):
    monkeypatch.setattr("server.summarizer.as_pin_task", _no_summary)
    r = client.post(f"/api/sessions/{SID}/pins",
                    json={"text": "price holds to 30 Sep", "kind": "assistant", "ts": TS})
    assert r.status_code == 200
    assert r.json()["bqr_note"] == {"ref": REF}
    assert r.json()["bqr_note_error"] is None
    assert "price holds to 30 Sep" in linked.notes[0][1]["text"]


def test_re_pinning_does_not_stack_a_second_note(client, linked, monkeypatch):
    """The pin button survives a repaint, and unpin/re-pin is a normal thing to
    do. Either one writing another paragraph would make the bid unreadable."""
    monkeypatch.setattr("server.summarizer.as_pin_task", _no_summary)
    body = {"text": "one and only", "kind": "user", "ts": TS}
    client.post(f"/api/sessions/{SID}/pins", json=body)
    client.post(f"/api/sessions/{SID}/pins", json=body)
    assert len(linked.notes) == 1


def test_pinning_an_unlinked_session_touches_nothing(client, tracker, monkeypatch):
    monkeypatch.setattr("server.summarizer.as_pin_task", _no_summary)
    r = client.post(f"/api/sessions/{OTHER}/pins", json={"text": "no bid here"})
    assert r.status_code == 200
    assert "bqr_note" not in r.json()
    assert tracker.notes == []


def test_a_refused_note_does_not_cost_you_the_pin(client, linked, monkeypatch):
    """The pin is local truth and already written. Failing the request because
    the tracker was down would lose it for the sake of a copy."""
    monkeypatch.setattr("server.summarizer.as_pin_task", _no_summary)

    def down(method, path, body=None, _open=None):
        if method == "POST":
            raise bqr.PresalesUnavailable("tracker unreachable")
        return linked(method, path, body, _open)

    monkeypatch.setattr(bqr, "_call", down)
    r = client.post(f"/api/sessions/{SID}/pins", json={"text": "kept anyway"})
    assert r.status_code == 200
    assert r.json()["bqr_note"] is None
    assert "unreachable" in r.json()["bqr_note_error"]
    from server import pins as pinstore
    assert [p["text"] for p in pinstore.list_pins(SID)] == ["kept anyway"]
