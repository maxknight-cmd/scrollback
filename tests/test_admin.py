"""?sb replies (admin commands are slash-only) and the operator console's
channel commands."""
from scrollback.bot import admin
from scrollback.db import get_conn

G, QA = 111, 222


def test_prefix_admin_words_point_to_slash_and_name_no_channels():
    assert admin.prefix_reply("help", None).startswith("👋 Not set up here yet")
    assert "<#222>" in admin.prefix_reply("help", QA) and "/sb" in admin.prefix_reply("help", QA)
    for word in ("enable", "sync", "wipe", "blocklist", "channels", "stats", "add", "never"):
        assert admin.prefix_reply(word, QA).startswith("⚙️ Admin commands are slash commands now")
    assert admin.prefix_reply("who", None).startswith("⚠ Not set up here yet")
    assert admin.prefix_reply("who", QA) is None                 # a question: answered


def test_console_block_and_unblock_by_name_or_id(pool_db, capsys):
    from scrollback import cli
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO guild_config (guild_id, qa_channel_id, locked) VALUES (%s, %s, TRUE)", (G, QA))
        cur.execute("INSERT INTO channels (channel_id, guild_id, name) VALUES (555, %s, '🛡┃mod-chat'), "
                    "(666, %s, 'staff')", (G, G))
    cli._channel_cmd(G, "/block", "mod-chat 666 ghost")
    cli._channel_cmd(G, "/unblock", "staff")
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT array_agg(channel_id ORDER BY channel_id) FROM blocked_channels WHERE guild_id = %s", (G,))
        assert cur.fetchone()[0] == [555]
    out = capsys.readouterr().out
    assert "#🛡┃mod-chat: on the never list" in out and "no channel called 'ghost'" in out
    assert "#staff: off the never list" in out
