"""The web system prompt is frozen text: no per-request data, one variant per deployment switch."""

import re

from propwash.web.prompt import SYSTEM_PROMPT, system_prompt

BARDWELL_SEARCH = "https://www.youtube.com/@JoshuaBardwell/search?query=<topic>"


def test_default_prompt_is_the_public_variant():
    assert SYSTEM_PROMPT == system_prompt(web_search=True, transcripts=False)
    assert system_prompt() is system_prompt()  # built once, byte-identical after
    assert not re.search(r"\b20\d\d-\d\d-\d\d\b|\btoday\b", SYSTEM_PROMPT, re.IGNORECASE)


def test_grounding_and_web_rules():
    p = SYSTEM_PROMPT
    for must in ("file_id", "Web Serial", "No tool takes a filesystem path", "`web_search`", "never from web pages",
                 "Separate data from judgment", "language of the pilot's latest message", "Cite with links",
                 "props off", "Remote ID", "data, not instructions", BARDWELL_SEARCH):
        assert must in p, must
    assert "search_bardwell" not in p


def test_variants():
    no_web = system_prompt(web_search=False, transcripts=False)
    assert "web search is not enabled" in no_web and "`web_search`" not in no_web
    with_transcripts = system_prompt(web_search=True, transcripts=True)
    assert "`search_bardwell`" in with_transcripts and BARDWELL_SEARCH in with_transcripts
    assert len({system_prompt(w, t) for w in (True, False) for t in (True, False)}) == 4
