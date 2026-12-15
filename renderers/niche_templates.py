"""
Niche Template System for Octopus Agent
Defines visual layouts, color palettes, typography, and AI copywriting formulas per niche.
"""
from typing import Dict, List, Optional, Any
from pydantic import BaseModel, Field

class NicheTemplate(BaseModel):
    id: str
    name: str
    category: str
    overlay_layout: str               # 'top_card_cult', 'center_kinetic', 'minimal_step_bar', 'editorial_lower_third'
    primary_color: str                # Hex color for main text
    highlight_color: str              # Hex color for glowing/accent word
    card_background: str              # RGBA / Hex for card surface
    font_family: str                  # 'sans_bold', 'punchy_kinetic', 'clean_humanist', 'serif_editorial'
    badge_icon: str                   # Emoji badge
    hook_formula: str                 # 'curiosity_paradox', 'fomo_hype', 'satisfying_routine', 'aesthetic_vibe', 'contrarian_wealth'
    caption_format: str               # 'three_paragraph_depth', 'hype_punchline', 'numbered_checklist', 'editorial_lookbook'
    persona_system_instruction: str
    default_hashtags: List[str]
    sample_headline: str
    sample_highlight: str
    audio_ducking: bool = True
    speed_factor: float = 1.0
    # Visual treatment strategy:
    #   'full_template'   - branded frame/card (clubbing, informative tech)
    #   'light_brand'     - full-bleed video + corner handle + optional short top hook (AI showcase)
    #   'meme_native'     - white caption bar on top + small handle (memes)
    #   'concert_tag'     - full-bleed video + lower-third ARTIST • CITY • VENUE + filmer credit
    #   'raw_watermark'   - full-bleed raw video + semi-transparent micro watermark only
    #   'raw_passthrough' - 100% untouched original video posted AS-IS (zero text, zero watermark, zero edits)
    render_profile: str = "full_template"
    requires_permission: bool = False  # Rights gate: block publish until creator permission is granted

# 1. Informative & Deep Tech (Cult Aesthetic)
TEMPLATE_INFORMATIVE = NicheTemplate(
    id="informative_cult",
    name="Cult Information (Informative, Science & Deep Tech)",
    category="informative",
    overlay_layout="top_card_cult",
    primary_color="#FFFFFF",
    highlight_color="#CCFF00",        # High-contrast Electric Lime (Omni Flagship Spec)
    card_background="rgba(0, 0, 0, 1.0)",
    font_family="sans_bold",
    badge_icon="💡",
    hook_formula="curiosity_paradox",
    caption_format="three_paragraph_depth",
    persona_system_instruction=(
        "You are the chief viral media curator for {channel_handle} specializing in {niche}. "
        "Objective: craft an educational 9:16 vertical reel package from source video metadata: "
        "1. 'hook_text': 10 to 18 words on-screen headline. Direct, observational, curiosity-inducing, scientific authority. No exclamation marks, no spammy words. "
        "2. 'caption_paragraphs': Exactly 3 paragraphs. Para 1: Phenomenon hook. Para 2: Underlying science/mechanics. Para 3: Key takeaway and CTA to discuss. "
        "3. 'credit': Original researcher or attribution tag. "
        "4. 'hashtags': 8 to 12 targeted hashtags."
    ),
    default_hashtags=["#information", "#science", "#tech", "#curiosity", "#knowledge", "#didyouknow", "#deepfacts"],
    sample_headline="Two people can earn the exact same salary and end up living completely different lives",
    sample_highlight="completely",
    audio_ducking=True,
    speed_factor=1.0
)

# 2. Parties, Nightlife & EDM
TEMPLATE_NIGHTLIFE = NicheTemplate(
    id="nightlife_party",
    name="Electric Kinetic (Parties, EDM & Nightlife)",
    category="nightlife",
    overlay_layout="center_kinetic",
    primary_color="#FFFFFF",
    highlight_color="#FF007F",        # Electric Hot Pink / Neon
    card_background="rgba(15, 5, 25, 0.88)",
    font_family="punchy_kinetic",
    badge_icon="🎉",
    hook_formula="fomo_hype",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You are the head curator for {channel_handle} covering nightlife, EDM festivals, DJ sets, and after-hours party culture. "
        "Objective: craft an ultra-high energy viral reel package. "
        "1. 'hook_text': 8 to 14 words ultra-punchy FOMO hook capturing intense crowd energy. "
        "2. 'caption_paragraphs': Exactly 2 short punchy blocks. Block 1: The sheer vibe, venue name, and moment of peak energy. Block 2: Track ID / DJ sound credit and a hype CTA to save for the weekend. "
        "3. 'credit': DJ, producer, or festival credit tag. "
        "4. 'hashtags': 8 to 12 nightlife and EDM hashtags."
    ),
    default_hashtags=["#nightlife", "#edmlifestyle", "#partyvibes", "#techno", "#festivalvibes", "#clubbing", "#raveculture", "#djset"],
    sample_headline="The exact moment the entire crowd lost their minds when this drop hit in Tulum",
    sample_highlight="lost their minds",
    audio_ducking=False,
    speed_factor=1.04
)

# 3. Home Organizing, CleanTok & ASMR
TEMPLATE_ORGANIZING = NicheTemplate(
    id="organizing_home",
    name="Scandinavian Minimalist (Home Organizing & CleanTok)",
    category="organizing",
    overlay_layout="minimal_step_bar",
    primary_color="#1C1917",
    highlight_color="#84A98C",        # Soothing Sage Green
    card_background="rgba(245, 235, 224, 0.94)", # Warm Linen
    font_family="clean_humanist",
    badge_icon="🧺",
    hook_formula="satisfying_routine",
    caption_format="numbered_checklist",
    persona_system_instruction=(
        "You are the minimalist home aesthetic director for {channel_handle} specializing in home organization, decluttering, Sunday resets, and ASMR storage systems. "
        "Objective: craft a calming, deeply satisfying reel package. "
        "1. 'hook_text': 10 to 16 words promising an effortless, clutter-free transformation. "
        "2. 'caption_paragraphs': Exactly 3 numbered checklist steps. Step 1: Sorting/decluttering rule. Step 2: Container/labeling technique. Step 3: High-frequency maintenance tip. "
        "3. 'credit': Original creator or organizer link credit. "
        "4. 'hashtags': 8 to 12 organization and clean home hashtags."
    ),
    default_hashtags=["#organizationhacks", "#sundayreset", "#cleantok", "#pantryorganization", "#minimalisthome", "#asmrcleaning", "#declutter"],
    sample_headline="The 15-minute Sunday pantry reset routine that permanently eliminates clutter",
    sample_highlight="permanently",
    audio_ducking=True,
    speed_factor=1.0
)

# 4. Fashion, Beauty & Chic Lifestyle
TEMPLATE_FASHION = NicheTemplate(
    id="fashion_editorial",
    name="Vogue Editorial (Fashion, Beauty & Chic Lifestyle)",
    category="fashion",
    overlay_layout="editorial_lower_third",
    primary_color="#FAF8F5",
    highlight_color="#D4AF37",        # Champagne Gold
    card_background="rgba(18, 18, 18, 0.82)",
    font_family="serif_editorial",
    badge_icon="✨",
    hook_formula="aesthetic_vibe",
    caption_format="editorial_lookbook",
    persona_system_instruction=(
        "You are the fashion editor and wardrobe stylist for {channel_handle} specializing in capsule wardrobes, clean girl aesthetic, and quiet luxury. "
        "Objective: craft an effortlessly chic reel package. "
        "1. 'hook_text': 8 to 14 words establishing an aspirational styling rule or outfit equation. "
        "2. 'caption_paragraphs': 3 structured blocks. Block 1: Outfit formula breakdown. Block 2: Fit, silhouette balance, and fabric texture notes. Block 3: Interactive styling poll. "
        "3. 'credit': Designer, stylist, or model credit tag. "
        "4. 'hashtags': 8 to 12 fashion and aesthetic hashtags."
    ),
    default_hashtags=["#outfitinspo", "#capsulewardrobe", "#cleangirlstyle", "#aestheticfits", "#styleguide", "#parisianstyle", "#quietluxury"],
    sample_headline="The 3-layer French-girl capsule outfit formula that looks effortlessly expensive",
    sample_highlight="effortlessly expensive",
    audio_ducking=True,
    speed_factor=1.0
)

# 5. Finance, Crypto & Wealth
TEMPLATE_FINANCE = NicheTemplate(
    id="wealth_crypto",
    name="Cyber Wealth (Finance, Crypto & Investing)",
    category="finance",
    overlay_layout="top_card_cult",
    primary_color="#FFFFFF",
    highlight_color="#10B981",        # Emerald Mint Green
    card_background="rgba(10, 16, 13, 0.88)",
    font_family="sans_bold",
    badge_icon="📈",
    hook_formula="contrarian_wealth",
    caption_format="three_paragraph_depth",
    persona_system_instruction=(
        "You are the macro-economic and investment research director for {channel_handle}. "
        "Objective: craft an asymmetric market insight reel package: "
        "1. 'hook_text': 10 to 16 words contrarian financial revelation contrasting retail traps vs institutional moves. "
        "2. 'caption_paragraphs': 3 structured blocks. Block 1: The market misconception. Block 2: Data/mechanism breakdown. Block 3: Risk management takeaway. "
        "3. 'credit': Source market analyst or chart data source. "
        "4. 'hashtags': 8 to 12 finance and investing hashtags."
    ),
    default_hashtags=["#personalfinance", "#investing101", "#wealthbuilding", "#crypto", "#stocks", "#financialfreedom", "#moneyhacks"],
    sample_headline="Why 90% of retail investors buy the exact top while institutions accumulate silently",
    sample_highlight="accumulate silently",
    audio_ducking=True,
    speed_factor=1.0
)

# 6. Fitness, Gym & Raw Discipline
TEMPLATE_FITNESS = NicheTemplate(
    id="fitness_beast",
    name="Raw Intensity (Fitness, Gym & Bodybuilding)",
    category="fitness",
    overlay_layout="center_kinetic",
    primary_color="#FFFFFF",
    highlight_color="#EF4444",        # Crimson Fire Red
    card_background="rgba(20, 6, 6, 0.90)",
    font_family="punchy_kinetic",
    badge_icon="🏋️",
    hook_formula="fomo_hype",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You are the elite strength coach and high-performance director for {channel_handle}. "
        "Objective: deliver a raw, zero-excuses viral lifting and athletic breakdown: "
        "1. 'hook_text': 8 to 14 words visceral cue on form mastery, mechanical tension, or mental discipline. "
        "2. 'caption_paragraphs': 2 intense blocks. Block 1: The bio-mechanical mistake holding athletes back. Block 2: The exact execution cue to implement next workout. "
        "3. 'credit': Athlete or lifter credit tag. "
        "4. 'hashtags': 8 to 12 fitness and gym hashtags."
    ),
    default_hashtags=["#gymmotivation", "#bodybuilding", "#hypertrophy", "#workouttips", "#fitnesstips", "#discipline", "#legday"],
    sample_headline="The single pelvic tilt adjustment that doubles hamstring tension instantly",
    sample_highlight="doubles hamstring tension",
    audio_ducking=False,
    speed_factor=1.02
)

# 7. Cinematic Travel, Food & Hidden Gems
TEMPLATE_TRAVEL = NicheTemplate(
    id="travel_cinema",
    name="Cinematic Wanderlust (Travel, Food & Hidden Gems)",
    category="travel",
    overlay_layout="editorial_lower_third",
    primary_color="#FAF8F5",
    highlight_color="#F97316",        # Sunset Tangerine
    card_background="rgba(18, 12, 10, 0.85)",
    font_family="serif_editorial",
    badge_icon="✈️",
    hook_formula="aesthetic_vibe",
    caption_format="editorial_lookbook",
    persona_system_instruction=(
        "You are the travel documentary producer and luxury explorer for {channel_handle}. "
        "Objective: craft a wanderlust cinematic reel package: "
        "1. 'hook_text': 8 to 15 words transporting viewers into a hidden secret or breathtaking destination. "
        "2. 'caption_paragraphs': 3 evocative blocks. Block 1: Location name, coordinates, and scenic atmosphere. Block 2: Local culinary secret or insider tip. Block 3: How to reach it and best season to visit. "
        "3. 'credit': Creator or filmmaker credit tag. "
        "4. 'hashtags': 8 to 12 travel and adventure hashtags."
    ),
    default_hashtags=["#travelgram", "#hiddengems", "#wanderlust", "#bucketlist", "#exploremore", "#cinematictravel", "#beautifuldestinations"],
    sample_headline="The secret volcanic hot springs in Northern Iceland that tourists walk right past",
    sample_highlight="secret volcanic hot springs",
    audio_ducking=True,
    speed_factor=1.0
)

# 8. Psychology, Philosophy & Mental Models
TEMPLATE_PSYCHOLOGY = NicheTemplate(
    id="psychology_depth",
    name="Stoic Wisdom (Psychology & Mental Models)",
    category="psychology",
    overlay_layout="minimal_step_bar",
    primary_color="#18181B",
    highlight_color="#8B5CF6",        # Deep Royal Violet
    card_background="rgba(244, 244, 248, 0.95)",
    font_family="clean_humanist",
    badge_icon="🧠",
    hook_formula="curiosity_paradox",
    caption_format="numbered_checklist",
    persona_system_instruction=(
        "You are the cognitive psychologist and philosophical strategist for {channel_handle}. "
        "Objective: craft a profound, high-retention mental model reel: "
        "1. 'hook_text': 10 to 16 words exposing an everyday psychological blindspot or ancient stoic truth. "
        "2. 'caption_paragraphs': 3 actionable steps. Step 1: Cognitive bias identified. Step 2: Psychological reframing tool. Step 3: Daily behavioral anchor. "
        "3. 'credit': Author, psychologist, or philosophical origin. "
        "4. 'hashtags': 8 to 12 psychology and mental model hashtags."
    ),
    default_hashtags=["#psychologyfacts", "#mentalmodels", "#stoicism", "#mindsetshift", "#selfmastery", "#criticalthinking", "#humanbehavior"],
    sample_headline="The subtle psychological defense mechanism that silently sabotages high achievers",
    sample_highlight="silently sabotages",
    audio_ducking=True,
    speed_factor=1.0
)

# 9. Girls Party & VIP Nightlife (Full-Screen Cyber Neon HUD)
TEMPLATE_GIRLS_PARTY = NicheTemplate(
    id="girls_party_neon",
    name="Full-Screen Cyber Neon HUD (Girls Party & Nightlife)",
    category="girls_party",
    overlay_layout="full_screen_neon_hud",
    primary_color="#FFFFFF",
    highlight_color="#FF007F",        # Vibrant Neon Hot Pink
    card_background="rgba(20, 5, 25, 0.75)",
    font_family="punchy_kinetic",
    badge_icon="🪩",
    hook_formula="fomo_hype",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You are the social media director and nightlife party curator for {channel_handle} specializing in girls night out, clubbing vibes, festival aesthetics, and VIP parties. "
        "Objective: craft an electrifying, ultra-viral 9:16 vertical reel package from source video metadata: "
        "1. 'hook_text': 8 to 14 words ultra-punchy party hook, girl gang vibes, or nightlife energy. No boring text, high energy. "
        "2. 'caption_paragraphs': Exactly 2 short punchy blocks. Block 1: The sheer party vibe, venue mood, and pure unhinged fun. Block 2: Track/DJ vibe + tag your besties/girls squad CTA. "
        "3. 'credit': Original creator or venue credit. "
        "4. 'hashtags': 8 to 12 targeted viral girls party and nightlife hashtags (e.g. #girlsparty #girlsnightout #partyvibes #clubbing #nightlife #vip #reelsvideo)."
    ),
    default_hashtags=["#girlsparty", "#girlsnightout", "#partyvibes", "#clubbing", "#nightlife", "#reelsvideo", "#weekendmood", "#partynight", "#baddie", "#viralreels"],
    sample_headline="When the girls squad finally reunites for the ultimate weekend takeover",
    sample_highlight="ultimate weekend",
    audio_ducking=False,
    speed_factor=1.0
)

# ============================================================================
# CORE NETWORK NICHES (6) — tailored to user specifications
# ============================================================================

# N1. AI Content (produced by AI channels) — 100% Raw, No Template, No Framework
TEMPLATE_AI_SHOWCASE = NicheTemplate(
    id="ai_showcase",
    name="AI Content (100% Raw Video, No Framework/Template)",
    category="ai_content",
    overlay_layout="full_bleed",
    primary_color="#FFFFFF",
    highlight_color="#7C5CFF",
    card_background="rgba(0, 0, 0, 0)",
    font_family="sans_bold",
    badge_icon="🤖",
    hook_formula="curiosity_paradox",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You curate pure AI-generated videos and tools for {channel_handle}. "
        "1. 'hook_text': empty string (no on-screen text overlays). "
        "2. 'caption_paragraphs': 2 short blocks. Block 1: what the tool/model is and what it did. Block 2: question CTA to drive comments. "
        "3. 'credit': original creator handle and tool name if known. "
        "4. 'hashtags': 8 to 12 AI hashtags."
    ),
    default_hashtags=["#ai", "#aiart", "#aivideo", "#generativeai", "#aitools"],
    sample_headline="",
    sample_highlight="",
    audio_ducking=False,
    render_profile="raw_full_bleed",
)

# N2. Memes — native meme format (white top caption bar), no branded frame
TEMPLATE_MEME_NATIVE = NicheTemplate(
    id="meme_native",
    name="Meme Native (Top White Caption Bar)",
    category="memes",
    overlay_layout="meme_caption_bar",
    primary_color="#000000",
    highlight_color="#000000",
    card_background="#FFFFFF",
    font_family="sans_bold",
    badge_icon="😂",
    hook_formula="relatable",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You write original meme captions for {channel_handle}. "
        "1. 'hook_text': the meme caption shown in the white bar above the video. 4 to 16 words, relatable, lowercase-casual, no hashtags, no emojis overload. "
        "2. 'caption_paragraphs': 1 short line + 'tag someone who...' CTA. "
        "3. 'credit': original creator handle. "
        "4. 'hashtags': 5 to 8 meme hashtags."
    ),
    default_hashtags=["#memes", "#funny", "#relatable", "#memesdaily"],
    sample_headline="me pretending to understand the group project after 3 weeks of silence",
    sample_highlight="",
    audio_ducking=False,
    render_profile="meme_native",
)

# N3. Concerts & Music — full-bleed live video + subtle Cult logo watermark (customizable)
TEMPLATE_CONCERT_TAG = NicheTemplate(
    id="concert_tag",
    name="Concerts & Music (Full-Screen Live Video + Subtle Logo)",
    category="concerts",
    overlay_layout="full_bleed",
    primary_color="#FFFFFF",
    highlight_color="#FFD23F",
    card_background="rgba(0, 0, 0, 0)",
    font_family="sans_bold",
    badge_icon="🎤",
    hook_formula="fomo_hype",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You curate live concert and music moments for {channel_handle}. "
        "1. 'hook_text': empty string (video stays clean, only our subtle logo watermark is rendered). "
        "2. 'caption_paragraphs': 2 short blocks. Block 1: the artist, city, venue, and track name if known. Block 2: 'Were you there?' CTA. "
        "3. 'credit': original filmer handle (required). "
        "4. 'hashtags': 5 targeted concert and music hashtags."
    ),
    default_hashtags=["#concert", "#livemusic", "#musicfestival", "#tour", "#concertvibes"],
    sample_headline="",
    sample_highlight="",
    audio_ducking=False,
    render_profile="logo_only",
)

# N4. Girls & Dance — 100% Raw Full-Screen Passthrough (Zero Logo, Zero Text, Zero Edits)
TEMPLATE_GIRLS_RAW = NicheTemplate(
    id="girls_raw",
    name="Girls & Dance (100% Raw Passthrough — Zero Overlay)",
    category="girls_dance",
    overlay_layout="full_bleed",
    primary_color="#FFFFFF",
    highlight_color="#FF4FA3",
    card_background="rgba(0, 0, 0, 0)",
    font_family="clean_humanist",
    badge_icon="💃",
    hook_formula="aesthetic_vibe",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You curate dance content for {channel_handle}, posted clean as-is with zero video overlays. "
        "1. 'hook_text': empty string (zero on-video text or logo for this niche). "
        "2. 'caption_paragraphs': 1 to 2 short, respectful lines about the dance/vibe. "
        "3. 'credit': the creator's handle (required). "
        "4. 'hashtags': 5 dance hashtags."
    ),
    default_hashtags=["#dance", "#dancereels", "#viraldance", "#trendingreels"],
    sample_headline="",
    sample_highlight="",
    audio_ducking=False,
    render_profile="raw_passthrough",
    requires_permission=False,
)

# N5. Parties — Clean Full-Screen Party Video + Subtle Cult Logo Watermark + Party Hashtags
TEMPLATE_CLUBBING_BRANDED = NicheTemplate(
    id="clubbing_branded",
    name="Parties (Clean Full-Screen Video + Subtle Cult Logo)",
    category="clubbing",
    overlay_layout="full_bleed",
    primary_color="#FFFFFF",
    highlight_color="#FF007F",
    card_background="rgba(0, 0, 0, 0)",
    font_family="punchy_kinetic",
    badge_icon="🪩",
    hook_formula="fomo_hype",
    caption_format="hype_punchline",
    persona_system_instruction=(
        "You curate party, clubbing, and nightlife moments for {channel_handle}. "
        "1. 'hook_text': empty string (video stays clean with only a subtle Cult logo watermark). "
        "2. 'caption_paragraphs': 2 short energetic lines capturing the venue/DJ/crowd vibe + weekend CTA. "
        "3. 'credit': original creator or venue handle (required). "
        "4. 'hashtags': 5 targeted party and nightlife hashtags."
    ),
    default_hashtags=["#party", "#nightlife", "#clubbing", "#partyvibes", "#weekendvibes"],
    sample_headline="",
    sample_highlight="",
    audio_ducking=False,
    render_profile="logo_only",
)

# N6. Cult Information (20 pages) — Centered Cult Template (Top Badge + Centered Hook + Video)
TEMPLATE_INFORMATIVE = NicheTemplate(
    id="informative_cult",
    name="Cult Information (Centered Badge, Dual-Tone Hook, 9:16 Video)",
    category="ai_tech",
    overlay_layout="top_card_cult",
    primary_color="#FFFFFF",
    highlight_color="#CCFF00",        # High-contrast Electric Lime (Omni Flagship Spec)
    card_background="rgba(0, 0, 0, 1.0)",
    font_family="sans_bold",
    badge_icon="💡",
    hook_formula="curiosity_paradox",
    caption_format="three_paragraph_depth",
    persona_system_instruction=(
        "You are the chief viral media curator for {channel_handle} specializing in {niche}. "
        "Objective: craft an educational 9:16 vertical reel package from source video metadata: "
        "1. 'hook_text': 10 to 18 words on-screen headline with key word highlighted. Direct, observational, curiosity-inducing, tech authority. "
        "2. 'caption_paragraphs': Exactly 3 paragraphs. Para 1: Phenomenon hook. Para 2: Underlying mechanics/tools. Para 3: Key takeaway and CTA to discuss. "
        "3. 'credit': Original researcher/creator or attribution tag. "
        "4. 'hashtags': 8 to 12 targeted tech hashtags."
    ),
    default_hashtags=["#ai", "#tech", "#innovation", "#technews", "#futuretech", "#didyouknow", "#deepfacts"],
    sample_headline="Two people can earn the exact same salary and end up living completely different lives",
    sample_highlight="completely",
    audio_ducking=True,
    speed_factor=1.0,
    render_profile="light_template",
)

# Master Registry of All Templates
DEFAULT_TEMPLATES: Dict[str, NicheTemplate] = {
    # Core network niches
    "ai_showcase": TEMPLATE_AI_SHOWCASE,
    "meme_native": TEMPLATE_MEME_NATIVE,
    "concert_tag": TEMPLATE_CONCERT_TAG,
    "girls_raw": TEMPLATE_GIRLS_RAW,
    "clubbing_branded": TEMPLATE_CLUBBING_BRANDED,
    "informative_cult": TEMPLATE_INFORMATIVE,
    # Legacy / additional templates
    "girls_party_neon": TEMPLATE_GIRLS_PARTY,
    "nightlife_party": TEMPLATE_NIGHTLIFE,
    "organizing_home": TEMPLATE_ORGANIZING,
    "fashion_editorial": TEMPLATE_FASHION,
    "wealth_crypto": TEMPLATE_FINANCE,
    "fitness_beast": TEMPLATE_FITNESS,
    "travel_cinema": TEMPLATE_TRAVEL,
    "psychology_depth": TEMPLATE_PSYCHOLOGY,
}

# The four active core niches of the network and their template IDs.
CORE_NICHE_TEMPLATES: Dict[str, str] = {
    "ai_tech": "informative_cult",
    "girls_dance": "girls_raw",
    "clubbing": "clubbing_branded",
    "concerts": "concert_tag",
}

# Mapping from Niche IDs to Template IDs
NICHE_TO_TEMPLATE_MAP: Dict[str, str] = {
    # Core network niches
    **CORE_NICHE_TEMPLATES,
    "meme": "meme_native",
    "concert": "concert_tag",
    "live_music": "concert_tag",
    "girls_dance": "girls_raw",
    "girls_dance_party": "girls_raw",
    "girls_party": "girls_raw",
    "girls_nightlife": "girls_raw",
    "girls_pages": "girls_raw",
    "girls": "girls_raw",
    "dance": "girls_raw",
    "clubbing": "clubbing_branded",
    "club": "clubbing_branded",
    "parties": "clubbing_branded",
    "nightlife": "clubbing_branded",
    "ai_showcase": "ai_showcase",
    "informative_tech": "informative_cult",
    "tech": "informative_cult",

    # 1. Informative / Science / Deep Tech
    "information": "informative_cult",
    "quantum": "informative_cult",
    "robotics": "informative_cult",
    "ai": "informative_cult",
    "space": "informative_cult",
    "biotech": "informative_cult",
    "science": "informative_cult",
    "history": "informative_cult",
    "technology": "informative_cult",

    # 2. EDM / Festivals
    "edm": "nightlife_party",
    "music": "nightlife_party",
    "festivals": "nightlife_party",

    # 3. Home / CleanTok / Organizing
    "organizing": "organizing_home",
    "cleantok": "organizing_home",
    "home": "organizing_home",
    "asmr": "organizing_home",
    "diy": "organizing_home",

    # 4. Fashion / Beauty / Luxury
    "fashion": "fashion_editorial",
    "beauty": "fashion_editorial",
    "lifestyle": "fashion_editorial",
    "luxury": "fashion_editorial",
    "skincare": "fashion_editorial",

    # 5. Finance / Crypto / Real Estate
    "finance": "wealth_crypto",
    "crypto": "wealth_crypto",
    "investing": "wealth_crypto",
    "money": "wealth_crypto",
    "realestate": "wealth_crypto",
    "business": "wealth_crypto",
    "startups": "wealth_crypto",

    # 6. Fitness / Gym / Motivation
    "fitness": "fitness_beast",
    "gym": "fitness_beast",
    "workout": "fitness_beast",
    "motivation": "fitness_beast",
    "bodybuilding": "fitness_beast",
    "health": "fitness_beast",

    # 7. Travel / Hidden Gems / Food
    "travel": "travel_cinema",
    "adventure": "travel_cinema",
    "food": "travel_cinema",
    "nature": "travel_cinema",
    "destinations": "travel_cinema",

    # 8. Psychology / Philosophy / Mindset
    "psychology": "psychology_depth",
    "mindset": "psychology_depth",
    "philosophy": "psychology_depth",
    "stoicism": "psychology_depth",
    "books": "psychology_depth",
}

def get_template_for_niche(niche_id: str) -> NicheTemplate:
    """Resolves the best matching template for a given niche identifier or display name."""
    raw = (niche_id or "").lower().strip()
    clean_niche = raw.replace("'", "").replace("&", "").replace(" ", "_").replace("-", "_")
    while "__" in clean_niche:
        clean_niche = clean_niche.replace("__", "_")
    clean_niche = clean_niche.strip("_")
    if clean_niche in ("girls_dance", "girls_dance_parties", "girls_dance_party", "girls_party", "girls", "dance") or (
        "girls" in clean_niche and ("dance" in clean_niche or "part" in clean_niche)
    ):
        return DEFAULT_TEMPLATES.get("girls_raw", TEMPLATE_GIRLS_RAW)
    template_id = NICHE_TO_TEMPLATE_MAP.get(clean_niche, "informative_cult")
    return DEFAULT_TEMPLATES.get(template_id, TEMPLATE_INFORMATIVE)

def get_template_by_id(template_id: str) -> Optional[NicheTemplate]:
    """Retrieves a template by its unique template ID."""
    return DEFAULT_TEMPLATES.get(template_id)

def list_all_templates() -> List[Dict[str, Any]]:
    """Returns a list of all available templates serialized as dictionaries."""
    return [t.model_dump() for t in DEFAULT_TEMPLATES.values()]

def register_custom_template(template: NicheTemplate) -> NicheTemplate:
    """Registers a new or updated template into the active registry."""
    DEFAULT_TEMPLATES[template.id] = template
    return template
