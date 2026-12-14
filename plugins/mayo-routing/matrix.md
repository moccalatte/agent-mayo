# Mayo routing matrix (mayo-routing)

Format: one `## Topik: <name>` block per topic. Topic names and
keywords are functional matching data (Indonesian + English) and are
matched as whole tokens; edit them as data, not prose.

- `Keywords:` — specific words; one match activates the topic. Write
  whole tokens and spell morphological variants explicitly (for
  example `ngobrol`, `ngobrolin`, `membahas`, `dibahas`), because
  matching is whole-token, not substring: `bahas` must not match
  inside `bahasa`. Message tokens are normalized before matching
  (suffixes `-ku/-mu/-nya` stripped, colloquial forms mapped, for
  example `ingetin` -> `ingatkan`, `mutusin` -> `putuskan`,
  `ngobrolin` -> `ngobrol`), so write keywords in their standard form
  only. One-letter typo matching (insert/delete/transpose, no
  substitution) lives in `router.py`.
- `Broad:` — common words. One broad word alone never activates a
  topic; it needs >= 2 distinct broad words, or 1 specific word.
- `Required:` / `Optional:` — skills the topic brings (exact names
  from `SKILL.md` frontmatter). A skill missing from the current
  catalog is skipped silently; the matrix never forces an uninstalled
  skill.

Weights: Required 6.0, Optional 4.0 (see `router.py`). One matrix
Required hit alone already passes the score gate (>= 3.0).

Evidence-based drop rules (`select()` in `router.py`):

- A topic activated only by broad words loses to a specific execution
  task (the broad word is the task object, not a standalone fact
  question).
- A candidate whose only matrix evidence is a note-word (`catat` /
  `mencatat` / `catatan` / `note`) loses to a candidate with specific
  non-note evidence.
- A candidate whose only matrix evidence is a reminder word (`ingat` /
  `ingatkan` / `remember` / `lupa` / ...) loses to a session candidate
  with a conversation verb.
- `catatan`/`note` immediately after a destination preposition
  (`di`/`ke`/`dalam`/`jadi`/`sebagai`) is ignored: there it is a noun
  (a work artifact), not an instruction to record a fact.
- On tied scores, a prompt asking about past conversation ranks
  session above memory (ranking only, not score).
- `percakapan`/`conversation` alone as a noun (no nearby past marker
  within 10 tokens: kemarin/tadi/dulu/yesterday/last/week) drops when
  another candidate has specific evidence: "percakapan dasar" (basic
  conversation) is a learning goal, not a past conversation. A distant
  marker does not count.
- `rencana` alone, without a task verb or broad word, drops: it is a
  noun there ("rencananya berangkat pagi" — the plan is to leave in
  the morning).
- `cek` alone (a generic verb) loses to another candidate whose
  specific evidence is not a note-word ("Cek antrean kurator" goes to
  the curator).
- `jadwal` alone drops when another candidate has specific evidence,
  and also drops without a personal marker (-ku/-mu/-nya,
  aku/saya/gue), which separates a personal schedule ("jadwal gym-ku")
  from a public one ("jadwal kereta"). Known limit: "jadwalnya kereta"
  still passes because of the -nya suffix (a possessive heuristic, not
  understanding).

Per-topic notes:

- "Fakta tersimpan" (stored facts): `belajar` + `bahasa` are
  deliberately broad — "Aku lagi belajar bahasa apa?" (what language
  am I learning?) needs corroboration (`target`, `tujuan`, ...).
  `catat`/`mencatat` are specific, following the memory skill's
  description ("remember, save, note down"), subject to the note-word
  drop rule above. English pairs: `remember`, `remind`, `forgot`,
  `goal`, `note`.
- "Percakapan lalu" (past conversation): conversation verbs are
  specific; time markers (`kemarin`, `tadi`, ...) are broad, so
  "kemarin hujan" (it rained yesterday) does not route to session
  search. English pairs: `talk`/`discuss`/`said`/`mention`/
  `conversation` specific; `yesterday`/`last`/`week` broad.
- "Tugas multi-langkah" (multi-step tasks): `tugas`/`kerjakan`/
  `susun`/`verifikasi` specific; `buat`/`tahap`/`langkah` broad.
  English pairs: `handle`/`research`/`compare`/`recommendation`/
  `evidence` specific; `schedule` broad.
- "Kurasi skill" (skill curation): `mayo-curator` is Optional, not
  Required — the curator is a review cron, not a task-execution skill.
- "Kumpul insight" (collect insights): `mayo-council` is Optional —
  the council is the gate before `mining_store` (store an insight only
  after an APPROVE verdict), not a task-execution skill itself.
- "Korpus sosial" (social corpus): the `kesimpen`/`kesimpan`/
  `disimpen`/`tersimpan`/`simpanan` family is the colloquial passive
  of "simpan" (to save). It is written as-is as corpus keywords and is
  deliberately not normalized to `simpan`, because that would also
  activate the stored-facts topic and send corpus questions to memory
  recall instead of corpus search. `post`/`postingan` are Broad only,
  so a live-browsing prompt ("open X, see the latest posts in the
  feed") is not hijacked into the corpus. `mirip`/`serupa` trigger the
  similar-post procedure; `diposting` asks for an old post's date. If
  a corpus prompt also activates memory (for example an explicit
  `simpan`), both skills are injected and the social-search skill
  decides: saved-corpus questions are answered from corpus search, not
  memory recall.

## Topik: Fakta tersimpan
Keywords: ingat, mengingat, ingatkan, ingatan, simpan, menyimpan, catat, mencatat, catatan, fakta, preferensi, tujuan, target, ralat, koreksi, mengoreksi, kesukaan, lupa, remember, remind, reminded, forgot, forgotten, goal, note, notes, warna, color, colour, rasa, favorit, favorite, favourite, penulis, author, makanan, jadwal
Broad: belajar, bahasa, suka, putuskan, keputusan, makan
Required: mayo-memory-discipline
Optional:

## Topik: Percakapan lalu
Keywords: ngobrol, ngobrolin, obrolan, membahas, dibahas, pembahasan, bahasan, bahas, bicara, berbicara, bicarakan, diskusi, omong, ngomong, ngomongin, percakapan, talk, talked, talking, discuss, discussed, discussing, said, say, mention, mentioned, conversation, bilang
Broad: kemarin, kemaren, tadi, sebelumnya, lalu, semalam, dulu, sesi, chat, yesterday, last, week, schedule
Required: mayo-session-search
Optional:

## Topik: Tugas multi-langkah
Keywords: tugas, kerjakan, mengerjakan, susun, menyusun, verifikasi, bukti, rencanakan, merencanakan, rencana, proyek, handle, research, compare, recommendation, evidence, bikin, panduan, cek, troubleshooting, selesaikan, menyelesaikan, rangkum, bandingkan, beres, urus, riset, rekomendasi, verify, plan
Broad: buat, buatkan, tahap, langkah, beberapa, schedule
Required: mayo-executor
Optional:

## Topik: Kurasi skill
Keywords: kurator, kurasi, kurasikan, nunggu, menunggu, review, direview, antrean, usulan, kandidat, pending, curator
Broad: skill, perbarui, tambah
Required:
Optional: mayo-curator

## Topik: Jelajah browser
Keywords: jelajah, jelajahi, browsing, browse, scroll, scrolling, feed, timeline, replies, balasan, komentar, twitter, threads, facebook, reddit, linkedin, instagram, sosmed, trending, viral, situs, website, x.com, twitter.com, threads.com, formulir, pendaftaran, lamaran, melamar, registrasi, isikan, form, fill, filling, register, registration, apply, application, submit, signup, sign-up, checkout, questionnaire, kuesioner, survei, survey, unggah, upload
Broad: buka, lihat, liat, cek, post, menarik, internet, kirim, daftar
Required: mayo-browser
Optional:

## Topik: Kumpul insight
Keywords: mining, kumpulkan, kumpulin, sintesis, mensintesis, arsipkan, koleksi, insight, bookmark, temuan, rangkuman
Broad: kumpul, pelajaran, pelajari, organisasi, arsip
Required: mayo-mining
Optional: mayo-council

## Topik: Korpus sosial
Keywords: korpus, corpus, kesimpen, kesimpan, disimpen, tersimpan, simpanan, mirip, serupa, diposting
Broad: post, postingan
Required: mayo-social-search
Optional:
