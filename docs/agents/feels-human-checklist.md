# "Feels human" checklist (AK-72)

What the Content Reviewer checks so a post does not read as AI-made or as a template. Research and
sources: `docs/research/ak-72-marketing-rethink.md`, sections 2d and 2e. Code: `tools/agents/g6_feels_human.py`.
The AI editor's part is in `docs/agents/g6_content_reviewer.md`, "Feels human".

**What this is:** a filter for tells we know about. **What it is not:** a prediction that a post will
perform, or proof that a post "is human". It never asks a post to hide that the art is AI-assisted.

It applies to posts dated **2026-11-20 or later**. Earlier posts (week 1, already approved by the owner)
are measured and recorded, never held.

## Checks made by code

| ID | Blocks when | Why it matters | Threshold and where it came from |
|---|---|---|---|
| `hashtag_stack` | more than 4 hashtags | Stacks read as auto-posted | 4. Week 1 used 5 |
| `emoji_stack` | 3 or more emoji, or two in a row | Reads as auto-written | — |
| `buzzwords` | a stock phrase ("unleash", "dive into", "elevate your", "look no further"…) | The best-known tell of machine copy | list in the code |
| `shouting` | 2+ exclamation marks, or a hard-sell line ("shop now", "don't miss") | Off-brand, reads as an advert | — |
| `title_band` | a flat band fills the top fifth of the first frame. **Blocks on TikTok and Instagram; advice only on Pinterest and YouTube** (a look-inside video with its title is search content there) | Slide-style framing reads as a template | 0.80 of band pixels near one colour. Our old videos: 0.91. Real-paper close-up: 0.20 |
| `blank_start` | the first frame shows under 35% of the colour in the last frame | The payoff must be visible at once | old time-lapses: 2–7%. Close-up: 66% |
| `flat_fill` | the colour is a pure bucket-fill | No texture at all reads as an app | 0.60. **Limit:** this did not separate our old video (2.0–2.3) from the new one (1.2), because both have hatching, so it only catches truly flat fills |
| `ai_label` | an AI-generated clip whose words don't say it is AI | Platforms require it and we never hide it | manifest `ai_label_needed` |
| `same_format_run` | advice only: third post in a row of one format on a platform | Template sameness | — |
| `video_readable` | the video can't be opened: **not judged**, goes to the owner | Unknown is never a pass | — |

Measured on 2026-11-12 on the four week-1 videos and the first close-up render.

## Judged by the AI editor (code can't measure these)

Line quality, wrong hands or faces, garbled lettering in the art, waxy shading, whether the frame
looks filmed or like a slide, whether the words sound like a person talking about this page.

## Not used, on purpose

- **AI-image detectors** (Hive, Sightengine and similar). False positives above 20% in independent
  tests, no benchmark for illustrations, and tuning to beat a detector teaches evasion, not honesty.
- **A finger-count check.** It only matters for AI-generated hands; it comes with slice S5 if
  the owner approves the AI-hands test.

## How to see it

Each post's result is in `out/<book>/marketing/posts/decisions.json` (`feels_human`), and the
reviewer's state file counts posts blocked and the reasons. Run one file by hand:

```
python tools/agents/g6_feels_human.py path/to/video.mp4 "caption text"
```
