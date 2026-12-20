# SEO & Editorial Quality Rubric (100 Points)

Every article undergoes two layers of verification before human review:
1. **Layer 1 — Deterministic Lint (`scripts/seo_lint.py`)**: Objective checks (blockers must be `0`).
2. **Layer 2 — Structured Editorial Rubric (Below)**: 4 dimensions × 25 points = 100 points.

## Pass / Fail Thresholds
An article **PASSES** a check round only if **ALL** conditions hold:
- `seo_lint.py` reports **0 blockers**.
- **Total Rubric Score ≥ 85 / 100**.
- **Every single dimension ≥ 18 / 25**.

## Max Retry Policy
- Maximum **3 verification rounds** per article (`round = 1, 2, 3`).
- If PASS on Round 1 or 2 → stop immediately and push to Human Review.
- If still FAIL on Round 3 → stop automatically and push to Human Review with a clear **Remaining Risks** list.

---

## Scoring Dimensions

### 1. Search Intent & SEO Structure (0–25)
- **22–25**: Nails the primary search intent within the first 100 words; clean H1→H2→H3 hierarchy; primary and secondary keywords woven naturally into Title, H1, intro, and subheadings; strong Meta Title & Description with clear click appeal; FAQ or quick-takeaway block answers follow-up queries.
- **18–21**: Matches intent and covers main subtopics, minor meta or heading polish needed.
- **< 18 (Fail)**: Misses search intent, keyword stuffing, chaotic heading hierarchy, or weak/missing meta tags.

### 2. Information Gain & E-E-A-T Credibility (0–25)
- **22–25**: Delivers concrete frameworks, real-world scenarios, trade-offs, checklists, or comparison tables that beat generic top-10 SERP filler; honest limitations; zero fabricated stats (explicit `[DATA_NEEDED]` markers where real numbers belong).
- **18–21**: Useful and accurate, though parts feel somewhat standard.
- **< 18 (Fail)**: Shallow platitudes, repetitive padding, unverified/made-up statistics, or factually shaky claims.

### 3. Readability & Anti-AI-Slop Naturalness (0–25)
- **22–25**: Crisp hook; varied sentence rhythm; short skimmable paragraphs (2–4 sentences); concrete examples instead of abstract adjectives; zero obvious AI clichés; voice matches `brand-voice.md`.
- **18–21**: Generally readable, with a few stiff transitions or slightly wordy paragraphs.
- **< 18 (Fail)**: Heavy "AI-sounding" prose, wall-of-text paragraphs, repetitive phrasing, or robotic summaries.

### 4. Commercial Value & Natural Conversion (0–25)
- **22–25**: Product/brand mention feels earned and genuinely helpful; internal link anchors make sense for topical authority; closing CTA matches the reader's funnel stage without feeling spammy.
- **18–21**: Product/CTA present and acceptable, could be tied more smoothly to reader pain points.
- **< 18 (Fail)**: Missing CTA/internal link hooks entirely, OR overly pushy/salesy tone that hurts trust.

---

## Anti-AI-Cliché Watchlist (Checked by `seo_lint.py` & Reviewers)

### English Overused AI Clichés
- `in today's fast-paced world`, `in the ever-evolving landscape`, `in conclusion` (as a lazy wrap-up heading), `delve into`, `delving into`, `tapestry`, `testament to`, `game-changer`, `unlock the power of`, `revolutionize`, `it is important to note that`, `without further ado`, `leverage the power of`, `elevate your`, `realm of`, `navigate the complexities`

### Chinese Overused AI Clichés
- `在当今快节奏的时代`, `随着科技的飞速发展`, `在数字化浪潮下`, `总而言之`, `综上所述`, `不容忽视的是`, `毫无疑问`, `换句话说`, `赋能`, `抓手`, `闭环` (when used as empty buzzwords outside business/tech context), `助力您轻松实现`, `开启全新篇章`
