# V2 Multi-Assistant Prompts & Contracts

## 1. Three Independent Drafting Personas (Step V2-1)

All 3 assistants receive `brief.md`, `brand-voice.md`, and the SEO Draft Template from `prompts-v1.md`, **without seeing each other's drafts**:

- **Assistant A (`draft_a.md`) — SEO Growth Strategist**:
  - Prioritize search intent alignment, SERP gap coverage, semantic keyword clustering, snippet-friendly headings, and FAQ structure.
- **Assistant B (`draft_b.md`) — Industry Deep-Dive Writer**:
  - Prioritize technical/practical depth, step-by-step workflows, honest trade-offs, decision frameworks, and E-E-A-T credibility.
- **Assistant C (`draft_c.md`) — Conversion Copywriter**:
  - Prioritize scroll-stopping intro hooks, reader empathy, vivid real-world scenarios, scannable storytelling, and frictionless product/CTA integration.

---

## 2. Anonymous Cross-Review Ballot Format (Step V2-2)

Each assistant evaluates **only the 2 anonymized drafts assigned to it** by `score_reviews.py anonymize` (strictly excluding its own draft).

### Draft Evaluation Rubric (100 Points)
- `seo_potential` (0–25): Intent match, keyword architecture, metadata clickability.
- `information_gain` (0–25): Originality, depth, actionable frameworks vs. generic fluff.
- `structure_clarity` (0–25): Logical flow, scannability, completeness of outline.
- `conversion_fit` (0–25): Natural brand/product placement and reader-aligned CTA.

### Required JSON Ballot (`v2_candidates/ballot_<a|b|c>.json`)
```json
{
  "reviewer": "a",
  "evaluations": [
    {
      "anonymous_id": "Draft-2",
      "scores": {
        "seo_potential": 22,
        "information_gain": 23,
        "structure_clarity": 21,
        "conversion_fit": 20
      },
      "strengths": [
        "Concrete comparison matrix in H2-3 directly answers commercial intent"
      ],
      "weaknesses": [
        "Meta title slightly too generic"
      ],
      "borrowable_ideas": [
        "Keep the troubleshooting table even if another draft wins"
      ]
    },
    {
      "anonymous_id": "Draft-3",
      "scores": {
        "seo_potential": 20,
        "information_gain": 19,
        "structure_clarity": 22,
        "conversion_fit": 23
      },
      "strengths": [
        "Strong pain-point opening hook"
      ],
      "weaknesses": [
        "Needs deeper comparison criteria"
      ],
      "borrowable_ideas": [
        "Opening story framing"
      ]
    }
  ],
  "preferred_id": "Draft-2",
  "rationale": "Stronger information gain and clearer SERP differentiation."
}
```

---

## 3. Dual-Assistant Final Review Roles (Step V2-4)

After the Main Agent writes `article_v<N>.md`, **Assistant B** and **Assistant C** independently inspect it in parallel.

### Assistant B — SEO, Depth & Factual Reviewer
Focus exclusively on:
1. Search intent satisfaction & keyword naturalness (cross-check with `lint_r<N>.json`).
2. Information gain, practical depth, and E-E-A-T signals.
3. Unsupported claims or fabricated data (flag anything needing `[DATA_NEEDED]` or softening).

### Assistant C — Readability, Voice & Conversion Reviewer
Focus exclusively on:
1. Intro hook strength, pacing, scannability, and paragraph rhythm.
2. AI-slop / cliché detection and adherence to `brand-voice.md`.
3. Naturalness of product mentions, internal link anchors, and closing CTA effectiveness.

### Required Review Output Structure (JSON or Structured Markdown)
```json
{
  "reviewer": "b",
  "role": "SEO & Depth Reviewer",
  "score": 88,
  "passed": true,
  "blockers": [],
  "suggested_edits": [
    {
      "location": "H2: ...",
      "issue": "...",
      "fix": "..."
    }
  ],
  "summary": "One-sentence overall verdict."
}
```

Pass threshold per reviewer: `score >= 85` AND `len(blockers) == 0` AND `passed == true`.
Both Assistant B and Assistant C must pass (plus `seo_lint.py` 0 blockers) for the round to pass.
