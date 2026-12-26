# Changelog

All notable changes to Sunny Narrator.

## v2.13.0 community (2026-12-25)

The unified community release: the public line (v2.10–v2.12) joined with bug fixes and prompt fixes ported from the main line — 36 commits over the baseline `9ddb9be` (the previous community sync, #202).

The community branch carries bug fixes and prompt fixes only — no new production features: embeddings/reranker/judge/QE scoring, quality gates, quality reports and post-edit DOCX with annotations are not included here.

### Fixed
- FB2 header writer: lxml 6.2 namespace declarations, mixed-content whitespace, unrootable headers and closer detection (port 28bf3a2, #287; port 4ab5a38, #287; port 7aab0c2, #287; port 631fc92, #287).
- XML/FB2 mechanical cleanups: `<p>`-tag detection, header dump, encoding fallback and error log formatting (port e2e3265, #287; port ce25aeb, #287).
- Hy-MT3 native translate branch: model gate, glossary dialect, full language names (port d8f6027, #287; port 292d4c0, #287); the native prompt is reachable at `JSON_MODE=true`, arm routing and per-call `sys_not_promt` (port 2e69fd2, #287; port a3415cf, #287); `user_hunyuan` speaks the Hy-MT3 reference wording (port d8f6027, #287); the skipped SYNOPSIS result carries the PROOFREAD role (port e039503, #287).
- Language registry (#224 slice): vi/th/hi/ms in, Norwegian out, es default México, locale norm warning (port fa31cba, #287); the source-language allow-list with fail-fast validation (port 2a8ec14, #287).
- Synopsis: a placeholder translation is not a lost candidate (port e609281, #287).
- Dictionary: `parse_candidate_json` + `DICT_AUTO_SAVE` warning (port 687c4b4, #287); an RLock around shared `VocabularyManager` state (port 4cf9027, #287; port c169697, #287); a rewritten `.dic` keeps its file mode (port 4fe543c, #287); vocabulary manager cleanups (port b0da2a5, #287).
- Build and resume: escape solo numbered paragraphs and strip leading prompt labels before pandoc (port 1e4e5cb, #287); unified config-fingerprint for dump/checkpoint reuse (port 967aeff, #287); dictionary-creation exits `rc=4` (needs_review) in both pipelines (port 8cda04f, #287; port e7ff2ef, #287).
- Config and tests: `SUNNY_NO_PROJECT_ENV` keeps the suite off a live `.env` (port bcddfce, #287); `httpx` declared as a direct dependency (port 247fd59, #287) and pinned by a test (port 49db73b, #287).
- Mechanical cleanups: pyright real defects (port b42872c, #287); #221 slices (port 130e18f, #287; port 0805c94, #287; port 3b5dc02, #287; port 7a096b5, #287; port b42c657, #287); lint (port e207a09, #287); utils cleanup (port 6a89c82, #287).

## v2.9.x community (lossy branch, issue #202)

The community branch carries the main-line reliability fixes without the quality-scoring stack (no embeddings/reranker/judge/QE, quality gates or reports, no post-edit DOCX with annotations):
- Checkpoint integrity (`9f790dc`, port `c169697`).
- Classic pipeline: run counters, SIGINT handling, atomic FB2 writes (`ad81bb0`, port `e4c2f50`).
- XXE hardening for XML input (`05681e1`, port `909d4f3`).
- Inline footnotes survive translation (`5101692`, port `baf3572`).
- Scene breaks preserved (`fe0a602`, port `ed21bad`).
- Markdown headings survive the EPUB pipeline (`750a23e`, port `ecbd330` core).
- EPUB build survives stray LLM markup, gets a `<title>`, retries a SplitError (`6ba9316`, port `d3b4b07`).
- A page falling back to a numeric title says so in the log (`c237e45`, port `d3b4b07`).
- `lxml` pinned `<6.2`: bs4 xml drops xlink-prefixed `l:href`, breaking FB2 covers (`8431d9a`).

## v2.9

### Translation
- New `PARALLEL_STAGES` (default `1`): `2` overlaps the translate stages of the next chunk with the proofread stages of the current one, for the translate and proofread LLMs on separate GPUs (each GPU serves one request at a time, so more than 2 gains nothing). On the logs of real books the translate side (S1 + synopsis) takes 34–38% of the time, so the expected gain is about 1.4–1.5× (ceiling 1.5–1.6×). The price: in this mode the synopsis and the dictionary candidates come from the first translation (S1), not from the final one — the next chunk needs them before the proofreading of the previous one is over. Both pipelines (classic and Calibre) use it; the order of the output, checkpoints (they hold the state as of their own chunk), retries, rechunking and the error handling are unchanged. Not used with `FAST_TRANS` (no proofread stages). The mechanism is `src/stage_pipeline.py`.
- A chunk that fails in the pipeline (`finish_reason='length'` after the model loops, a malformed response, an API error) is translated as two halves and glued back, in both pipelines; retrying the same input usually loops again. A half that fails re-raises the original error, so the whole-chunk retries still run.

### FAST_TRANS and resume: one behaviour for both pipelines
- DOCX/EPUB/PDF: `FAST_TRANS` from `.env` now applies to the Calibre pipeline too (it took only `--fast-mode`). Both pipelines read fast mode from one setting; with `FAST_TRANS` unset (default `on`) these books are now translated in fast mode as well — set `FAST_TRANS=false` for the full 5 stages.
- `--fresh` works for FB2/TXT too: the checkpoint is removed and the book is translated from scratch. In the Calibre pipeline `--fresh` now also drops the chunk checkpoint (it ignored only the finished translation dump), so neither old chunks nor the dictionary entries found by the old run come back.
- In `FAST_TRANS` mode the dictionary grows by the same rules (the synopsis stage is kept), but its candidates come from the unproofread first translation, and a translation under 200 characters gets no synopsis. New two-pass recipe (`docs/FAST_TRANS.md`, every README): a fast pass with `DICT_AUTO_SAVE=true`, review of the `.dic`, then `FAST_TRANS=false --fresh`.

### Output names
- Classic pipeline (FB2/TXT): the language marker in output names is taken from `LANG_CODE_MAP`, as in the Calibre pipeline — `TARGET_LANG=russian` now writes `Book_ru_1530-2909.fb2` and `Book_ru_cover.png` (was `Book_russian_…`). A language missing from the map keeps its name, lowercased (`serbian`). A checkpoint left under the old name is still resumed. Both pipelines take the marker from one place (`Config.lang_marker`).

### Docker and CI
- Docker: both images (GPU and CPU) include Calibre (`ebook-convert`) and pandoc (3.12, pinned), so EPUB/DOCX/PDF books are translated in the container too. The GPU image is based on `nvidia/cuda:12.6.3-runtime-ubuntu24.04` (Python 3.12, `torch 2.14.1+cu126`, the project in `/opt/venv`). The CPU image is based on Python 3.11: it was on 3.10, below the project's `requires-python`, and did not build.
- CI: both images are built and the test suite runs inside each of them (`scripts/docker-ci-test.sh`; the Calibre test must not be skipped there) — in GitLab (`docker-images` job, a privileged runner tagged `docker`) and in GitHub Actions, which then pushes them to GHCR: GPU as `main`, `2.9`, …, CPU as `main-cpu`, `2.9-cpu`, …. Pull requests build and test without pushing. `books/` is mounted read-write, since the translation and its checkpoint are written next to the book. `scripts/test-docker.sh` uses the existing `docker-compose.yml` (it pointed to a missing `docker-compose.gpu.yml`), its checks override the `app.py` entrypoint, and it checks Calibre and pandoc.

### Demo books
- `demo.sh` translates the demo books one after another into ru, es, fr, pl, pt, tr, zh, each with its own dictionary (`<book>_<lang>.dic`); the log of every run goes to `logs/<book>_<lang>.log`.
- Translated samples of *The Eternal Moment* in `books/` (ru, es, fr, pl, pt).
- The sample book of the tests is `books/eternal-moment.pg.epub`; the default `FILE` is `books/ExampleBook.fb2`, as in `env.sample` (`books/Cargo.fb2` was removed).

### Tools
- New `scripts/clean_dic.py`: cleans a `.dic` into a new file with a report — merges duplicates by the loader's rule (`lexicon.word_key`), normalizes gender synonyms (an unknown value is kept and reported), drops ordinary words by the vectors of the NER model (`--model`, `--keep`) and cut variants; every field is CSV-quoted as needed, so the result loads without losses.

## v2.8

### Dictionary: growth without duplicates
- A name or coined term reported by the synopsis stage is added only when nothing of it is in the dictionary yet, so compounds no longer shadow the base entry with another translation. Another case or inflected form of an entry is that entry (`Jain nodes` = `Jain node`, `Gabbleducks` = `gabbleduck`; a name by inflection only — `Jains` is `Jain`, `Marie` is not `Mary`; an ALL-CAPS acronym only by itself — `ECS` is not `EC`); a phrase containing a known term is skipped (`Jain node`, `Jain-tech`, `jain shriek`, `Jason Williams` when `Jain` / `Jason` are there). A hyphen, a space or no separator make different entries (`gabble-duck` / `gabbleduck`). Of one batch the shorter candidate is taken first. The file and the in-memory dictionary share one set of rules.
- The synopsis prompt gets the chunk's glossary (`<glossary>`) and is told not to report its terms, their forms or phrases built on them.
- New `DICT_AUTO_SAVE` (default `false`): found entries join the in-memory dictionary for the rest of the run and are kept in the checkpoint for a resume; the `.dic` file is written only when it is on. Previously every entry went into the file.
- Duplicate lines of one entry in a `.dic` (`Jain tech` / `jain tech`) are reported on load and the first one is kept (previously the last one silently won). When both `Jain tech` and `Jain-tech` are in the dictionary, both reach the prompt for a chunk with either spelling, and the substitution uses the literal one.
- NER no longer puts a leading article into an entity (`a Jain` → `Jain`, `l'Empire`, `der Kaiser`, `los Jain`, `一个吉恩人`) for English, French, German, Spanish, Portuguese, Italian and Chinese; a capitalized article (`The Warship`, `El Greco`) and name particles (`de la Vega`, `da Silva`) stay.

### Prompts
- `prompts.json` rewritten: 21.7 KB → 12.6 KB, no repeated rule blocks, one directive per rule.
- Fixed: the reflection system prompt reached the model unformatted (literal `{target_lang} ({country})`): it used `{source_lang}`, which the caller never passed. `get_prompt` now logs every unformatted prompt, and `tests/test_prompts.py` checks each template against the variables of its call site.
- Fixed: EPUB/DOCX/PDF chunks (`user_text`) were translated without the glossary in the prompt.
- Fixed contradictions: the JSON translator was told to drop XML tags; the editor was told to "restore FB2 tags" it cannot see; improve was told to fix accuracy and apply the glossary without having either; the Markdown prompts spoke of FB2 tags; the retry prompt said "English" for any source language.
- The translator is told that glossary terms already substituted into the source are in base form and must be inflected; Markdown and image/HTML placeholders must be kept.
- Reflection writes self-contained fixes ("Replace «X» with «Y» — reason") or exactly `NO CHANGES`; improve always runs and then returns the text unchanged.
- Metadata: genre codes, dates, numbers and language codes are kept; glossary terms are translated in dictionary form.
- Unused keys removed (`*_hunyuan` of reflection/improve/editor/vocabulary, `vocabulary.system`, `metadata_translation.system`, JSON `user_xml`/`user_hunyuan`).

### Internationalization (checked with English → Turkish)
- `COUNTRY` defaults from `TARGET_LANG` (`tr` → Türkiye); it was "Россия" for every target. Calibre pipeline functions take languages and country from the settings instead of `en`/`ru`/`Russia` defaults.
- The wrong-language retry works for every target: it compares the ordinary words of the output with the source (markup, numbers and capitalized names/terms not counted), and the retry replaces the first answer only when it is more translated. It only knew Russian, so an untranslated chunk passed as Turkish, French, German.
- The "translation may have failed" warning (EPUB writer, Calibre output) runs only for targets with their own script and counts all letters; it fired for every Latin-script target and for every translated Chinese/Japanese/Greek book.
- Turkish/Azerbaijani capitals in term substitution: `iksir` → `İksir`, not `Iksir`.
- The EPUB footnotes chapter is titled in the target language (`Notlar`, `Примечания`, …) instead of "Notes"; the EPUB language falls back to the target, not `en`.
- NER for a source language without a spaCy pipeline uses the multilingual `xx_ent_wiki_sm` (was the English model); its `PER` label is normalized; a Turkish case suffix after an apostrophe is cut (`Ankara'ya` → `Ankara`), a foreign name stays whole (`O'Brien`). An empty `NERMODEL=` now means "by `SOURCE_LANG`" as documented.
- TXT chapter headings are recognized in more languages (`Bölüm 3`, `3. Bölüm`, `Kapitel`, `Chapitre`, `Capítulo`, `第3章`, …).
- `scripts/convert_dic.py` is no longer tied to an English→Russian dictionary: `--source-lang` / `--hint-lang` (defaults `SOURCE_LANG` / `TARGET_LANG`).

### Languages, documentation, tests
- Tested languages listed in every README and in `docs/LANGUAGES.md`: real book translations (English → Russian, Korean → Russian); source languages verified on real spaCy models by `tests/test_languages_real_models.py` (English, Korean, Japanese, Chinese, Russian, German, French, Spanish, Portuguese, Italian; Turkish limited); target languages covered by automated tests (Russian, Turkish, German, Chinese).
- README in Turkish (`README_TR.md`); the dictionary sections of every README describe `DICT_AUTO_SAVE` and the duplicate rules.
- `tests/test_prompts.py` checks every prompt template against the variables of its call site; `tests/test_languages_real_models.py` runs the source languages on real spaCy models.

### GPU
- Fixed: with CuPy installed (extra `[gpu]`) per-chunk term matching crashed (`Implicit conversion to a NumPy array is not allowed`) in both the GPU and the CPU variant, because the spaCy model keeps its vectors on the GPU after `prefer_gpu()`. A test now checks that both variants give the same result.

## v2.7

### Dictionary: priority and substitution
- A multi-word term takes priority over the shorter terms it contains (`Mad Hatter` over `Hatter`), then the longer one wins. A term that occurs only inside a longer one is no longer put into the prompt nor brought back by the cosine stage; the prompt lists the specific entries first.
- Substitution of terms into the source text before the first stage (`src/term_substitution.py`) follows the same priority and rules as matching. Tags, attributes, XML entities, markdown link targets, URLs and attribute blocks are never touched; a term does not span markup; whitespace and typographic apostrophes inside a term are tolerated; targets are XML-escaped in FB2. A lowercase term matches in any case (the target takes the capital), a name as written or in ALL CAPS (`Will` is not replaced in "will"); only an occurrence in the term's case shadows other terms.
- Fixed: substitution used to rewrite `<title>` and `l:href="#..."`, skipped `MAD HATTER`, `Queen’s Court`, `Mad⏎Hatter` and every CJK term, and missed a Latin term inside CJK text (`ABC社`, full-width `ＡＢＣ`).
- Coined words (`spidergun`) reported by the synopsis stage are appended to the `.dic` as `TERM`; only characters with a proper name are added as `PERSON`.
- One lexical pass per chunk with spaCy lemmas.
- `scripts/convert_dic.py`: convert a `.dic` to other target languages.

### CJK
- Korean entities go into the dictionary without the glued particle (`철수는` → `철수`, `서울에서` → `서울`), so a term matches every form of the word.
- New `cjk` extra (`pip install -e ".[cjk]"`): tokenizers for the Japanese (`sudachipy`, `sudachidict-core`) and Chinese (`spacy-pkuseg`) spaCy models; Korean needs nothing extra. Verified with `ko_core_news_lg`, `ja_core_news_lg`, `zh_core_web_lg`.

## v2.6

### Dictionary: one pipeline for all formats
- EPUB/DOCX/PDF (Calibre pipeline) now load, build, match and extend the dictionary through the same `VocabularyManager` as FB2/TXT. Glossary category and gender now reach the translation prompt for these formats too.
- A newly built dictionary stops the run for review in every format (previously DOCX/EPUB/PDF went on translating right away). Exit code 0, re-run to translate.
- Characters reported by the synopsis stage are written to the `.dic` and to the in-memory index during translation in every format, so the following chunks of the same run already use them.
- `--build-dict` uses the same builder and runs NER even with `NER=false`.

### Dictionary: term matching
- Terms are matched by word forms instead of an exact substring or `\b` regex: casefolded form, NLTK Snowball stem and spaCy lemma. `spidergun` finds `spiderguns`, `паукопушка` finds `паукопушками`, `wolf` finds `wolves`.
- Chinese, Japanese, Thai and Korean terms are matched as substrings (no spaces between words, particles glued to nouns); a Latin term inside CJK text is found too.
- A term no longer matches inside another word (`Ann` / `Annoying`), and a stem or lemma that is a stop word is ignored (`Ares` / `are`, `Wells` / `well`).
- spaCy runs on a chunk only when the lexical stage leaves terms unmatched; a spaCy model that cannot be loaded no longer aborts matching.

### Dictionary: building
- Frequent ordinary words are no longer added to a new dictionary by default — they filled the `.dic` with translations of common vocabulary. Enable with `DICT_FREQUENT_WORDS=true` or `--frequent-words`.
- Stop words for the source language (NLTK ∪ spaCy lists, incl. Japanese, Korean, Polish, Ukrainian) instead of English only; compared casefolded (German `daß`).
- Terms are translated by the proofread LLM for book and series dictionaries.
- The `.dic` is written only after every chunk of terms is translated: a failed or interrupted build no longer leaves a half-written dictionary that the next run would load as reviewed.
- Series dictionary (`--build-series-dict`): proper names keep their capitalization and all their words (`John Smith`, not `john`).
- The Calibre pipeline builds and matches the dictionary for the languages of the run.

### Other
- Calibre pipeline rechunking: a chunk that fails the length check is split at a paragraph break, a closing tag or a sentence end near its middle instead of mid-word.

## v2.5
- Reworked FB2 pipeline: chunks follow the section tree (nested sections, poems split between stanzas), LLM markup is repaired where it breaks, crash-safe resume.
- FB2 → EPUB via `--output-format epub` / `OUTPUT_FORMAT=epub` (nested TOC, footnotes, cover, images).
- Cover generation and the `sunny-narrator` command fixed.
- `env.sample` with Gemma 4 + Qwen 3.6 examples.
- Unused options removed (`CONCURRENT_LIMIT`, `COVER_PROMPT`, `S_PROMT_IMAGES`, `TEMP_IMAGES`, `SHORT`, `EXAMPLE`).
- Checkpoints from earlier versions are not resumed.

## v2.4
- `DICTIONARY` (`.env`) / `--dictionary` (CLI): explicit path to the `.dic` file for both pipelines.

## v2.3
- README overhaul: consolidated capabilities list, added CLI-only tool note, unified Docker registry links across all language versions, SEO improvements.

## v2.2
- Character gender detection written back to the dictionary.
- Per-book calibration of the translation length check.
- CJK adaptation (Korean, Japanese, Chinese) with direct translation from CJK into any language.

## v2.1
- Auto-detect pipeline by file extension (.docx/.epub/.pdf → Calibre; .fb2/.txt → classic); removed `--pipeline` flag.

## v2.0
- Migrated from pip requirements.txt to pyproject.toml; PyTorch CUDA 12.1 + cuPy.

## v1.4
- Added general workflow diagram and step-by-step instructions to README.

## v1.3
- Initial English README.

## v1.11
- Checkpoint/resume, empty response fallback, CPU Docker.

## v1.10
- remove_tags simplification, token stats fix.

## v1.9
- 5-stage pipeline, stage-specific temperatures.

## v1.0
- Initial release.
