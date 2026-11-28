---
description: Play today's swipe game in your browser, then learn from your swipes
---

1. Start `python3 app/feed.py` **in the background** (Bash with `run_in_background`, timeout 30 minutes). It opens today's deck in the user's browser and exits by itself when they close the notebook on the last page (or a few quiet minutes after the last card).
   - If it says there are no new cards, suggest `/scout` and stop.
   - If the browser does not open, give the user the URL that the script printed.
   - Tell the user that for each gift they can pick "Put it on the list" (→), "Maybe later" (↓, it comes back another day) or "Don't like it" (←), or "I already own this" (↑) for things they have already. Backspace undoes the last choice, and the wishlist page on the right can be paged through and tidied (✕ removes a gift). Say that you are finding tomorrow's ideas while they play, and that they finish with "Close the notebook" on the last page.
2. While they swipe, scout the next deck: follow `.claude/commands/scout.md` with the argument `next`. Today's deck is fixed once the page opens, so new cards wait for the next `/feed`. Keep it quiet: no questions to the user while they play. If the deck after this one is already full, skip this step.
3. When the feed script has exited, run the steps of the `/learn` command right away (read `.claude/commands/learn.md` and follow it). If scouting is still running, finish it first. Then end with one line: how many new ideas are ready for next time.
