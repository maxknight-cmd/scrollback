"""The operator console: one command table drives help, dispatch and the / menu."""
from scrollback import cli
from scrollback.db import get_conn

G = 7


def _session():
    cli._names[G] = "Test"
    return cli.Session(G, None)


def test_help_lists_every_command_in_one_group():
    grouped = [n for _, names in cli.HELP_GROUPS for n in names]
    assert sorted(grouped) == sorted(cli.COMMANDS)                        # each exactly once
    text = cli.help_text()
    for name, c in cli.COMMANDS.items():
        assert f"  {name}" in text and c.help in text, name
    assert text.index("\nOverview\n") < text.index("  /info") < text.index("\nIndexing\n") < text.index("  /sync")
    assert "quit (or Ctrl+D)" in text
    assert "\nChannels\n" not in cli.help_text(cli.Session(None, None))     # no server-only groups in global mode


def test_slash_menu_narrows_as_you_type_and_never_completes_questions(pool_db):
    s = _session()
    assert {r for r, _, _ in cli.completions(s, "/")} == set(cli.COMMANDS)
    assert [r for r, _, _ in cli.completions(s, "/sy")] == ["/sync", "/autosync"]   # starts-with first
    assert cli.completions(s, "/sy")[0][1] == -3 and cli.completions(s, "/sy")[0][2].startswith("fetch new")
    assert cli.completions(s, "who said /sync?") == [] and cli.completions(s, "hello") == []
    assert [r for r, _, _ in cli.completions(s, "/autosync hour 2")] == ["hour 2", "hour 20", "hour 21",
                                                                           "hour 22", "hour 23"]
    assert [r for r, _, _ in cli.completions(s, "/info d")] == ["detailed"]
    assert cli.completions(s, "/nope x") == []


def test_channel_commands_complete_channel_names_word_by_word(pool_db):
    with get_conn() as conn:
        conn.cursor().execute("INSERT INTO channels (channel_id, guild_id, name) VALUES "
                              "(1, %s, 'general'), (2, %s, 'memes'), (3, %s, 'gen-z')", (G, G, G))
    s = _session()
    assert [(r, start) for r, start, _ in cli.completions(s, "/block memes gen")] == [("gen-z", -3), ("general", -3)]


def test_run_line_dispatches_and_suggests_on_typos(pool_db, capsys, monkeypatch):
    s = _session()
    asked = []
    monkeypatch.setattr(cli, "_ask", lambda g, q: asked.append((g, q)))
    cli.run_line(s, "  who started the beach trip?  ")
    assert asked == [(G, "who started the beach trip?")]

    cli.run_line(s, "/sensitive maybe")
    assert "usage: /sensitive on|off" in capsys.readouterr().out
    cli.run_line(s, "/lock on")
    assert "lock on" in capsys.readouterr().out
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT locked FROM guild_config WHERE guild_id = %s", (G,))
        assert cur.fetchone()[0] is True

    cli.run_line(s, "/sycn")
    assert "unknown command /sycn" in capsys.readouterr().out
    cli.run_line(s, "/cach")
    assert "did you mean /cache?" in capsys.readouterr().out
    cli.run_line(s, "quit")
    assert s.done


def test_global_mode_offers_only_cross_server_commands(pool_db, capsys, monkeypatch):
    s = cli.Session(None, None)
    menu = {r for r, _, _ in cli.completions(s, "/")}
    assert menu == {"/info", "/usage", "/cache", "/autosync", "/backup", "/log", "/guild", "/help"}
    assert "/global" in {r for r, _, _ in cli.completions(_session(), "/")}        # offered from a server
    asked = []
    monkeypatch.setattr(cli, "_ask", lambda g, q: asked.append(q))
    cli.run_line(s, "who started it?")
    cli.run_line(s, "/sync")
    out = capsys.readouterr().out
    assert asked == [] and "Questions are about one server: /guild picks one." in out
    assert "/sync needs a server: /guild picks one." in out
    assert cli.help_text(s).startswith("Global mode:") and "/sync" not in cli.help_text(s)

    server = _session()
    cli.run_line(server, "/global")
    assert server.is_global


def test_global_info_and_schedules_cover_every_server(pool_db, capsys):
    from tests.test_backup import A, B, _seed
    _seed()
    cli._info_all()
    out = capsys.readouterr().out
    assert "2 server(s)" in out and "Server A  id=1" in out and "Server B  id=2" in out
    assert "3 messages" in out and "LOCKED" in out and "daily sync off" in out
    cli._autosync_all()
    out = capsys.readouterr().out
    assert out.count("Daily sync is off") == 2 and "Turn it on or off per server" in out


def test_picker_with_arrow_keys_and_the_numbered_fallback(monkeypatch):
    import sys
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        inp.send_text("\r")                                   # starts on global, listed first
        assert cli._choose("global", ["Server A", "Server B"]) == cli.GLOBAL
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        inp.send_text("\x1b[B\r")                             # down: the first server
        assert cli._choose("global", ["Server A", "Server B"]) == 0
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        inp.send_text("\x1b[B\x1b[B\r")                       # down twice: the next one
        assert cli._choose("global", ["Server A", "Server B"]) == 1

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)    # no terminal: numbered list
    answers = iter(["7", "serv", "b", "g"])
    monkeypatch.setattr(cli, "_input", lambda prompt: next(answers))
    assert cli._choose("global", ["Server A", "Server B"]) == 1   # '7' invalid, 'serv' ambiguous, 'b' → B
    assert cli._choose("global", ["Server A", "Server B"]) == cli.GLOBAL


def test_picker_lists_servers_by_message_count_across_databases(monkeypatch):
    monkeypatch.setattr(cli, "_databases", lambda only: ["db1", "db2"])
    rows = {"db1": [(1, "Small", 10, "2024-01-01", "2024-02-01", True, True)],
            "db2": [(2, "Big", 5000, "2023-01-01", "2024-02-01", True, True),
                    (3, "Medium", 300, "2023-01-01", "2024-02-01", False, True)]}
    monkeypatch.setattr(cli, "_guilds", lambda db: rows[db])
    seen = {}
    monkeypatch.setattr(cli, "_choose", lambda g, labels: seen.setdefault("labels", labels) and None)
    cli._pick_guild(None)
    assert [l.split()[0] for l in seen["labels"]] == ["Big", "Medium", "Small"]
