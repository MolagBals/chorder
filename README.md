# Chorder — guitar chord viewer

A self-contained chord viewer that fetches **live** chord/tab data from three
real sources — no bundled song data, no placeholders, nothing hallucinated:

| Source | What is pulled |
|---|---|
| **ultimate-guitar.com** | search (artist/song/type/votes/rating/key), full tab content (chords-over-lyrics and ASCII tabulature), declared tuning + key, tab versions, view counts |
| **amdm.ru** | search, chord-over-lyrics blocks, chord diagram images from its library |
| **amdm.one** | search, chord/lyric rows with section labels, and the site's own inline SVG chord diagrams (with fret positions and barre info) |

Plus a YouTube search endpoint used by the embedded **play-along** player.

## Run

```bash
python3 server.py                 # serves on http://0.0.0.0:8765
python3 server.py --port 9000 --host 127.0.0.1   # custom
```

Stdlib only — no pip installs, no API keys. Then open http://localhost:8765/

## Features

- **Search across all three sources** with per-source status. If a source has
  no result or fails, it says so explicitly; if everything comes up empty you
  get a "No song found" panel — never invented results. Cyrillic queries work.
- **Play counts on amdm.ru results**: joined from the per-song view tables
  ("Просмотров") that amdm.ru publishes on artist pages — shown as "N plays";
  songs without a published count simply show none.
- **"Guitar chords/tabs only" filter (UG)**: hides Guitar Pro files, videos,
  and bass/ukulele/drum tabs from Ultimate Guitar results (keeps Chords, Tabs,
  Official, Power); the count shows what was hidden.
- **Chord notation viewer**: for every song, the top of the page shows a strip
  of chord cards with the fingering diagrams. amdm.one diagrams are the site's
  own SVGs (frets + barre shown); UG/amdm.ru tabs use the amdm.ru chord
  library diagrams (sharps `#`→`w`, slash `/`→`s`, augmented `+`→`p` filename
  encoding — e.g. F#m7, G/B, E+). Click any chord in the text to highlight its
  card.
- **Single-scroll song view**: the whole tab scrolls as one column with the
  control bar (transpose/autoscroll/play-along) sticky at the top — scroll the
  header and chord strip away and keep reading chords with the autoscroll
  controls always visible. Section jump chips included.
- **Minimizable play-along**: the YouTube panel minimizes to a small floating
  player (bottom-right) that keeps playing while you use the rest of the app;
  the iframe is never moved in the DOM, so playback never restarts.
- **Neat rendering per source**: chords styled over lyrics, section labels,
  ASCII tabulature lines in their own style — matching how each source lays
  out its content.
- **Section navigation**: jump chips (Intro / Verse / Chorus / …) scroll the
  tab straight to that section.
- **Variable-speed autoscroll**: play/pause, 1–40 px/s speed slider in 1 px/s
  steps, reset-to-top, optional loop, a clamped frame delta so switching
  browser tabs mid-scroll never causes a jump, and float-accumulated
  positioning so even 1 px/s scrolls smoothly despite pixel-quantized
  scrollTop. A seam cover above the sticky control bar prevents white
  hairline flashes while scrolling.
- **Transpose** −12…+12 semitones (sharps up / flats down), applied to every
  chord token, the chord strip and the key display; diagrams are looked up
  for the transposed chord name.
- **Tuning listed at the top**: UG tabs show the tuning the source declares
  (e.g. "Standard — E A D G B E"). amdm.ru/amdm.one pages do not state a
  tuning, and the app says so: "Standard E A D G B E (assumed — not stated by
  source)". Capo is shown when the tab states one (e.g. "[Capo Fret 7]").
- **Album/artist cover art** in the header when the source publishes it (UG).
- **Tab versions** (UG): switch between community versions of the same song;
  access-restricted versions report their failure honestly.
- **Play along**: embeds the top YouTube result for "<artist> <song>", with
  the full candidate list (title/channel/duration) to switch between. If
  YouTube returns nothing, it says so instead of embedding something random.
- **Text size** control (A− / A+), **recent songs** history (localStorage),
  and keyboard shortcuts:
  `Space` autoscroll play/pause · `[` / `]` transpose ∓1 · `L` loop ·
  `Esc` close play-along.
- **Mobile layout**: on phones, at the very top of a song everything renders
  fully; once scrolled past the beginning the search header hides and the
  control bar collapses to a slim autoscroll-only strip (play/speed/loop) —
  scroll back to the top to restore the full controls.

## API

```
GET /api/search?q=QUERY&sources=ug,amdm,amdmone
GET /api/tab?source=ug|amdm|amdmone&url=TAB_URL      (host-locked to the source)
GET /api/chordsvg?name=CHORD                          (diagram proxy, amdm.ru library)
GET /api/youtube?q=QUERY
```

All responses are JSON; errors are `{"error": "..."}` with a truthful message.
Short in-memory cache (search 10 min, tabs 30 min, diagrams 7 days) to stay
polite to the sources.

## Notes / honesty policy

- Every chord, lyric, tab line, diagram, video and metadata value shown comes
  from a live fetch of the page in question, parsed server-side.
- If a source blocks automated access or changes its layout, the app reports
  the failure as-is rather than substituting anything.
- Chord diagrams for UG/amdm.ru tabs come from amdm.ru's published diagram
  library (chord fingerings are universal; the library is a real provider's).
  A name-only card means the library genuinely has no diagram for that name.
- UG "Pro/Guitar Pro" and "Video" results are marked *not renderable* and are
  not pretended to be text tabs.

## License

MITNC-1.0 — the **MIT + NO CLAUDE License**. MIT-style permissive terms for
everyone, except Anthropic, PBC and its affiliates (see LICENSE for the full
text). SPDX-License-Identifier: LicenseRef-MITNC-1.0