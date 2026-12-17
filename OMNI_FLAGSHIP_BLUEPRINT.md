# 🐙 Octopus Tech-Niche Pod Architecture Blueprint (Copy-Paste Spec)

> **Instructions for Octopus AI Agent:** Use this document as the authoritative specification for Octopus's **3-Column Niche Pod Architecture** (`LEFT: Scraping Accounts` ➔ `MIDDLE: Hardcoded Niche AI Agent` ➔ `RIGHT: Destination Posting Accounts`), configured specifically for our **Tech / AI / Deep Knowledge Niche** (Cult Information–type pages) while keeping the design cleanly reusable across Octopus's other Niche Pods.
>
> **CRITICAL PER-ACCOUNT MIDDLE-NAME & BRANDING RULE:**
> Just as `@cult_information` renders **`CULT INFORMATION`** cleanly in the **middle** (cover divider-bar wordmark, top-center crown badge, and corner watermarks), **EVERY destination account on the RIGHT side MUST have its OWN unique `middle_brand_name`** (e.g., `account.display_name.upper()` or an explicit `account.middle_brand_name` field such as `NOVA SIGNAL`, `TECH PULSE`, `AI HORIZON`). When the middle **Tech Niche AI Agent** edits a scraped Carousel or Reel for multiple right-side pages, it MUST smartly render a **separate, per-account branded output** for each destination page — replacing the competitor's logo/middle-name with **that specific destination page's own middle name, `@handle`, circular logo/monogram, caption follow line, and `#brandtag`** (zero hardcoded `CULT INFORMATION` leaks!).

---

## 1. Octopus 3-Column Tripartite Niche Architecture (`LEFT ➔ MIDDLE ➔ RIGHT`)

```mermaid
flowchart LR
    subgraph LEFT["⬅️ LEFT: Scraping Accounts (Tech Niche Sources)"]
        S1["@technology"]
        S2["@evolving.ai"]
        S3["@artificialintelligenceee"]
        S4["@theaifocus"]
        S5["+ Optional 1-2 Top Tech Pages"]
    end

    subgraph MIDDLE["🧠 MIDDLE: Hardcoded Tech Niche AI Agent"]
        G{"Pre-Scan Gate<br/>IST Peak Windows<br/>3h Live Spacing<br/>4/Day Cap"}
        AP["⚡ Single-Run Batched Apify Engine<br/>(resultsLimit=3, 2 days, skipPinned)<br/>+ Zero-Cost CDN Cache"]
        ED["🎨 Smart Per-Account Visual Editor<br/>• Drops Competitor Promo Outros<br/>• Erases Competitor Logos (Every Slide)<br/>• Re-Themes ANY Color ➔ Niche Accent (#CCFF00)<br/>• Renders EACH Account's Own MIDDLE NAME<br/>• 9:16 Reel Framing + Concurrent Story<br/>• Anti-Spam Caption + anti_shadowban.py"]
        G -->|Eligible| AP --> ED
    end

    subgraph RIGHT["➡️ RIGHT: Destination Posting Accounts (Unique Per Page)"]
        P1["Page #1: @cult_information<br/>Middle Name: CULT INFORMATION<br/>Feed + Story (Batch-4 Meta API)"]
        P2["Page #2: @your_new_flagship<br/>Middle Name: YOUR BRAND NAME<br/>Feed + Story (Batch-4 Meta API)"]
        P3["Page #N: @tech_pod_page_n<br/>Middle Name: PAGE N NAME<br/>Feed + Story (Batch-4 Meta API)"]
    end

    S1 & S2 & S3 & S4 & S5 --> G
    ED --> P1 & P2 & P3
```

### How the 3-Column Tech Niche Pod Operates
1. **LEFT (`Scraping Accounts`):** Curated Tech/AI competitor accounts assigned to the Tech Niche Pod. Scraped exclusively via our **Single-Run Batched Apify Engine** (anonymous residential proxies, 100% isolated from Meta App tokens, ~\$2–\$3.50/month inside Apify's free \$5/mo tier).
2. **MIDDLE (`Hardcoded Tech Niche AI Agent`):** Locked to the **Tech / AI / Deep Knowledge Niche** (`informative_cult` template: Electric Lime `#CCFF00` on deep matte black `#000000`, `Roboto-Black`/`Roboto-Bold`, 5-Rule Carousel Brand Swapper, 9:16 Reel + Concurrent Story compositor, and anti-spam copywriter).
3. **RIGHT (`Destination Accounts`):** One or more destination Instagram pages linked to this Tech Niche Pod. For **each** right-side account, the Middle Agent generates a **dedicated, individually branded render**:
   - **Unique Middle Name on Divider Bar / Cover Center:** Replaces competitor center logos (`TECHNOLOGY`, `EVOLVING AI`, circular center marks) with **`account.middle_brand_name`** (e.g., `CULT INFORMATION` on Page 1, `NOVA SIGNAL` on Page 2, `DEEP TECH` on Page 3 — crisp uppercase typography centered cleanly on the horizontal divider bar or top-center crown strip!).
   - **Unique Corner Watermarks & Reel Avatar/Header:** Uses each account's own `@handle` and `account.logo_path` (or dynamic monogram initials in `#CCFF00`).
   - **Unique Anti-Shadowban Fingerprint:** Applies subtle per-account hash/pixel/audio uniqueness via `anti_shadowban.py`.
   - **Unique Caption Footer & Brand Hashtag:** Dynamically interpolates each account's `@handle` and `#brandtag` into rotated anti-spam follow lines.

---

## 2. Per-Niche Brand & Template Matrix (Dynamic — Never Hardcoded)

Every `NichePodAgent` resolves its visual identity strictly from its assigned `NicheTemplate` in `renderers/niche_templates.py` + per-account `brand_color` / `logo_path` override in `storage/db.py`:

| Niche Template ID (`niche_templates.py`) | Default Accent (`highlight_color`) | `render_profile` | Target Niche Pod / Content Style |
| :--- | :--- | :--- | :--- |
| `informative_cult` | `#C1F02A` / `#CCFF00` (Cult Lime) | `full_template` / `light_template` | Information, Science, AI, Quantum, Robotics, Space, Biotech |
| `nightlife_party` / `clubbing_branded` | `#FF007F` (Electric Hot Pink) | `full_template` | Parties, Clubbing, EDM & Nightlife |
| `wealth_crypto` | `#10B981` (Emerald Mint) | `full_template` | Finance, Crypto, Business & Wealth |
| `psychology_depth` | `#8B5CF6` (Royal Violet) | `full_template` | Psychology, Mindset & Deep Human Behavior |
| `ai_showcase` | `#7C5CFF` (Electric Indigo) | `raw_full_bleed` | Generative AI Demos & Visual Tech |
| `fashion_editorial` | `#D4AF37` (Champagne Gold) | `full_template` | Fashion, Luxury & Lookbooks |
| `fitness_beast` | `#EF4444` (Crimson Red) | `full_template` | Gym, Athletics & High-Intensity Fitness |
| `travel_cinema` | `#F97316` (Sunset Tangerine) | `full_template` | Travel, Landscapes & Cinematic Reels |
| `organizing_home` | `#84A98C` (Sage Green) | `full_template` | Home Organization & Aesthetics |
| `concert_tag` | `#FFD23F` (Stage Gold) | `logo_only` | Live Concerts (`ARTIST • CITY • VENUE`) |
| `meme_native` | `#000000` (Native White Bar) | `meme_native` | Memes & Viral Humor |
| `girls_raw` | `#FF4FA3` (Neon Rose) | `raw_full_bleed` | Lifestyle / Creator Full-Bleed |

### Zero-Leak Per-Account Isolation Rules
- **Per-Account Avatar & Watermark:** During multi-account fan-out inside a pod, each destination account uses **its own** `account.logo_path` (e.g., `assets/logos/logo_info_01.png`), `account.handle`, and `account.display_name`. If `logo_path` is missing, dynamically render a circular monogram badge using the account's initials in `template.highlight_color` — **never** fall back to another account's avatar or handle!
- **Per-Account Unique Render (`anti_shadowban.py`):** When fanning out 1 source post/reel to multiple accounts inside the same Niche Pod, apply unique micro-pixel / hash / subtle audio-pitch variations per account + swap each account's own `@handle` badge so Instagram treats every upload as distinct original media.
- **Rights Gate Compliance (`rights_ledger.py`):** Respect `template.requires_permission` before auto-publishing any protected creator media.

---

## 3. Production Apify Scraping Engine (Coordinator-Level Batched Discovery)

### Why Apify Is the Primary Scraping Backbone for All Pods
- **Immune to cloud IP bans:** Meta blocks datacenter IPs (Railway, Render, Docker VPS, GitHub Actions, AWS, Azure) and kills browser `sessionid` cookies within 1–2 IP hops. Apify routes through managed residential proxies with zero Instagram login.
- **100% isolated from your Meta App & Ad Accounts:** Unlike `Meta business_discovery`, Apify creates zero API telemetry link between competitor scraping and your destination Instagram accounts' publishing tokens.
- **Zero manual Apify dashboard work:** Octopus reads `APIFY_TOKEN` from `.env` / secrets and passes each active Niche Pod's `sources[]` programmatically to Apify's REST API.

### Coordinator-Level Single-Run Batched Apify Contract
Instead of each `NichePodAgent` spawning separate Apify runs across 20 threads:
1. **`OctopusSwarmCoordinator` collects eligible sources first:** Only include `sources[]` belonging to Niche Pods that have **at least 1 destination account passing the Pre-Scan Gate** (active IST window, `>= 180m` since last live post, under daily quota).
2. **Fire ONE batched Apify API request** (`scrapers/apify_harvester.py`):
   - **Endpoint:** `POST https://api.apify.com/v2/acts/apify~instagram-scraper/run-sync-get-dataset-items?token={APIFY_TOKEN}&timeout=95`
   - **HTTP Timeout:** `115s`
   - **Exact Request Payload:**
     ```json
     {
       "directUrls": [
         "https://www.instagram.com/<niche1_source1>/",
         "https://www.instagram.com/<niche1_source2>/",
         "https://www.instagram.com/<niche2_source1>/"
       ],
       "resultsType": "posts",
       "resultsLimit": 3,
       "onlyPostsNewerThan": "2 days",
       "skipPinnedPosts": true
     }
     ```
3. **Normalize & Route Back to Each `NichePodAgent`:**
   - Group dataset items by normalized `ownerUsername` (fallback: regex on `inputUrl`), ignoring items with `error`/`errorDescription`.
   - **Carousel (`Sidecar`):** Extract ordered `slides: [{ "type": "image"|"video", "url": displayUrl|videoUrl }]` from `childPosts`.
   - **Reel (`Video`/`Clip`):** Extract `videoUrl` + `displayUrl` cover.
   - **Photo (`Image`):** Extract `displayUrl`.
   - Preserve `shortCode`, `caption`, `timestamp`, `likesCount`, `commentsCount`, `videoViewCount`, and `url`.
   - HTTP `200` with `[]` for a quiet source = clean success (`0` items, `\$0.00` charged) — **never** fall back to a blocked browser scraper.

### Free-Tier & Scale Budget Guardrails
- **All-Inclusive Rate:** `\$2.70 / 1,000 results` (`\$0.0027` per item; ~₹230 per 1,000 items) on Free Plan — residential proxies, compute units, and storage are **\$0.00 extra (included)**.
- **Free Monthly Credit:** **\$5.00/month** (~**1,851 items/month**, no card required, hard stop at \$5.00).
- **Budget Control Knobs (configurable per deployment):**
  - **1 Pod / 4–6 active sources (Free Tier \$0/mo):** `resultsLimit = 3` (or `2` for 6 sources), `onlyPostsNewerThan = "2 days"` (or `"1 day"`), 4 daytime scans/day → **~\$2.00 – \$3.89/month** (100% free!).
  - **Multi-Pod Network (10–25 sources):** Set `APIFY_RESULTS_PER_PAGE=2`, `APIFY_NEWER_THAN="1 day"`, and stagger pod scan slots so each pod scans only when its accounts are eligible (or upgrade to Starter `\$19/mo` at `\$2.30/1,000` = ~8,260 items/mo).
  - **Never** poll every 5–10 minutes ("zero-delay"): burns \$5 in 1 day AND triggers Instagram instant-mirror bot penalties.
- **Apify Billing / Auth Telegram Alerts:**
  - HTTP `402` → immediate Telegram alert: `💳 Apify Monthly Credit Reached!` (halts scraping cleanly without spamming dead browser fallbacks).
  - HTTP `401`/`403` → immediate Telegram alert: `🔑 Apify Token Rejected — update APIFY_TOKEN`.

### Zero-Cost Media CDN Cache + 3-Tier Downloader (`scrapers/content_harvester.py`)
1. **Cache on Scan (`data/apify_media_cache.json`, TTL 4h):** Store every scanned item's `displayUrl`, `videoUrl`, and ordered `slides[]` keyed by `shortcode`.
2. **Tier 1 (Swarm Fast Path — ~2s, \$0.00 extra):** Stream directly from cached Instagram CDN URLs in parallel.
3. **Tier 2 (Multi-Platform Standard):** `yt-dlp` (Instagram, YouTube Shorts, Reddit, TikTok).
4. **Tier 3 (Cloud-Safe Apify Single-Post Fallback):** If an Instagram URL fails Tier 2 on a cloud IP (e.g., manual Telegram link), fetch that single URL via Apify (`resultsLimit: 1`, `\$0.0027`) so manual commands never fail.

---

## 4. Per-Account Pre-Scan Gate & Anti-Spam Pacing (`scheduler/peak_scheduler.py`)

Enforce **BEFORE** invoking Apify or Meta Graph API for autonomous runs (manual Telegram commands bypass on demand):
- **Night Blackout:** `21:30 – 08:30 IST` → **0 scans, 0 posts** (configurable timezone per pod).
- **Peak Audience Windows (IST):**
  - Morning: `08:30 – 11:30 IST`
  - Lunch / Afternoon: `12:30 – 16:30 IST`
  - Evening Prime-Time: `17:00 – 21:30 IST`
- **Off-Peak Gaps (`11:30–12:30` & `16:30–17:00 IST`):** Skip scan (`\$0.00` spent).
- **Live Per-Account Instagram Graph API Guard:** Check each destination account's live `/{ig_user_id}/media` timestamps:
  - Minimum **180 minutes (3 hours)** since that account's last live post.
  - Default safe cap **4 posts / rolling 24h per account** (balanced **2 Carousels + 2 Reels** via dual-lane interleaving, overrideable in `automation_config`).
  - Max **1 post per account per cycle** (zero back-to-back burst spam).
- **Breaking Priority:** Tier-0 items (`<= 5 hours` old) always rank ahead of older items (48h freshness window).

---

## 5. 5-Rule Niche Carousel & Photo Brand Swapper (`renderers/carousel_brand_swapper.py`)

Runs **Slide 1 first** (captures dimensions, detected source brand, topic summary) then **Slides 2..N in parallel (`ThreadPoolExecutor(max_workers=3)`)**, dynamically parameterized by **`target_hex = template.highlight_color`** and **`target_brand = account.handle`**:

1. **Rule 1 — Trailing Competitor Promo/Outro Auto-Dropper:** Walks backward from last slide (never drops Slide 1); drops `"link in bio"`, `"newsletter"`, `"follow us / follow now"`, `"never come across this page again"`, `"we share major updates"`, and sibling-network CTA slides using bright + colored text OCR (`maxCh > 140 || luma > 130`) + Vision AI. Requires actual promo CTA text (never drops real content photos with a corner mark).
2. **Rule 2 — Every-Slide Competitor Logo & Watermark Erasure:**
   - **Divider-Bar & Circular Center Emblems:** Detects horizontal divider bars + centered wordmarks/emblems (`±56px` symmetric arc check, narrow center-only erase so headlines above/below stay untouched).
   - **Stretched Crown & Thin-Border Edge Wordmarks (`headline_crown_strip` + `top_right_edge_strip` / `top_left_edge_strip`):** Runs un-stretched OCR (`scaleX=2.0, scaleY=3.6`) above giant headlines AND inside the ultra-thin `0–5.2%` top border strip (catching stretched logos on thin magazine/TIME borders without crossing the inner border seam).
   - **Corner & Bright-White Drop-Shadow Marks + Strong Sibling Consensus (`confirmCount >= 3`):** Scans all 4 corners + top bar with adaptive dark-shadow dilation for faint white-outlined logos over bright white windows/flags/skies; builds normalized sibling-slide corner consensus and runs a 4× un-stretched shadow-boosted OCR backfill pass — automatically swapping confirmed `>= 3`-sibling corners even when pure-white pixels defeat single-slide OCR.
   - **Content Shield:** Never touches tweet authors, tweet timestamps, or tweet/meme screenshots.
3. **Rule 3 — Universal All-Color Accent Conversion (`any competitor hue -> template.highlight_color`):**
   - Converts **ANY** vivid competitor color (blue, cyan, orange, gold, red, brown, purple, pink, green, teal — hue distance `>= 18°` from `template.highlight_color`) into the target Niche Pod's `template.highlight_color` (resolved cleanly from `THEME_PALETTE[theme_style]` or custom `accent_color`) while preserving exact font typography & anti-aliasing:
     - **Mode 1A (`divider_headline_band`):** Remaps cover headline band hue to `template.highlight_color`.
     - **Mode 1B (`all_white_keyword_highlight`):** On all-white dark covers, highlights **32%–36% proportional power words** (4–5 spread across lines, fixing OCR `"Al"` → `"AI"`) in `template.highlight_color`.
     - **Mode 1C (`dark_card_full_slide_theme` + Green-Face Portrait Shield):** Across true full-black infographic/quote cards ONLY (`bodyDarkFrac >= 0.72` AND `upperDarkFrac >= 0.68` with `luma < 38`, `spanDark >= 0.56`, `strictTextOnly: true`), harmonizes colored subheadings and accent bars while strictly shielding portraits and human faces from ever turning green.
     - **Mode 2 (`ocr_headline_tight_words` — Zero Blind Spots `6%..100%`):** Scans 6 overlapping bands including `mid_split_strip` (`Y = 34%..57%`, catching mid-slide split-screen names like `SAM ALTMAN`, `ELON MUSK`, `GREG BROCKMAN`), lowers dark-stroke threshold (`0.03`) for vivid non-skin hues over bright white walls, rejects 2-letter lowercase OCR hallucinations on faces, and runs a **per-line contiguous vertical text-band glyph scanner** (`findTextBoundedHueClustersOnLine`) that splits disconnected background glow and discovers per-line non-theme hues to catch short/merged tokens (`$1`, `ELON`, `41`) cleanly with zero photo bleed.
   - Respects `template.render_profile`: skips aggressive frame/recolor on `meme_native` / `raw_full_bleed` pods where native aesthetics convert better.
4. **Rule 4 — Destination Account Identity Swap (`middle_brand_name`):** Replaces removed competitor marks with the specific destination account's `middle_brand_name` (or `brand_display_name` / `name`) + `@handle` / circular niche badge (`assets/logos/...` or dynamic monogram) in `template.highlight_color` — unobtrusive, compact single-line lockup on thin borders, dark glass pill on bright corners, zero headline overlap.
5. **Rule 5 — Stage-3 Visual QA & Fast Vision AI Failover (`processors/slide_vision_architect.py`):**
   - Gemini 2.5/2.0 Flash primary with process-level circuit breaker (`401`/`403` immediate failover; `429` 60s cooldown) → **Groq Llama-4 Vision** (`llama-4-scout-17b-16e-instruct` / `maverick`) automatic failover.
   - Downscales slide images to max `768px` JPEG (quality 82) before base64 upload (~50–70% faster Vision calls).
   - `white_card_bleed` guard uses a **7×7 local background patch check** so tightly stacked bold white headlines on black never false-revert theme highlights.

---

## 6. Per-Niche 9:16 Reel & Concurrent Story Pipeline (`renderers/video_compositor.py`)

1. **Pre-Frame Video Brand Swap:** Strips baked-in competitor corner watermarks or static colored headline accents before compositing.
2. **On-Screen Headline OCR (OpenCV + OCR):** Purges social-media header strips, preserves decimals (`3.5`), strips stray asterisks, rejects tabular spec debris, and highlights power words in `template.highlight_color`.
3. **Deterministic Auto-Cropper:** Removes competitor letterbox bars and burned-in top/bottom competitor text.
4. **Profile-Aware 1080×1920 Compositor:** Applies the pod's `template.render_profile` (`full_template`, `light_template`, `meme_native`, `concert_tag`, `raw_full_bleed`) + destination account avatar/monogram + verified badge + `anti_shadowban.py` unique per-account fingerprint.
5. **Concurrent Companion Story (`1080×1920`):** Launched **in parallel** with Feed Reel, Feed Carousel (using Slide 1), or Feed Photo publishing using gapless multi-ratio geometry (9:16, 4:5, 1:1, 16:9) + diffused `template.highlight_color` aura + destination account header badge (zero caption field).

---

## 7. Per-Niche Anti-Spam Copywriting Engine (`processors/ai_enricher.py`)

1. **Sanitize Source Text:** Strip leading glued competitor handles (e.g., `evolving.aiI cannot...`), `@mentions`, `"link in bio"`, and follow pleas.
2. **Niche-Persona Original Rewrite:** Rewrite using `template.persona_system_instruction` interpolated with `{channel_handle}` and `{niche}` — never copy competitor text verbatim.
3. **Clean Rotated Per-Account Footer (Zero Spam CTAs):**
   - Drop repetitive engagement-bait lines (`"Drop your thoughts below"`, `"Save this reel"`).
   - Rotate across **4 natural niche-tailored follow lines** hashed per post + account handle (e.g., for `informative_cult`: `💡 Follow @{account.handle} for daily mind-blowing tech, history, untold phenomena & deep knowledge.`, for `nightlife_party`: `🪩 Follow @{account.handle} for the wildest club sets, concert moments & festival drops!`, etc.).
4. **Dynamic Per-Post Hashtags (Max 5 Total):**
   - `1` dynamic destination brand tag (`#{clean_account_handle}`) + `3–4` fresh story-specific topic tags per post (drawn from story entities + niche defaults — never the same static 15-tag wall on every post).
5. **Caption Clamp:** Clamp safely under Instagram's 2,200-char limit (`max 2,150`) preserving the trailing hashtag line.

---

## 8. Parallel Meta Graph API v21.0 Fan-Out Publisher (`publisher/meta_graph_api.py` & `octopus_fanout.py`)

- **Reels:** Direct Meta Resumable Video Upload (`upload_type=resumable`) with hosted URL fallback.
- **Carousels (2–10 photo or mixed photo+video slides):**
  - Upload child containers in **parallel batches of 4** (`ThreadPoolExecutor(max_workers=4)`), preserving exact slide order, with 3-attempt backoff retry on Meta `9004` / `2207052` transient fetch errors.
  - Poll all video child containers **concurrently**, then create & poll parent `CAROUSEL` container with tiered backoff (`1.5s` → `2s` → `3s`, max 80 attempts) and publish.
- **Concurrent Story:** Launch `publish_story()` concurrently alongside Feed publish for every destination account in the fan-out batch.
- **Audible Telegram Summary:** Send a fresh standalone Telegram notification (`disable_notification=False`) listing every destination account's live Feed permalink + Story link.

---

## 9. Octopus Module Implementation Map & Required Secrets

| Subsystem | Target File in `reels_automation_engine/` |
| :--- | :--- |
| Batched Apify Scraper + CDN Cache | `scrapers/apify_harvester.py` + wire into `agents/swarm_coordinator.py` & `scrapers/instagram_harvester.py` |
| 3-Tier CDN/yt-dlp/Apify Downloader | `scrapers/content_harvester.py` (add Carousel multi-slide return support) |
| Pre-Scan IST & Live 3h Spacing Gate | `scheduler/peak_scheduler.py` |
| 5-Rule Niche Carousel Swapper | `renderers/carousel_brand_swapper.py` + `processors/slide_vision_architect.py` |
| Pre-Frame Reel Swap + Concurrent Story | `renderers/video_compositor.py` + `renderers/card_renderer.py` |
| Per-Niche Anti-Spam Copywriter | `processors/ai_enricher.py` |
| Batch-4 Carousel & Concurrent Story Publisher | `publisher/meta_graph_api.py` + `publisher/octopus_fanout.py` |

### Required Environment Variables
- `APIFY_TOKEN` — Primary residential Instagram scraping & fallback download token
- `APIFY_RESULTS_PER_PAGE=3` / `APIFY_NEWER_THAN="2 days"` — Free-tier budget controls
- `GEMINI_API_KEY` + `GROQ_API_KEY` — Primary + automatic failover Vision & Copywriting engines
- `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` — 2-step Niche/Account command center + Apify billing alerts
- Per-account `ig_user_id`, `access_token`, `handle`, `display_name`, `middle_brand_name` (uppercase center/divider-bar label, e.g., `CULT INFORMATION`, `NOVA SIGNAL`, `TECH PULSE`), `logo_path`, `niche_id`, `daily_quota=4`, `min_spacing_minutes=180` stored in `storage/db.py`
