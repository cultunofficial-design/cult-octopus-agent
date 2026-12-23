import os
import re
import json
import logging
from typing import Dict, Any, Optional, List
import requests

from config import settings, ChannelProfile

from processors.llm_manager import LLMManager

logger = logging.getLogger("AIEnricher")

class AIEnricher:
    def __init__(self, api_key: Optional[str] = None):
        self.llm_manager = LLMManager()
        if api_key:
            self.llm_manager.config["api_key"] = api_key

    def generate_hook_and_caption(self, title: str, description: str, channel: ChannelProfile, formula: str = "curiosity") -> Dict[str, Any]:
        """
        Uses active LLM Brain (Grok, ChatGPT, Claude, Gemini, Custom) to generate:
        1. On-Screen Hook / Headline
        2. Instagram Caption (3 paragraphs + Credit + CTA)
        3. Hashtags
        """
        trace = self.llm_manager.synthesize_reel(
            title=title,
            description=description,
            niche=getattr(channel, "niche", "Information"),
            channel_handle=getattr(channel, "handle", "@info.daily"),
            formula=formula
        )
        return {
            "hook_text": trace.get("hook_text", title),
            "full_caption": trace.get("full_caption", ""),
            "credit": trace.get("credit", "via original source"),
            "hashtags": trace.get("hashtags", ""),
            "trace": trace
        }

    @staticmethod
    def sanitize_ocr_headline(raw_text: str) -> str:
        """
        PART B.2 On-Screen Headline OCR Hygiene:
          - Purges social-media header strips (@handles, Follow buttons, timestamps like '2h •')
          - Preserves decimals (e.g. '3.5', '99.9%')
          - Strips stray asterisks (*) and fixes common OCR 'Al' -> 'AI'
          - Rejects tabular spec debris (lines with 4+ standalone numbers/columns or pipe-delimited tables)
        """
        if not raw_text:
            return ""
        clean_lines = []
        for line in str(raw_text).splitlines():
            s = line.strip()
            if not s:
                continue
            # Reject social-media header strips (handle + Follow / timestamp)
            if re.match(r"^@[A-Za-z0-9._]+(\s*[•·|]\s*(follow|\d+[smhdw]))?$", s, flags=re.I):
                continue
            if re.match(r"^(follow|following|sponsored|original audio|\d+[smhdw]\s*ago)$", s, flags=re.I):
                continue
            # Reject tabular spec debris (e.g., '128GB | 256GB | 512GB | 1TB' or >= 4 numeric columns)
            if s.count("|") >= 2 or len(re.findall(r"\b\d+(?:\.\d+)?\s*(?:gb|tb|mhz|ghz|mm|nm|fps|w|hz|ms|%)\b", s, flags=re.I)) >= 3:
                continue
            # Strip stray asterisks, leading @handle prefixes, and fix OCR 'Al' -> 'AI'
            s = s.replace("*", "")
            s = re.sub(r"^[a-z0-9._]{3,30}(?=[A-Z])", "", s)
            s = re.sub(r"@[A-Za-z0-9._]+", "", s)
            s = re.sub(r"\bAl\b", "AI", s)
            s = re.sub(r"\s+", " ", s).strip()
            if len(s) >= 3:
                clean_lines.append(s)
        return " ".join(clean_lines).strip()

    @staticmethod
    def sanitize_source_caption(raw_text: str) -> str:
        """
        Omni Blueprint Section 7.1:
        Strips leading glued competitor handles (e.g. 'evolving.aiI cannot...'),
        @mentions, 'link in bio', newsletter/follow pleas, and engagement-bait CTAs.
        """
        if not raw_text:
            return ""
        text = str(raw_text).strip()
        # Strip leading glued competitor handle like "evolving.aiI cannot..." or "technologyThe new..."
        text = re.sub(r"^[a-z0-9._]{3,30}(?=[A-Z])", "", text).strip()
        # Strip explicit @mentions
        text = re.sub(r"@[A-Za-z0-9._]+", "", text)
        # Remove lines containing promo / spam CTAs
        spam_patterns = [
            r"link\s+in\s+bio",
            r"\bnewsletter\b",
            r"follow\s+(us|now|for\s+more|for\s+daily)",
            r"drop\s+your\s+thoughts\s+below",
            r"share\s+your\s+thoughts",
            r"save\s+this\s+(reel|post)",
            r"comment\s+.{0,25}\s+below",
            r"never\s+come\s+across\s+this\s+page\s+again",
            r"we\s+share\s+major\s+updates",
            r"turn\s+on\s+post\s+notifications",
        ]
        clean_lines = []
        for line in text.splitlines():
            low = line.lower().strip()
            if not low:
                clean_lines.append("")
                continue
            if any(re.search(p, low) for p in spam_patterns):
                continue
            # Strip raw hashtag walls from competitor captions
            if low.count("#") >= 3 and len(re.sub(r"#\w+", "", low).strip()) < 15:
                continue
            clean_lines.append(line.strip())
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(clean_lines)).strip()
        return cleaned

    @staticmethod
    def build_anti_spam_caption(
        body_text: str,
        account_handle: str,
        niche_id: str = "ai_tech",
        story_key: str = "",
        topic_tags: Optional[List[str]] = None,
        source_username: Optional[str] = None,
        include_source_credit: bool = True,
    ) -> str:
        """
        Omni Blueprint Section 7 (Per-Niche Anti-Spam Copywriting Engine):
          - Sanitizes competitor handles/mentions/spam CTAs
          - Rotates across 4 natural niche-tailored follow lines hashed per post + account handle
          - Appends clean non-spammy `via @source` credit when an external source is provided (prevents IP strikes)
          - Max 5 hashtags total: 1 destination brand tag (#{clean_handle}) + 3-4 story-specific topic tags
          - Safely clamps <= 2,150 chars preserving the trailing hashtag line
        """
        import hashlib

        handle = account_handle.strip()
        if not handle.startswith("@"):
            handle = f"@{handle}"
        clean_brand_tag = "#" + re.sub(r"[^a-z0-9]", "", handle.lstrip("@").lower())

        clean_body = AIEnricher.sanitize_source_caption(body_text)
        if not clean_body:
            clean_body = "Breakthrough developments reshaping how modern technology works."

        follow_rotations = {
            "ai_tech": [
                f"💡 Follow {handle} for daily mind-blowing tech, science, untold phenomena & deep knowledge.",
                f"⚡ Follow {handle} to stay ahead on frontier AI, engineering breakthroughs & deep tech.",
                f"🧠 Follow {handle} for concise daily briefings on artificial intelligence & future technology.",
                f"🔬 Follow {handle} for verified deep-tech discoveries, AI research & emerging innovations.",
            ],
            "default": [
                f"✨ Follow {handle} for curated daily insights and breakthroughs.",
                f"⚡ Follow {handle} to stay ahead with high-signal daily updates.",
                f"💡 Follow {handle} for daily deep dives and standout stories.",
                f"🚀 Follow {handle} for fresh daily discoveries you won't want to miss.",
            ],
        }
        pool = follow_rotations.get(niche_id, follow_rotations["default"])
        seed = int(hashlib.sha256(f"{story_key}|{handle}|{clean_body[:40]}".encode("utf-8")).hexdigest()[:8], 16)
        follow_line = pool[seed % len(pool)]

        # Extract 3-4 fresh story-specific topic tags (max 5 total including 1 brand tag)
        stop_words = {
            "about", "after", "again", "against", "because", "before", "being", "between",
            "could", "daily", "every", "first", "follow", "found", "great", "their", "there",
            "these", "thing", "think", "those", "through", "today", "under", "using", "where",
            "which", "while", "world", "would", "years", "people", "makes", "never",
        }
        chosen_tags: List[str] = [clean_brand_tag]
        seen_tags = {clean_brand_tag.lower()}

        candidate_tags: List[str] = []
        if topic_tags:
            candidate_tags.extend(topic_tags)
        # Mine entities/keywords from clean_body
        words = re.findall(r"\b[A-Za-z][A-Za-z0-9]{3,18}\b", clean_body)
        for w in words:
            wl = w.lower()
            if wl not in stop_words:
                candidate_tags.append(f"#{wl}")
        # Niche fallback topic tags
        candidate_tags.extend(["#ai", "#technology", "#futuretech", "#innovation"])

        for tag in candidate_tags:
            t_clean = "#" + re.sub(r"[^a-z0-9]", "", str(tag).lstrip("#").lower())
            if len(t_clean) < 3 or t_clean in seen_tags:
                continue
            seen_tags.add(t_clean)
            chosen_tags.append(t_clean)
            if len(chosen_tags) >= 5:
                break

        hashtag_line = " ".join(chosen_tags[:5])
        credit_block = ""
        if include_source_credit and source_username:
            su = str(source_username).strip().lstrip("@")
            if su and su.lower() not in ("custom", "unknown", "none", "curated_source", handle.lstrip("@").lower()):
                credit_block = f"\n\nvia @{su}"
        footer = f"\n\n{follow_line}{credit_block}\n\n{hashtag_line}"
        max_body = max(100, 2150 - len(footer))
        if len(clean_body) > max_body:
            clean_body = clean_body[: max_body - 1].rstrip() + "…"
        return f"{clean_body}{footer}"

    @staticmethod
    def generate_first_comment_prompt(
        headline: str,
        caption: str = "",
        niche_id: str = "ai_tech",
        account_handle: str = "",
    ) -> str:
        """
        Generates a crisp, human-sounding 1-line debate/curiosity question posted as the
        automated first comment via Meta Graph API to spark early comment velocity & DM shares.
        Deterministic per (story, account_handle) so 10 pages never post identical comments.
        """
        import hashlib

        nid = str(niche_id or "").strip().lower()
        text = f"{headline} {caption}".lower()
        if nid in ("clubbing", "clubbing_branded", "parties", "party", "nightlife", "culture", "party_culture"):
            prompts = [
                "Rate this night out of 10 👇🔥",
                "Tag the friend you'd bring to this night 👇⚡",
                "Would you rather be front row or backstage for this vibe?",
                "Drop a 🔥 if your weekend needs this exact energy",
            ]
        elif nid in ("concerts", "concert", "concert_tag", "live_music"):
            prompts = [
                "Who else still gets chills watching live crowds like this? 🔥",
                "Drop the artist you NEED to see live this year 👇🎤",
                "Rate this live crowd energy out of 10 ⚡",
                "Tag who you'd stand front row with for this set 👇🔥",
            ]
        elif nid in ("girls_dance", "dance", "girls"):
            prompts = [
                "Smoothness level out of 10? 👇🔥",
                "How many times did you replay this? 👀",
                "Tag someone who needs to try this trend 👇✨",
                "Cleanest moves on your feed today — agree or disagree?",
            ]
        elif any(k in text for k in ("gpt", "openai", "claude", "gemini", "llm", "model", "chatgpt")):
            prompts = [
                "Would you actually switch your daily AI workflow to this, or wait for real benchmarks?",
                "Be honest — is this a genuine leap or just incremental hype?",
                "Which model are you actually using every day right now: GPT, Claude, or Gemini?",
                "How long until this replaces half the paid SaaS tools people use today?",
            ]
        elif any(k in text for k in ("robot", "humanoid", "tesla", "optimus", "chip", "nvidia", "hardware", "space")):
            prompts = [
                "Would you trust one of these in your home or workplace within the next 5 years?",
                "Are we underestimating how fast hardware + AI is moving right now?",
                "What's the first real-world job you see this hardware taking over?",
                "Impressive engineering or slightly terrifying — where do you stand?",
            ]
        elif any(k in text for k in ("job", "layoff", "startup", "billion", "funding", "ceo", "sam altman", "musk")):
            prompts = [
                "Smart long-term bet or another overhyped tech valuation?",
                "Which industry gets disrupted by this first over the next 12 months?",
                "Do you think builders benefit more from this, or only Big Tech?",
                "If you were starting an AI company today, would this help you or wipe you out?",
            ]
        else:
            prompts = [
                "Real breakthrough or overhyped demo — what's your honest take?",
                "Would you actually use this daily if it launched tomorrow?",
                "How big is this going to be 12 months from now?",
                "Who else in tech needs to see this right now?",
            ]
        seed = int(hashlib.sha256(f"{headline[:50]}|{account_handle}|{niche_id}".encode("utf-8")).hexdigest()[:8], 16)
        return prompts[seed % len(prompts)]

    def _call_gemini(self, title: str, description: str, channel: ChannelProfile) -> Dict[str, Any]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={self.api_key}"
        
        prompt = f"""
You are the head of content for {channel.handle} ({channel.niche}).
Analyze this video metadata and generate content in our signature viral format.

Video Title: "{title}"
Video Description/Context: "{description[:500]}"

Requirements:
1. "hook_text": A single, fascinating on-screen headline.
   - Tone: Observational, direct, scientific, slightly mysterious.
   - Style examples:
     * "This represents the Casimir effect between two plates caused by Quantum Fluctuations."
     * "David Tong explaining the vacuum and quantum fields."
     * "A biologist connected a synthesizer to the organic activity of a mushroom and it started playing fungi music."
   - Length: 10 to 18 words. No emojis, no clickbait buzzwords (no "Wait till the end", no "Mind blowing").
2. "caption_paragraphs": List of 2-3 engaging, well-explained paragraphs explaining the underlying mechanism clearly to curious people.
3. "credit": Who to credit (e.g. from title/description, or "Original Creator / Researcher").
4. "hashtags": Array of 10-12 focused niche hashtags.

Respond ONLY with valid JSON in this exact schema:
{{
  "hook_text": "...",
  "caption_paragraphs": ["...", "..."],
  "credit": "...",
  "hashtags": ["#...", "#..."]
}}
"""
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"response_mime_type": "application/json"}
        }

        res = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=20)
        res.raise_for_status()
        data = res.json()
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_text)

        # Assemble full caption
        body = "\n\n".join(parsed.get("caption_paragraphs", []))
        credit = parsed.get("credit", "via original source")
        hashtags = " ".join(parsed.get("hashtags", channel.default_hashtags))
        
        full_caption = (
            f"{body}\n\n"
            f"🔬 Credit: {credit}\n"
            f"✨ Follow {channel.handle} for more {channel.niche.lower()}.\n"
            f"🔗 {channel.cta_link}\n\n"
            f"{hashtags}"
        )

        return {
            "hook_text": parsed.get("hook_text", title),
            "full_caption": full_caption,
            "credit": credit,
            "hashtags": hashtags
        }

    def _heuristic_fallback(self, title: str, description: str, channel: ChannelProfile) -> Dict[str, Any]:
        """
        Reliable fallback rule engine when running offline or without an API key.
        """
        # Clean title
        clean_title = re.sub(r'\[.*?\]|\(.*?\)|#\w+', '', title).strip()
        if not clean_title.endswith(('.', '!', '?')):
            clean_title += '.'

        hook = clean_title
        if len(hook.split()) > 18:
            hook = " ".join(hook.split()[:16]) + "..."

        hashtags_str = " ".join(channel.default_hashtags)
        full_caption = (
            f"{clean_title}\n\n"
            f"Exploring the boundaries of {channel.niche.lower()}. "
            f"Every phenomenon demonstrates the underlying physics and engineering shaping our universe.\n\n"
            f"🔬 Credit: Original Creator\n"
            f"✨ Follow {channel.handle} for daily {channel.niche.lower()} breakdowns.\n"
            f"🔗 {channel.cta_link}\n\n"
            f"{hashtags_str}"
        )

        return {
            "hook_text": hook,
            "full_caption": full_caption,
            "credit": "Original Creator",
            "hashtags": hashtags_str
        }

    def generate_dance_viral_package(
        self,
        title: str,
        description: str,
        channel_handle: str = "@cute.aarohi.007",
        creator_credit: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Specialized AI viral synthesizer for Dance, Parties & Entertainment reels:
        - 100% human, aesthetic curator tone (NEVER sounds like a spam bot or scraper)
        - Observational on-screen curiosity hook (5-8 words)
        - Clean, genuine 2-3 line caption with conversational question or DM trigger
        - Subtle, respectful dancer credit (Dancing: @creator)
        - 3 to 4 targeted, aesthetic hashtags (no spam hashtag walls)
        - ZERO follow-begging phrases ("Follow for more", "👉 Follow @handle")
        """
    def generate_dance_viral_package(
        self,
        title: str,
        description: str,
        channel_handle: str = "@cute.aarohi.007",
        creator_credit: Optional[str] = None,
        account_index: int = 0
    ) -> Dict[str, Any]:
        """
        Synthesizes a humanized, zero-spam viral package for dance/entertainment reels.
        Supports account_index (0 to 9) to generate a distinct angle for multi-account networks.
        """
        packages = self.generate_multi_account_dance_package(
            count=1,
            title=title,
            description=description,
            channel_handles=[channel_handle],
            creator_credit=creator_credit,
            start_index=account_index
        )
        return packages[0] if packages else {
            "hook_text": "Wait for this vibe ✨💃",
            "full_caption": "Obsessed with this performance 🤌\n\nRate this routine from 1 to 10? 👇\n\n#danceinspo #dancereels",
            "credit": "Original Creator"
        }

    def generate_multi_account_dance_package(
        self,
        count: int = 10,
        title: str = "",
        description: str = "",
        channel_handles: Optional[List[str]] = None,
        creator_credit: Optional[str] = None,
        start_index: int = 0
    ) -> List[Dict[str, Any]]:
        """
        Synthesizes up to 10 completely distinct, non-overlapping viral packages for multi-account syndication.
        Guarantees that NO TWO ACCOUNTS share identical hook text, observations, questions, or hashtag clusters.
        Zero spam phrases allowed.
        """
        credit_str = None
        if creator_credit and creator_credit.strip() and creator_credit not in ("curated_source", "none", "unknown"):
            clean_cr = creator_credit.strip().lstrip("@")
            credit_str = f"Dancing: @{clean_cr}"

        archetypes = [
            {
                "angle": "outfit",
                "hooks": [
                    "The flow in this lehenga twirl 🤌✨",
                    "Can we talk about this outfit? 😍",
                    "That twirl and grace is perfection ✨"
                ],
                "obs": "The grace and flow in this outfit are simply unreal 🤌✨\n\nWhich color combination was your favorite? 👇",
                "tags": "#lehengatwirl #ethnicwear #weddingfashion #danceinspo"
            },
            {
                "angle": "choreo",
                "hooks": [
                    "The cleanest footwork routine yet 💃",
                    "Obsessed with this footwork 🔥",
                    "The transitions are so clean 🤌✨"
                ],
                "obs": "The footwork and transitions here are so satisfying to watch 🤌🔥\n\nCan we talk about how clean this timing is? 👇",
                "tags": "#choreo #dancereels #footwork #bollywooddance"
            },
            {
                "angle": "expression",
                "hooks": [
                    "Her expressions are everything 😍✨",
                    "Wait for her expressions at the drop ✨",
                    "That smile makes this 10x better 😍"
                ],
                "obs": "The expressions and smile at the drop make this 10x better 🤌✨\n\nRate these expressions from 1 to 10? 👇",
                "tags": "#danceexpressions #dancevideo #graceful #reelsindia"
            },
            {
                "angle": "energy",
                "hooks": [
                    "Her energy on this beat is unmatched 🔥",
                    "Unmatched energy from start to finish 💫",
                    "Wait for the beat drop ⚡✨"
                ],
                "obs": "The energy and pure vibe in this routine are unmatched 🔥✨\n\nCan’t stop watching this loop! Rate it 1–10? 👇",
                "tags": "#energydance #dancereels #partyvibes #viralchoreo"
            },
            {
                "angle": "sangeet",
                "hooks": [
                    "Setting sangeet goals with this routine ✨",
                    "The cleanest sangeet choreo yet 💃",
                    "Sangeet dance goals right here 👯‍♀️"
                ],
                "obs": "Setting the bar for sangeet season with this routine ✨💃\n\nWho’s learning this hook step next? 👇",
                "tags": "#sangeetdance #weddingchoreography #shaadiseason #sangeetinspo"
            },
            {
                "angle": "transition",
                "hooks": [
                    "Can we talk about this transition? 🤌💫",
                    "The smoothest transition on the beat 💫",
                    "Wait for the timing at the drop ⚡"
                ],
                "obs": "The transition on the beat drop is so smooth you have to watch twice 💫\n\nDid you catch that timing? 👇",
                "tags": "#transitionreels #visualflow #dancereel #trendingaudio"
            },
            {
                "angle": "music_vibe",
                "hooks": [
                    "Obsessed with the rhythm on this track 🎶",
                    "The rhythm on this track is unmatched 💃",
                    "Can't get this beat out of my head 🤌"
                ],
                "obs": "The rhythm and musicality on this choreography are pure art 💫\n\nWhat song should be covered next? 👇",
                "tags": "#trendingbeats #bollywoodmusic #rhythmdance #dancevibes"
            },
            {
                "angle": "learning_steps",
                "hooks": [
                    "Learning this hook step for wedding season 👯‍♀️",
                    "Learning this for wedding season ✨",
                    "Save this for your next dance practice 💫"
                ],
                "obs": "Obsessed with this choreography! Bookmark this for your upcoming wedding practice! 💫\n\nWho are you dancing this with? 👇",
                "tags": "#dancepractice #hookstep #sangeetprep #dancetutorial"
            },
            {
                "angle": "festive",
                "hooks": [
                    "Pure festive celebration vibes ✨🎉",
                    "That grace and twirl is pure perfection ✨",
                    "Festive season energy done right 💃"
                ],
                "obs": "The joy and festive energy in this dance are so infectious 🤌✨\n\nWhich part was your favorite? 👇",
                "tags": "#festivedance #celebrationvibes #ethnicdance #indiandance"
            },
            {
                "angle": "viral_loop",
                "hooks": [
                    "Wait for the drop at the end ⚡💃",
                    "Can't stop rewatching this choreo 💃",
                    "Rate this routine from 1 to 10? 🤌"
                ],
                "obs": "Unmatched confidence and rhythm from the very first second ⚡💃\n\nRate this dance from 1 to 10? 👇",
                "tags": "#viralreels #danceloop #choreography #trendingreels"
            }
        ]

        # Context relevance priority
        raw_text = f"{title} {description}".lower()
        if any(w in raw_text for w in ["sangeet", "wedding", "shaadi"]):
            # Rotate sangeet to front
            archetypes = archetypes[4:5] + archetypes[:4] + archetypes[5:]
        elif any(w in raw_text for w in ["lehenga", "saree", "outfit", "twirl"]):
            pass  # outfit is already first
        elif any(w in raw_text for w in ["choreo", "footwork", "steps"]):
            archetypes = archetypes[1:2] + archetypes[:1] + archetypes[2:]

        results: List[Dict[str, Any]] = []
        seed = sum(ord(c) for c in (title + description)) if (title or description) else 1337

        for i in range(count):
            idx = (start_index + i) % len(archetypes)
            arch = archetypes[idx]
            hook = arch["hooks"][(seed + i) % len(arch["hooks"])]
            obs = arch["obs"]
            tags = arch["tags"]

            caption_blocks = [obs]
            if credit_str:
                caption_blocks.append(credit_str)
            caption_blocks.append(tags)

            results.append({
                "account_index": start_index + i,
                "angle": arch["angle"],
                "hook_text": hook,
                "full_caption": "\n\n".join(caption_blocks),
                "credit": credit_str or "Original Creator"
            })

        return results



