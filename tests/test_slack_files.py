"""The text of files shared in Slack (slack_files.py, slack_socket.py): text,
md, csv, docx and PDF extraction, the caps, errors recorded instead of
failures, edits that do not fetch again, `[slack].files` off, the backfill
(no file contents; `backfill_days`), dry_run downloads, and the masking and
truncation of file text in the Assistant's day file and the notes prompt."""

import io
import time
import zipfile
from datetime import date, datetime

import httpx
from fpdf import FPDF

from archbot import redact, slack, slack_files
from tests.test_slack import _engine
from tests.test_slack_socket import _socket, _web


def _docx(*paragraphs: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document xmlns:w='x'><w:body>" + body + "</w:body></w:document>")
    return buf.getvalue()


def _pdf(text: str) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(text=text)
    return bytes(pdf.output())


def _shared(n: int, **files) -> dict:
    """A live message event sharing `files` ({name: (mimetype, size or None)})."""
    return {"event": {"type": "message", "subtype": "file_share", "channel": "C1", "user": "U1",
                      "text": "see files", "ts": f"170000000{n}.000100", "files": [
                          {"id": f"F{i}", "name": name, "mimetype": mime, "size": size or 10,
                           "url_private": f"https://files.slack.com/F{i}/{name}"}
                          for i, (name, (mime, size)) in enumerate(files.items())]}}


async def _files_of(engine, ts: str) -> dict:
    (m,) = [m for m in await engine.events.slack_messages("C1") if m["ts"] == ts]
    return {f["name"]: f for f in m["files"]}


async def test_file_text_of_live_messages_is_extracted_and_stored(tmp_path):
    engine, _ = await _engine(tmp_path)
    assert engine.settings.dry_run                                # a download is a read: allowed
    api = _web(engine, {
        "n.txt": httpx.Response(200, content="plain note \u011f".encode()),
        "r.md": httpx.Response(200, content=b"# Title\n\nbody"),
        "t.csv": httpx.Response(200, content=b"a,b\n1,2"),
        "d.docx": httpx.Response(200, content=_docx("First &amp; second", "Third")),
        "p.pdf": httpx.Response(200, content=_pdf("Hello PDF world")),
        "bad.pdf": httpx.Response(200, content=b"not a pdf"),
        "bin.txt": httpx.Response(200, content=b"ab\0cd"),
        "gone.log": httpx.Response(404),
        "big.log": httpx.Response(200, content=b"y" * (slack_files.MAX_CHARS + 50)),
    })
    await _socket(engine).dispatch(_shared(
        1, **{"n.txt": ("text/plain", None), "r.md": ("text/markdown", None),
              "t.csv": ("text/csv", None), "d.docx": ("application/octet-stream", None),
              "p.pdf": ("application/pdf", None), "pic.png": ("image/png", None),
              "a.zip": ("application/zip", None), "huge.txt": ("text/plain", 11 * 1024 * 1024),
              "bad.pdf": ("application/pdf", None), "bin.txt": ("text/plain", None),
              "gone.log": ("text/plain", None), "big.log": ("text/plain", None)}))
    f = await _files_of(engine, "1700000001.000100")
    assert f["n.txt"]["text"] == "plain note \u011f" and f["r.md"]["text"] == "# Title\n\nbody"
    assert f["t.csv"]["text"] == "a,b\n1,2"
    assert f["d.docx"]["text"] == "First & second\nThird"
    assert f["p.pdf"]["text"] == "Hello PDF world"
    assert "text" not in f["pic.png"] and "text" not in f["a.zip"]      # metadata only
    assert "url_private" not in f["n.txt"]
    assert f["huge.txt"]["error"] == "ValueError: file too large"
    assert not api.called("huge.txt") and not api.called("a.zip") and not api.called("pic.png")
    assert "error" in f["bad.pdf"] and f["bin.txt"]["error"].endswith("binary content")
    assert f["gone.log"]["error"].startswith("HTTPStatusError")
    assert len(f["big.log"]["text"]) == slack_files.MAX_CHARS            # the stored text is capped
    assert {a for _, _, a in api.calls} == {f"Bearer {engine.settings.slack_bot_token}"}
    assert [m["text"] for m in await engine.events.slack_messages("C1")] == ["see files"]


async def test_download_cap_and_edits_do_not_fetch_again(tmp_path, monkeypatch):
    engine, _ = await _engine(tmp_path)
    monkeypatch.setattr(slack_files, "MAX_BYTES", 5)
    api = _web(engine, {"n.txt": httpx.Response(200, content=b"1234567890"),
                        "s.txt": httpx.Response(200, content=b"tiny")})
    sock = _socket(engine)
    first = _shared(1, **{"n.txt": ("text/plain", 4), "s.txt": ("text/plain", 4)})
    await sock.dispatch(first)                       # the announced size is fine, the body counts
    f = await _files_of(engine, "1700000001.000100")
    assert f["n.txt"]["error"] == "ValueError: file too large" and f["s.txt"]["text"] == "tiny"
    await sock.dispatch({"event": {"type": "message", "subtype": "message_changed", "channel": "C1",
                                   "hidden": True, "ts": "1700000009.000000",
                                   "message": {**first["event"], "text": "edited"}}})
    assert len(api.called("s.txt")) == 1 and len(api.called("n.txt")) == 1   # an edit reuses it
    assert (await _files_of(engine, "1700000001.000100"))["s.txt"]["text"] == "tiny"


async def test_files_off_keeps_metadata_only(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.instance.slack.files = False
    api = _web(engine, {"n.txt": httpx.Response(200, content=b"secret text")})
    await _socket(engine).dispatch(_shared(1, **{"n.txt": ("text/plain", None)}))
    assert (await _files_of(engine, "1700000001.000100"))["n.txt"] == {
        "id": "F0", "name": "n.txt", "mimetype": "text/plain", "size": 10}
    assert api.calls == []


async def test_backfill_never_reads_files_and_zero_days_skips_it(tmp_path):
    engine, _ = await _engine(tmp_path)
    msg = {"user": "U1", "text": "x", "ts": f"{int(time.time()) - 60}.000100", "files": [
        {"id": "F1", "name": "n.txt", "mimetype": "text/plain", "size": 3, "url_private": "https://f/n.txt"}]}
    api = _web(engine, {"conversations.history": {"ok": True, "messages": [msg]}})
    sock = _socket(engine)
    engine.instance.slack.backfill_days = 0
    await sock.backfill(["C1"])
    assert api.calls == [] and await engine.store.get_setting("slack.backfill") is None
    engine.instance.slack.backfill_days = 7
    await sock.backfill(["C1"])
    assert [m["files"] for m in await engine.events.slack_messages("C1")] == [
        [{"id": "F1", "name": "n.txt", "mimetype": "text/plain", "size": 3}]]
    assert api.called("n.txt") == []


async def test_file_text_is_masked_and_cut_in_the_day_file_and_the_notes_prompt(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.profile.privacy = redact.PrivacyRules(mask=[])
    engine.instance.slack.mask = ["email"]
    es, day = engine.events, date(2026, 10, 17)
    base = datetime(2026, 10, 17, 9, 0, tzinfo=engine.instance.tz).timestamp()
    head = "mail ada@example.com\n"
    files = [{"id": "F1", "name": "n.txt", "mimetype": "text/plain", "size": 9,
              "text": head + "z" * 5000},
             {"id": "F2", "name": "i.png", "mimetype": "image/png", "size": 9}]
    for i in range(3):
        await es.record_slack_message({"channel": "C1", "ts": f"{base + i * 60:.6f}", "user": "U1",
                                       "text": f"m{i}", "files": files if i == 0 else []})
    day_file = await engine.assistant._slack_day("C1", "2026-10-17")
    assert "file n.txt (cut):" in day_file and "    mail [email masked]" in day_file
    assert "ada@example.com" not in day_file
    assert day_file.count("z") == 3000 - len(head)
    assert "[files: n.txt, i.png]" in day_file
    engine.runner.analyst_outputs = {"slack": ["<note>- n</note><findings>[]</findings>"]}
    await slack.write_notes(engine, day)
    prompt = next(c for c in engine.runner.analyst_calls if c["role"] == "slack")["prompt"]
    assert "[email masked]" in prompt and "ada@example.com" not in prompt
    assert "file n.txt (cut)" in prompt
