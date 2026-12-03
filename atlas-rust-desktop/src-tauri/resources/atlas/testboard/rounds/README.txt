How to add the next test round (one file, nothing else to change)

1. Copy the newest file here to NNN-<slug>.json with the next number (002-..., 003-...).
   Rounds are read in file-name order. The last one is the open round and gets the new tab "Test - <name>".
   Once you add a newer file, the older round is closed and read-only. Its marks stay in History.

2. Fill in these fields:
   id        unique text, e.g. "2026-12-05-abc1234"
   name      the update name. The tab reads "Test - <name>".
   build     the build id (commit or version) shown on the tab, and on every card passed in this round
   date      YYYY-MM-DD
   cards     ONLY the cards that are new or whose text you rewrite. Each card has:
               id     short and stable, never reused for a different test
               area   the part of the app (cards are grouped by it)
               title  one line
               how    the exact steps and what must happen
             A card you do not list stays as it was.
   changed   ids of EXISTING cards whose feature changed in this build. A passed card in this list is asked
             again. Rewording a card without changing the feature must NOT be listed here.
   removed   ids of cards that no longer apply

3. Leave "recorded" out. It is only for a round that was run somewhere else (the first file). A round with
   "recorded": {"works": [ids]} is closed, and every card not listed there shows as "failed or not tried".

What the user sees: cards that are new, changed, or not passed last time are asked. Cards passed in an earlier
round sit in a collapsed "Already passed" group with the build they passed on. If ../coverage.json says a card
is fully covered by automated tests, it sits in a collapsed "Covered by automated tests" group and is not asked.
The user's marks are saved under the app data folder (testboard-marks.json) and are never reset by a new round.
Read the latest submitted round as JSON: GET http://127.0.0.1:8090/api/testboard/latest
