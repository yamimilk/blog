# V1 Prompts & Output Templates

## 1. SEO Draft Template (`draft.md`)

Use this exact structure when generating `<post_dir>/draft.md`:

```markdown
# SEO Draft: <Working Title>

## 1. Search Intent & Reader Context
- **Primary Keyword**: <keyword>
- **Secondary / LSI Keywords**: <kw1, kw2, kw3, ...>
- **Search Intent**: <Informational / Commercial Investigation / Transactional>
- **Target Reader & Core Pain Point**: <2-3 sentences>
- **Information Gain Angle**: <What unique perspective, checklist, table, or practical breakdown makes this better than generic articles?>

## 2. On-Page SEO Metadata
- **Suggested Slug**: `<kebab-case-slug>`
- **Meta Title**: `<EN: 50-60 chars | ZH: 20-32 chars>`
- **Meta Description**: `<EN: 135-155 chars | ZH: 65-110 chars>`
- **Target Word/Char Count**: `<e.g., 1400-1800 words (EN) or 1800-2800 chars (ZH)>`

## 3. Detailed Article Outline
### H1: <Article Title>
- **Intro Hook**: <Pain point + immediate promise + primary keyword placement>

### H2: <Section 1 Heading>
- Key points:
  - ...
- Concrete example / table / data placeholder: ...

### H2: <Section 2 Heading>
- ### H3: <Sub-section>
- Key points:
  - ...
- Natural internal link / product mention opportunity (if relevant): ...

### H2: <Section N: FAQ or Actionable Checklist>
- 2-4 real reader questions with crisp answers

### Closing & CTA
- Soft wrap-up + funnel-appropriate CTA

## 4. Internal Linking & Conversion Plan
- `[INTERNAL_LINK: anchor -> target page/topic]`
- Product mention placement: <which H2 and why it feels helpful>
```

---

## 2. Article Frontmatter & Writing Checklist (`article_v1.md`)

Every article version **must** begin with YAML frontmatter so `seo_lint.py` and future CMS exporters can parse it reliably:

```markdown
---
title: "<H1 Title>"
slug: "<kebab-case-slug>"
meta_title: "<Meta Title>"
meta_description: "<Meta Description>"
primary_keyword: "<primary keyword>"
secondary_keywords:
  - "<kw1>"
  - "<kw2>"
lang: "<en or zh>"
---

# <H1 Title>

<Article body...>
```

Writing rules:
- Put the primary keyword naturally in the H1, first 100 words (or first 150 Chinese characters), and at least one H2.
- Keep paragraphs short (2–4 sentences). Include at least one structured comparison table, numbered playbook, or concrete checklist.
- Never invent statistics or fake customer stories; use `[DATA_NEEDED: ...]` if real internal data would strengthen a claim.

---

## 3. Self-Verification Report Template (Appended to `review_log.md`)

```markdown
## Self-Check Round <N> (`article_v<N>.md`)

### 1. Deterministic Lint (`seo_lint.py`)
- Blockers: <count>
- Warnings: <count>
- Key lint notes: <summary>

### 2. Rubric Scores (Threshold: Total >= 85, Each >= 18, Blockers == 0)
| Dimension | Score (/25) | Evidence & Deductions |
| :--- | :---: | :--- |
| Search Intent & SEO Structure | X | ... |
| Information Gain & E-E-A-T | X | ... |
| Readability & Anti-AI-Slop | X | ... |
| Commercial Value & CTA | X | ... |
| **Total** | **XX / 100** | **Verdict: PASS / FAIL** |

### 3. Targeted Revision Plan (Only if FAIL and Round < 3)
1. [Section / Issue] -> [Exact fix to make]
2. ...
```
