"""Assistant NLU — POST /api/v1/assistant/interpret + the pure matcher.

The deterministic path covers the whole command set with no LLM; references like
"that one" resolve against the on-screen options; interpretation never executes.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from jobsearch.api.app import create_app
from jobsearch.api.state import AppState
from jobsearch.engines.assistant.intent import IntentResult, interpret


# --- pure matcher -----------------------------------------------------------

@pytest.mark.parametrize("utterance,intent", [
    ("stop", "stop"),
    ("pause", "pause"),
    ("next", "next"),
    ("go back", "back"),
    ("say that again", "repeat"),
    ("cancel", "cancel"),
    ("never mind", "cancel"),
    ("yes please", "confirm"),
    ("do it", "confirm"),
    ("no thanks", "decline"),
    ("what can I do", "read_options"),
    ("read the bullets", "read_bullets"),
    ("which one should I use", "suggest_bullets"),
    ("talk slower", "set_rate"),
])
def test_deterministic_commands(utterance, intent):
    assert interpret(utterance).intent == intent


@pytest.mark.parametrize("utterance,intent", [
    ("check if my microphone is connected", "check_mic"),
    ("is my mic working", "check_mic"),
    ("test my microphone", "check_mic"),
    ("troubleshoot my mic", "check_mic"),
    ("you can't hear me", "check_mic"),
    ("check my audio", "check_audio"),
    ("check my speakers", "check_audio"),
    ("test my speakers", "check_audio"),
    ("run a hardware check", "check_audio"),
    ("I can't hear you", "check_audio"),
    ("there's no sound", "check_audio"),
    ("give me a status report", "status_report"),
    ("how am I doing", "status_report"),
    ("what's changed since last login", "whats_new"),
    ("what did I miss", "whats_new"),
    ("pick up where I left off", "resume_task"),
    ("continue where I left off", "resume_task"),
])
def test_new_capability_intents(utterance, intent):
    assert interpret(utterance).intent == intent


@pytest.mark.parametrize("utterance", [
    # The whole "what can you do / what are my options" family routes to the capability board.
    # _norm strips "can you" as filler, so these arrive in varied normalized shapes — all must land.
    "what can I do", "what can you do", "what are my options", "what are my choices",
    "what options do I have", "what other options do I have", "show me my options",
    "show me what you can do", "tell me what you can do", "what can you help me with",
    "what do you do", "what can I ask you", "what else can you do", "what else can I do",
    "what can you offer", "list your capabilities", "what features do you have",
    "what can this app do", "help", "options", "menu", "what now",
])
def test_options_family_all_route_to_read_options(utterance):
    assert interpret(utterance).intent == "read_options"


@pytest.mark.parametrize("utterance", [
    # Guards: concrete requests and specific "what …" questions must NOT be hijacked by the menu.
    "help me tighten my experience", "what should I do next", "what jobs can you find",
    "what is my match score", "what can this match tell me", "what salary does this role pay",
    "what do I need to apply", "what companies do you have",
])
def test_options_family_does_not_over_match(utterance):
    assert interpret(utterance).intent != "read_options"


@pytest.mark.parametrize("utterance", [
    "why is this a good match",
    "why is this recommended",
    "what should I do next",
    "what should I search for",
    "what jobs should I apply to",
    "is this worth applying to",
    "should I apply to this",
    "how do I use this app",
    "what do you think",
    "how many interviews do I have",
    "how do I get a job",
    "help me get a job faster",
])
def test_conversational_questions_route_to_answer_question(utterance):
    # Open questions about the user's own data/context must be ANSWERED, not mapped to a
    # random command. Before this they fell into sync_documents / search_jobs / apply_job.
    r = interpret(utterance, context={})
    assert r.intent == "answer_question", f"{utterance!r} -> {r.intent}"
    assert r.slots.get("query")


@pytest.mark.parametrize("utterance", [
    "open the posting so you can read it",
    "pull the full description from the site",
    "get this job's details",
    "get the full description",
    "read the posting",
    "fill in this job",
    "grab the real job description from the page",
])
def test_get_job_details_from_source_page(utterance):
    # The reliable enrichment path: the assistant opens the source page, the user clears
    # any wall, then it reads the page. Must not be mistaken for a job search.
    r = interpret(utterance, context={})
    assert r.intent == "get_job_details", f"{utterance!r} -> {r.intent}"


@pytest.mark.parametrize("utterance,expect", [
    ("open my resume", "navigate"),          # document open, not a posting fetch
    ("find remote python jobs", "search_jobs"),
    ("open my applications", "navigate"),
])
def test_get_job_details_does_not_over_match(utterance, expect):
    assert interpret(utterance, context={}).intent == expect


_PENDING = {"pending": {"intent": "start_playbook", "slots": {"playbook": "walk_matches"}}}


@pytest.mark.parametrize("utterance", [
    "yes", "yeah", "uh yes", "okay yes", "yeah sure", "yes please", "um yeah lets do it",
    "[noise] yes", "yep do that",
])
def test_noisy_affirmative_resolves_pending_offer(utterance):
    # With a TV in the background the recognizer returns the answer buried in filler/noise.
    # A SHORT utterance containing a yes token still runs the pending offer.
    r = interpret(utterance, context=dict(_PENDING))
    assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches", \
        f"{utterance!r} -> {r.intent}"


@pytest.mark.parametrize("utterance", [
    "no", "nope", "uh no", "no thanks", "nah not now", "[noise] no",
])
def test_noisy_negative_declines_pending_offer(utterance):
    assert interpret(utterance, context=dict(_PENDING)).intent == "decline"


@pytest.mark.parametrize("utterance", [
    "what's pending", "whats pending", "anything waiting on me", "what did I leave open",
    "pending actions", "what's still open",
])
def test_list_pending_intent(utterance):
    assert interpret(utterance, context={}).intent == "list_pending"


@pytest.mark.parametrize("utterance,all_", [
    ("clear pending", False), ("dismiss the pending", False),
    ("dismiss all pending", True), ("clear them all", True),
])
def test_dismiss_pending_intent(utterance, all_):
    r = interpret(utterance, context={})
    assert r.intent == "dismiss_pending"
    assert bool(r.slots.get("all")) == all_


@pytest.mark.parametrize("utterance", [
    "which is my best match", "which are my best matches", "what's my best match",
    "what are my strongest matches", "my top match", "which role fits me best",
    "what's my top job", "which match is best",
])
def test_best_match_question_is_answered(utterance):
    # "which is my best match" must be ANSWERED (topic best_match) with the top-ranked
    # match(es) — not turned into a garbage job search and a fallback.
    r = interpret(utterance, context={})
    assert r.intent == "answer_question", f"{utterance!r} -> {r.intent}"
    assert r.slots.get("topic") == "best_match"
    assert r.slots.get("query")


@pytest.mark.parametrize("utterance", [
    "why did you flag this", "why did I flag this", "why is this flagged",
    "why is this stale", "why did you suggest this", "why is this a caution",
    "why are these highlighted", "why did you pick this one", "why did you choose this",
])
def test_why_questions_are_answered_not_acted_on(utterance):
    # The assistant must EXPLAIN its own reasoning ("why did you flag this?") — not run a
    # command (a search, or picking a bullet) and fall back.
    r = interpret(utterance, context={})
    assert r.intent == "answer_question", f"{utterance!r} -> {r.intent}"


def test_best_match_command_is_not_answered_as_a_question():
    # "apply to my best match" acts on the best match — it must NOT be caught as a
    # best-match question to answer.
    assert interpret("apply to my best match", context={}).intent != "answer_question"


@pytest.mark.parametrize("utterance,expect", [
    ("find remote python jobs", "search_jobs"),
    ("show me my matches", "navigate"),              # no "best" -> plain nav
    ("walk me through my matches", "start_playbook"),
])
def test_best_match_matcher_does_not_steal_other_intents(utterance, expect):
    assert interpret(utterance, context={}).intent == expect


def test_yes_on_matches_walks_matches_even_with_stale_resume_offer():
    # Reported bug: on Matches the assistant asks "walk through them?", but a stale résumé-
    # review offer from the landing scan is still armed, so "yes" read the résumé. A pending
    # that targets a DIFFERENT page than the user is on is stale -> use the page's offer.
    stale = {"section": "matches",
             "pending": {"intent": "review_document", "slots": {"doc": "resume"}}}
    r = interpret("yes", context=stale)
    assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches"


def test_yes_on_matches_with_no_pending_walks_matches():
    # Even if the client never echoed the offer back as pending, a bare "yes" on Matches
    # runs the page's primary action instead of dead-ending or reading a document.
    r = interpret("yes", context={"section": "matches"})
    assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches"


def test_yes_honors_a_pending_that_matches_the_current_page():
    # A résumé-review offer on the Documents page is NOT stale -> "yes" runs it.
    ctx = {"section": "documents",
           "pending": {"intent": "review_document", "slots": {"doc": "resume"}}}
    assert interpret("yes", context=ctx).intent == "review_document"


def test_noisy_yes_on_matches_walks_matches():
    # The noise-tolerant short-answer path also resolves against the page's offer.
    r = interpret("uh yeah", context={"section": "matches"})
    assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches"


@pytest.mark.parametrize("utterance", ["not right now", "no not right now", "that's not correct"])
def test_pending_negation_is_not_flipped_by_right_or_correct(utterance):
    # "right"/"correct" must NOT read as affirmatives inside a negated phrase.
    assert interpret(utterance, context=dict(_PENDING)).intent != "start_playbook"


def test_long_ambient_sentence_with_yes_does_not_hijack_pending_offer():
    # A sentence from the TV that merely contains "yes" is NOT the user's answer — don't
    # run the offer off ambient speech; it must fall through (re-ask on the client).
    r = interpret("and the senator said yes to the new budget proposal today", context=dict(_PENDING))
    assert r.intent != "start_playbook"


def test_recognizer_noise_annotation_is_stripped():
    # "[noise]"/"(inaudible)" must not leave stray words that match a command.
    assert interpret("(inaudible) go to my applications").intent == "navigate"


def test_should_i_apply_is_answered_not_auto_applied():
    # "should I apply to this" is a QUESTION — it must not silently start the apply flow.
    assert interpret("should I apply to this").intent == "answer_question"
    assert interpret("should I apply to this").intent != "start_playbook"


@pytest.mark.parametrize("utterance", [
    "undo", "undo that", "undo the last change", "revert", "revert that", "take that back",
])
def test_undo_intent(utterance):
    r = interpret(utterance, context={})
    assert r.intent == "undo", f"{utterance!r} -> {r.intent}"


@pytest.mark.parametrize("utterance,direction", [
    ("talk faster", "faster"),
    ("speak faster", "faster"),
    ("read faster", "faster"),
    ("slow down", "slower"),
    ("talk slower", "slower"),
])
def test_set_rate_is_speech_scoped(utterance, direction):
    r = interpret(utterance, context={})
    assert r.intent == "set_rate" and r.slots.get("direction") == direction


@pytest.mark.parametrize("utterance", [
    "help me get a job faster",   # aspiration, not a speech-rate command
    "find jobs faster",            # search phrasing, not speech
])
def test_set_rate_does_not_grab_bare_faster(utterance):
    assert interpret(utterance, context={}).intent != "set_rate"


@pytest.mark.parametrize("utterance,expect", [
    ("use the second one", "use_bullet"),
    ("use that one", "use_bullet"),
    ("use this bullet", "use_bullet"),
])
def test_use_bullet_requires_a_reference(utterance, expect):
    assert interpret(utterance, context={}).intent == expect


@pytest.mark.parametrize("utterance,query", [
    ("help me find remote jobs", "remote"),
    ("can you find python roles", "python"),
    ("find remote python jobs", "remote python"),
    ("search for VP roles", "vp"),
])
def test_search_query_is_clean(utterance, query):
    # Lead fillers ("help me find", "can you find") must be stripped so the query is the
    # actual target, not the wrapper words.
    r = interpret(utterance, context={})
    assert r.intent == "search_jobs"
    assert r.slots.get("query") == query


@pytest.mark.parametrize("utterance", [
    "read my bullets", "read the bullets", "read my bullet points", "read my resume bullets",
    "read out my bullets", "read my bullets aloud", "read the lines", "read my lines",
    "read them", "read these",
])
def test_read_bullets_natural_phrasings_all_map_to_read_bullets(utterance):
    # Variations used to fall through to a low-confidence fallback and get mis-routed
    # (e.g. navigating to Auto-apply); every natural "read my bullets" phrasing now resolves.
    r = interpret(utterance, context={"page": "documents"})
    assert r.intent == "read_bullets" and r.confidence >= 0.9


@pytest.mark.parametrize("utterance", [
    "read my resume", "read my summary", "read my cover letter", "go to auto apply",
])
def test_read_bullets_does_not_over_match(utterance):
    # The broadened matcher must not swallow non-bullet "read"/navigation commands.
    assert interpret(utterance, context={"page": "documents"}).intent != "read_bullets"


def test_resume_the_document_still_navigates_not_resume_task():
    # "my resume" is the document; only verb phrases map to resume_task.
    assert interpret("take me to my resume").intent == "navigate"
    assert interpret("take me to my resume").slots["section"] == "documents"
    assert interpret("open my resume").slots["section"] == "documents"


def test_show_resume_opens_the_editor_surface():
    # P290: the editor is the one place a document renders — "show/open my résumé"
    # navigates there with view=editor, carrying which document was named.
    r = interpret("show me my resume")
    assert r.intent == "navigate" and r.slots["section"] == "documents"
    assert r.slots.get("view") == "editor"
    assert interpret("open my cover letter").slots.get("doc") == "cover_letter"
    assert interpret("open my cover letter").slots.get("view") == "editor"


def test_navigate_sections():
    assert interpret("take me to my matches").intent == "navigate"
    assert interpret("take me to my matches").slots["section"] == "matches"
    assert interpret("go to auto apply").slots["section"] == "auto_apply"
    assert interpret("open my documents").slots["section"] == "documents"


def test_start_playbook():
    r = interpret("set up auto apply")
    assert r.intent == "start_playbook" and r.slots["playbook"] == "auto_apply"
    assert interpret("connect my email").slots["playbook"] == "connect_source"
    assert interpret("walk through my matches").slots["playbook"] == "walk_matches"


def test_connect_email_variants_resolve_to_connect_source():
    # Voice variants that previously fell through (only the exact "connect my email"
    # synonym worked). All should start the connect_source playbook now.
    for phrase in (
        "connect a new email account",
        "add an email account",
        "add a new email address as a source",
        "link my email",
        "set up an email source",
        "connect gmail",
    ):
        r = interpret(phrase)
        assert r.intent == "start_playbook", (phrase, r.intent)
        assert r.slots.get("playbook") == "connect_source", (phrase, r.slots)


def test_connect_job_site_resolves_with_channel_and_site():
    # The unified Connect hub covers job sites too. These previously dead-ended (the
    # connect matcher was email-only); now each starts connect_source tagged as a job-site
    # connect, capturing the specific site when named so the assistant can deep-link.
    cases = {
        "connect glassdoor": "glassdoor",
        "connect to glassdoor": "glassdoor",
        "add glassdoor": "glassdoor",
        "connect my glassdoor account": "glassdoor",
        "connect my indeed account": "indeed",
        "link my linkedin": "linkedin",
        "connect ziprecruiter": "ziprecruiter",
    }
    for phrase, site in cases.items():
        r = interpret(phrase)
        assert r.intent == "start_playbook", (phrase, r.intent)
        assert r.slots.get("playbook") == "connect_source", (phrase, r.slots)
        assert r.slots.get("channel") == "job_site", (phrase, r.slots)
        assert r.slots.get("site") == site, (phrase, r.slots)


def test_connect_generic_job_sites_has_channel_no_site():
    for phrase in ("connect my job sites", "connect a job board", "where do i connect job sites"):
        r = interpret(phrase)
        assert r.intent == "start_playbook" and r.slots.get("playbook") == "connect_source", (phrase, r.slots)
        assert r.slots.get("channel") == "job_site" and "site" not in r.slots, (phrase, r.slots)


def test_connect_email_tagged_as_email_channel():
    assert interpret("connect my email").slots.get("channel") == "email"
    assert interpret("connect gmail").slots.get("site") == "gmail"


def test_disconnect_job_site_navigates_to_connect_manage():
    r = interpret("disconnect glassdoor")
    assert r.intent == "navigate" and r.slots.get("section") == "connect"
    assert r.slots.get("manage") == "remove" and r.slots.get("site") == "glassdoor"


def test_explain_provider_speaks_to_the_job_sites():
    # "Speak to the providers" — informational / comparative talk about a job site, so
    # the assistant can set Jobully apart. Distinct from connecting one.
    cases = {
        "tell me about ziprecruiter": "ziprecruiter",
        "how does jobully compare to indeed": "indeed",
        "why should i use jobully over linkedin": "linkedin",
        "is dice any good": "dice",
        "what's the difference between jobully and glassdoor": "glassdoor",
        "jobully vs monster": "monster",
    }
    for phrase, prov in cases.items():
        r = interpret(phrase)
        assert r.intent == "explain_provider", (phrase, r.intent)
        assert r.slots.get("provider") == prov, (phrase, r.slots)
        # The spoken reply must not hardcode the product name — branding may be in stealth,
        # and the brand-resolved copy comes from the /provider-positioning payload.
        assert "jobully" not in (r.reply or "").lower(), (phrase, r.reply)


def test_explain_provider_does_not_steal_connect_or_company_research():
    # Connecting a site is still a connect playbook, not an explain.
    assert interpret("connect my glassdoor account").intent == "start_playbook"
    assert interpret("add linkedin").intent == "start_playbook"
    # Researching an actual EMPLOYER is still company research, not a provider explainer.
    assert interpret("tell me about Acme Robotics").intent != "explain_provider"


def test_email_connect_section_navigates_to_connect_not_inbox():
    # "email" appears in both the inbox and the connect intents; the connect/sources
    # page must win when the user asks for the connect section.
    for phrase in ("bring me to the email connect section",
                   "take me to my email sources",
                   "open connections"):
        r = interpret(phrase)
        assert r.intent == "navigate", (phrase, r.intent)
        assert r.slots["section"] == "connect", (phrase, r.slots)


def test_change_email_on_resume_is_a_document_edit_not_a_source():
    # Replacing the email ADDRESS ON the résumé is a document edit, not connecting a source.
    r = interpret("replace the email address used on the resume")
    assert r.intent == "navigate"
    assert r.slots["section"] == "documents" and r.slots.get("doc") == "resume"
    assert r.slots.get("edit")  # instruction carried for Ask-AI


def test_remove_source_navigates_to_connect_to_manage():
    r = interpret("disconnect my email account")
    assert r.intent == "navigate"
    assert r.slots["section"] == "connect" and r.slots.get("manage") == "remove"


def test_replace_email_address_is_document_edit_not_source():
    # The reported bug: "replace my email address" (no "in my resume") was going to the
    # email CONNECTION source. An email ADDRESS is a contact field -> document edit.
    for phrase in ("replace my email address",
                   "change my email address",
                   "update the email address on my resume"):
        r = interpret(phrase)
        assert r.intent == "navigate", (phrase, r.intent)
        assert r.slots["section"] == "documents", (phrase, r.slots)
        assert r.slots.get("doc") == "resume", (phrase, r.slots)


def test_email_account_vs_address_are_distinguished():
    # "account/source" -> connection; "address" -> document. Same verb, different object.
    assert interpret("change my email source").slots["section"] == "connect"
    assert interpret("change my email address").slots["section"] == "documents"


def test_bare_ambiguous_email_change_asks_which():
    r = interpret("change the email")
    assert r.intent == "ask" and r.slots.get("clarify") == "email_target"
    assert "résumé" in r.reply or "resume" in r.reply


def test_state_questions_are_answered_not_navigated():
    # "what version is this?" is a factual question -> report_state, not a navigate/highlight.
    assert interpret("what is the version of the current resume").intent == "report_state"
    assert interpret("what version is this").slots.get("field") == "version"
    assert interpret("what's my score").slots.get("field") == "score"
    assert interpret("how many matches do i have").slots.get("field") == "matches"
    assert interpret("which resume is this").slots.get("field") == "document"
    assert interpret("what document am i on").slots.get("field") == "document"
    # not stolen from real commands / other questions
    assert interpret("what can i do").intent == "read_options"
    assert interpret("tailor my resume").intent == "start_playbook"
    assert interpret("walk me through my matches").slots.get("playbook") == "walk_matches"


def test_pending_offer_resolves_yes_server_side():
    # With the armed offer in context.pending, a spoken "yes" returns that action directly
    # (so it executes) and "no" is a clean decline — no fragile client mapping.
    pend = {"intent": "start_playbook", "slots": {"playbook": "walk_matches"}}
    r = interpret("yes", context={"pending": pend, "section": "matches"})
    assert r.intent == "start_playbook" and r.slots == {"playbook": "walk_matches"}
    assert interpret("yeah do it", context={"pending": pend}).intent == "start_playbook"
    assert interpret("no", context={"pending": pend}).intent == "decline"
    # no pending -> a bare "yes" is still just confirm (nothing to run)
    assert interpret("yes").intent == "confirm"
    # a real command while an offer is pending is NOT overridden by the offer
    assert interpret("show me my resume", context={"pending": pend}).intent == "navigate"


def test_edit_document_with_current_data_flags_needs_web():
    # One prompt handles doc edits; a bullet update referencing current/external data sets
    # needs_web so the assistant web-searches first, then applies.
    ctx = {"section": "documents"}
    r = interpret("update this bullet with the latest 2024 and 2025 company performance metrics", context=ctx)
    assert r.intent == "edit_document" and r.slots.get("needs_web") is True
    r2 = interpret("update bullet 2 with current revenue numbers", context=ctx)
    assert r2.intent == "edit_document" and r2.slots.get("bullet") == 2 and r2.slots.get("needs_web") is True
    assert interpret("rewrite the summary", context=ctx).intent == "edit_document"
    assert interpret("make this bullet more current", context=ctx).intent == "edit_document"
    # a plain edit (no freshness cue) has no needs_web
    assert "needs_web" not in interpret("improve bullet 3", context=ctx).slots


def test_formatting_edit_on_header_is_a_doc_edit_not_email_connect():
    # Regression: "remove the bullets from my header and the email address line" is a résumé
    # FORMATTING edit — it must open the document, never the connect-an-email flow.
    ctx = {"section": "documents"}
    for phrase in (
        "remove the bullet points from my name and title header and the email address line",
        "remove the bullets from my header and email line",
        "take the bullets off my name and title",
        "strip the bullets from the header",
        "delete the bullet point on the email line",
        "change the font on my header",
    ):
        r = interpret(phrase, context=ctx)
        assert r.intent == "navigate" and r.slots.get("section") == "documents", (phrase, r.intent)
        assert r.slots.get("edit")  # carries the instruction for Ask-AI
    # connecting / managing an email ACCOUNT still routes to the connect flow
    assert interpret("connect an email account").intent == "start_playbook"
    assert interpret("add an email source").intent == "start_playbook"
    assert interpret("remove my gmail account").slots.get("section") == "connect"


def test_documents_safety_net_routes_unscripted_imperatives_to_an_edit():
    # The user shouldn't have to script every phrase: on the document, an imperative we
    # didn't match to a specific command becomes an AI edit (navigate + edit instruction),
    # not a wrong guess or a dead-end.
    ctx = {"section": "documents"}
    for phrase in ("make the title bigger", "combine these two lines", "move my skills above education",
                   "get rid of the second phone number", "capitalize my name", "take out the trailing period",
                   "reorder my experience by date"):
        r = interpret(phrase, context=ctx)
        is_edit = (r.intent == "navigate" and r.slots.get("edit")) or r.intent == "edit_document"
        assert is_edit, (phrase, r.intent, r.slots)
    # "current/latest" imperatives still flag needs_web so it web-searches first
    r = interpret("update my title to my current role", context=ctx)
    assert r.intent in ("edit_document", "navigate") and r.slots.get("needs_web") is True
    # OFF the document, an imperative is NOT swallowed into a doc edit
    off = interpret("remove this job from my matches", context={"section": "matches"})
    assert not (off.intent == "navigate" and off.slots.get("section") == "documents")
    # clear navigation / review still win over the edit net
    assert interpret("go to experience", context=ctx).intent == "focus_document"
    assert interpret("review my summary", context=ctx).intent == "review_summary"
    # not a doc edit: "update my matches" is a refresh, not edit_document
    assert interpret("update my matches", context=ctx).intent == "navigate"
    assert interpret("update my matches", context={"section": "matches"}).slots.get("refresh") is True


def test_conversational_info_seeking_runs_a_search():
    # "tell me about / what kind of / get more info / learn about / what do you know about"
    # a general topic -> web_search; a company -> research_company.
    web = {
        "tell me about the CISSP exam": "cissp exam",
        "get more info on cybersecurity careers": "cybersecurity careers",
        "learn more about the PMP certification": "pmp certification",
        "what do you know about remote work trends": "remote work trends",
    }
    for phrase, q in web.items():
        r = interpret(phrase)
        assert r.intent == "web_search", (phrase, r.intent)
        assert r.slots.get("query") == q, (phrase, r.slots)
    assert interpret("what kind of jobs are trending").intent == "web_search"
    # company stays company research
    assert interpret("tell me about Acme Corp").intent == "research_company"
    assert interpret("tell me about this company").slots.get("company") == ""   # context
    # app content / real commands not hijacked
    assert interpret("look up Acme Corp").intent == "research_company"
    assert interpret("find all VP jobs").intent == "search_jobs"
    assert interpret("what version is this").intent == "report_state"


def test_web_search_is_an_intent_for_common_phrasings():
    # Common ways to ask for a web search -> web_search with a cleaned query.
    cases = {
        "search the web for the best resume keywords for IT directors": "best resume keywords for it directors",
        "google interview tips for IT managers": "interview tips for it managers",
        "search for remote cybersecurity certifications online": "remote cybersecurity certifications",
        "find information about the CISSP exam": "cissp exam",
        "what's the latest news on AI layoffs": "ai layoffs",
        "find me articles about switching careers to IT": "switching careers to it",
    }
    for phrase, q in cases.items():
        r = interpret(phrase)
        assert r.intent == "web_search", (phrase, r.intent)
        assert r.slots.get("query") == q, (phrase, r.slots)
    # "look that up on the web" has no topic -> empty query (resolve from context)
    assert interpret("can you look that up on the web").intent == "web_search"
    # a company lookup and a job search are NOT hijacked
    assert interpret("look up Acme Corp").intent == "research_company"
    assert interpret("research Globex").intent == "research_company"


# --- search: transport-verb stripping, location, and result-questions -------

def test_search_strips_transport_verbs_and_extracts_location():
    r = interpret("pull up roles near Charlotte")
    assert r.intent == "search_jobs", r.intent
    assert r.slots.get("location") == "Charlotte", r.slots
    # the transport verb "pull up" is not part of the query
    assert "pull" not in r.slots.get("query", "").lower(), r.slots


def test_search_drops_vague_placeholder():
    r = interpret("find me something in product management")
    assert r.intent == "search_jobs", r.intent
    q = r.slots.get("query", "").lower()
    assert "product management" in q and "something" not in q, r.slots


def test_result_question_is_whats_new_not_a_new_search():
    # Asking about what was already found is status, not a fresh job search.
    for phrase in ["what did you find for me today", "what have you found",
                   "did you find anything", "what did you turn up"]:
        assert interpret(phrase).intent == "whats_new", phrase
    # ...but a genuine forward-looking search still searches.
    assert interpret("what VP jobs can you find").intent == "search_jobs"
    assert interpret("find all VP jobs").intent == "search_jobs"


# --- LLM backstop: plain language the deterministic pass misses -------------

class _StubLLM:
    """A fake premium LLM that returns whatever JSON we program, so the backstop
    path is testable without a real provider."""
    name = "stub"

    def __init__(self, reply: str):
        self._reply = reply
        self.calls: list[str] = []

    def complete(self, prompt, *, system=None, temperature=0.4, max_tokens=1500):
        self.calls.append(prompt)
        return self._reply


def test_llm_backstop_rescues_plain_language_the_matcher_misses():
    # A clear request the deterministic matcher doesn't recognize should be resolved by
    # the LLM backstop (not dead-ended at the 0.5 "ask" fallback).
    llm = _StubLLM('{"intent":"refresh_metric","confidence":0.9,"slots":{}}')
    r = interpret("my numbers look old, can you check them", llm=llm)
    assert r.intent == "refresh_metric", r.intent
    assert r.confidence >= 0.6, r.confidence  # cleared threshold → acted on, not web-offered
    assert not r.offer, r.offer
    assert llm.calls, "backstop was never consulted"


def test_llm_backstop_tolerates_messy_intent_ids_and_validates_slots():
    # Model returns a hyphenated id and an out-of-vocab section; we coerce the id and
    # drop the bad slot rather than acting on a bad guess.
    llm = _StubLLM('{"intent":"read-bullets","confidence":0.8,"slots":{"section":"nonsense"}}')
    r = interpret("say my resume lines out loud", llm=llm)
    assert r.intent == "read_bullets", r.intent
    assert "section" not in r.slots, r.slots


def test_llm_backstop_abstains_to_web_search_offer():
    # When the model says "ask", we fall through to the coherent web-search offer, not a
    # confidently wrong command.
    llm = _StubLLM('{"intent":"ask","confidence":0.4,"slots":{}}')
    r = interpret("what's the capital of Mongolia", llm=llm)
    assert r.intent in ("ask", "web_search"), r.intent
    assert r.offer, "expected a web-search offer for a coherent out-of-app request"


def test_improvement_questions_are_a_document_review():
    for p in ["what should I fix on my resume", "what needs work on my résumé",
              "how can I improve my resume", "what do I fix on my cv"]:
        assert interpret(p).intent == "review_document", p
    # summary-scoped improvement stays a summary review
    assert interpret("what should I fix in my summary").intent == "review_summary"


def test_reach_an_expert_is_coming_soon():
    for p in ["put me in front of a recruiter", "talk to a recruiter",
              "connect me with a hiring manager", "can I get advice from an HR pro",
              "have an expert review my resume"]:
        r = interpret(p)
        assert r.intent == "connect_expert", (p, r.intent)
        assert "coming soon" in r.reply.lower(), r.reply
    # not every "recruiter"/"review" mention triggers it
    assert interpret("review my resume").intent == "review_document"
    assert interpret("is Acme a real company").intent == "research_company"


def test_more_matches_guidance_points_to_search_and_sources():
    for p in ["how do I get more matches", "I'm not getting enough matches",
              "how do I get better matches", "why do I have so few matches",
              "how do I increase my matches", "how do I get more jobs coming in",
              "how can I find more roles"]:
        r = interpret(p)
        assert r.intent == "more_matches", (p, r.intent)
        low = r.reply.lower()
        # names the real levers: broaden the search AND connect more sources
        assert ("source" in low or "connect" in low) and ("search" in low or "refresh" in low), (p, r.reply)
        assert "mailbox" in low and "job site" in low, (p, r.reply)
        # offers to open the sources page to connect more
        assert r.offer.get("on_yes", {}).get("slots", {}).get("section") == "connect", r.offer
    # must not be read as a new job search or a web search
    assert interpret("how do I get more matches").intent != "search_jobs"
    # "rate my matches" stays the walk-matches playbook, not more_matches
    assert interpret("rate my matches").intent == "start_playbook"
    # a specific job search is still a search, not guidance
    assert interpret("find me more VP jobs in Dallas").intent == "search_jobs"


def test_show_document_opens_the_editor_not_upload():
    # "show/open/display/view/read my (or the) résumé" opens the document in the editor —
    # it must NOT fall to the upload playbook or ask. Regression for a résumé request that
    # read bullets in the right pane instead of opening the main editor.
    for p in ["show my resume", "show the resume", "display my resume", "view my résumé",
              "pull up my resume", "read my resume", "open my cover letter"]:
        r = interpret(p)
        assert r.intent == "navigate" and r.slots.get("section") == "documents", (p, r.intent)
        assert r.slots.get("view") == "editor", (p, r.slots)
    assert interpret("read my resume").slots.get("read") is True
    assert interpret("open my cover letter").slots.get("doc") == "cover_letter"
    # genuine upload / tailor / bullets are not hijacked
    assert interpret("upload my resume").intent == "start_playbook"
    assert interpret("tailor my resume").slots.get("playbook") == "tailor"
    assert interpret("read my bullets").intent == "read_bullets"


def test_strengthen_resume_growth_advice():
    for p in ["what certifications should I get", "how can I make my skillset stronger",
              "what skills do I need to become a data scientist",
              "do I need a degree to become a software engineer",
              "how do I make my resume stronger", "what would make me a stronger candidate"]:
        assert interpret(p).intent == "strengthen_resume", p
    # role target is extracted when named
    assert interpret("what skills do I need to become a data scientist").slots.get("role") == "data scientist"
    assert interpret("do I need a degree to become a software engineer").slots.get("role") == "software engineer"
    # must NOT swallow a writing-fix review or a plain edit
    assert interpret("what should I fix on my resume").intent == "review_document"
    assert interpret("how do I improve my resume").intent == "review_document"


def test_help_prefix_does_not_hijack_a_concrete_request():
    # Bare help asks are read_options...
    for p in ["help", "what can I do", "what are my options", "read my options"]:
        assert interpret(p).intent == "read_options", p
    # ...but "help me <do something concrete>" is NOT a generic help request; it must not
    # fall into read_options just because it starts with "help me" (it routes to the
    # concrete action / the LLM backstop instead).
    assert interpret("help me tighten my work experience").intent != "read_options"
    assert interpret("help me improve my summary").intent != "read_options"


def test_debug_trail_shows_the_comprehension_path():
    llm = _StubLLM('{"intent":"refresh_metric","confidence":0.9,"slots":{}}')
    r = interpret("my numbers look old, can you check them", context={"debug": True}, llm=llm)
    assert r.debug.get("source") == "llm", r.debug
    assert r.debug.get("llm_intent") == "refresh_metric", r.debug
    assert "deterministic" in r.debug and "final" in r.debug, r.debug
    # No debug trail unless asked.
    assert interpret("stop").debug == {}
    assert interpret("find all VP jobs").intent == "search_jobs"


def test_company_slot_is_the_bare_name_across_phrasings():
    # The company slot the web lookup runs on must be the bare name — not a trailing
    # "as an employer" / "the company" descriptor or a "who is the CEO of" lead-in.
    cases = {
        "research Ross Stores as an employer": "ross stores",
        "who is the CEO of Anterior": "anterior",
        "tell me about Prudentia Sciences the company": "prudentia sciences",
        "look up Plaid as a company": "plaid",
        "tell me about the founder of Rylo": "rylo",
    }
    for phrase, name in cases.items():
        r = interpret(phrase)
        assert r.intent == "research_company", (phrase, r.intent)
        assert r.slots.get("company") == name, (phrase, r.slots)
    # a real suffix is NOT eaten, and a pure reference still resolves from context
    assert interpret("tell me about Acme Corp").slots.get("company") == "acme corp"
    assert interpret("tell me about this company").slots.get("company") == ""
    # "research this/the top company" is a CONTEXT reference (the focused/top match) —
    # resolve from context, don't search for the literal words "top company".
    for phrase in ("research this company", "research the top company",
                   "research the top employer", "look up this company"):
        r = interpret(phrase)
        assert r.intent == "research_company" and r.slots.get("company") == "", (phrase, r.slots)


def test_is_x_legit_routes_to_company_research_not_job_search():
    # Trust checks about an employer must research the company, not run a job search.
    for phrase, name in {
        "find out online whether Rylo is a real company": "rylo",
        "is Globex legit": "globex",
        "check if Initech is a legitimate employer": "initech",
        "find out if Acme is a scam": "acme",
    }.items():
        r = interpret(phrase)
        assert r.intent == "research_company", (phrase, r.intent)
        assert r.slots.get("company") == name, (phrase, r.slots)


def test_archive_and_unarchive_are_understood():
    # "unarchive my email" must NOT be mis-read as "connect my email".
    assert interpret("unarchive my email").slots == {"action": "unarchive", "target": "email"}
    assert interpret("unarchive my resume").slots == {"action": "unarchive", "doc_type": "resume"}
    assert interpret("restore my cover letter").slots == {"action": "unarchive", "doc_type": "cover_letter"}
    assert interpret("archive this resume").slots == {"action": "archive", "doc_type": "resume"}
    for p in ("unarchive my email", "archive this resume", "bring back my resume"):
        assert interpret(p).intent == "archive"
    # not stolen: a real connect still connects, a show still navigates
    assert interpret("connect my email").intent == "start_playbook"
    assert interpret("show me my resume").intent == "navigate"


def test_sync_documents_on_external_boards():
    # Keeping documents current on job sites -> sync_documents with doc_type/board.
    r = interpret("update my resume on linkedin")
    assert r.intent == "sync_documents" and r.slots == {"doc_type": "resume", "board": "linkedin"}
    assert interpret("sync my resume everywhere").intent == "sync_documents"
    assert interpret("is my resume up to date on indeed").slots.get("board") == "indeed"
    assert interpret("push my cover letter to the boards").slots.get("doc_type") == "cover_letter"
    # a bare "update my resume" (no board/target) stays a refresh, not a board sync
    assert interpret("update my resume").intent == "navigate"


def test_read_me_the_page_runs_through_all_values():
    # "what's on my dashboard" / "run through the tallies" -> report_state field=page
    # (narrate every readout), not a purpose blurb and not a single metric.
    for phrase in ("what is on my dashboard", "what's on this page", "run through the tallies",
                   "read me the numbers", "what are my totals", "go through each section"):
        r = interpret(phrase)
        assert r.intent == "report_state" and r.slots.get("field") == "page", (phrase, r.slots)
    # a single-metric question still resolves to that metric, and a matches walk still walks
    assert interpret("how many matches do i have").slots.get("field") == "matches"
    assert interpret("walk me through my matches").slots.get("playbook") == "walk_matches"


def test_reference_a_bullet_by_number():
    # Numbered bullets: "bullet 3" / "line 2" resolve to that option so the user can
    # reference a bullet by its number to the assistant.
    ctx = {"options": [{"id": "b1", "label": "First"}, {"id": "b2", "label": "Second"},
                       {"id": "b3", "label": "Third"}]}
    assert interpret("use bullet 3", context=ctx).slots.get("option_id") == "b3"
    assert interpret("bullet 1", context=ctx).slots.get("option_id") == "b1"
    # "reword line 2" is an edit of that numbered line → edit_document carrying the number
    rw = interpret("reword line 2", context=ctx)
    assert rw.intent == "edit_document" and rw.slots.get("bullet") == 2


def test_use_email_address_on_resume_is_a_document_edit_not_a_bullet():
    # "use …" normally selects a bullet, but "use a different email address on my resume"
    # is a document edit (was misclassified as use_bullet).
    r = interpret("use a different email address on my resume")
    assert r.intent == "navigate"
    assert r.slots["section"] == "documents" and r.slots.get("doc") == "resume"
    # a real bullet selection still works
    assert interpret("use that one").intent == "use_bullet"


def test_navigate_to_cover_letter_vs_resume_carries_the_doc():
    # "go to my cover letter" must open the COVER LETTER, not just the Documents section
    # (which was defaulting to the résumé).
    r = interpret("go to my cover letter")
    assert r.intent == "navigate"
    assert r.slots["section"] == "documents" and r.slots.get("doc") == "cover_letter"
    assert interpret("show my cover letter").slots.get("doc") == "cover_letter"
    assert interpret("open my resume").slots.get("doc") == "resume"
    # a plain "open my documents" names no specific doc
    assert "doc" not in interpret("open my documents").slots


def test_every_suggested_command_is_understood():
    # The promise behind suggestions: anything the assistant offers, it can parse.
    from jobsearch.engines.assistant.intent import _SUGGESTIONS, suggest_commands
    for screen in ("matches", "documents", "dashboard", "", "job"):
        for s in suggest_commands({"section": screen}, limit=12):
            r = interpret(s["text"])
            assert r.intent not in ("unknown", "ask"), (screen, s["text"], r.intent)
            assert r.intent == s["intent"]
    # the catalog itself is all parseable (no dead examples ship)
    for text, _tags in _SUGGESTIONS:
        assert interpret(text).intent not in ("unknown", "ask"), text


def test_suggestions_are_screen_aware():
    from jobsearch.engines.assistant.intent import suggest_commands
    on_matches = [s["text"].lower() for s in suggest_commands({"section": "matches"}, limit=12)]
    assert any("matches" in t for t in on_matches)
    on_docs = [s["text"].lower() for s in suggest_commands({"section": "documents"}, limit=12)]
    assert any("résumé" in t or "resume" in t or "bullets" in t for t in on_docs)


def test_unknown_utterance_suggests_nearest_understood_wording():
    # A garbled utterance should come back with "did you mean…" wording that parses.
    r = interpret("the matches whatchamacallit thingy", context={"page": "matches"})
    assert r.intent in ("unknown", "ask")
    assert r.suggestions, "an unclear utterance should offer suggestions"
    for s in r.suggestions:
        assert interpret(s["text"]).intent not in ("unknown", "ask")
    # on the matches screen, the nearest wording should surface a matches command
    assert any("match" in s["text"].lower() for s in r.suggestions)


def test_save_this_job_is_a_command():
    assert interpret("save this one for later").intent == "save"
    assert interpret("bookmark it").intent == "save"


def test_clear_command_has_no_suggestions_noise():
    r = interpret("take me to my matches")
    assert r.intent == "navigate" and not r.suggestions  # understood → no "did you mean"


def test_refresh_matches_navigates_not_grand_tour():
    # "refresh my matches" must NOT start the walk_matches playbook (grand tour) —
    # it token-overlaps "review my matches". An explicit refresh verb navigates there.
    for phrase in ("refresh my matches", "reload matches", "refresh matches"):
        r = interpret(phrase)
        assert r.intent == "navigate", (phrase, r.intent)
        assert r.slots["section"] == "matches"
        assert r.slots.get("refresh") is True
    # a plain "review my matches" still walks them
    assert interpret("review my matches").slots["playbook"] == "walk_matches"


def test_rate_my_matches_rates_them_and_does_not_set_voice_speed():
    # the "Rate my matches" quick action must execute (the read-only walk that scores
    # them), not fall through to unknown and do nothing — and "rate" here must NOT be
    # read as a voice-speed command (which needs a number).
    for phrase in ("rate my matches", "score my matches", "rank my matches",
                   "grade my matches", "how good are my matches"):
        r = interpret(phrase)
        assert r.intent == "start_playbook", (phrase, r.intent)
        assert r.slots["playbook"] == "walk_matches", (phrase, r.slots)
    # a genuine voice-speed command with a number still sets the rate
    assert interpret("set the rate to 1.2").slots == {"rate": 1.2}


def test_set_rate_direction_and_value():
    assert interpret("faster").slots == {"direction": "faster"}
    assert interpret("set the speed to 1.5").slots == {"rate": 1.5}


def test_change_voice_captures_name():
    r = interpret("switch to the coral voice")
    assert r.intent == "change_voice"
    assert r.slots.get("voice") == "coral"


def test_use_that_one_resolves_focused_option():
    ctx = {"focused_index": 1, "options": [
        {"id": "b0", "label": "Led a team of 8"},
        {"id": "b1", "label": "Cut cloud spend 30%"},
    ]}
    r = interpret("use that one", context=ctx)
    assert r.intent == "use_bullet"
    assert r.slots["option_id"] == "b1" and r.slots["index"] == 1


def test_use_ordinal_resolves_option():
    ctx = {"options": [{"id": "b0", "label": "A"}, {"id": "b1", "label": "B"}, {"id": "b2", "label": "C"}]}
    r = interpret("use the second one", context=ctx)
    assert r.intent == "use_bullet" and r.slots["option_id"] == "b1"


def test_use_that_one_ambiguous_asks_to_disambiguate():
    ctx = {"options": [{"id": "b0", "label": "A"}, {"id": "b1", "label": "B"}]}  # no focused_index
    r = interpret("use that one", context=ctx)
    assert r.intent == "use_bullet"
    assert [o["id"] for o in r.needs_disambiguation] == ["b0", "b1"]


def test_choose_by_label():
    ctx = {"options": [{"id": "b0", "label": "Led a team of eight engineers"},
                       {"id": "b1", "label": "Cut cloud spend thirty percent"}]}
    r = interpret("the one about cloud spend", context=ctx)
    assert r.intent == "choose" and r.slots["option_id"] == "b1"


def test_freeform_becomes_ask():
    # A genuinely free-form, non-command utterance falls back to ask.
    r = interpret("I'm feeling overwhelmed today")
    assert r.intent == "ask" and r.slots["query"] == "I'm feeling overwhelmed today"
    # "make my summary punchier" is a document edit, not a freeform ask
    assert interpret("make my summary punchier", context={"section": "documents"}).intent == "edit_document"


def test_empty_is_unknown():
    assert interpret("").intent == "unknown"
    assert interpret("   ").intent == "unknown"


def test_llm_backstop_used_only_when_deterministic_is_weak():
    class FakeLLM:
        calls = 0

        def complete(self, prompt, *, system=None, temperature=0.4, max_tokens=1500):
            FakeLLM.calls += 1
            return '{"intent": "navigate", "confidence": 0.8, "slots": {"section": "interview"}}'

    llm = FakeLLM()
    # A clear command must NOT reach the LLM.
    interpret("stop", llm=llm)
    assert FakeLLM.calls == 0
    # An opaque phrase falls through to the backstop.
    r = interpret("zxcv qwerty", llm=llm)
    assert FakeLLM.calls == 1 and r.intent == "navigate" and r.slots["section"] == "interview"


def test_llm_failure_never_raises():
    class BoomLLM:
        def complete(self, *a, **k):
            raise RuntimeError("down")

    r = interpret("asdf lkjh", llm=BoomLLM())  # 2 words → ask fallback, no raise
    assert isinstance(r, IntentResult) and r.intent in ("ask", "unknown")


# --- endpoint ---------------------------------------------------------------

def _client():
    return TestClient(create_app(state=AppState()))


def _auth(client, email="nlu@demo.com"):
    client.post("/api/v1/auth/register",
                json={"email": email, "password": "supersecret12", "full_name": "N"})
    tok = client.post("/api/v1/auth/login",
                      json={"email": email, "password": "supersecret12"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_interpret_endpoint_classifies():
    client = _client()
    h = _auth(client)
    r = client.post("/api/v1/assistant/interpret", headers=h,
                    json={"transcript": "take me to my matches"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["intent"] == "navigate" and body["slots"]["section"] == "matches"
    assert body["utterance"] == "take me to my matches"


def test_interpret_endpoint_resolves_use_that_one():
    client = _client()
    h = _auth(client, email="nlu2@demo.com")
    r = client.post("/api/v1/assistant/interpret", headers=h, json={
        "transcript": "use that one",
        "context": {"focused_index": 0, "options": [{"id": "x1", "label": "First bullet"}]},
    })
    assert r.status_code == 200
    body = r.json()
    assert body["intent"] == "use_bullet" and body["slots"]["option_id"] == "x1"


def test_interpret_requires_auth():
    client = _client()
    r = client.post("/api/v1/assistant/interpret", json={"transcript": "stop"})
    assert r.status_code in (401, 403)


def test_suggestions_endpoint_returns_screen_commands():
    client = _client()
    h = _auth(client, email="sug@demo.com")
    r = client.get("/api/v1/assistant/suggestions", headers=h, params={"section": "matches"})
    assert r.status_code == 200, r.text
    sugg = r.json()["suggestions"]
    assert sugg, "the matches screen should have suggestions"
    assert any("match" in s["text"].lower() for s in sugg)
    # the guarantee: every suggested command round-trips through /interpret as a command
    for s in sugg[:4]:
        ri = client.post("/api/v1/assistant/interpret", headers=h,
                         json={"transcript": s["text"]}).json()
        assert ri["intent"] not in ("unknown", "ask")


def test_interpret_endpoint_offers_suggestions_on_a_miss():
    client = _client()
    h = _auth(client, email="sug2@demo.com")
    r = client.post("/api/v1/assistant/interpret", headers=h, json={
        "transcript": "the matches whatchamacallit thingy", "context": {"page": "matches"}})
    body = r.json()
    assert body["suggestions"], "a miss should come back with wording it understands"
    assert all("text" in s and "intent" in s for s in body["suggestions"])


def test_generic_walk_resolves_to_current_screen():
    """A generic 'walk me through / from the top / start over' with no named target
    must resolve against the CURRENT screen — on Matches it walks the matches, so it
    doesn't fall through to a default route (which had sent it to Documents)."""
    for phrase in ("walk me through from the top", "from the top", "start over",
                   "go through these one by one", "take me through these", "walk me through"):
        r = interpret(phrase, context={"section": "matches"})
        assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches", phrase

    # Off Matches, a bare generic walk doesn't get wrongly routed to the matches walk.
    assert interpret("walk me through from the top", context={"section": "documents"}).intent != "start_playbook"
    assert interpret("walk me through from the top", context={"section": "dashboard"}).intent != "start_playbook"

    # Naming a different target wins over the fuzzy matches-walk match.
    assert interpret("walk me through my resume", context={"section": "matches"}).slots.get("playbook") != "walk_matches"

    # Explicit matches phrasing still works from anywhere.
    assert interpret("walk through my matches", context={"section": "dashboard"}).slots.get("playbook") == "walk_matches"


def test_every_result_carries_a_spoken_reply():
    """Regression: the client routes every utterance through /interpret and speaks
    `reply`. If reply is ever empty the assistant goes silent, so every classified
    intent (and the yes/no paths) must come back with spoken text."""
    utterances = [
        "yes", "no", "take me to my matches", "refresh my matches",
        "walk me through my matches", "search the web for the CISSP exam",
        "tell me about Acme Corp", "find me devops jobs", "what version is this",
        "what's my score", "update this bullet with the 2025 numbers",
        "update my document on my job sites", "archive this", "unarchive it",
        "save", "stop", "repeat that", "slower", "check my mic",
        "what can you do", "asdkfjhasdf nonsense tokens here",
    ]
    for u in utterances:
        r = interpret(u, context={"section": "matches"})
        # "repeat" intentionally returns empty (client re-speaks the prior line).
        if r.intent == "repeat":
            continue
        assert r.reply.strip(), f"empty reply for {u!r} (intent={r.intent})"


def test_pending_yes_reply_names_the_action():
    """A spoken 'yes' resolved against a pending offer must speak what it's doing,
    not stay silent (the loop/no-op the client showed)."""
    pending = {"intent": "start_playbook", "slots": {"playbook": "walk_matches"}}
    r = interpret("yes", context={"section": "matches", "pending": pending})
    assert r.intent == "start_playbook" and r.slots.get("playbook") == "walk_matches"
    assert r.reply.strip() and "matches" in r.reply.lower()

    r2 = interpret("no", context={"section": "matches", "pending": pending})
    assert r2.intent == "decline" and r2.reply.strip()


# --- web-search offer on a coherent-but-unrecognized request (P268) ---------
def test_coherent_unrecognized_offers_web_search():
    r = interpret("what is the capital of Mongolia")
    assert r.intent in ("ask", "unknown")
    assert r.offer and r.offer["on_yes"]["intent"] == "web_search"
    assert r.offer["on_yes"]["slots"]["query"] == "what is the capital of Mongolia"
    assert "web" in r.reply.lower()


def test_gibberish_gets_no_web_offer():
    for junk in ("asdfghjkl", "qwrtzxcv", "x", "zzzzzzzzzzzzzzzzz"):
        r = interpret(junk)
        assert not r.offer, junk


def test_recognized_command_has_no_web_offer():
    r = interpret("go to my matches")
    assert r.intent != "unknown" and not r.offer


def test_web_offer_yes_resolves_via_pending():
    # the offer arms as pending; a "yes" then resolves to web_search server-side
    r = interpret("yes", context={"pending": {"intent": "web_search", "slots": {"query": "capital of Mongolia"}}})
    assert r.intent == "web_search" and r.slots.get("query") == "capital of Mongolia"


# --- campaigns: promote / walk through / initiate (create-freely, gate automation) ----------
@pytest.mark.parametrize("utterance,intent,slots", [
    ("start a campaign for remote backend roles", "create_campaign", {"goal": "remote backend roles"}),
    ("create a campaign called Spring Search", "create_campaign", {"name": "spring search"}),
    ("set up a job campaign for me", "create_campaign", {}),
    ("kick off an application campaign", "create_campaign", {}),
    ("which resume version should I use for my campaign", "campaign_version_plan", {}),
    ("suggest resume versions for my campaign jobs", "campaign_version_plan", {}),
    ("where was each version applied in my campaign", "campaign_version_plan", {}),
    ("turn on auto-apply for my campaign", "campaign_autoapply", {"on": True}),
    ("let the campaign apply for me", "campaign_autoapply", {"on": True}),
    ("stop auto applying on my campaign", "campaign_autoapply", {"on": False}),
])
def test_campaign_action_intents(utterance, intent, slots):
    r = interpret(utterance, context={})
    assert r.intent == intent
    for k, v in slots.items():
        assert r.slots.get(k) == v


def test_campaign_version_plan_fires_on_the_campaigns_page_without_the_word():
    # on the campaigns page, "which version should I use" is a version-plan ask (no "campaign" word)
    r = interpret("which version should I use", context={"section": "campaigns"})
    assert r.intent == "campaign_version_plan"


def test_campaign_matchers_do_not_steal_non_campaign_phrases():
    # the campaign matchers require the word "campaign" (or the campaigns page) — generic
    # résumé/automation talk is untouched.
    assert interpret("what version is this", context={}).intent == "report_state"
    assert interpret("set up auto apply", context={}).intent == "start_playbook"
    assert interpret("tailor my resume", context={}).intent == "start_playbook"


def test_turn_on_campaign_autoapply_reply_asks_before_enabling():
    # the spoken lead-in makes the gate explicit: it asks before enabling and promises approval-gated
    r = interpret("turn on auto-apply for my campaign", context={})
    assert "approval" in r.reply.lower() and "?" in r.reply
