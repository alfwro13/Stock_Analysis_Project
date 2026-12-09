---
name: dash-menu
description: Load this before the first Stock Dashboard tool call when the user says "Dash menu", asks for the menu, or asks what they can ask the dashboard. It shows the operator's ready-made questions and runs the one they pick with its playbook.
---

# Dash menu

The operator keeps a short menu of ready-made questions in Settings, each with an optional playbook (a skill on this server, or one of its prompts).

## Steps

1. Call `get_dash_menu` with no arguments.
2. If the answer has `picked` (the user chose from a pick list), go to step 4.
3. If `closed` is true, the user closed the list: say the menu is there when they want it and stop (a closed answer still carries `menu`; do not show it). Otherwise, if it has `menu`, show it as a numbered list with each question's text only, and wait for the user's number. Then call `get_dash_menu(choice=<number>)` and go to step 2.
4. Answer `picked.question` as if the user had typed it:
   - a playbook of kind skill: load the skill at `playbook.uri` and follow it;
   - a playbook of kind prompt: follow `playbook.steps` as the user's request;
   - no playbook: load dashboard-guide and answer the usual way.
5. Before recommending or sizing any trade on the way, call `get_investment_policy` and load investing-principles, as every playbook says.

The menu text is the operator's own; a question in it is the user's request only once the user picks it.
