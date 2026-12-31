# Glossary Learning

A spaced-repetition study system layered on top of the Glossary. Reachable
only via the 🎓 **Learn the Glossary** button next to the Glossary page header (`/glossary`) —
there is deliberately no separate navbar entry.

## Why

The Glossary (`templates/glossary/_*.html`) holds ~300 curated explanations of the app's
concepts, metrics, and engines, but reading a definition once rarely makes it stick. Glossary
Learning turns every term-box into a study card and schedules reviews using a **Leitner box**
system — a well-established spaced-repetition method — so weak terms resurface more often than
strong ones, without any scores or gamification beyond visible progress.

## Architecture

| Concern | File |
|---|---|
| Quiz fields (git-tracked, one entry per glossary term-box) | `learn/learn_cards_seed.py` |
| Card explanation and candle drawing, from the glossary partials | `learn/glossary_card_text.py` |
| DB tables + idempotent seeding | `db/schema.py` (`learn_cards`, `learn_term_state`, `_seed_learn_cards()`) |
| Leitner-box math, session builder, overview | `learn/glossary_learn_engine.py` |
| API endpoints | `api/routes.py` (`/api/learn/overview`, `/api/learn/session`, `/api/learn/answer`, `/api/learn/preference`) |
| Page route | `pages/page_routes.py` (`GET /glossary/learn`) |
| Study UI | `templates/learn.html` + `static/js/learn.js` |

The quiz fields live in a git-tracked Python module (not `data/`, which is gitignored) and the
explanations in the glossary partials. Both are upserted into `learn_cards` on every `init_db()`
run, so editing a card's question/answer/distractors or a term-box and restarting the app is
enough to update the card. `learn_term_state` (per-term progress) is never touched by re-seeding.

## Leitner-box spec

Five boxes, box 0 = never studied:

| Box after a "good" answer | Next review interval |
|---|---|
| 1 | 1 day |
| 2 | 3 days |
| 3 | 7 days |
| 4 | 14 days |
| 5 | 30 days (repeats) |

- **Grading:** multiple-choice correct → `good`; wrong → `fail`. Flip-card recall: "Knew it" →
  `good`, "Fuzzy" → `hard`, "Didn't know" → `fail`.
- **`good`** advances a box (capped at 5) and increments the correct streak.
- **`hard`** holds the box at its current level (floor of 1) and resets the streak.
- **`fail`** (a lapse) drops the box straight back to 1, increments the lapse counter.
- **Exercise mode:** box ≤ 2 uses multiple-choice (recognition); box ≥ 3 switches to a
  self-graded flip card (active recall) — a term only reaches recall mode after two consecutive
  correct answers, and a lapse demotes it back to multiple-choice.
- **Derived status** (not stored, computed from `box`/`total_reviews`/`lapses`/`last_result`):
  `new`, `learning` (box 1-2), `strong` (box 3-4), `learned` (box 5), `weak` (box ≤ 2 with 2+
  lapses or the most recent answer was wrong).

All timestamps are UTC (`datetime.now(timezone.utc)`), matching the app-wide time convention.

## Course structure

Terms are grouped into 30 levels matching the glossary's own accordion sections
(`learn.learn_cards_seed.LEVELS`), ordered from foundational to advanced: Market Fundamentals →
Candlestick Anatomy → Technical Analysis → Company Valuation → Trading Strategies →
Investor Psychology → AI & Risk Metrics → … → System Methodology. A level unlocks once at least
80% of the previous level's terms have been studied at least once, so the course can't jump
straight to advanced engine terminology before the fundamentals are covered.

## Session composition

`learn.glossary_learn_engine.build_session(size=10, section_id=None, include_locked=False)`:
1. Due reviews first (`due_at <= now`), oldest debt first.
2. Remaining slots filled with unstudied terms from the lowest unlocked, incomplete level — or,
   with `include_locked=True`, from the lowest incomplete level regardless of lock status (still in
   course order; see "Study All Levels toggle" below).
3. Each item includes `mode` (`mcq`/`recall`), the question, and (for `mcq`) four shuffled
   options. Grading happens client-side (single-user app) via `POST /api/learn/answer`.

**Per-section practice:** clicking an unlocked level tile on the dashboard (`static/js/learn.js`,
`learnStartSession(sectionId, size)`) passes `section_id` through to `build_session()`, which
switches to a section-scoped path — due reviews in that section first, then the rest of its
cards — and does not apply the level-unlock filter (`build_session()` never checked unlock status
for an explicit `section_id` in the first place — that gate exists only in the dashboard UI, via
the `unlocked` flag `overview()` computes). With `GLOSSARY_LEARN_UNLOCK_ALL` off (it is on by default), a locked level's tile is greyed out with
a 🔒 and is not clickable.

**Unlock All toggle:** the `learn.html` dashboard has an "Unlock All" checkbox next to Start
Session (`static/js/learn.js`: `learnToggleUnlockAll()`) that makes every level tile clickable
regardless of its computed `unlocked` status, so a level can be jumped into directly without
first mastering the levels before it. This is a pure front-end display override — it does not
change `_level_unlocked_map()` or `overview()`'s `unlocked` field. The checked state persists
across visits via `UI_PREFERENCES.GLOSSARY_LEARN_UNLOCK_ALL` in `config.json`, written by
`POST /api/learn/preference` and read server-side into the checkbox's initial `checked` attribute
on page load.

**Study All Levels toggle:** a second checkbox next to Start Session controls whether the general
"Start Session"/"Another Session" buttons (no `section_id`) may also pull new cards from locked
levels once the due reviews and current unlocked level(s) run out — `build_session(include_locked=True)`,
requested via `POST /api/learn/session?study_all=true` (`static/js/learn.js`:
`learnStartSessionFromDashboard()`). Unlike Unlock All, this does change session composition, but
still walks `learn.learn_cards_seed.LEVELS` in the same course order — it only removes the stop-at-the-
lock-boundary condition, it does not reorder or randomize across levels. Persisted the same way, via
`UI_PREFERENCES.GLOSSARY_LEARN_STUDY_ALL`.

**Answer review:** a multiple-choice answer is submitted to `POST /api/learn/answer` the instant
it's picked (so SRS state updates immediately even if the tab is closed), but the UI holds on
the same card — highlighting the correct option and waiting for an explicit "Next" click —
rather than auto-advancing, so a wrong answer doesn't flash past before it can be read. Both
modes then show the card's `explanation` — the body of the source glossary term-box — not just the bare answer string, so a wrong guess (or a "Fuzzy"/"Didn't know" recall)
surfaces the actual material rather than a one-line fact to memorise by rote. Cards for
candlestick patterns also carry `candle_html` (the term-box's `.candle-display` markup), which `static/js/learn.js` renders as part of the question itself
so the pattern being asked about is visible while answering, not only afterward.

## `explanation` / `candle_html` fields

The term-box is the only source of both. `learn.glossary_card_text.derive_card_texts()` renders
every `templates/glossary/_*.html` partial when the cards are seeded, matches term-boxes to cards
by title, and returns for each:

- `explanation` — the whole body of the term-box after its title: paragraphs, lists,
  code blocks and `.rule` boxes, without the candlestick drawing. A link to `#anchor` points to
  `/glossary#anchor` and opens in a new tab, so the study session keeps running; the glossary page
  opens the section that holds the anchor. `id` attributes are dropped.
- `candle_html` — the term-box's `.candle-display` block, on the candlestick cards that have one.

The partials take their variables from `glossary_context()`, which the glossary page uses too, so
a card and the page show the same numbers. Rendering is strict: an undefined variable raises
instead of rendering as empty text. A partial that cannot be read is logged as an error and the
cards of its term-boxes keep their stored `explanation` and `candle_html` (a card with no stored row
gets an empty explanation); the quiz fields are still updated and the app starts. The same applies
to a card with no matching term-box or a term-box with no text.

`learn_cards.explanation` is `NOT NULL DEFAULT ''`; `candle_html` is nullable.

## Adding a new glossary term — checklist

When a new `<div class="term-box">` is added to any `templates/glossary/_*.html` partial:

1. Add a matching entry to `learn.learn_cards_seed.CARDS` — `term_key` (unique slug), `section_id`
   (an existing `LEVELS` entry, or a new one added to `LEVELS` if it's a new section),
   `term_title` (must exactly match the term-box's `<span class="term-title">` text, including
   punctuation — entity-decoded and whitespace-normalized for comparison), `question`, `answer`,
   and exactly 3 `distractors` (common misunderstandings as long and detailed as the answer, so its length
   does not give it away: the tests refuse an answer more than 1.4 times the longest wrong option, and
   a right answer that is the longest option on more than a third of the cards). The card has no
   explanation or drawing of its own — see "`explanation` / `candle_html` fields" above.
2. Restart the app — `_seed_learn_cards()` upserts the new card on the next `init_db()` run.
3. `tests/learn/test_glossary_learn_seed.py`'s coverage tests enforce this 1:1 — a term-box with no
   seed card (or a seed card with no matching term-box) fails the suite, so forgetting this step
   is caught by `./run_tests.sh`, not silently shipped.

Removing a term-box works the same way in reverse: delete its `CARDS` entry, restart — the
seeding prune step removes the orphaned `learn_cards` row (and any `learn_term_state` progress
for it) automatically.
