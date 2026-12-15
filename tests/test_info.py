"""Console /info: a rundown of one server."""
from scrollback import cli
from tests.test_backup import A, _seed


def test_info_summarises_the_server(pool_db, capsys):
    _seed()
    cli._names[A] = "Server A"
    cli._info(A)
    out = capsys.readouterr().out
    for part in ["Server A  id=1", "Data       3 messages", "2 conversations + 0 bursts; 2 summarized, 2 embedded",
                 "Channels   included: #general", "never: #99", "removed: #12 (auto-wipe 2026-10-31)",
                 "Q&A #99 · LOCKED · sensitive off · voice custom (11 chars)",
                 "Questions  1 today, limit 5/day (set for this server); 1 logged in all",
                 "Daily sync is off", "nothing running", "Cache      1 summary (", "(/info detailed:"]:
        assert part in out, part

    cli._info(A, detailed=True)
    out = capsys.readouterr().out
    for part in ["\nChannels\n", "#general", "fetched up to", "Voice note\n  talk casual",
                 "Questions, last 30 days", "Messages by hour", "Most active, last 90 days"]:
        assert part in out, part
