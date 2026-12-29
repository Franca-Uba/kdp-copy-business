# Short-video review checklist (AK-61)

What a professional short-video reviewer checks before a Kettle & Crayon video goes out on
TikTok, Instagram Reels, YouTube Shorts or a Pinterest video pin. The AI Content Reviewer
applies it through its brief (`docs/agents/g6_content_reviewer.md`, "Video checklist"). The
code enforces V2 itself.

Research: research-and-reuse-first on 2026-11-10, covering platform creator and ads guides,
public-sector accessibility guidance and practitioner safe-zone guides. **Official** means the
platform's own page. **Practitioner** means a third-party guide, used only where the platforms
publish nothing for organic posts. Most official numbers come from *ads* guides, because the
platforms publish few organic specs. We treat them as good practice, not hard rules.

What the reviewer can see: the post text, 3 frames (start, middle, end), the video's format
(duration, width, height) and the audio facts from `<video>.sound.json`. It can't watch motion
or hear sound, so V1, V5 and V8 are judged from frames and timings and stay judgement calls.

| ID | Check | Pass looks like | Source |
|---|---|---|---|
| V1 | **Hook in the first 1–3 s** | The first frame already shows the payoff (a coloured page, a striking line-art page) or a clear promise. No blank or title-only opening. The core idea is clear by second 3. | TikTok *Creative best practices* (official): content proposition in the first 3 s, hook within 6 s, https://ads.tiktok.com/help/article/creative-best-practices · Pinterest guides: hook in 1–3 s because autoplay starts at once (practitioner), https://offeo.com/learn/pinterest-video-best-practices |
| V2 | **Sound and music licence** | Sound fits the mood (calm pencil, soft piano or cozy lo-fi). Loudness is near -14 LUFS. Every track is CC0 or public domain with a source page. Business accounts can't use trending or label music. | TikTok (official): use sound or music, https://ads.tiktok.com/help/article/creative-best-practices · TikTok Commercial Music Library limit for business accounts (practitioner), https://www.soundstripe.com/blogs/tiktok-music-licensing-rules · our licence record `assets/audio/LICENSES.md` |
| V3 | **On-screen text in the safe zone** | No title, text or key art in the top ~14% or bottom ~35% of a 1080×1920 frame, or at the far right edge where the like, comment and share buttons sit. Nothing important is cut off. | TikTok (official): keep content within the UI safe zone, https://ads.tiktok.com/help/article/creative-best-practices · Meta: safe zone keeps elements from being covered by the profile icon or CTA (per Meta Ads Guide, summarised), https://www.hopperhq.com/blog/instagram-reel-size/ · margins compared across platforms (practitioner), https://reap.video/blog/short-form-video-safe-zones |
| V4 | **Aspect ratio, resolution and length per platform** | Vertical 9:16, at least 720p (we render 1080×1920). Length suits the platform: TikTok and Reels short (our 8–10 s is fine; TikTok's ad guides suggest about 10 s or more), Shorts at 3 min or less (vertical or square only), Pinterest about 6–15 s. | TikTok (official): 9:16, ≥720p, https://ads.tiktok.com/help/article/creative-best-practices · Pinterest product specs (official, ads): 6–15 s, 1:1/2:3/4:5/9:16, https://help.pinterest.com/business/article/pinterest-product-specs · Shorts up to 3 min since Oct 2024, https://riverside.com/blog/how-long-can-youtube-shorts-be · Shorts ads specs (official), https://support.google.com/google-ads/answer/16041697 |
| V5 | **Loop and ending** | The last frame is a satisfying finish, such as the fully coloured page or the book. Ideally it leads cleanly back into the first frame, because Shorts, TikTok and Reels loop automatically. No abrupt cut mid-stroke. | Platforms auto-loop Shorts, Reels and TikToks. YouTube Help has no official loop guidance, so this is practitioner advice: https://www.hopperhq.com/blog/youtube-shorts-dimensions/ |
| V6 | **Call to action** | One clear, soft ask that the platform allows, such as "linked in our bio", "save this for a cozy evening" or "which page would you colour first?". Not several asks, and not pushy. On Pinterest, the title and description do the work. | YouTube Blog (official): put verbal and visual cues in the final 5 s, and keep the Short worth watching on its own, https://blog.youtube/creator-and-artist-stories/youtube-related-videos-traffic-guide/ · YouTube Help (official): use text for calls to action, https://support.google.com/youtube/answer/13380879 |
| V7 | **Accessibility** | Alt text describes what is shown. Any on-screen words are large, high-contrast and readable at feed size. The post still makes sense with the sound off: the text carries the message, because burned-in captions can't be turned off and screen readers can't read them, so the caption body must say it too. No rapid flashing. | WCAG 2.2 SC 1.2.2 captions and 2.3.1 three flashes (official W3C), https://www.w3.org/TR/WCAG22/ · University at Buffalo: open captions when a platform lacks closed captions, https://www.buffalo.edu/ubsocial/best-practices/accessibility.html · Willamette: burned-in captions aren't screen-readable, https://my.willamette.edu/site/digital-accessibility/guidelines/video-accessibility |
| V8 | **Pacing** | On-screen text stays up long enough to read (TikTok suggests 5–10 words per second at most). Something visibly changes every few seconds: colour filling in, a page turning, a zoom. No long static hold at the start. | TikTok (official): 5–10 words per second for text, https://ads.tiktok.com/help/article/creative-best-practices |
| V9 | **Brand safety and honesty** | No medical claims, no "hand-drawn" claim (the art is AI-assisted), no trademarks, no fake scarcity or reviews. TikTok commercial content carries the "your brand" disclosure. | Project hard rules (`CLAUDE.md`), already in the brief's rubric and the rules checker |

## What the reviewer did NOT check before AK-61

Checked before: the hook (first line or first frame), visual readability at feed size, voice,
platform fit (in general terms), trend fit, novelty, honesty and medical claims. These were
missing:

- **V2 sound and licence**: the AI got no audio information at all, and every video was silent.
- **V3 safe zones**: the renderer keeps text inside them (`SAFE_TOP`/`SAFE_BOTTOM` in
  `tools/marketing_assets.py`), but the reviewer never checked.
- **V4 aspect ratio and length per platform**: the AI did not get the duration or the size.
- **V5 loop and ending**: never judged. The end frame was shown but not asked about.
- **V6 call to action**: never judged.
- **V7 accessibility**: alt text was passed in but never judged, and the sound-off reading was not checked.
- **V8 pacing**: never judged.
- **V1** was only partly covered: "the first frame stops a thumb", with no 3-second promise check.
