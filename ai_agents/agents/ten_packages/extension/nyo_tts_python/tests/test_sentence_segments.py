"""segment_sentence_end: one NRSP request per sentence.

SpeechT5 (hil) synthesizes only at the end of its NRSP request, so with the default settings the first audio of a
reply waits for the whole reply (or for segment_max_ms, 6 s). A low segment_max_ms does not give one request per
sentence: the chunk that opens a segment has age 0, so a sentence that arrives as one chunk never ends its own
segment and is spoken together with the next one (the first test below).

segment_sentence_end ends the open segment BEFORE a chunk that begins with whitespace when the chunk sent before it
ended a sentence. main_python parse_sentences leaves the whitespace at the start of the next chunk, so "nyolab." +
"ai" and "₱3." + "50" are never cut. The reply's last sentence ends with text_input_end or the idle end.
"""
import asyncio

from ten_ai_base.message import TTSAudioEndReason

from .helpers import harness, run, text_input, wait_for

SENTENCES = ["Maayong aga.", " Kumusta ka?", " Ari ako para magbulig sa imo.", " Ano ang kinahanglan mo?"]


def _wire(srv):
    return [(t["request_id"], t["text"], t["end"]) for t in srv.received("text")]


def _requests(wire):
    """Text per NRSP request id, in order of first use."""
    out: dict = {}
    for rid, text, _ in wire:
        out[rid] = out.get(rid, "") + text
    return list(out.items())


def _audio_order(srv):
    """Request ids in the order the server sent their audio, consecutive repeats merged."""
    out = []
    for kind, p in srv.log:
        if kind == "tx:audio" and (not out or out[-1] != p["request_id"]):
            out.append(p["request_id"])
    return out


def _emitted_ms(rec):
    frames = rec.of("audio")
    return sum(f["n"] for f in frames) * 1000 // (frames[0]["rate"] * 2)


def _assert_one_timeline(rec):
    """Frame timestamps run on one cumulative timeline (no gap, no reorder) and tts_audio_end's duration is the
    audio actually emitted. Returns that duration in ms."""
    emitted = 0
    for f in rec.of("audio"):
        expected = emitted * 1000 // (f["rate"] * 2)
        assert abs(f["ts"] - expected) <= 20, (f["ts"], expected)
        emitted += f["n"]
    end = rec.of("audio_end")[0]
    total_ms = _emitted_ms(rec)
    assert abs(end["duration_ms"] - total_ms) <= 1, (end["duration_ms"], total_ms)
    assert end["interval_ms"] > 0
    return total_ms


async def _speak(ext, chunks, gap=0.05):
    for c in chunks:
        await ext.request_tts(text_input("r", c))
        await asyncio.sleep(gap)
    await ext.request_tts(text_input("r", "", end=True))


def test_segment_max_ms_alone_does_not_split_one_chunk_sentences():
    """A low segment_max_ms is not one request per sentence: the chunk that opens a segment has age 0, so it never ends
    its own segment, and one-chunk sentences are spoken two at a time (chunks 50 ms apart, limit 20 ms)."""
    async def go():
        async with harness(segment_idle_ms=5000, segment_max_ms=20, boundary_hint_ms=0) as (srv, ext, rec):
            await ext._ensure_connected()
            await _speak(ext, SENTENCES)
            await wait_for(lambda: rec.of("audio_end"), timeout=5, what="tts_audio_end")
            assert _requests(_wire(srv)) == [("r", SENTENCES[0] + SENTENCES[1]),
                                             ("r~2", SENTENCES[2] + SENTENCES[3])], _wire(srv)

    run(go())


def test_sentence_end_gives_one_request_per_sentence():
    async def go():
        async with harness(segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0,
                           segment_sentence_end=True) as (srv, ext, rec):
            await ext._ensure_connected()
            await _speak(ext, SENTENCES)
            await wait_for(lambda: rec.of("audio_end"), timeout=5, what="tts_audio_end")
            wire = _wire(srv)
            assert _requests(wire) == [("r", SENTENCES[0]), ("r~2", SENTENCES[1]), ("r~3", SENTENCES[2]),
                                       ("r~4", SENTENCES[3])], wire
            # each request is ended before the next one opens, and no character is lost or repeated
            assert [w[0] for w in wire if w[2]] == ["r", "r~2", "r~3", "r~4"], wire
            assert "".join(w[1] for w in wire) == "".join(SENTENCES)
            end = rec.of("audio_end")
            assert len(end) == 1 and end[0]["reason"] == TTSAudioEndReason.REQUEST_END
            assert rec.names().count("audio_start") == 1 and not rec.of("error")

    run(go())


def test_sentence_end_keeps_clauses_decimals_and_domains_whole():
    """parse_sentences also cuts after ',' and inside "₱3.50" and "nyolab.ai": none of these is a sentence end."""
    async def go():
        async with harness(segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0,
                           segment_sentence_end=True) as (srv, ext, rec):
            await ext._ensure_connected()
            chunks = ["Maayong aga,", " amigo.", " Ang bili ₱3.", "50 lang.", " Kadto sa nyolab.", "ai subong.",
                      " Salamat."]
            await _speak(ext, chunks)
            await wait_for(lambda: rec.of("audio_end"), timeout=5, what="tts_audio_end")
            wire = _wire(srv)
            assert _requests(wire) == [("r", "Maayong aga, amigo."), ("r~2", " Ang bili ₱3.50 lang."),
                                       ("r~3", " Kadto sa nyolab.ai subong."), ("r~4", " Salamat.")], wire
            assert "".join(w[1] for w in wire) == "".join(chunks)
            assert not rec.of("error")

    run(go())


def test_sentence_end_is_off_by_default():
    async def go():
        async with harness(segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0) as (srv, ext, rec):
            await ext._ensure_connected()
            await _speak(ext, SENTENCES)
            await wait_for(lambda: rec.of("audio_end"), timeout=5, what="tts_audio_end")
            assert _requests(_wire(srv)) == [("r", "".join(SENTENCES))], _wire(srv)

    run(go())


def test_sentence_end_flush_cancels_every_queued_sentence():
    """Barge-in while sentences wait behind the one being spoken: each unfinished request is flushed, the TEN request
    ends once as INTERRUPTED and no audio follows."""
    async def go():
        async with harness(segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0, segment_sentence_end=True,
                           server_kw={"first_audio_delay_ms": 300, "chunk_interval_ms": 40}) as (srv, ext, rec):
            await ext._ensure_connected()
            for c in SENTENCES:
                await ext.request_tts(text_input("r", c))
            await wait_for(lambda: "audio" in rec.names(), what="first audio")
            await ext.cancel_tts()
            ends = rec.of("audio_end")
            assert len(ends) == 1 and ends[0]["reason"] == TTSAudioEndReason.INTERRUPTED, ends
            await wait_for(lambda: len(srv.received("flush")) >= 4, what="flush for every sentence")
            assert sorted(f["request_id"] for f in srv.received("flush")) == ["r", "r~2", "r~3", "r~4"]
            n_audio = rec.names().count("audio")
            await asyncio.sleep(0.6)  # longer than the fake server's first-audio delay for a queued request
            assert rec.names().count("audio") == n_audio, "audio of a queued sentence leaked after the flush"
            assert len(rec.of("audio_end")) == 1 and not rec.of("error")
            assert len(srv.connections) == 1, "flush must not reconnect"

    run(go())


def test_sentence_end_long_reply_on_a_slow_engine():
    """Twelve sentences reach the gateway faster than a slow engine speaks them, one request at a time per socket:
    all are spoken in order, on one socket, as one TEN request, and nothing times out while later sentences wait."""
    async def go():
        async with harness(key="nyo-test-key+serial", segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0,
                           segment_sentence_end=True,
                           request_timeout_ms=1500,
                           server_kw={"first_audio_delay_ms": 250, "chunk_interval_ms": 10}) as (srv, ext, rec):
            await ext._ensure_connected()
            chunks = ["Una nga dinalan."] + [f" Dinalan numero {i} sang sabat." for i in range(2, 13)]
            await _speak(ext, chunks, gap=0.02)
            await wait_for(lambda: rec.of("audio_end"), timeout=20, what="tts_audio_end")
            wire = _wire(srv)
            ids = ["r"] + [f"r~{i}" for i in range(2, 13)]
            assert _requests(wire) == list(zip(ids, chunks)), wire
            assert _audio_order(srv) == ids, _audio_order(srv)
            _assert_one_timeline(rec)
            end = rec.of("audio_end")
            assert len(end) == 1 and end[0]["reason"] == TTSAudioEndReason.REQUEST_END, end
            assert rec.names().count("audio_start") == 1 and not rec.of("error")
            assert len(srv.connections) == 1

    run(go())


def test_sentence_end_audio_is_one_timeline_on_a_serial_gateway():
    """The gateway speaks the sentence requests one after another. The TEN request's audio is one ordered timeline
    and tts_audio_end reports exactly the audio emitted across all sentence segments."""
    async def go():
        async with harness(key="nyo-test-key+serial", segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0,
                           segment_sentence_end=True) as (srv, ext, rec):
            await ext._ensure_connected()
            await _speak(ext, SENTENCES)
            await wait_for(lambda: rec.of("audio_end"), timeout=5, what="tts_audio_end")
            assert _audio_order(srv) == ["r", "r~2", "r~3", "r~4"], _audio_order(srv)
            total_ms = _assert_one_timeline(rec)
            assert total_ms == sum(len(s.strip()) * 60 for s in SENTENCES)  # the fake speaks 60 ms per character
            assert rec.of("audio_end")[0]["reason"] == TTSAudioEndReason.REQUEST_END and not rec.of("error")

    run(go())


def test_sentence_end_flush_after_audio_reports_partial_duration_and_next_request_works():
    """Barge-in while the first sentence is being spoken and the others wait: tts_audio_end carries the audio emitted
    so far, and the next request on the same socket is spoken normally."""
    async def go():
        async with harness(key="nyo-test-key+serial", segment_idle_ms=5000, segment_max_ms=6000, boundary_hint_ms=0,
                           segment_sentence_end=True,
                           server_kw={"first_audio_delay_ms": 50, "chunk_interval_ms": 40}) as (srv, ext, rec):
            await ext._ensure_connected()
            for c in SENTENCES:
                await ext.request_tts(text_input("r", c))
            await wait_for(lambda: rec.names().count("audio") >= 3, what="first sentence playing")
            await ext.cancel_tts()
            end = rec.of("audio_end")
            assert len(end) == 1 and end[0]["reason"] == TTSAudioEndReason.INTERRUPTED, end
            assert abs(end[0]["duration_ms"] - _emitted_ms(rec)) <= 1, (end[0]["duration_ms"], _emitted_ms(rec))
            assert 0 < end[0]["duration_ms"] <= len(SENTENCES[0]) * 60
            n_audio = rec.names().count("audio")
            await ext.request_tts(text_input("r2", "Salamat."))
            await ext.request_tts(text_input("r2", "", end=True))
            await wait_for(lambda: len(rec.of("audio_end")) == 2, timeout=5, what="next request end")
            nxt = rec.of("audio_end")[1]
            assert nxt["request_id"] == "r2" and nxt["reason"] == TTSAudioEndReason.REQUEST_END, nxt
            assert rec.names().count("audio") > n_audio and not rec.of("error")
            assert len(srv.connections) == 1

    run(go())


def test_sentence_end_socket_lost_between_sentences():
    """The socket drops while sentence segments are unfinished: one non-fatal error, a reconnect, and the TEN request
    still ends once as REQUEST_END with the duration of the audio actually emitted."""
    async def go():
        async with harness(key="nyo-test-key+serial+rt", segment_idle_ms=5000, boundary_hint_ms=0,
                           segment_sentence_end=True,
                           server_kw={"first_audio_delay_ms": 100, "chunk_interval_ms": 40}) as (srv, ext, rec):
            ext._reconnect_delay = lambda attempt: 0.01
            await ext._ensure_connected()
            for c in SENTENCES[:3]:
                await ext.request_tts(text_input("r", c))
            await wait_for(lambda: len(rec.of("audio")) > 2, timeout=3, what="first sentence playing")
            ext.client.websocket.transport.abort()
            await wait_for(lambda: rec.of("error"), timeout=3, what="connection lost error")
            await ext.request_tts(text_input("r", SENTENCES[3]))
            await ext.request_tts(text_input("r", "", end=True))
            await wait_for(lambda: rec.of("audio_end"), timeout=8, what="tts_audio_end")
            end = rec.of("audio_end")
            assert len(end) == 1 and end[0]["reason"] == TTSAudioEndReason.REQUEST_END, end
            assert len(rec.of("error")) == 1 and rec.names().count("audio_start") == 1
            assert abs(end[0]["duration_ms"] - _emitted_ms(rec)) <= 1, (end[0]["duration_ms"], _emitted_ms(rec))
            assert len(srv.connections) == 2

    run(go())
