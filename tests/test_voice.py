"""Voice notes: sampling, emoji, cleaning, generation, and /sb voice."""
import asyncio
from collections import Counter
from types import SimpleNamespace

from scrollback import bedrock
from scrollback.bot import admin, slash
from scrollback.db import get_conn
from scrollback.query import voice
from tests.fakes import FakeClaude, response, text_block

G, CH = 9, 91


def _seed(n_eps=12, msgs_per_ep=5):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO guild_config (guild_id, qa_channel_id) VALUES (%s, 1)", (G,))
        cur.execute("INSERT INTO identities (user_id, guild_id, username, is_bot) VALUES (1, %s, 'a', FALSE), "
                    "(2, %s, 'bot', TRUE)", (G, G))
        mid = 1
        for e in range(n_eps):
            day = f"20{20 + e % 6}-0{1 + e % 9}-01"
            first = mid
            for k in range(msgs_per_ep):
                cur.execute("INSERT INTO messages (id, guild_id, channel_id, author_id, content, created_at) "
                            "VALUES (%s, %s, %s, %s, %s, %s)",
                            (mid, G, CH, 1 if k else 2, "lol yeah <:KEKW:1> fuck" if k % 2 else "Okay.", day))
                mid += 1
            cur.execute("INSERT INTO episodes (id, guild_id, channel_id, first_message_id, last_message_id, started_at, "
                        "ended_at, message_count, participant_ids, transcript) VALUES (%s, %s, %s, %s, %s, %s, %s, "
                        "20, '{1}', %s)", (e + 1, G, CH, first, mid - 1, day, day, f"conversation {e}"))


def test_emoji_offered_only_if_still_on_the_server_and_cleaning():
    use = Counter({"KEKW": 9, "Gone": 5, "Wave": 3})
    offered = voice.offered_emoji(use, {"KEKW": "<:KEKW:1>", "Wave": "<:Wave:2>"})
    assert offered == {"KEKW": "<:KEKW:1>", "Wave": "<:Wave:2>"}
    note = "Para one.\n<:KEKW:1> laughing\n<:Fake:99> made up\n" + "\n".join("x" * 200 for _ in range(20))
    cleaned = voice._clean(note, set(offered.values()))
    assert "<:Fake:99>" not in cleaned and "<:KEKW:1> laughing" in cleaned
    assert len(cleaned) <= voice._MAX_NOTE_CHARS and cleaned.endswith("x" * 200)    # cut at a line break


def test_samples_spread_over_history_and_stats_skip_bots(pool_db):
    _seed()
    with get_conn() as conn:
        cur = conn.cursor()
        samples = voice.sample_conversations(cur, G, n=6, seed=1)
        stats = voice.style_stats(cur, G)
    assert len(samples) == 6 and len(set(samples)) == 6
    assert stats["messages"] == 12 * 4                         # the bot's messages left out
    assert stats["emoji_use"]["KEKW"] == 24 and stats["swearing_pct"] == 50.0


def test_generate_needs_enough_chat_and_keeps_only_real_emoji(pool_db, monkeypatch):
    _seed()
    assert "error" in voice.generate(G, {})
    monkeypatch.setattr(voice, "MIN_MESSAGES", 10)
    claude = FakeClaude(response([text_block("Chill crew.\n\nTalk casual.\n<:KEKW:1> laughs\n<:Nope:5> fake")]))
    monkeypatch.setattr(bedrock, "claude", lambda: claude)
    r = voice.generate(G, {"KEKW": "<:KEKW:1>"}, seed=1)
    assert r["note"] == "Chill crew.\n\nTalk casual.\n<:KEKW:1> laughs"
    prompt = claude.calls[0]["messages"][0]["content"]
    assert "<:KEKW:1> (used KEKW)" in prompt and "<conversation>" in prompt
    assert "Don't name any members" in claude.calls[0]["system"]


def _inter():
    log = []

    class Resp:
        _done = False

        def is_done(self):
            return self._done

        async def send_message(self, content=None, *, view=None, ephemeral=False, embeds=None):
            self._done = True
            log.append(("send", content, view))

        async def defer(self, **kw):
            self._done = True

        async def edit_message(self, *, content=None, view=None, embeds=None):
            log.append(("edit", content, view))

        async def send_modal(self, modal):
            log.append(("modal", modal, None))

    async def edit_original_response(*, content=None, view=None, embeds=None):
        log.append(("edit", content, view))

    return SimpleNamespace(guild_id=G, guild=SimpleNamespace(emojis=[]), user=SimpleNamespace(id=1), log=log,
                           response=Resp(), edit_original_response=edit_original_response)


def test_slash_voice_regenerate_previews_then_saves_on_confirm(pool_db, monkeypatch):
    _seed()
    admin.set_voice(G, "old note")
    monkeypatch.setattr(slash.voice_gen, "generate", lambda g, emoji: {"note": "new note", "samples": 30})

    async def go():
        i = _inter()
        await slash.cmd_voice_regenerate(i)
        assert "new note" in i.log[-1][1] and admin.get_voice(G) == "old note"   # not saved yet
        b = _inter()
        await i.log[-1][2].on_confirm(b)
        assert admin.get_voice(G) == "new note"
    asyncio.run(go())


def test_slash_voice_edit_form_and_off(pool_db):
    _seed()
    admin.set_voice(G, "current note")

    async def go():
        i = _inter()
        await slash.cmd_voice_edit(i)
        modal = i.log[-1][1]
        assert modal.note.default == "current note"
        modal.note._value = "edited note"
        sub = _inter()
        await modal.on_submit(sub)
        assert admin.get_voice(G) == "edited note" and sub.log[-1][1] == "✅ Voice note saved."
        i = _inter()
        await slash.cmd_voice_off(i)
        await i.log[-1][2].on_confirm(_inter())
        assert admin.get_voice(G) is None
        i = _inter()
        await slash.cmd_voice_show(i)
        assert "default voice" in i.log[-1][1]
    asyncio.run(go())
