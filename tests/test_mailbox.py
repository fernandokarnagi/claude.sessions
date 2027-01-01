"""Mailbox: keyword-only subject matching, nothing unmatched kept, attachments to disk."""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from server import emails, m365, summarizer, tasks  # noqa: E402
from server import app as app_module  # noqa: E402
from server.app import app  # noqa: E402


def _msg(i, subject, att=False):
    return {"id": f"AAMk/{i}=", "subject": subject, "receivedDateTime": f"2026-11-0{i}T01:00:00Z",
            "from": {"emailAddress": {"name": f"S{i}", "address": f"s{i}@x.com"}},
            "hasAttachments": att, "bodyPreview": f"secret body {i}"}


def _setup(tmp_path, monkeypatch, msgs, keywords=("kong",)):
    monkeypatch.setattr(emails, "_PATH", str(tmp_path / ".emails.json"))
    monkeypatch.setattr(tasks, "_PATH", str(tmp_path / ".tasks.json"), raising=False)
    seen = {"since": []}

    async def inbox(since, cap=1000):
        seen["since"].append(since)
        return msgs

    monkeypatch.setattr(m365, "list_inbox_since", inbox)
    if keywords:
        emails.set_keywords("s1", list(keywords))
    return seen


def _pull(sid, title, rescan=False):
    return asyncio.run(emails.pull(sid, title, rescan))


def test_pull_runs_as_a_background_job_and_reports_its_result(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong")])

    async def go():
        j = emails.start_pull("s1", "Kong")
        assert j["state"] == "running" and emails.start_pull("s1", "Kong") is j   # no second pull
        await emails._tasks["s1"]
        return emails.mailbox("s1")["job"]

    j = asyncio.run(go())
    assert j["state"] == "done" and j["result"]["matched"] == 1 and j["finished"]


def test_pull_keeps_only_keyword_matches_with_no_model_call(tmp_path, monkeypatch):
    msgs = [_msg(1, "Re: CTC/SIA SASE RFP tender | Closing"), _msg(2, "CTC | Palo | Cisco"),
            _msg(3, "Lunch?"), _msg(4, "Kong rollout")]
    seen = _setup(tmp_path, monkeypatch, msgs, None)
    c = TestClient(app)
    assert c.put("/api/sessions/s1/mail/keywords",
                 json={"keywords": [" sase ", "ctc*cisco", "", "sase"]}).json() == {"keywords": ["sase", "ctc*cisco"]}
    r = _pull("s1", "Kong")                 # title says Kong; only keywords count
    assert (r["scanned"], r["matched"]) == (4, 2)
    first_since = seen["since"][0]
    assert timedelta(days=13.9) < datetime.now(timezone.utc) - first_since < timedelta(days=14.1)
    raw = open(emails._PATH).read()
    assert "Lunch?" not in raw and "Kong rollout" not in raw and "secret body 3" not in raw
    assert not hasattr(summarizer, "match_subjects")     # no AI matcher exists to call
    assert emails.keyword_hit("x SIA y", ["s?a"]) and not emails.keyword_hit("Lunch", ["sia"])
    rfq = "RE: [EXTERNAL]Re: [Request for Quote] [CTC] Network Tech Refresh + New Facilities"
    assert emails.keyword_hit(rfq, ["[Request for Quote] [CTC] Network Tech Refresh"])
    assert not emails.keyword_hit("RE: C Network", ["[CTC] Network"])   # brackets are literal

    # next pull starts at last_pull; rescan looks back 14 days again
    last = emails.mailbox("s1")["last_pull"]
    _pull("s1", "Kong")
    assert seen["since"][1] == datetime.fromisoformat(last)
    _pull("s1", "Kong", True)
    assert timedelta(days=13.9) < datetime.now(timezone.utc) - seen["since"][2] < timedelta(days=14.1)
    assert len(emails.mailbox("s1")["emails"]) == 2                       # never kept twice


def test_pull_without_keywords_is_refused_and_saves_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong")], None)
    r = TestClient(app).post("/api/sessions/s1/mail/pull", json={"title": "Kong"})
    assert r.status_code == 400 and "keywords" in r.json()["detail"]
    assert emails.mailbox("s1")["emails"] == []


def test_flags_survive_pull_and_rescan_and_mail_is_never_kept_twice(tmp_path, monkeypatch):
    msgs = [_msg(1, "Kong a"), _msg(2, "Kong b")]
    _setup(tmp_path, monkeypatch, msgs)
    _pull("s1", "Kong")
    k1, k2 = (e["key"] for e in emails.mailbox("s1")["emails"])
    c = TestClient(app)
    writes = []

    async def set_read(mid, read):
        writes.append((mid, read))

    async def set_flagged(mid, flagged):
        writes.append((mid, "flag", flagged))

    monkeypatch.setattr(m365, "set_read", set_read)
    monkeypatch.setattr(m365, "set_flagged", set_flagged)
    c.post(f"/api/sessions/s1/mail/{k1}/flags", json={"read": True})
    r = c.post(f"/api/sessions/s1/mail/{k2}/flags", json={"read": True, "important": True}).json()
    assert r["counts"] == {"total": 2, "active": 1, "unread": 0, "important": 1}
    _pull("s1", "Kong", True)            # rescan sees the same two mails again
    box = emails.mailbox("s1")
    assert len(box["emails"]) == 2
    assert {e["key"]: (e["read"], e["important"]) for e in box["emails"]} == {k1: (True, False), k2: (True, True)}
    assert c.post("/api/sessions/s1/mail/nope/flags", json={"read": True}).status_code == 404
    id2 = emails.get("s1", k2)["id"]
    assert sorted(writes, key=str) == sorted([("AAMk/1=", True), ("AAMk/2=", True),
                                              (id2, "flag", True)], key=str)
    c.post(f"/api/sessions/s1/mail/{k2}/flags", json={"important": False})
    assert writes[-1] == (id2, "flag", False)


def test_read_all_marks_outlook_first_and_keeps_refused_ones_unread(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong a"), _msg(2, "Kong b")])
    _pull("s1", "Kong")

    async def set_read(mid, read):
        if mid == "AAMk/2=":
            raise m365.GraphError("Outlook refused the change")

    monkeypatch.setattr(m365, "set_read", set_read)
    r = TestClient(app).post("/api/sessions/s1/mail/read-all").json()
    assert (r["marked"], r["failed"]) == (1, 1) and "refused" in r["error"]
    assert {e["id"]: e["read"] for e in emails.mailbox("s1")["emails"]} == {"AAMk/1=": True, "AAMk/2=": False}


def test_outlook_refusal_leaves_local_read_flag_alone(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong")])
    _pull("s1", "Kong")
    key = emails.mailbox("s1")["emails"][0]["key"]

    async def refuse(mid, read):
        raise m365.GraphError("Outlook refused the change")

    monkeypatch.setattr(m365, "set_read", refuse)
    r = TestClient(app).post(f"/api/sessions/s1/mail/{key}/flags", json={"read": True})
    assert r.status_code == 502 and "refused" in r.json()["detail"]
    assert emails.mailbox("s1")["emails"][0]["read"] is False


def _discuss_setup(tmp_path, monkeypatch, set_read):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong")])
    _pull("s1", "Kong")
    monkeypatch.setattr(emails, "ATTACH_DIR", str(tmp_path / "app"))
    ws = tmp_path / "ws"
    ws.mkdir()
    from server import parser
    monkeypatch.setattr(parser, "session_cwd", lambda sid: str(ws))

    async def mime(mid):
        return b"From: a\r\n\r\nhi"

    monkeypatch.setattr(m365, "message_mime", mime)
    monkeypatch.setattr(m365, "set_read", set_read)
    return emails.mailbox("s1")["emails"][0]["key"]


def test_discuss_marks_discussed_and_leaves_read_alone(tmp_path, monkeypatch):
    async def set_read(mid, read):
        raise AssertionError("discuss must not touch read/unread")

    key = _discuss_setup(tmp_path, monkeypatch, set_read)
    c = TestClient(app)
    r = c.post(f"/api/sessions/s1/mail/{key}/discuss").json()
    e = emails.mailbox("s1")["emails"][0]
    assert e["read"] is False and e["discussed"] is True and e["discussed_at"]
    assert r["counts"]["active"] == 1 and "help me understand it" in r["prompt"]
    emails.set_flags("s1", key, read=True)
    assert emails.mailbox("s1")["counts"]["active"] == 0      # read hides it, discussed or not


def test_draft_hands_the_session_a_prompt_and_save_creates_an_unsent_draft(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong", att=True)])
    monkeypatch.setattr(emails, "ATTACH_DIR", str(tmp_path / "att"))
    monkeypatch.setattr(app_module, "DRAFT_SIGNATURE", "<div>—<br><b>Jane Doe</b></div>")
    _pull("s1", "Kong")
    key = emails.mailbox("s1")["emails"][0]["key"]
    calls = {}

    async def get_message(mid, as_text=False):
        calls["as_text"] = as_text
        return {"body": {"content": "Can you quote by Friday?"}}

    async def no_atts(mid):
        raise AssertionError("attachments must not be fetched for a draft")

    async def draft(mid, html, reply_all):
        calls["draft"] = (mid, html, reply_all)
        return {"id": "D1", "web_link": "L"}

    monkeypatch.setattr(m365, "get_message", get_message)
    monkeypatch.setattr(m365, "list_attachments", no_atts)
    monkeypatch.setattr(m365, "create_reply_draft", draft)
    c = TestClient(app)
    assert c.post(f"/api/sessions/s1/mail/{key}/draft", json={"instruction": " "}).status_code == 400
    p = c.post(f"/api/sessions/s1/mail/{key}/draft",
               json={"instruction": "say yes", "reply_all": False}).json()["prompt"]
    assert calls["as_text"] is True and "say yes" in p and "Never send" in p
    assert f"/mail/{key}/draft-save?reply_all=false" in p and "draft" not in calls
    body = p.split("Read the email text in ")[1].split(" (")[0]
    assert "quote by Friday" in open(body).read()

    r = c.post(f"/api/sessions/s1/mail/{key}/draft-save?reply_all=false",
               content="Yes <we> can.\nRegards".encode(),
               headers={"Content-Type": "text/plain"}).json()
    mid, html, reply_all = calls["draft"]
    assert "Yes &lt;we&gt; can.<br>Regards" in html and reply_all is False
    assert html.index("Regards") < html.index("Jane Doe")     # signature after the reply
    assert r["web_link"] == "L" and emails.mailbox("s1")["emails"][0]["drafted_at"]

def test_set_read_patches_only_isread(monkeypatch):
    sent = []

    async def fake_send(method, url, **kw):
        sent.append((method, url, kw.get("json")))
        return type("R", (), {"status_code": 200, "text": "", "content": b""})()

    async def tok():
        return "t"

    monkeypatch.setattr(m365, "_send", fake_send)
    monkeypatch.setattr(m365, "_token", tok)
    asyncio.run(m365.set_read("AAMk/1=", True))
    asyncio.run(m365.set_flagged("AAMk/1=", False))
    url = m365.GRAPH + "/me/messages/AAMk/1="
    assert sent == [("PATCH", url, {"isRead": True}),
                    ("PATCH", url, {"flag": {"flagStatus": "notFlagged"}})]
    assert "Mail.Send" not in m365.SCOPE


def test_mail_gone_from_outlook_is_dropped_on_mark_read(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong"), _msg(2, "Kong")])
    _pull("s1", "Kong")
    k1, k2 = [e["key"] for e in emails.mailbox("s1")["emails"]]

    async def gone(*a, **kw):
        raise m365.ItemGone("Graph HTTP 404: ErrorItemNotFound")

    monkeypatch.setattr(m365, "get_message", gone)
    monkeypatch.setattr(m365, "set_read", gone)
    monkeypatch.setattr(m365, "set_flagged", gone)
    c = TestClient(app)
    r = c.get(f"/api/sessions/s1/mail/{k1}")
    assert r.status_code == 410 and "no longer in Outlook" in r.json()["detail"]
    assert c.post(f"/api/sessions/s1/mail/{k1}/flags", json={"important": True}).status_code == 410
    assert len(emails.mailbox("s1")["emails"]) == 2                    # only read drops it
    assert c.post(f"/api/sessions/s1/mail/{k1}/flags", json={"read": True}).json()["gone"] is True
    assert [e["key"] for e in emails.mailbox("s1")["emails"]] == [k2]
    r = c.post("/api/sessions/s1/mail/read-all").json()
    assert r["failed"] == 0 and emails.mailbox("s1")["emails"] == []

def test_write_waits_and_retries_when_graph_throttles(monkeypatch):
    codes = [429, 429, 200]

    async def send(method, url, **kw):
        return type("R", (), {"status_code": codes.pop(0), "text": "", "content": b"",
                              "headers": {"Retry-After": "0"}})()

    async def tok():
        return "t"

    monkeypatch.setattr(m365, "_send", send)
    monkeypatch.setattr(m365, "_token", tok)
    asyncio.run(m365.set_read("m", True))
    assert codes == []


def test_reply_draft_is_saved_never_sent(monkeypatch):
    sent = []

    class R:
        status_code, text, content = 201, "", b"x"

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    async def fake_send(method, url, **kw):
        sent.append((method, url, kw.get("json")))
        if url.endswith("/createReplyAll"):
            return R({"id": "D1", "webLink": "https://outlook/D1",
                      "body": {"content": "<quoted/>"}})
        return R({})

    async def tok():
        return "t"

    monkeypatch.setattr(m365, "_send", fake_send)
    monkeypatch.setattr(m365, "_token", tok)
    d = asyncio.run(m365.create_reply_draft("M1", "<p>hi</p>", reply_all=True))
    assert d == {"id": "D1", "web_link": "https://outlook/D1"}
    assert sent == [("POST", m365.GRAPH + "/me/messages/M1/createReplyAll", {}),
                    ("PATCH", m365.GRAPH + "/me/messages/D1",
                     {"body": {"contentType": "HTML", "content": "<p>hi</p><quoted/>"}})]
    src = open(m365.__file__).read()
    assert '/send"' not in src and "/send'" not in src and "Mail.Send" not in m365.SCOPE


def test_summarize_sends_body_text_without_attachments(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong", att=True)])
    c = TestClient(app)
    _pull("s1", "Kong")
    key = emails.mailbox("s1")["emails"][0]["key"]
    calls = {}

    async def get_message(mid, as_text=False):
        calls["as_text"] = as_text
        return {"body": {"contentType": "text", "content": "Please approve C3 by Friday."}}

    async def no_atts(mid):
        raise AssertionError("attachments must not be fetched for a summary")

    async def summ(text):
        calls["text"] = text
        return "Summary: approve C3.\nWhat to do: approve by Friday."

    monkeypatch.setattr(m365, "get_message", get_message)
    monkeypatch.setattr(m365, "list_attachments", no_atts)
    monkeypatch.setattr(summarizer, "summarize_email", summ)
    rec = c.post(f"/api/sessions/s1/mail/{key}/summarize").json()
    assert calls["as_text"] is True and "approve C3 by Friday" in calls["text"]
    assert rec["summary"].startswith("Summary") and rec["summarized_at"]


def test_task_saves_attachments_and_cites_their_paths(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong / spec", att=True)])
    monkeypatch.setattr(emails, "ATTACH_DIR", str(tmp_path / "att"))
    added = {}
    monkeypatch.setattr(tasks, "add_task", lambda sid, text, **k: added.update(sid=sid, text=text) or {"id": "t"})
    c = TestClient(app)
    _pull("s1", "Kong")
    key = emails.mailbox("s1")["emails"][0]["key"]

    async def atts(mid):
        return [{"id": "a1", "name": "../../etc/spec.pdf", "isInline": False,
                 "@odata.type": "#microsoft.graph.fileAttachment"},
                {"id": "a2", "name": "logo.png", "isInline": True,
                 "@odata.type": "#microsoft.graph.fileAttachment"}]

    async def data(mid, aid):
        return b"%PDF"

    monkeypatch.setattr(m365, "list_attachments", atts)
    monkeypatch.setattr(m365, "attachment_bytes", data)
    r = c.post(f"/api/sessions/s1/mail/{key}/task").json()
    assert len(r["attachments"]) == 1
    p = r["attachments"][0]
    assert p.startswith(str(tmp_path / "att")) and p.endswith("spec.pdf") and open(p, "rb").read() == b"%PDF"
    assert added["sid"] == "s1" and f"- {p}" in added["text"] and "Email: Kong / spec" in added["text"]


def test_unknown_email_key_is_404(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [])
    assert TestClient(app).get("/api/sessions/s1/mail/deadbeef").status_code == 404


def test_discuss_exports_eml_and_attachments(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "CTC/SIA SASE  RFP", att=True)], ["sase"])
    _pull("s1", "SASE")
    e = emails.mailbox("s1")["emails"][0]
    monkeypatch.setattr(emails, "ATTACH_DIR", str(tmp_path / "app"))

    async def mime(mid):
        return b"From: a\r\n\r\nhi"

    async def atts(mid):
        return [{"id": "a1", "name": "spec.pdf", "isInline": False,
                 "@odata.type": "#microsoft.graph.fileAttachment"}]

    async def data(mid, aid):
        return b"%PDF"

    monkeypatch.setattr(m365, "message_mime", mime)
    monkeypatch.setattr(m365, "list_attachments", atts)
    monkeypatch.setattr(m365, "attachment_bytes", data)
    ws = tmp_path / "ws"
    ws.mkdir()
    d = asyncio.run(emails.discuss(e, str(ws)))
    assert d["folder"] == str(ws / "_email" / "CTC_SIA_SASE_RFP")
    assert open(d["eml"], "rb").read() == b"From: a\r\n\r\nhi"
    assert (ws / "_email" / "CTC_SIA_SASE_RFP" / "spec.pdf").read_bytes() == b"%PDF"
    assert d["attachments"][0].startswith(str(tmp_path / "app"))     # prompt reads the ~/App copy
    assert d["attachments"][0] in d["prompt"] and d["local_eml"] in d["prompt"]
    assert open(d["local_eml"], "rb").read() == b"From: a\r\n\r\nhi"
    assert " " not in os.path.relpath(d["local_eml"], str(tmp_path))
    asyncio.run(emails.discuss(e, str(ws)))                           # rerun: folder exists, no error


def test_reset_carries_the_mailbox_to_the_new_session_id(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, [_msg(1, "Kong rollout")])
    _pull("s1", "x")
    emails.rekey("s1", "s2")
    old, new = emails.mailbox("s1"), emails.mailbox("s2")
    assert old["keywords"] == [] and old["emails"] == []
    assert new["keywords"] == ["kong"] and len(new["emails"]) == 1
    emails.rekey("s2", "s2")                      # same id: no-op
    assert len(emails.mailbox("s2")["emails"]) == 1


def test_send_goes_direct_when_the_proxy_times_out(monkeypatch):
    """The proxy from an old network is unreachable, not refused: httpx raises
    ConnectTimeout, which is not a ConnectError."""
    import httpx
    from server import m365
    used = []

    class Client:
        def __init__(self, timeout=None, trust_env=True):
            self.trust_env = trust_env

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, **kw):
            used.append(self.trust_env)
            if self.trust_env:
                raise httpx.ConnectTimeout("proxy gone")
            return httpx.Response(200)

    monkeypatch.setattr(m365.httpx, "AsyncClient", Client)
    assert asyncio.run(m365._send("GET", "https://example.test")).status_code == 200
    assert used == [True, False]
