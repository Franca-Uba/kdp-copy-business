#!/usr/bin/env python3
"""G6 Creative Director (AK-36): picks the angle and hook for every post slot.

What it is
  An angle library (each angle is a testable claim about why someone stops
  scrolling) plus a chooser that is scored against real engagement, which is
  the condition AK-13 set for keeping this agent at all.

How it chooses
  Per platform, per angle, it reads the Performance Reader's rows
  (schema g6.post_metrics/v1, AK-38) and keeps a Beta(1+eng, 1+imp-eng)
  posterior on engagement rate.
    * Cold start (platform has < MIN_IMPRESSIONS measured impressions):
      round-robin over the angles that fit the asset, so every angle gets
      tested before anything is called a winner.
    * After that: Thompson sampling (draw from each posterior, take the
      highest). Losing angles still get picked occasionally, so a lucky
      early streak can't lock the library in.
  Angles are never compared across platforms: a TikTok winner says nothing
  about Pinterest.

Output: a creative brief (g6.creative_brief/v1) the Content Writer turns into
copy. It never posts, never schedules (the Coordinator owns timing) and
never writes captions itself.

Usage:
  python tools/agents/g6_creative_director.py --manifest <manifest.json>
      --concept <concept.json> --out <brief.json> [--start 2026-11-09]
      [--metrics data/performance/post_metrics.jsonl] [--seed 7]
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g6_copy_common as C  # noqa: E402
import g6_creative_intel as I  # noqa: E402  (AK-55: niche profile + hook scoring)
import g6_trend_scout as TS  # noqa: E402  (AK-100: what is working outside the business)

AGENT_ID = "g6_creative_director"
MIN_IMPRESSIONS = 1000          # per platform, before leaving round-robin
LIBRARY_VERSION = 3          # v3 (AK-72): page stories, curiosity + relatable hooks, format rules

# AK-72 format rules (docs/research/ak-72-marketing-rethink.md). They apply to briefs that
# start on or after V3_FROM, so the week the owner already approved is never re-planned.
V3_FROM = dt.date(2026, 11, 20)
# the owner, 13 Nov 2026: "those are still fine ... post all of them so no content is wasted".
# So nothing is retired. Older slide-style videos are still made and posted; they go where they
# fit (search platforms), and the stronger new formats are scheduled first in every week.
RETIRED_TEMPLATES: dict = {
    # AK-102: the illustrated hand (capsule fingers over a third of the page, title header, pale
    # fills) is clearly a cartoon, so it does not break the "realistic must not look AI" rule, but
    # it is not polished. The drawn-marker close-up replaces it; the factory no longer makes it.
    # AK-131: Toadstool's clip still went out on Instagram on 21 Nov (planned 17 Nov, before this
    # rule applied). Re-checked frame by frame: cartoon sleeve and capsule fingers, the pencil not
    # held, a title header, pale fills, and it ends before the page is done. Not realistic, so not an
    # AI-look breach, but it fails "polished" and fakes the "real hands" promise. Retired for every
    # week now: go-live withdraws any unsent post on a retired format and re-plans its slot.
    "hands_colouring": "illustrated hand is unpolished; replaced by the marker close-up (AK-102)",
    # AK-102 (Destroyer, 17 Nov): pale pencil on a drawn wood table, opening on a still page; the
    # marker close-up does the same colour-with-me job in the brand look, clearly animated.
    "paper_closeup": "pencil close-up is pale and opens still; replaced by the marker close-up (AK-102)",
}
# AK-102: a Ken Burns zoom over an uncoloured page is a still, mostly-white frame: retired unless
# the page in it is coloured (asset "coloured": true).
KENBURNS_NEEDS_COLOUR = True
MAX_POSTS_PER_PAGE = 2          # AK-102: no page in more than two posts a week
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from brand_palette import AK102_FROM, FILL_TYPES, PIN_TYPES, look_ok  # noqa: E402
# template -> platforms it is planned for. Slide-style videos (title band, page on a card) answer
# "what's inside" for people searching on Pinterest and YouTube; on TikTok and Reels the
# feels-human gate blocks that look, so they are not planned there.
SEARCH_ONLY = {"pinterest", "youtube_shorts"}
PLATFORM_FIT = {"page_turn": SEARCH_ONLY, "kenburns": SEARCH_ONLY, "timelapse": SEARCH_ONLY}
# planned first within a week, in this order; everything else follows in manifest order
LEAD_TEMPLATES = ("real_hands", "marker_closeup", "colour_bloom", "search_table", "bloom_pin")   # AK-91: no ai_hands; AK-102: marker first
V3_ANGLES = ("page_story", "colour_curiosity", "one_more_page", "analogue_escape",   # AK-131: new angle, v3 weeks only
             "unwind_colour_along",                                                    # AK-144: the relaxation angle
             "spot_the_detail", "marker_test")                                         # AK-208: Copilot-review gaps
# AK-208: the two newest angles are capped per platform per week, so an untested angle (which wins
# the cold-start round-robin and a wide Thompson draw) can't crowd out the measured ones. Results
# still decide: the Performance Reader scores them like any other angle; a cap is a ceiling, not a quota.
ANGLE_WEEKLY_CAP = {"spot_the_detail": 1, "marker_test": 1}
# ...and a trial turn: the round-robin goes in library order, so the newest angles would rarely be
# reached. Every TRIAL_EVERY-th post on a platform offers a capped angle that fits, is under its cap,
# and has under TRIAL_IMPRESSIONS on that platform (the Performance Reader's "too early to tell" line).
# Once measured, Thompson sampling alone decides: a loser stops being drawn.
TRIAL_EVERY = 3
TRIAL_IMPRESSIONS = 300

PIN_COLOURED = {"before_after", "coloured_hero", "search_table", "bloom_pin"}   # search_table: AK-72; bloom_pin: AK-91
PIN_PAGES = {"fanned_pages", "minimal_frame", "band_top", "arch_window"}
ALL_PINS = PIN_COLOURED | PIN_PAGES
VIDEO = {"timelapse", "page_turn", "kenburns", "hands_colouring", "paper_closeup", "ai_hands", "colour_bloom",
         "marker_closeup", "calm_colour_along"}   # calm_colour_along: AK-144, the relaxation format (g6_marker_video --calm)
# AK-144: the calm colour-along only carries calm framings (unwind, screen-free, cosy season, analogue
# hour, colour with me); the quick-hook angles (curiosity, palette choice, gift) stay on the short formats.
CALM = {"calm_colour_along"}
# a tool colouring the page: the illustrated hand (AK-55) and the real-paper close-up (AK-72)
HANDS = {"hands_colouring", "paper_closeup", "ai_hands", "marker_closeup"}   # ai_hands: AI-animated clips (AK-72 S5), always labelled

# AK-91 (destroyer review AK-88): the week's format mix and seasons follow the Growth Lead's
# playbook (data/growth/review.json, written by g7_growth_lead.py), so the owner's rules live in one
# place. These are the fallbacks when that file is missing or damaged; they match g7's PLAYBOOK.
MIX_DEFAULTS = {
    "max_format_share": 0.35,                                # no format above 35% of a week
    "realistic_ai_formats": ["video_ai_hands", "video_ai"],  # the owner: realistic must never look AI
    "posts_per_week": {"pinterest": [5, 14], "tiktok": [2, 5], "instagram": [2, 5], "youtube_shorts": [2, 5]},
    "season_lead_days": 45,
}
GIFT_SEASONS = {"Christmas gifting", "Valentine's Day", "Mother's Day"}
# how a season reads inside a sentence ("a rainy afternoon before Christmas"); the Growth Lead's
# names are labels, not copy
SEASON_WORDS = {"Christmas gifting": "Christmas", "New-year new hobby": "the New Year",
                "Valentine's Day": "Valentine's Day", "Mother's Day": "Mother's Day",
                "Summer holidays": "the summer holidays", "Cosy autumn": "the first cosy autumn days",
                "Halloween": "Halloween"}
ANALOGUE_EVERY = 4      # AK-131: "analogue escape, real hands, real book" is a planned angle, not luck
SEASON_EVERY = 3        # in a season window, every 3rd post on a platform carries the season

# Seasonal scenes the cosy_season angle can use. Keyed by C.season_for().
SEASON_SCENES = {   # niche-neutral (AK-55): no kitchen or baking words
    "autumn": ["a rainy afternoon", "a misty autumn evening", "a leaf-crunching weekend"],
    "winter": ["a snowy-window evening", "a candlelit winter night", "a slow Sunday by the fire"],
    "spring": ["a bright spring morning", "a soft spring afternoon", "a first-warm-day Saturday"],
    "summer": ["a long light evening", "a lazy summer afternoon", "a warm weekend morning"],
}

# The library. Each angle is a hypothesis the Performance Reader can falsify.
# hooks: (hook_id, hook_type, text). bodies: the supporting line.
# Placeholders: {title} {colour} {colouring} {coloured} {scene} {designs}
ANGLES = {
    "screen_free_evening": {
        "hypothesis": "People stop for a phone-down evening ritual.",
        "fits": ALL_PINS | VIDEO,
        "hooks": [("sfe_q1", "question", "What if tonight's scroll was a {colouring} page instead?"),
                  ("sfe_pov1", "pov", "POV: phone in the drawer, kettle on, one page to {colour}"),
                  ("sfe_s1", "statement", "The best part of my evening has no notifications"),
                  ("sfe_q2", "question", "Half an hour without a screen: what would you do with it?"),
                  ("sfe_s2", "statement", "Notifications off. One page. Pencils out.")],
        "bodies": ["One page from {title}: bold lines, no rush, finished in a sitting.",
                   "Put the phone down for half an hour. {title} has {designs} pages waiting."],
        "pin_keywords": ["screen free hobby for adults", "relaxing evening hobby"],
        "board": "Screen-Free Evening Ideas",
        "hashtags": ["screenfree", "cozyevening"],
    },
    "cosy_season": {
        "hypothesis": "Seasonal cosiness is a stronger stop than the book itself.",
        "fits": ALL_PINS | VIDEO,
        "hooks": [("cs_s1", "statement", "Made for {scene}"),
                  ("cs_q1", "question", "Plans for {scene}? Tea, pencils and this page."),
                  ("cs_pov1", "pov", "POV: it's {scene} and you have nowhere to be"),
                  ("cs_l1", "list", "{scene}: tea, pencils, one slow page"),
                  ("cs_c1", "curiosity", "The page I'd save for {scene}")],
        "bodies": ["{title} is {designs} {aesthetic} scenes to {colour} slowly, one per page.",
                   "{Subject}: a {colouring} page from {title}."],
        "pin_keywords": ["cozy coloring pages", "{aesthetic} aesthetic"],
        "board": "Cozy Season Coloring",
        "hashtags": ["cozyseason", "slowliving"],
    },
    "gift_idea": {
        "hypothesis": "Gift-search intent converts better than hobby intent (Nov-Dec).",
        "fits": {"fanned_pages", "coloured_hero", "minimal_frame", "band_top", "page_turn"},
        "hooks": [("gi_q1", "question", "Stuck on a gift for someone who loves {aesthetic}?"),
                  ("gi_s1", "statement", "A small gift for the cosiest person you know"),
                  ("gi_l1", "list", "Gift idea: a {colouring} book, good pencils, a nice tea"),
                  ("gi_q2", "question", "Who on your list would love a quiet evening?"),
                  ("gi_s2", "statement", "For the friend who never gets an evening to themselves")],
        "bodies": ["{title}: {designs} {aesthetic} pages with bold, easy lines.",
                   "A {colouring} book for grown-ups who love {aesthetic}: {title}."],
        "pin_keywords": ["coloring book gift for adults", "cozy gift ideas for her"],
        "board": "Cozy Gift Ideas",
        "hashtags": ["giftideas", "cozygifts"],
    },
    "bold_easy": {
        "hypothesis": "'No fiddly bits' reassurance stops beginners and older colourers.",
        "fits": ALL_PINS | {"kenburns", "page_turn"},
        "hooks": [("be_s1", "statement", "Big shapes, thick lines, nothing fiddly"),
                  ("be_q1", "question", "Do tiny details put you off {colouring}? Start here."),
                  ("be_l1", "list", "Bold lines, big pages, one design per page"),
                  ("be_q2", "question", "Ever given up on a page because the spaces were too small?"),
                  ("be_s2", "statement", "No magnifying glass needed")],
        "bodies": ["{title} keeps every outline thick and every space roomy.",
                   "Easy to stay inside the lines: {title}, {designs} bold and easy pages."],
        "pin_keywords": ["bold and easy coloring book", "large print coloring book adults"],
        "board": "Bold and Easy Coloring Pages",
        "hashtags": ["boldandeasy", "adultcoloring"],
    },
    "satisfying_reveal": {
        "hypothesis": "Watching a page fill in holds attention past 3 seconds.",
        "fits": {"timelapse", "before_after"} | HANDS,
        "hooks": [("sr_c1", "curiosity", "Wait for the last corner to fill in"),
                  ("sr_s1", "statement", "Blank {place} page to full colour in seconds"),
                  ("sr_q1", "question", "Line art or {coloured}: which do you like more?"),
                  ("sr_c2", "curiosity", "Watch this {place} go from black and white to full {colour}"),
                  ("sr_s2", "statement", "The last region is the best part")],
        "bodies": ["A page from {title}, {coloured} in one region at a time.",
                   "Every outline stays crisp. This is one of {designs} pages in {title}."],
        "pin_keywords": ["coloring page before and after", "satisfying coloring"],
        "board": "Before and After Coloring",
        "hashtags": ["satisfying", "colortok"],
    },
    "cottagecore_aesthetic": {
        # key kept for metric history; the angle is "the book's own aesthetic" for any niche
        "hypothesis": "The niche aesthetic itself is the stop, not the hobby.",
        "fits": ALL_PINS | VIDEO,
        "hooks": [("ca_q1", "question", "Would you live in this {place}?"),
                  ("ca_s1", "statement", "{Subject}"),
                  ("ca_s2", "statement", "{Aesthetic}, but you get to {colour} it"),
                  ("ca_q2", "question", "Which corner of this {place} would you sit in?"),
                  ("ca_c1", "curiosity", "Look closer: every corner of this {place} has a story")],
        "bodies": ["{title} is {designs} {aesthetic} scenes in bold outline.",
                   "{Subject}: {title}, one scene per page."],
        "pin_keywords": ["{niche_keyword}", "{aesthetic} aesthetic"],
        "board": "{Aesthetic} Coloring Pages",
        "hashtags": ["{tag0}", "{tag1}"],
    },
    "palette_choice": {
        "hypothesis": "Asking for a choice (palette) earns comments and saves.",
        "fits": PIN_COLOURED | {"timelapse"} | HANDS,
        "hooks": [("pc_q1", "question", "Soft pastels or warm earth tones: what would you pick?"),
                  ("pc_q2", "question", "Same page, your {colours}. Where would you start?"),
                  ("pc_c1", "curiosity", "I'd never have picked these {colours} for a {place}"),
                  ("pc_q3", "question", "Warm or cool {colours} for this one?"),
                  ("pc_s1", "statement", "Same outline, a hundred possible palettes")],
        "bodies": ["The page is from {title}. Tell me your palette.",
                   "{title} has {designs} pages like this one, waiting for your {colours}."],
        "pin_keywords": ["coloring palette ideas", "coloring page color ideas"],
        "board": "Coloring Palette Ideas",
        "hashtags": ["colorpalette", "coloringideas"],
    },
    "look_inside": {
        "hypothesis": "Showing the real pages removes the 'is it any good?' doubt.",
        "fits": {"page_turn", "fanned_pages", "minimal_frame", "kenburns", "band_top"},
        "hooks": [("li_s1", "statement", "Here's what's actually inside {title}"),
                  ("li_l1", "list", "{designs} scenes, one per page, printed single-sided"),
                  ("li_c1", "curiosity", "Flip through every kind of page with me"),
                  ("li_q1", "question", "Want to see the pages before you buy?"),
                  ("li_s2", "statement", "Every page, flipped one by one")],
        "bodies": ["Large 8.5 x 11 pages, bold outlines, single-sided so markers don't bleed through.",
                   "A real look at the pages in {title} before you decide."],
        "pin_keywords": ["coloring book look inside", "{niche_keyword}"],
        "board": "Coloring Book Flip-Throughs",
        "hashtags": ["lookinside", "coloringbook"],
    },
    "together_time": {
        "hypothesis": "A shared activity (family, friends) widens who stops.",
        "fits": ALL_PINS | {"page_turn", "timelapse"} | HANDS,
        "hooks": [("tt_s1", "statement", "One book, two pencil cases, a quiet afternoon"),
                  ("tt_q1", "question", "Who would you {colour} this page with?"),
                  ("tt_l1", "list", "{colouring} night: tea, biscuits, a page each"),
                  ("tt_q2", "question", "Who's your {colouring} buddy?"),
                  ("tt_s2", "statement", "Two chairs, one table, a page each")],
        "bodies": ["{title} has {designs} pages, so there's one for everyone at the table.",
                   "Bold, easy pages from {title}, good for {colouring} side by side."],
        "pin_keywords": ["coloring night ideas", "cozy activities for adults"],
        "board": "Cozy Activities at Home",
        "hashtags": ["coloringnight", "cozyactivities"],
    },
    "page_story": {
        # AK-72: the Coco Wyo / Jade Summer mechanic. Each page is one small story about a
        # real thing, never "page 4 of the book". Uses the subject of the page actually shown.
        "hypothesis": "A page framed as one small story about a real thing beats the book pitch.",
        "fits": ALL_PINS | {"timelapse"} | HANDS, "needs_page_subject": True,
        "hooks": [("ps_s1", "statement", "Today's page: {subject}"),
                  ("ps_q1", "question", "{Subject}. What {colours} would you give it?"),
                  ("ps_c1", "curiosity", "One page, one small story: {subject}"),
                  ("ps_s2", "statement", "{Subject}, waiting for your {colours}"),
                  ("ps_l1", "list", "{Subject}: one page, one evening")],
        "bodies": ["From {title}: {designs} {aesthetic} scenes, one small story per page.",
                   "Bold lines and roomy spaces. This one is from {title}."],
        "pin_keywords": ["{niche_keyword}", "{aesthetic} coloring page"],
        "board": "{Aesthetic} Coloring Pages",
        "hashtags": ["{tag0}", "coloringpage"],
    },
    "colour_curiosity": {
        "hypothesis": "A one-line curiosity gap holds people to the end of the fill.",
        "fits": {"timelapse", "before_after"} | HANDS,
        "hooks": [("cq_c1", "curiosity", "Guess the palette before the last corner fills in"),
                  ("cq_q1", "question", "Three {colours} or thirty: how would you do this page?"),
                  ("cq_c2", "curiosity", "The last corner changes the whole page"),
                  ("cq_q2", "question", "Bright or muted: which way would you take this page?"),
                  ("cq_c3", "curiosity", "One {colour} changes how the whole page feels")],
        "bodies": ["A page from {title}. Tell me what you'd have done differently.",
                   "One of {designs} bold, easy pages in {title}."],
        "pin_keywords": ["coloring page color ideas", "satisfying coloring"],
        "board": "Coloring Palette Ideas",
        "hashtags": ["coloringideas", "satisfying"],
    },
    "one_more_page": {
        # Relatable moment, said TO the viewer. Never "I coloured this" (the fill is rendered).
        "hypothesis": "A relatable 'just one more page' moment earns shares and comments.",
        "fits": {"timelapse"} | HANDS,
        "hooks": [("om_s1", "statement", "That 'just one more page' feeling"),
                  ("om_pov1", "pov", "POV: you said one corner. It's the whole {place} now."),
                  ("om_s2", "statement", "Tea's gone cold. Worth it."),
                  ("om_q1", "question", "Who else says 'one more page' and means five?"),
                  ("om_pov2", "pov", "POV: it's late and the page is almost done")],
        "bodies": ["{title}: {designs} pages that are hard to stop at one.",
                   "Bold, easy pages from {title}. Put the kettle back on."],
        "pin_keywords": ["cozy hobby for adults", "{niche_keyword}"],
        "board": "Cozy Activities at Home",
        "hashtags": ["cozyhobby", "{tag0}"],
    },
    "colour_with_me": {
        "hypothesis": "A hand colouring the page (AK-13: what sells colouring books) holds viewers.",
        "fits": HANDS | CALM,
        "hooks": [("cwm_pov1", "pov", "POV: you finally sit down to {colour} {subject}"),
                  ("cwm_s1", "statement", "{colour} with me: one page of {aesthetic}"),
                  ("cwm_q1", "question", "Which part of this {place} would you {colour} first?"),
                  ("cwm_s2", "statement", "{colour} with me, one region at a time"),
                  ("cwm_q2", "question", "Pencils or markers for this {place}?")],
        "bodies": ["Real page from {title}, {coloured} with a pencil. {designs} pages like it.",
                   "Bold lines, big spaces, nothing fiddly: {title}."],
        "pin_keywords": ["coloring with me", "{niche_keyword}"],
        "board": "Color With Me",
        "hashtags": ["colorwithme", "{tag0}"],
    },
    "analogue_escape": {
        # AK-131 (Destroyer row 23): "analogue escape, real hands, real book". Trade data backs it
        # (Circana told booksellers in Mar 2026 to build "analog living" sections; Pinterest's 2026
        # hobbies report leads with offline crafts; a "screen-free creative activity" short had 18M
        # views). The words sell the real paper book and the offline hour. They never say the clip
        # shows real hands: until real footage exists (template real_hands) the clip is animated.
        "hypothesis": "An offline hour with a real paper book stops people more than the book pitch.",
        "fits": ALL_PINS | {"marker_closeup", "colour_bloom", "timelapse", "page_turn", "real_hands"} | CALM,
        "hooks": [("ae_q1", "question", "When did you last make something without a screen?"),
                  ("ae_s1", "statement", "Paper, pencils, no Wi-Fi needed"),
                  ("ae_pov1", "pov", "POV: your phone is in another room and the page is nearly done"),
                  ("ae_s2", "statement", "An analogue hour in a very online week"),
                  ("ae_q2", "question", "Real paper, real pencils: when did you last?")],
        "bodies": ["{title} is a real paper book: {designs} pages, bold lines, nothing to charge.",
                   "No app, no login. {title}: {designs} pages to {colour} at your own pace."],
        "pin_keywords": ["screen free hobby for adults", "analog hobbies for adults"],
        "board": "Screen-Free Evening Ideas",
        "hashtags": ["analoghobby", "screenfree"],
    },
    "unwind_colour_along": {
        # AK-144 (Destroyer row 48, the relaxation content the owner asked for). "Relax and color ASMR" (24M),
        # "#coloring #asmr #relax" (50M) and "cozy coloring" (18 of the top 25 over 1M) are what this audience
        # searches (YouTube Data API, 15 Nov). Words: relaxing, quiet, slow, unwind. Never a health claim
        # (no stress, anxiety, therapy, calm-your-mind: the writer's and reviewer's lists enforce it).
        "hypothesis": "A slow, quiet colour-along framed as a relaxing break holds viewers longer than a quick hook.",
        "fits": CALM | {"marker_closeup", "colour_bloom"} | PIN_COLOURED,
        "hooks": [("uw_s1", "statement", "Relaxing {colour} with me: one slow page, no talking"),
                  ("uw_pov1", "pov", "POV: the house is quiet and it's your turn to {colour}"),
                  ("uw_s2", "statement", "ASMR {colouring}: just the marker and the page"),
                  ("uw_q1", "question", "Ten quiet minutes? Watch this page fill in"),
                  ("uw_l1", "list", "Tea, a quiet room, one page to {colour}")],
        "bodies": ["Unwind with {title}: {designs} bold, easy pages to {colour} at your own pace.",
                   "One slow page from {title}. Bold lines, big spaces, nothing to rush."],
        "pin_keywords": ["relaxing coloring pages", "coloring asmr"],
        "board": "Relaxing Coloring Pages",
        "hashtags": ["coloringasmr", "relaxingcoloring"],
    },
    "spot_the_detail": {
        # AK-208 (Copilot review): a mini-challenge on one real page. "Find the hidden creature" is how
        # Ase Balko's hidden-creature colouring books sell; a question with one answer earns comments.
        # The detail is from the page's own plan (page_detail), never invented: no detail, no angle.
        "hypothesis": "Asking viewers to find a small detail on one real page earns comments, which widens reach.",
        "fits": {"kenburns", "minimal_frame", "band_top", "arch_window", "coloured_hero", "bloom_pin",
                 "marker_closeup", "colour_bloom"},
        "needs_page_detail": True,
        "hooks": [("sd_q1", "question", "Can you find {detail}?"),
                  ("sd_c1", "curiosity", "There's {detail} hiding on this page. Spotted it?"),
                  ("sd_q2", "question", "Quick one: where's {detail}?"),
                  ("sd_c2", "curiosity", "Look closer: {detail} is on this page somewhere"),
                  ("sd_s1", "statement", "Find {detail}, then tell me where it is")],
        # never {Subject} here: the page's description names the detail and gives the answer away
        "bodies": ["One of {designs} pages in {title}. Answer in the comments.",
                   "From {title}. Every page has small things to find while you {colour}."],
        "pin_keywords": ["{niche_keyword}", "{aesthetic} coloring page"],
        "board": "{Aesthetic} Coloring Pages",
        "hashtags": ["{tag0}", "coloringpage"],
    },
    "marker_test": {
        # AK-208 (Copilot review): the trust builder. Marker guides agree ink seeps through coloring-book
        # paper and single-sided printing is what protects the next design, so the words promise that
        # (never "markers won't bleed"). Used only when the book's spec says single-sided + bold (marker_safe).
        "hypothesis": "Showing that markers won't ruin the next page removes a buying doubt for marker users.",
        "fits": {"marker_closeup", "colour_bloom", "real_hands", "page_turn", "fanned_pages", "minimal_frame",
                 "coloured_hero", "bloom_pin"},
        "needs_single_sided": True,
        "hooks": [("mt_q1", "question", "Do markers ruin the next page in your {colouring} books?"),
                  ("mt_s1", "statement", "Markers welcome: every design has a blank back"),
                  ("mt_s2", "statement", "Bold lines, single-sided pages, markers out"),
                  ("mt_q2", "question", "Marker or pencil person? This book is printed for both."),
                  ("mt_c1", "curiosity", "The reason marker fans like single-sided pages")],
        "bodies": ["Every design in {title} is printed single-sided, so marker ink never spoils the next one.",
                   "{title}: {designs} bold-line designs, one per sheet, with a blank back behind each."],
        "pin_keywords": ["coloring book for markers", "single sided coloring book"],
        "board": "Coloring Tips and Supplies",
        "hashtags": ["markercoloring", "coloringbook"],
    },
}


# --------------------------------------------------------- scoring -------
def load_metrics(path: str) -> tuple[dict, list[str]]:
    """Latest cumulative row per post_id -> {(platform, angle): [imp, eng]}.

    Bad rows are skipped and reported, never fatal: one broken line from the
    Performance Reader must not stop the week's brief.
    """
    warnings: list[str] = []
    stats: dict = {}
    if not path or not os.path.exists(path):
        return stats, [f"no metrics file yet ({C.rel(path) if path else 'none'}): cold start"]
    latest: dict = {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if r.get("schema") != C.METRICS_SCHEMA:
                    raise ValueError(f"schema {r.get('schema')!r}")
                pid, plat, ang = r["post_id"], r["platform"], r["angle"]
                imp, eng = int(r["impressions"]), int(r["engagements"])
                if plat not in C.PLATFORMS or ang not in ANGLES:
                    raise ValueError(f"unknown platform/angle {plat}/{ang}")
                if imp < 0 or eng < 0 or eng > imp:
                    raise ValueError(f"impossible counts imp={imp} eng={eng}")
                at = str(r["measured_at"])
            except (ValueError, KeyError, TypeError) as e:
                warnings.append(f"metrics line {n} skipped: {e}")
                continue
            if pid not in latest or at >= latest[pid][0]:
                latest[pid] = (at, plat, ang, imp, eng)
    for _, plat, ang, imp, eng in latest.values():
        s = stats.setdefault((plat, ang), [0, 0])
        s[0] += imp
        s[1] += eng
    return stats, warnings


def scoreboard(stats: dict) -> dict:
    """Per platform: angle -> posterior mean and counts, for state + Jira."""
    out: dict = {}
    for (plat, ang), (imp, eng) in sorted(stats.items()):
        out.setdefault(plat, {})[ang] = {
            "impressions": imp, "engagements": eng,
            "rate_posterior_mean": round((1 + eng) / (2 + imp), 5)}
    return out


def choose_angle(platform: str, fits: list[str], stats: dict, used: dict,
                 rng: random.Random) -> tuple[str, str]:
    plat_imp = sum(v[0] for (p, _), v in stats.items() if p == platform)
    if plat_imp < MIN_IMPRESSIONS:
        # round-robin: least-used on this platform, then least-used anywhere (so the
        # platforms test different angles in week 1), then library order
        ang = min(fits, key=lambda a: (used.get((platform, a), 0), used.get(("*", a), 0),
                                       list(ANGLES).index(a)))
        return ang, f"cold start ({plat_imp} impressions < {MIN_IMPRESSIONS}): least-tested angle"
    draws = {}
    for a in fits:
        imp, eng = stats.get((platform, a), (0, 0))
        draws[a] = rng.betavariate(1 + eng, 1 + imp - eng)
    ang = max(draws, key=draws.get)
    imp, eng = stats.get((platform, ang), (0, 0))
    return ang, f"Thompson draw {draws[ang]:.4f} (measured {eng}/{imp})"


# ---------------------------------------------------------- planning ------
# ------------------------------------------------------------ niche ------
NICHE_FIELDS = ("aesthetic", "Aesthetic", "place", "subject", "Subject", "niche_keyword",
                "tag0", "tag1", "detail")
WRITER_WORDS = {"{colour}": "colour", "{colours}": "colours", "{colouring}": "colouring",
                "{coloured}": "coloured"}


def niche_values(profile: dict, k: int) -> dict:
    subs = profile.get("subjects") or [profile.get("theme", "this page")]
    sub = subs[k % len(subs)]
    tags = (profile.get("hashtags") or []) + ["coloringbook", "adultcoloring"]
    aest = profile.get("aesthetic") or "cosy"
    return {"aesthetic": aest, "Aesthetic": aest.title(), "place": profile.get("place", "page"),
            "subject": sub[0].lower() + sub[1:] if sub else sub, "Subject": sub,
            "niche_keyword": profile.get("niche_keyword", ""), "tag0": tags[0], "tag1": tags[1]}


def niche_fill(template: str, v: dict) -> str:
    """Fill only the niche fields; the Writer's own fields ({title}, {colour}...) stay."""
    import string
    out = []
    for lit, field, _spec, _conv in string.Formatter().parse(template):
        out.append(lit)
        if field is not None:
            # a niche field with no value (e.g. no page detail) stays visible, so the checks block it
            out.append(str(v[field]) if field in NICHE_FIELDS and field in v else "{" + field + "}")
    return "".join(out)


def rank_hooks(lib: dict, platform: str, profile: dict, nv: dict, own: dict,
               recent: set, k: int) -> list[tuple[tuple, float, list[str]]]:
    """The angle's hooks, best first (AK-55), each as (hook, score, notes).

    Score = rule-based hook strength (g6_creative_intel.hook_score) plus, once our
    own audience is measured, how this hook type did on this platform. A hook used recently on
    this platform (by id, or by its words: AK-131) goes to the back.
    """
    p = (own or {}).get(platform) or {}
    base = p.get("rate") if p and not p.get("cold") else None
    ranked = []
    for j, h in enumerate(lib["hooks"]):
        text = niche_fill(h[2], nv)
        for a, b in WRITER_WORDS.items():
            text = text.replace(a, b)
        sc, notes = I.hook_score(text, profile, platform)
        ht = (p.get("by_hook_type") or {}).get(h[1]) if base else None
        if ht and ht["impressions"] >= 300:
            sc += 0.2 * max(-1.0, min(1.0, ht["rate"] / base - 1))
        # hooks within ~0.15 of each other rotate, so every hook type still gets tested
        used = h[0] in recent or ("{" not in text and hook_key(text) in recent)
        ranked.append(((used, -round(sc / 0.15), (j - k) % len(lib["hooks"])), h, round(sc, 3), notes))
    ranked.sort(key=lambda r: r[0])
    return [(h, sc, notes) for _, h, sc, notes in ranked]


def pick_hook(lib: dict, platform: str, profile: dict, nv: dict, own: dict,
              recent: set, k: int) -> tuple[tuple, float, list[str]]:
    """Best-scoring hook of the angle not used recently on this platform (AK-55)."""
    return rank_hooks(lib, platform, profile, nv, own, recent, k)[0]


def hook_key(text: str) -> str:
    """AK-131: how Creative Intel's novelty check compares hooks (exact words, any case), made
    spelling-blind (the Writer respells UK -> US) and punctuation-blind. Kept in `recent` sets
    beside hook ids, prefixed so the two never collide."""
    t = str(text).lower().replace("colour", "color").replace("cosy", "cozy").replace("cosi", "cozi")
    return "t:" + " ".join(re.findall(r"[a-z0-9']+", t))


def hook_words(template: str, scene: str, concept: dict) -> str:
    """The hook as the Writer will fill it (same fill as g6_content_writer.write_post)."""
    import g6_content_writer as W     # local: the Writer imports nothing from here
    v = {"title": concept.get("title") or "this book", "colour": "colour", "colours": "colours",
         "coloured": "coloured", "colouring": "colouring", "scene": scene, "designs": W.design_count(concept)}
    return W.fill(template, v)


def recent_hooks(root: str, now: dt.datetime | None = None) -> dict:
    """platform -> hook ids AND hook words (hook_key) used in the last 30 days.

    AK-131: the Coordinator ledger has ids only and only for posts it has planned, so it missed
    every draft still waiting (other weeks, replacement slots, the other book); Creative Intel then
    blocked those repeats as "duplicate-looking" and the reviewer rejected them. So every book's
    drafts (posts.json, plus the AI writer's rewrites in revisions.json) count too, by id and words.
    A withdrawn draft never goes out, so it doesn't count."""
    out: dict = {}
    now = now or I.now_utc()
    try:
        rows = I.ledger_history(root, now)
    except Exception:  # noqa: BLE001 - a broken ledger must not stop the brief
        rows = []
    for r in rows:
        if r.get("hook_id"):
            out.setdefault(r.get("platform"), set()).add(r["hook_id"])
    cut = (now - dt.timedelta(days=I.RECENT_DAYS)).date().isoformat()
    out_dir = os.path.join(root, "out")
    for slug in (sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []):
        pdir = os.path.join(out_dir, slug, "marketing", "posts")
        try:
            with open(os.path.join(pdir, "posts.json"), encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        try:
            with open(os.path.join(pdir, "revisions.json"), encoding="utf-8") as f:
                revs = json.load(f)
        except (OSError, ValueError):
            revs = {}
        revs = revs if isinstance(revs, dict) else {}
        for p in (doc.get("posts") if isinstance(doc, dict) else None) or []:
            if (not isinstance(p, dict) or p.get("status") == "withdrawn" or not p.get("platform")
                    or str(p.get("date") or "") < cut):
                continue
            s = out.setdefault(p["platform"], set())
            if p.get("hook_id"):
                s.add(p["hook_id"])
            r = revs.get(p.get("post_id"))
            for h in (p.get("hook"), r.get("hook") if isinstance(r, dict) else None):
                if isinstance(h, str) and h.strip():
                    s.add(hook_key(h))
    return out


def page_subject(asset: dict, concept: dict) -> str | None:
    """The subject of the one page this asset shows, from the concept's page plan (AK-72).

    Matched by words, because design ids are truncated slugs ("004-004-wild-garlic-and-...").
    None when the asset shows several pages or nothing matches well: a hook must never
    describe a different page from the one on screen.
    """
    p = page_entry(asset, concept)
    return I.short_subject(p["subject"].strip().rstrip(".")) if p else None


def page_entry(asset: dict, concept: dict) -> dict | None:
    """The concept's page-plan entry for the one page this asset shows, or None (see page_subject)."""
    ids = asset.get("design_ids") if isinstance(asset, dict) else None
    if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str):
        return None
    want = {t for t in I.tokens(ids[0]) if not t.isdigit() and len(t) > 2}
    best, score = None, 0
    for p in (concept.get("page_plan") or []) if isinstance(concept, dict) else []:
        e = p if isinstance(p, dict) else {"subject": str(p)}
        s = str(e.get("subject", ""))
        n = len(want & set(I.tokens(s)))
        if n > score:
            best, score = e, n
    if not best or score < max(2, len(want) // 2):
        return None
    return {**best, "subject": str(best.get("subject", ""))}


# spot_the_detail: a small thing drawn on the page, from the page's own plan. A detail list on the
# page-plan entry wins; otherwise the secondary part of the subject the art was drawn from ("... flanked
# by climbing roses and a sleeping cat" -> "the sleeping cat"). Never invented: no detail, no angle.
# Split only where the plan adds a thing to the scene; a surface or place ("on a board", "in the
# window", "by the gate") is where something is, not something to find (live re-plan r37, 12 Dec).
DETAIL_SPLIT = re.compile(r",|;|\b(?:with|and|beside|next to|flanked by|among|holding|carrying)\b", re.I)
PLACE_TAIL = re.compile(r"\s+\b(?:on|in|by|under|near|behind|between|onto|into|over|at|from)\b.*$", re.I)
DETAIL_START = re.compile(r"^(?:a|an|the|one|two|three|some|tiny|little|small)\s+", re.I)


def page_detail(asset: dict, concept: dict) -> str | None:
    """'the sleeping cat': a findable detail genuinely on the page this asset shows, or None."""
    p = page_entry(asset, concept)
    if not p:
        return None
    for d in (p["details"] if isinstance(p.get("details"), list) else []):
        d = str(d).strip().rstrip(".")
        if 2 <= len(d.split()) <= 5 and not re.search(r"[{}]", d):
            return DETAIL_START.sub("the ", d, count=1) if DETAIL_START.match(d) else "the " + d
    parts = [x.strip() for x in DETAIL_SPLIT.split(p["subject"].strip().rstrip(".")) if x and x.strip()]
    # the first part is the scene itself; a detail is a later noun phrase that starts like one
    ok = []
    for x in reversed(parts[1:]):
        m = DETAIL_START.match(x)
        if not m or m.group(0).strip().lower() in ("two", "three", "some"):
            continue
        w = PLACE_TAIL.sub("", x[m.end():]).split()   # "an owl on the top shelf" -> "owl"
        while len(w) > 1 and re.search(r"(ing|ed)$", w[-1], re.I):   # "the owl perched" -> "the owl"
            w.pop()
        if 1 <= len(w) <= 4:
            ok.append((m.group(0).strip().lower() == "the", "the " + " ".join(w)))
    # a thing the subject introduces ("a sleeping cat") before a place it names ("the front counter")
    return min(ok, key=lambda t: t[0])[1] if ok else None


def marker_safe(concept: dict) -> tuple[bool, str]:
    """marker_test's claim checked against the book's real spec: single-sided interior and bold lines.

    Single-sided is the same test the factory uses to compose the interior (book_factory.single_sided),
    and the page count must agree (single-sided = every design has a blank back). Bold lines come from
    the style's line weight or the bold_easy angle. Anything missing or contradictory: not used.
    """
    if not isinstance(concept, dict):
        return False, "no concept"
    angle = concept.get("angle") if isinstance(concept.get("angle"), list) else []
    style = concept.get("style") if isinstance(concept.get("style"), dict) else {}
    if not ("single_sided" in angle or "single-sided" in json.dumps(style).lower()):
        return False, "the book's spec does not say single-sided"
    d, f, pc = (concept.get(k) for k in ("design_count", "front_matter_pages", "page_count"))
    if all(isinstance(x, int) and not isinstance(x, bool) for x in (d, f, pc)) and pc < 2 * d + f:
        return False, f"page count {pc} is too low for {d} single-sided designs"
    if not ("bold_easy" in angle or re.search(r"\b(thick|bold)\b", str(style.get("line_weight", "")), re.I)):
        return False, "the book's spec does not say bold lines"
    return True, "single-sided and bold lines in the book's spec"


def format_rules(assets: list[dict], start: dt.date) -> tuple[list[dict], list[dict]]:
    """Assets allowed this week, plus what was left out and why (AK-72)."""
    if start < V3_FROM:
        return assets, []
    keep, skipped = [], []
    retired = dict(RETIRED_TEMPLATES)
    for a in assets:
        why = retired.get(a.get("template"))
        if not why and KENBURNS_NEEDS_COLOUR and a.get("template") == "kenburns" and not a.get("coloured"):
            why = "Ken Burns over an uncoloured page opens on a still, mostly white frame (AK-102)"
        if not why and a.get("type") in PIN_TYPES and start.isoformat() >= AK102_FROM and not look_ok(a):
            why = ("pin drawn before AK-140 (a title band, a table mockup or an airbrushed fill, no marker "
                   "or paper texture): go-live re-makes it as a coloured page")
        if (not why and start.isoformat() >= AK102_FROM and str(a.get("type", "")).startswith("video_")
                and not look_ok(a) and a.get("type") not in MIX_DEFAULTS["realistic_ai_formats"]):
            why = ("rendered before AK-139 (the colour reads as a flat fill, no marker or paper texture): "
                   "go-live re-renders it" if a.get("look") == "ak102/1" and a.get("type") in FILL_TYPES else
                   "rendered before AK-102 (pale fills or a title header): go-live re-renders it in the "
                   "brand look; never posted with a hook added on top")
        if why:
            skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                            "why": "format retired: " + why})
        else:
            keep.append(a)
    return keep, skipped


def posted_assets(root: str) -> dict:
    """platform -> variant ids already planned, queued or posted there (Coordinator ledger).
    A platform treats the same file posted twice as spam, so a new week never plans one again.
    Posts that expired or failed without going out don't count. Unreadable ledger: nothing known."""
    seen: dict = {}
    try:
        with open(os.path.join(root, "data", "g6", "post_ledger.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or not r.get("post_id"):
                    continue
                rec = seen.setdefault(r["post_id"], {})
                rec.update({k: r[k] for k in ("platform", "variant_id") if r.get(k)})
                rec["status"] = r.get("event")
    except OSError:
        return {}
    out: dict = {}
    for rec in seen.values():
        if rec.get("platform") and rec.get("variant_id") and rec.get("status") not in ("expired", "failed"):
            out.setdefault(rec["platform"], set()).add(rec["variant_id"])
    # AK-131: drafts still waiting count too (any book, any week; never a withdrawn one). Creative
    # Intel compares a new draft with every draft in the book's posts.json, so an asset the ledger
    # hasn't seen yet was being planned twice on a platform and the second draft was blocked.
    for f in sorted(glob.glob(os.path.join(root, "out", "*", "marketing", "posts", "posts.json"))):
        try:
            with open(f, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        for p in (doc.get("posts") if isinstance(doc, dict) else None) or []:
            if (isinstance(p, dict) and p.get("platform") and p.get("asset_variant_id")
                    and (p.get("status") != "withdrawn" or p.get("withdrawn_asset_bad"))):   # stuck clip: never again
                out.setdefault(p["platform"], set()).add(p["asset_variant_id"])
    return out


def pages_of(a: dict) -> list[str]:
    """The pages a post features (AK-102). A flip-through showing many pages for a second each
    features none of them; a single-page asset features its page. Kept posts carry only the
    variant id (slug:type:template:design:hash), so the page is read from there."""
    ids = a.get("design_ids") if isinstance(a, dict) else None
    if isinstance(ids, list):
        return [str(i) for i in ids] if 0 < len(ids) <= 2 else []
    parts = str((a or {}).get("asset_variant_id") or (a or {}).get("variant_id") or "").split(":")
    return [parts[3]] if len(parts) >= 5 and parts[3] else []


def _page_ok(a: dict, page_n: dict) -> bool:
    return all(page_n.get(p, 0) < MAX_POSTS_PER_PAGE for p in pages_of(a))


def _iso(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(v))
    except ValueError:
        return None


def mix_rules(root: str | None = None, now: dt.datetime | None = None) -> dict:
    """the owner's mix and season rules, from the Growth Lead's review (AK-91).

    Reads data/growth/review.json: playbook.max_format_share, realistic_ai_formats,
    posts_per_week, season_lead_days, and seasons. A missing, damaged or wrongly typed value
    falls back to MIX_DEFAULTS and the brief's notes say so. Seasons come from the Growth
    Lead's own code when the review has none."""
    rules = json.loads(json.dumps(MIX_DEFAULTS))
    notes: list[str] = []
    rev = None
    path = os.path.join(root, "data", "growth", "review.json") if root else None
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                rev = json.load(f)
        except (OSError, ValueError):
            notes.append("data/growth/review.json unreadable: built-in rules used")
    elif path:
        notes.append("no data/growth/review.json yet: built-in rules used")
    pb = rev.get("playbook") if isinstance(rev, dict) else None
    if isinstance(pb, dict):
        v = pb.get("max_format_share")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0.1 <= v <= 1:
            rules["max_format_share"] = float(v)
        elif v is not None:
            notes.append("playbook.max_format_share ignored (not a share between 0.1 and 1)")
        v = pb.get("realistic_ai_formats")
        if isinstance(v, list) and all(isinstance(x, str) for x in v):
            # the file can add formats, never remove the owner's own rule
            rules["realistic_ai_formats"] = sorted(set(v) | set(MIX_DEFAULTS["realistic_ai_formats"]))
        elif v is not None:
            notes.append("playbook.realistic_ai_formats ignored (not a list of names)")
        v = pb.get("posts_per_week")
        if isinstance(v, dict):
            for plat, band in v.items():
                if (plat in rules["posts_per_week"] and isinstance(band, list) and len(band) == 2
                        and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in band)):
                    rules["posts_per_week"][plat] = band
        v = pb.get("season_lead_days")
        if isinstance(v, int) and not isinstance(v, bool) and 7 <= v <= 120:
            rules["season_lead_days"] = v
    elif isinstance(rev, dict) or rev is not None:
        notes.append("review.json has no playbook: built-in rules used")
    seasons = rev.get("seasons") if isinstance(rev, dict) else None
    good = [x for x in (seasons if isinstance(seasons, list) else [])
            if isinstance(x, dict) and isinstance(x.get("season"), str) and _iso(x.get("date"))]
    if not good:
        try:
            import g7_growth_lead as G7
            good = G7.seasons(now or dt.datetime.now(dt.timezone.utc),
                              {"season_lead_days": rules["season_lead_days"]})
        except Exception as e:  # noqa: BLE001 - seasons must never stop the brief
            notes.append(f"seasons unavailable: {type(e).__name__}")
            good = []
    rules["seasons"] = good
    rules["notes"] = notes
    return rules


def seasons_for_week(seasons: list, start: dt.date, lead_days: int) -> tuple[list[dict], list[dict]]:
    """(in their window during this week, the next ones to plan). A season's window opens
    lead_days before the day and closes on the day. Past dates roll on to next year."""
    now_in, ahead = [], []
    end = start + dt.timedelta(days=6)
    for s in seasons or []:
        day = _iso(s.get("date")) if isinstance(s, dict) else None
        if not day or not isinstance(s.get("season"), str):
            continue
        while day < start:
            try:
                day = day.replace(year=day.year + 1)
            except ValueError:          # 29 Feb
                day = day.replace(year=day.year + 1, day=28)
        open_from = day - dt.timedelta(days=lead_days)
        rec = {"season": s["season"], "date": day.isoformat(), "plan_from": open_from.isoformat(),
               "gift": s["season"] in GIFT_SEASONS}
        (now_in if open_from <= end else ahead).append(rec)
    return sorted(now_in, key=lambda r: r["date"]), sorted(ahead, key=lambda r: r["plan_from"])[:3]


def plan_slots(assets: list[dict], start: dt.date, rules: dict | None = None,
               kept: list[dict] | None = None, posted: dict | None = None,
               earliest: dt.date | None = None, want: list[dict] | None = None,
               report: dict | None = None) -> list[dict]:
    """A draft week. The Coordinator owns real timing; this is only a default.

    Weeks before AK-72: every distinct asset once per platform (never the same asset twice on
    one platform: AK-15 spam rule), exactly as approved.
    AK-72 weeks on (AK-91): realistic-looking AI formats are never planned; each platform stays
    inside its evidence band (Buffer: 2-5 a week on short video); formats are taken in turn,
    rarest first, so the week is varied; no format may be more than max_format_share of the week.
    An asset left out for the cap is not wasted: it is not recorded as posted, so a later week
    takes it. kept: posts already in this week (re-planning): they count towards every limit.
    earliest: no new post before this day (re-planning a week that has already started).
    A kept post marked "week": false is from another week: it only stops its asset being planned
    again on that platform (AK-91 follow-up: no duplicate file on a platform), it isn't counted.
    want (AK-91 follow-up): fill exactly these {platform, date} slots instead of the bands, one
    asset each, so a withdrawn post's day keeps a post. Per slot: the rarest format that keeps
    the week inside the cap; if none does, the rarest format anyway (spread, never stack) and
    the brief's mix says why. A slot with no unused asset goes to report["unfilled"] with why.
    """
    v3 = start >= V3_FROM or want is not None     # a replacement always follows the current rules
    if v3:      # AK-72: the stronger new formats lead the week; older styles follow
        rank = {t: i for i, t in enumerate(LEAD_TEMPLATES)}
        assets = sorted(assets, key=lambda a: rank.get(a.get("template"), len(rank)))   # stable
    pins = [a for a in assets if a["type"] == "pinterest_pin"]
    vids = [a for a in assets if a["type"].startswith("video_")]

    def fit(v: dict, plat: str) -> bool:
        return not v3 or plat in PLATFORM_FIT.get(v.get("template"), {plat})

    queues = {"pinterest": pins + [v for v in vids if "pinterest" in v.get("platforms", [])]}
    for plat in ("tiktok", "instagram", "youtube_shorts"):
        key = "instagram_reels" if plat == "instagram" else plat
        queues[plat] = [v for v in vids if key in v.get("platforms", []) and fit(v, plat)]
    if not v3:
        slots = [{"platform": "pinterest", "asset": a, "day": i % 7} for i, a in enumerate(queues["pinterest"])]
        for plat in ("tiktok", "instagram", "youtube_shorts"):
            slots += [{"platform": plat, "asset": v, "day": (i * 2) % 7} for i, v in enumerate(queues[plat])]
        for s in slots:
            s["date"] = (start + dt.timedelta(days=s["day"])).isoformat()
        return sorted(slots, key=lambda s: (s["date"], s["platform"]))

    rules = rules or MIX_DEFAULTS
    banned = set(rules["realistic_ai_formats"])
    cap = float(rules["max_format_share"])
    kept = [k for k in (kept or []) if isinstance(k, dict) and k.get("platform") in queues]
    inweek = [k for k in kept if k.get("week", True) is not False]
    count: dict = {}
    per_plat: dict = {}
    days: dict = {}
    page_n: dict = {}
    for k in inweek:
        for p in pages_of(k):
            page_n[p] = page_n.get(p, 0) + 1
        count[k.get("asset_type")] = count.get(k.get("asset_type"), 0) + 1
        per_plat[k["platform"]] = per_plat.get(k["platform"], 0) + 1
        d = _iso(k.get("date"))
        if d:
            days.setdefault(k["platform"], []).append((d - start).days)
    taken = {(k["platform"], k.get("asset_variant_id")) for k in kept}
    taken |= {(plat, v) for plat, vs in (posted or {}).items() for v in vs}
    for plat in queues:
        queues[plat] = [a for a in queues[plat] if a["type"] not in banned
                        and (plat, a["variant_id"]) not in taken]
    top = {p: int(b[1]) for p, b in rules["posts_per_week"].items()}
    lead = {t: i for i, t in enumerate(LEAD_TEMPLATES)}
    if want is not None:
        floor = {p: int(b[0]) for p, b in rules["posts_per_week"].items()}
        return _fill_slots(want, queues, count, lead, cap, len(inweek), start,
                           report if report is not None else {}, per_plat, floor, page_n)
    chosen: list[dict] = []
    moved = True
    while moved:                      # one post per platform per round, rarest format first
        moved = False
        for plat in ("tiktok", "instagram", "youtube_shorts", "pinterest"):
            if per_plat.get(plat, 0) >= top.get(plat, 99) or not queues[plat]:
                continue
            ok = [x for x in queues[plat] if _page_ok(x, page_n)]     # AK-102: <= 2 posts per page
            if not ok:
                continue
            if per_plat.get(plat, 0) == 0:     # AK-72: each platform's week opens with a lead format
                a = min(ok, key=lambda x: (lead.get(x.get("template"), len(lead)),
                                                     count.get(x["type"], 0)))
            else:                               # then the rarest format so far
                a = min(ok, key=lambda x: (count.get(x["type"], 0),
                                                     lead.get(x.get("template"), len(lead))))
            queues[plat].remove(a)
            for p in pages_of(a):
                page_n[p] = page_n.get(p, 0) + 1
            chosen.append({"platform": plat, "asset": a})
            count[a["type"]] = count.get(a["type"], 0) + 1
            per_plat[plat] = per_plat.get(plat, 0) + 1
            moved = True
    # the cap: drop the dominant format's picks until it fits, or nothing new of it is left
    while chosen:
        total = len(kept) + len(chosen)
        fmt, n = max(count.items(), key=lambda kv: kv[1])
        if n / total <= cap + 1e-9:
            break
        mine = [c for c in chosen if c["asset"]["type"] == fmt]
        if not mine:
            break
        floor = {p: int(b[0]) for p, b in rules["posts_per_week"].items()}
        mine = [c for c in mine if per_plat.get(c["platform"], 0) > floor.get(c["platform"], 0)]
        if not mine:      # posting at all beats a perfect mix: never below a platform's minimum
            break
        drop = max(reversed(mine), key=lambda c: per_plat.get(c["platform"], 0))   # busiest platform
        chosen.remove(drop)
        count[fmt] -= 1
        per_plat[drop["platform"]] -= 1
    first = max(0, (earliest - start).days) if earliest else 0
    if first > 6:
        return []
    for c in chosen:                  # least-busy day on that platform, earliest first
        used = days.setdefault(c["platform"], [])
        day = min(range(first, 7), key=lambda d: (used.count(d), d))
        used.append(day)
        c["day"] = day
        c["date"] = (start + dt.timedelta(days=day)).isoformat()
    return sorted(chosen, key=lambda s: (s["date"], s["platform"]))


def _fill_slots(want: list, queues: dict, count: dict, lead: dict, cap: float, n_kept: int,
                start: dt.date, report: dict, per_plat: dict | None = None,
                floor: dict | None = None, page_n: dict | None = None) -> list[dict]:
    """plan_slots(want=...): one asset per requested slot, rarest format first. Then the cap:
    the dominant format's new picks are dropped (latest day first) until the week fits, but never
    below a platform's weekly minimum (posting at all beats a perfect mix); each dropped slot
    is reported with the reason."""
    per_plat = dict(per_plat or {})
    floor = floor or {}
    page_n = dict(page_n or {})
    unfilled = report.setdefault("unfilled", [])
    ok = [w for w in want if isinstance(w, dict) and w.get("platform") in queues and _iso(w.get("date"))]
    for w in want:
        if w not in ok:
            unfilled.append({"platform": (w or {}).get("platform") if isinstance(w, dict) else None,
                             "date": (w or {}).get("date") if isinstance(w, dict) else None,
                             "why": "not a known platform and date"})
    total = n_kept + sum(1 for w in ok if queues[w["platform"]])
    chosen = []
    for w in sorted(ok, key=lambda w: (str(w["date"]), w["platform"])):
        plat, d = w["platform"], _iso(w["date"])
        q = [a for a in queues[plat] if _page_ok(a, page_n)]
        if not q:
            unfilled.append({"platform": plat, "date": d.isoformat(),
                             "why": f"no {plat.replace('_', ' ')} asset left that isn't already planned or "
                                    "posted there (the same file twice reads as spam)"})
            continue
        fits = [a for a in q if count.get(a["type"], 0) + 1 <= cap * total + 1e-9]
        a = min(fits or q, key=lambda x: (count.get(x["type"], 0), lead.get(x.get("template"), len(lead))))
        queues[plat].remove(a)
        for p in pages_of(a):
            page_n[p] = page_n.get(p, 0) + 1
        count[a["type"]] = count.get(a["type"], 0) + 1
        per_plat[plat] = per_plat.get(plat, 0) + 1
        chosen.append({"platform": plat, "asset": a, "day": (d - start).days, "date": d.isoformat()})
    # AK-180 loop owner, rule post_daily: a requested slot is a day that would otherwise lose its post, so the
    # cap only picks between formats above; it never drops a filled slot (the week's mix reports the overage).
    import g6_loop_owner as LO
    while chosen and LO.cap_may_empty_slot():
        n = n_kept + len(chosen)
        fmt, k = max(count.items(), key=lambda kv: kv[1])
        if k / n <= cap + 1e-9:
            break
        mine = [c for c in chosen if c["asset"]["type"] == fmt
                and per_plat.get(c["platform"], 0) > floor.get(c["platform"], 0)]
        if not mine:
            break
        drop = max(mine, key=lambda c: (c["date"], per_plat.get(c["platform"], 0)))
        chosen.remove(drop)
        count[fmt] -= 1
        per_plat[drop["platform"]] -= 1
        unfilled.append({"platform": drop["platform"], "date": drop["date"],
                         "why": f"a {fmt.replace('_', ' ')} here would push it over {round(100 * cap)}% of the "
                                f"week, and no unused asset in another format fits {drop['platform'].replace('_', ' ')}"})
    return sorted(chosen, key=lambda s: (s["date"], s["platform"]))


def week_mix(slots: list[dict], kept: list[dict], cap: float) -> dict:
    """What the week will look like by format, for the brief and the Growth Lead."""
    fm: dict = {}
    for t in [s["asset_type"] for s in slots] + [k.get("asset_type") for k in kept]:
        fm[t] = fm.get(t, 0) + 1
    total = sum(fm.values())
    top = max(fm.items(), key=lambda kv: kv[1]) if fm else (None, 0)
    share = round(top[1] / total, 3) if total else 0.0
    ok = bool(total) and share <= cap + 1e-9
    return {"posts": total, "formats": dict(sorted(fm.items(), key=lambda kv: -kv[1])),
            "top_format": top[0], "top_share": share, "cap": cap, "ok": ok,
            "why": "" if ok else ("no posts planned" if not total else
                                  f"{top[0]} is {round(100 * share)}% of the week and no other format is "
                                  "left to balance it: the book needs assets in more formats")}


def validate_manifest(m) -> list[str]:
    errs = []
    if not isinstance(m, dict):
        return ["manifest is not a JSON object"]
    if not isinstance(m.get("book"), dict) or not m["book"].get("slug"):
        errs.append("manifest.book.slug missing")
    assets = m.get("assets")
    if not isinstance(assets, list) or not assets:
        errs.append("manifest.assets missing or empty")
        return errs
    for i, a in enumerate(assets):
        if not isinstance(a, dict):
            errs.append(f"asset {i} is not an object")
            continue
        for k in ("variant_id", "type", "template", "platforms"):
            if not a.get(k):
                errs.append(f"asset {i} missing {k}")
    vids = [a.get("variant_id") for a in assets if isinstance(a, dict)]
    if len(vids) != len(set(vids)):
        errs.append("duplicate variant_id in manifest")
    return errs


def build_brief(manifest: dict, concept: dict, start: dt.date, stats: dict,
                seed: int, intel: dict | None = None, recent: dict | None = None,
                posted: dict | None = None, rules: dict | None = None,
                kept: list[dict] | None = None, tag: str = "", earliest: dt.date | None = None,
                want: list[dict] | None = None, base: str | None = None, scout: dict | None = None) -> dict:
    rng = random.Random(seed)
    profile = (intel or {}).get("niche") or I.niche_profile(concept)
    own = (intel or {}).get("own") or {}
    recent = recent or {}
    used_hooks: dict = {}
    # AK-55: a moment peaking within 30 days (from the intel calendar) colours the seasonal scene
    soon = [m for m in (intel or {}).get("moments", []) if m.get("days_to_peak", 99) <= 30]
    moment = soon[0]["moment"] if soon else None
    used: dict = {}
    season = C.season_for(start.isoformat())
    out = []
    last_angle: dict = {}
    assets, skipped = format_rules(manifest["assets"], start if want is None else max(start, V3_FROM))
    v3 = start >= V3_FROM or want is not None     # AK-91: replacements follow the current rules
    rules = rules or {**MIX_DEFAULTS, "seasons": [], "notes": []}
    kept = [k for k in (kept or []) if isinstance(k, dict) and k.get("platform") in C.PLATFORMS]
    if v3:   # AK-91: realistic-looking AI video is never planned (the owner, 14 Nov)
        for a in assets:
            if a.get("type") in rules["realistic_ai_formats"]:
                skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                                "why": "realistic-looking AI video: the owner's rule is that real-looking "
                                       "content must never look AI"})
    in_window, ahead = seasons_for_week(rules.get("seasons"), start, rules["season_lead_days"]) if v3 else ([], [])
    gift_now = any(x["gift"] for x in in_window)
    per_plat_n: dict = {}
    if v3 and posted:   # an asset already out on a platform is never planned there again
        for plat, vs in posted.items():
            for a in assets:
                if a.get("variant_id") in vs:
                    skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                                    "platform": plat, "why": f"already posted or queued on {plat}"})
    if v3:   # a format no angle knows is left out before planning, so it takes no room in the mix
        known = set().union(*(v["fits"] for v in ANGLES.values()))
        for a in assets:
            if a.get("template") not in known and a.get("type") not in rules["realistic_ai_formats"]:
                skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                                "why": "no angle in the library fits this format"})
        assets = [a for a in assets if a.get("template") in known]
    if want is not None and base:   # a replacement must point at a file that is really there
        missing = [a for a in assets if not os.path.isfile(os.path.join(base, str(a.get("path") or "")))]
        for a in missing:
            skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                            "why": f"asset file missing: {a.get('path')}"})
        assets = [a for a in assets if a not in missing]
    fill: dict = {}
    planned = plan_slots(assets, start, rules, kept, posted if v3 else None, earliest,
                         want=want, report=fill)
    kept = [k for k in kept if k.get("week", True) is not False]     # mix: this week's posts only
    marker_ok, marker_why = marker_safe(concept)                     # AK-208: marker_test's claim, checked
    kept_angles: dict = {}                                           # AK-208: caps count kept posts too
    for k_ in kept:
        kept_angles[(k_.get("platform"), k_.get("angle"))] = kept_angles.get((k_.get("platform"), k_.get("angle")), 0) + 1
    for n, s in enumerate(planned):
        a, plat = s["asset"], s["platform"]
        subject = page_subject(a, concept) if v3 else None
        detail = page_detail(a, concept) if v3 else None       # AK-208: spot_the_detail needs one
        fits = [k for k, v in ANGLES.items() if a["template"] in v["fits"]
                and (subject or not v.get("needs_page_subject"))
                and (detail or not v.get("needs_page_detail"))
                and (marker_ok or not v.get("needs_single_sided"))]
        # AK-208: a capped angle at its weekly ceiling on this platform gives way to the others
        capped = [k for k in fits if k in ANGLE_WEEKLY_CAP
                  and used.get((plat, k), 0) + kept_angles.get((plat, k), 0) >= ANGLE_WEEKLY_CAP[k]]
        fits = [k for k in fits if k not in capped] or fits
        if not v3:   # the approved week keeps the library it was planned with
            fits = [k for k in fits if k not in V3_ANGLES]
        if not fits:   # a template no angle knows: leave it out and say so (once), never crash
            if a.get("variant_id") not in {x.get("asset_variant_id") for x in skipped}:
                skipped.append({"asset_variant_id": a.get("variant_id"), "template": a.get("template"),
                                "why": "no angle in the library fits this format"})
            continue
        # gift angle only in gifting season (Nov-Dec, or a gift season's window); avoid same angle twice running
        if start.month not in (11, 12) and not gift_now:
            fits = [k for k in fits if k != "gift_idea"] or fits
        if v3 and plat == "pinterest" and a["type"].startswith("video_"):   # AK-102: video pins: no link,
            fits = [k for k in fits if k != "gift_idea"]             # so a gift pin is a picture pin
            if not fits:
                continue
        if last_angle.get(plat) in fits and len(fits) > 1:
            fits.remove(last_angle[plat])
        # AK-91: in a season's 45-day window, every SEASON_EVERY-th post on a platform is about it
        topic = None
        per_plat_n[plat] = per_plat_n.get(plat, 0) + 1
        if in_window and per_plat_n[plat] % SEASON_EVERY == 1:
            topic = in_window[0]
            want = ("gift_idea", "cosy_season") if topic["gift"] else ("cosy_season",)
            pick = [k for k in want if k in fits]
            if pick:
                fits = pick[:1]
        elif v3 and "analogue_escape" in fits and per_plat_n[plat] % ANALOGUE_EVERY == 2:
            fits = ["analogue_escape"]      # AK-131: the planned angle, the 2nd post of every 4 per platform
        elif v3 and per_plat_n[plat] % TRIAL_EVERY == 0:
            trial = [k for k in fits if k in ANGLE_WEEKLY_CAP and k not in capped
                     and stats.get((plat, k), (0, 0))[0] < TRIAL_IMPRESSIONS]
            if trial:   # AK-208: the least-tried new angle gets this slot (this week, recent posts, measured)
                fits = [min(trial, key=lambda t: (
                    used.get((plat, t), 0),
                    any(h[0] in recent.get(plat, set()) for h in ANGLES[t]["hooks"]),
                    stats.get((plat, t), (0, 0))[0], used.get(("*", t), 0), list(ANGLES).index(t)))]
        ang, why = choose_angle(plat, fits, stats, used, rng)
        if ang in ANGLE_WEEKLY_CAP and fits == [ang]:
            why = (f"trial turn (AK-208): a new angle, under {TRIAL_IMPRESSIONS} impressions on {plat}, "
                   f"at most {ANGLE_WEEKLY_CAP[ang]} a week; " + why)
        if ang == "analogue_escape" and fits == ["analogue_escape"]:
            why = f"planned angle (AK-131): every {ANALOGUE_EVERY} posts on a platform, one is analogue escape; " + why
        if topic and ang in ("gift_idea", "cosy_season"):
            why = f"season: {topic['season']} on {topic['date']} (planned from {topic['plan_from']}); " + why
        else:
            topic = None
        used[(plat, ang)] = used.get((plat, ang), 0) + 1
        used[("*", ang)] = used.get(("*", ang), 0) + 1
        last_angle[plat] = ang
        lib = ANGLES[ang]
        k = used[("*", ang)] - 1          # rotate hooks across platforms too
        nv = niche_values(profile, n)
        if subject:   # the hook talks about the page on screen, not a random one
            nv.update(Subject=subject, subject=subject[0].lower() + subject[1:])
        if detail:
            nv["detail"] = detail
        seen = recent.get(plat, set()) | used_hooks.get(plat, set())
        scenes = SEASON_SCENES[season]
        tail = (f" before {SEASON_WORDS.get(topic['season'], topic['season'])}" if topic
                else f" before {moment}" if moment else "")
        # AK-131: hook and scene together, so the words the Writer will write are new on this
        # platform (Creative Intel blocks a repeated hook, and replacement runs restart k at 0, which
        # gave one Instagram hook five times). Best-ranked hook first; a {scene} hook tries each scene.
        pick = None
        ranked = rank_hooks(lib, plat, profile, nv, own, seen, k)
        for h, sc_, notes_ in ranked:
            tmpl = niche_fill(h[2], nv)
            for off in range(len(scenes) if "{scene}" in tmpl else 1):
                scene_ = scenes[(k + off) % len(scenes)] + tail
                if hook_key(hook_words(tmpl, scene_, concept)) not in seen:
                    pick = (h, sc_, notes_, scene_)
                    break
            if pick:
                break
        if pick is None:       # every hook of this angle is recent: keep the best, the checks will say so
            h, sc_, notes_ = ranked[0]
            pick = (h, sc_, notes_ + ["every hook of this angle was used on this platform in the last "
                                      f"{I.RECENT_DAYS} days"], scenes[k % len(scenes)] + tail)
        (hook_id, hook_type, hook), hook_pre, hook_notes, scene = pick
        used_hooks.setdefault(plat, set()).update(
            {hook_id, hook_key(hook_words(niche_fill(hook, nv), scene, concept))})
        # AK-100: a trend from outside backs this angle, format or hook (None without a fresh digest)
        control = bool(scout) and per_plat_n[plat] % TS.CONTROL_EVERY == 0   # the baseline that it's measured against
        tr = TS.trend_for_slot(scout, ang, hook_type, a["template"], plat) if scout and not control else None
        out.append({
            "slot_id": f"{manifest['book']['slug']}:{plat}:{s['date']}:{tag}{n:02d}",
            "date": s["date"], "platform": plat,
            "asset_variant_id": a["variant_id"], "asset_type": a["type"],
            "asset_template": a["template"], "page_subject": subject,
            "page_detail": detail if ang == "spot_the_detail" else None,
            "angle": ang, "angle_version": LIBRARY_VERSION, "hook_id": hook_id,
            "hook_type": hook_type, "hook_template": niche_fill(hook, nv),
            "hook_prescore": hook_pre, "hook_notes": hook_notes,
            "body_template": niche_fill(lib["bodies"][k % len(lib["bodies"])], nv),
            # AK-131: the angle's other body lines, for the Writer when the first wording repeats a post
            "body_alternates": [niche_fill(lib["bodies"][(k + j) % len(lib["bodies"])], nv)
                                for j in range(1, len(lib["bodies"]))],
            "season": season,
            "scene": scene,
            "season_topic": topic["season"] if topic else None,
            "pin_keyword": niche_fill(lib["pin_keywords"][k % len(lib["pin_keywords"])], nv),
            "trend_phrases": TS.ranked_phrases(scout) if tr else [],      # AK-100: plain phrases ranked this week
            "trend": tr["label"] if tr else None, "trend_source": tr, "trend_control": control,
            "board": niche_fill(lib["board"], nv),
            "hashtags": [niche_fill(t, nv) for t in lib["hashtags"]] + TS.trend_hashtags(tr),
            "why": why,
        })
    return {"schema": C.BRIEF_SCHEMA, "generated_at": C.now_iso(),
            "book_id": concept.get("concept_id") or manifest["book"]["slug"],
            "book_slug": manifest["book"]["slug"],
            "angle_library_version": LIBRARY_VERSION,
            "start": start.isoformat(), "season": season, "slots": out,
            "skipped_assets": skipped,
            "format_rules": ("AK-91: no realistic-looking AI video; no format above "
                             f"{round(100 * rules['max_format_share'])}% of the week; platforms inside "
                             "their weekly bands; one format per platform fit (AK-72)"
                             if v3 else "pre-AK-72 week: planned with the original rules"),
            "mix": week_mix(out, kept, rules["max_format_share"]) if v3 else None,
            "kept_posts": len(kept),
            "requested_slots": len(want) if want is not None else None,
            "unfilled": fill.get("unfilled", []),
            "seasons": {"in_window": in_window, "next": ahead,
                        "lead_days": rules["season_lead_days"]} if v3 else None,
            "rules_notes": rules.get("notes", []),
            "marker_test": {"allowed": marker_ok, "why": marker_why},    # AK-208: the spec check, shown
            "niche": {k: profile.get(k) for k in ("aesthetic", "place", "niche_keyword", "hashtags")},
            "intel": {"used": bool(intel), "generated_at": (intel or {}).get("generated_at"),
                      "honesty": (intel or {}).get("honesty", "no intel file: niche from concept only")},
            "trend_scout": {"used": bool(scout), "pulled_at": (scout or {}).get("pulled_at"),
                            "posts_with_trend": sum(1 for s in out if s.get("trend"))}}


CLIP_DROP = os.path.join("data", "inbox", "clips")   # where the owner's own clips go (AK-72)


def needs() -> list[dict]:
    """AK-72: three cards, none of them blocking. Posting carries on without any of them.

    Prices were read on 2026-11-12 (docs/research/ak-72-marketing-rethink.md), USD at 1.39.
    Nothing is bought here: a yes only lets the AI-video slice (S5) start.
    """
    return [{
        # the owner said yes to the test on 13 Nov. This card is the one step only she can do: pay.
        "id": "g6_creative_director-ak72-ai-hands-pay",
        "what": "Load about US$10 (about CAD 14) of prepaid credit at fal.ai for the AI-hands video "
                "test you said yes to. Never more than US$18 (CAD 25)",
        "where": "1) Go to fal.ai and click Sign up (use the brand Gmail). "
                 "2) Open fal.ai/dashboard/billing and click Add credits. "
                 "3) Choose the smallest amount offered; it should be US$10. If the smallest is more "
                 "than US$18, stop and tell me instead. Pay with your own card. "
                 "4) If you see 'auto top-up' or 'auto recharge', leave it OFF. "
                 "5) Open fal.ai/dashboard/keys, click Create key, name it kdp, and copy the key. "
                 "6) On the laptop open the file kdp-business\\.env in Notepad, add a new line "
                 "FAL_KEY= followed by the key, and save. Never paste the key or your card into chat.",
        "why": "fal.ai runs Kling, the AI video tool that can start on our real blank page and end on "
               "our real coloured page. It is prepaid: it can only spend what you load, so the test "
               "cannot go over. A 5-second clip costs about US$0.56 (CAD 0.78). US$10 covers about "
               "17 clips; the test needs 8 to 10. Credit you don't use stays for a year. It does not renew.",
        "when": "any time; I run the test the same day and show you the cost before each clip",
        "effort": "10 min", "blocks": [], "ticket": "AK-72", "kind": "money",
        "task": "ak72-marketing-rethink", "check": {"env": ["FAL_KEY"]},
    }, {
        "id": "g6_creative_director-ak72-elevenlabs",
        "what": "Optional, yes or no: ElevenLabs Starter, about CAD 8.34 a month (US$6), for more "
                "varied pencil and marker sounds and a licensed voice",
        "where": "Answer on this card",
        "why": "Free sounds come first and may be enough. This only adds variety. A voice made "
               "this way would be labelled as AI. It can be cancelled any month.",
        "when": "no rush; best decided after two weeks of the new videos",
        "effort": "1 min", "blocks": [], "ticket": "AK-72", "kind": "money",
        "task": "ak72-marketing-rethink", "check": {"manual": True},
    }, {
        "id": "g6_creative_director-ak72-author-copy-clip",
        "what": "Optional, no pressure: a 30-second phone video of your printed copy of the book. "
                "Hands only, no face, no talking needed",
        "where": "1) Put the book on a table near a window in daylight. "
                 "2) Hold the phone upright (tall, not sideways) about 30 cm above it. "
                 "3) Press record, then slowly flip through 6 to 8 pages, about 3 seconds a page. "
                 "4) If you like, colour one small area with a pencil for the last 10 seconds. "
                 "5) Email the video to yourself or save it to Google Drive, then on the laptop "
                 f"save it into the folder kdp-business\\{CLIP_DROP}",
        "why": "A real book in real hands is the most trusted colouring video there is, and it "
               "answers 'is this book any good?' better than anything we can render. One clip "
               "gives us several posts and the Amazon listing video.",
        "when": "whenever your author copy arrives; skip it if you'd rather not",
        "effort": "5 min", "blocks": [], "ticket": "AK-72", "kind": "info",
        "task": "ak72-marketing-rethink", "check": {"glob": CLIP_DROP.replace(os.sep, "/") + "/*.*"},
    }, {
        "id": "g6_creative_director-ak72-bio-links",
        "what": "Check that your Instagram, TikTok and YouTube profiles each have our website as their link",
        "where": "The link to paste is https://www.kettleandcrayon.com  "
                 "Instagram: Profile, Edit profile, Links, Add external link. "
                 "TikTok: Profile, Edit profile, Website (business accounts). "
                 "YouTube: studio.youtube.com, Customization, Basic info, Links.",
        "why": "Posts on these three can't carry a clickable link, so they say 'link in bio'. If the "
               "profile has no link, people who want the book have nowhere to tap. The website's "
               "book page has the Amazon button, which is where they buy.",
        "when": "today if you can: posts are already going out",
        "effort": "3 min", "blocks": [], "ticket": "AK-72", "kind": "account",
        "task": "ak72-marketing-rethink", "check": {"manual": True},
    }, {
        "id": "g6_creative_director-ak72-new-address-profiles",
        "what": "Replace the old website address (kettleandcrayon.workers.dev) with www.kettleandcrayon.com "
                "on your Pinterest and YouTube profiles",
        "where": "The new texts are in the file kdp-business/examples/brand/bios.md (copy and paste). "
                 "Pinterest (desktop): Settings, Edit profile: paste the new About text and set Website to "
                 "https://www.kettleandcrayon.com. Then Settings, Claimed accounts, Websites, Claim: enter "
                 "www.kettleandcrayon.com and press Verify (the site already carries your tag). "
                 "YouTube: studio.youtube.com, Customization: paste the new Description, set the link to "
                 "https://www.kettleandcrayon.com, and upload the new banner "
                 "kdp-business/examples/brand/youtube-banner-2560x1440.png.",
        "why": "The website moved to its own address. The old one still opens, but the profiles should show "
               "the real one. Claiming the new address on Pinterest may also be why Pinterest refuses our "
               "video pins when they carry a link; that is a guess I can only test after you claim it.",
        "when": "this week", "effort": "10 min", "blocks": [], "ticket": "AK-72", "kind": "account",
        "task": "ak72-marketing-rethink", "check": {"manual": True},
    }, {
        "id": "g6_creative_director-ak72-free-page",
        "what": "For your OK: I picked the gingerbread cottage page as the free printable on our "
                "website. Nothing to do if that's fine. To change it, answer 'swap to <page>'; "
                "to drop the idea, answer 'no'",
        "where": "Answer on this card",
        "why": "On Pinterest, people search for free coloring pages far more than for books. A free "
               "page brings them to our site, and the page there points to the book. I chose the "
               "gingerbread cottage because it is in season now, it is one clear thing everyone "
               "knows, and it is the page in our new video. One page out of 52; no sign-up.",
        "when": "before the next website update, which is when it would go public",
        "effort": "1 min", "blocks": [], "ticket": "AK-72", "kind": "decision",
        "task": "ak72-marketing-rethink", "check": {"manual": True},
    }]


def _retired_needs() -> list[dict]:
    return [{
        "id": "g6_creative_director-real-hands-clip",
        "what": "Optional: film 15 seconds of your own hands colouring one page (phone, top-down)",
        "where": "your phone, then drop the clip in the shared folder",
        "why": "Real hands colouring is the best-evidenced format (AK-15); without one clip "
               "the 'real hands' angle can't be tested against our synthetic time-lapses",
        "when": "before marketing week 2", "effort": "15 min",
        "blocks": [], "ticket": "AK-36", "kind": "decision"}]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--concept", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--start", default=None, help="first day, YYYY-MM-DD (default tomorrow)")
    ap.add_argument("--metrics", default=C.DEFAULT_METRICS)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--intel", default=None, help="g6.creative_intel/v1 file (AK-55)")
    ap.add_argument("--root", default=C.REPO, help="repo root for the post ledger")
    ap.add_argument("--state-dir", default=os.path.join(C.REPO, "data", "state"))
    ap.add_argument("--needs-dir", default=os.path.join(C.REPO, "data", "needs"))
    ap.add_argument("--honesty", default="simulated", choices=["live", "simulated"])
    ap.add_argument("--keep", default=None,
                    help="AK-91 re-plan: JSON list of posts already in this week "
                         "({platform, asset_variant_id, asset_type, date}); they count towards the mix")
    ap.add_argument("--tag", default="", help="slot-id prefix for a re-plan, so ids never collide")
    ap.add_argument("--from-date", default=None, help="re-plan: no new post before this day (YYYY-MM-DD)")
    ap.add_argument("--slots", default=None,
                    help="AK-91 re-plan: JSON list of {platform, date} slots to fill, one post each")
    a = ap.parse_args(argv)

    state = {"agent_id": AGENT_ID, "name": "Creative Director", "group": "G6", "kind": "AI", "ai": False, "ai_what": "code (rules): templates, no AI model",
             "ticket": "AK-36", "last_run": C.now_iso(),
             "inputs": [C.rel(a.manifest), C.rel(a.concept), C.rel(a.metrics)],
             "outputs": [], "metrics": {}, "honesty": a.honesty,
             "quality": {"checked_by": "g5_performance_reader", "score": None,
                         "note": "angles not yet scored against real engagement"}}
    items = needs()
    try:   # AK-52: answered cards are dropped, her words are kept on the open ones
        import owner_answers as fa
        os.makedirs(os.path.join(a.root, CLIP_DROP), exist_ok=True)
        from pathlib import Path
        items, acted = fa.settle(Path(a.root), AGENT_ID, items)
        fa.record(Path(a.root), acted)
        state["answers"] = fa.summary(Path(a.root), AGENT_ID)
    except Exception as e:  # noqa: BLE001 - a broken inbox must never stop the week's brief
        state["answers_note"] = f"could not read the owner's answers: {e}"
    C.write_needs(a.needs_dir, AGENT_ID, items)

    def fail(reason: str) -> int:
        state.update(status="PARTLY BUILT", reason=reason, last_result="FAILED",
                     honesty="not yet checked")
        C.write_state(a.state_dir, AGENT_ID, state)
        print("FAILED:", reason)
        return 2

    manifest, err = C.load_json(a.manifest, "manifest")
    if err:
        return fail(err)
    errs = validate_manifest(manifest)
    if errs:
        return fail("bad manifest: " + "; ".join(errs[:5]))
    concept, err = C.load_json(a.concept, "concept")
    if err or not isinstance(concept, dict):
        return fail(err or "concept is not a JSON object")
    try:
        start = (dt.date.fromisoformat(a.start) if a.start
                 else dt.date.today() + dt.timedelta(days=1))
    except ValueError:
        return fail(f"bad --start {a.start!r}, want YYYY-MM-DD")

    stats, warnings = load_metrics(a.metrics)
    intel = None
    if a.intel:
        intel, ierr = C.load_json(a.intel, "intel")
        if ierr or not isinstance(intel, dict) or intel.get("schema") != I.INTEL_SCHEMA:
            warnings.append(f"intel file unusable ({ierr or 'wrong schema'}): niche from concept only")
            intel = None
    kept = []
    if a.keep:
        kept, kerr = C.load_json(a.keep, "kept posts")
        if kerr or not isinstance(kept, list):
            return fail(kerr or "--keep is not a JSON list")
        kept = [k for k in kept if isinstance(k, dict)]
    if a.tag and not re.fullmatch(r"[a-z][a-z0-9]{0,7}", a.tag):
        return fail(f"bad --tag {a.tag!r}: lower-case letters and digits, up to 8")
    earliest = None
    if a.from_date:
        earliest = _iso(a.from_date)
        if not earliest:
            return fail(f"bad --from-date {a.from_date!r}, want YYYY-MM-DD")
    want = None
    if a.slots:
        want, serr = C.load_json(a.slots, "slots")
        if serr or not isinstance(want, list):
            return fail(serr or "--slots is not a JSON list")
    rules = mix_rules(a.root)
    brief = build_brief(manifest, concept, start, stats, a.seed, intel, recent_hooks(a.root),
                        posted_assets(a.root), rules=rules, kept=kept, tag=a.tag, earliest=earliest,
                        want=want, base=os.path.dirname(os.path.abspath(a.manifest)),
                        scout=TS.load_digest(a.root))   # AK-100: None when absent, stale or corrupt
    brief["metrics_warnings"] = warnings
    if not brief["slots"] and want is None:
        # AK-180: a week's brief with no slots is never written (8 Dec: Toadstool Hollow's empty 11 Dec brief
        # failed the Content Writer for every book, every run). Exit 4 = nothing left to plan from; the
        # posting loop owner (g6_loop_owner.fill) then makes fresh pins/clips for the days ahead.
        why = (f"no plannable picture or video left for the week of {start.isoformat()} "
               f"({len(brief.get('skipped_assets') or [])} left out: already posted, wrong format or missing)")
        state.update(status="LIVE", last_result="NOTHING TO PLAN", reason=why + "; no brief written",
                     metrics={"slots": 0})
        C.write_state(a.state_dir, AGENT_ID, state)
        print("nothing to plan:", why)
        return 4
    C.atomic_write_json(a.out, brief)

    per_angle: dict = {}
    for s in brief["slots"]:
        per_angle[s["angle"]] = per_angle.get(s["angle"], 0) + 1
    scored = sum(1 for (_, _), v in stats.items() if v[0] > 0)
    state.update(
        status="LIVE", last_result="OK",
        reason=(f"{len(brief['slots'])} slots across {len(per_angle)} angles; "
                + ("cold start, no engagement data yet" if not scored
                   else f"{scored} platform-angle pairs scored")),
        outputs=[{"label": f"Creative brief: {brief['book_id']}", "path": C.rel(a.out),
                  "kind": "json"}],
        metrics={"slots": len(brief["slots"]), "angles_in_library": len(ANGLES),
                 "angles_used": len(per_angle), "platform_angle_pairs_scored": scored,
                 "metrics_rows_skipped": sum(1 for w in warnings if "skipped" in w)},
        scoreboard=scoreboard(stats), angles_this_week=per_angle)
    C.write_state(a.state_dir, AGENT_ID, state)
    print(f"brief: {len(brief['slots'])} slots, angles {per_angle} -> {a.out}")
    for w in warnings:
        print("  note:", w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
