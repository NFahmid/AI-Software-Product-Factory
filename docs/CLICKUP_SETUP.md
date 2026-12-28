# ClickUp integration: setup guide

The factory keeps a **backlog card in ClickUp for every workflow**. You only have to do the steps
below once. Without them the factory works exactly as before and never contacts ClickUp.

## What you get

```
Engineering (space)
 └─ Automation (folder)                  <- the only place the factory writes
     ├─ bookreader-flutter (sub-folder)      <- one sub-folder per target repository
     │    └─ Workflows (list)
     │         ├─ Add bookmarks [wf-1a2b3c4d]   <- one task per workflow
     │         └─ Fix login crash [wf-9f8e7d6c]
     └─ shop-app (sub-folder)
          └─ Workflows (list)
```

(Sub-folders need to be enabled in the workspace. If you prefer one list per repository directly in
Automation, set `CLICKUP_REPO_CONTAINER=list`.)

Each task shows: where the workflow is now (status + plain words), the exact state, who started
it, who approved the user story and the design (or that the design step was off), the link to
the merge request, the checks and review result of each round, and the steps taken. The factory
rewrites the task as the workflow moves. Comments you add are never touched.

## Safety: it cannot touch anything else

* It only writes inside the one folder you name (`CLICKUP_ROOT_FOLDER_ID`).
* It creates sub-folders only inside that folder (and checks ClickUp put them there), and writes
  only to folders, lists and tasks it created itself (it remembers their ids in its own
  database). It has no delete and no search.
* It never reads other folders, spaces or tasks.
* Secrets are scrubbed from everything it sends.
* A ClickUp outage never stops or slows a workflow (it is sent in the background, errors are logged).

## Steps for you (about 10 minutes)

### 1. Decide whose token the factory uses
A ClickUp token acts as the person who created it. Simplest: use your own. Cleaner: make a
separate ClickUp user for the factory (for example `factory@your-company`) and generate the
token as that user, so the cards show "created by the factory". Note: ClickUp lets workspace
members see public spaces, so the factory's restriction to the Automation folder is enforced
by the factory's code (see Safety), not by ClickUp. If you want ClickUp to enforce it as well,
make the Engineering space or the Automation folder private and share it only with the people and the
factory user who should see it.

### 2. Create the API token
In ClickUp: click your avatar (top right) → **Settings** → in the left menu under
"Integrations & ClickApps" choose **ClickUp API** → **Generate** (starts with `pk_`). Copy it.
Treat it like a password.

### 3. Find the folder id
You already have it: it is the number in the folder's address,
`.../f/9012345678901234` → `9012345678901234`.

### 4. Put both in the factory's `.env`
Add two lines to the factory's settings file, the same `.env` that holds the GitLab and model
settings (the factory reads `$GTAF_FACTORY_ENV`, else `.env` in the folder you start it from,
else `<factory home>/.env`; it is never committed):

```
CLICKUP_API_TOKEN=pk_your_token_here
CLICKUP_ROOT_FOLDER_ID=9012345678901234
```

On the shared server, put the same two lines in the server's environment file
(`/etc/gtaf-factory/env`) and restart the factory there. On your own PC they are read from
your `.env`. Every machine that runs workflows needs them, otherwise workflows driven from
that machine do not update ClickUp.

### 5. Apply the database change
```
alembic upgrade head
```
(run where you normally migrate; it adds one small table, `clickup_links`).

### 6. Statuses (already done)
The Automation folder now has its own statuses (they apply to everything inside it and do not
change the rest of the Engineering space): `backlog`, `awaiting approval`, `design`, `in engineering`,
`in review`, `ready for review`, `needs attention`, `failed`, `cancelled` (plus ClickUp's
`complete`). The factory sets them automatically as the workflow moves.

### 7. Check it
```
factory clickup check
```
This only **reads** ClickUp. It tells you if the token works, shows the folder, and shows which
statuses will be used. Then start a workflow as usual; its card appears in a list named after
the repository within a few seconds of the Product Manager agent starting (a workflow that is only created, not started, has no card yet).

To send workflows that already exist: `factory clickup sync <workflow-id>`, or
`factory clickup sync --all` (asks first, creates a task for each old workflow).

## The review page

The review page (changes and tests) is served from the computer that runs `factory`, on
`127.0.0.1` only, with a one-time token; that is deliberate because it shows the repository's code.
The task therefore links to the merge request, which carries the changes and the check results,
and the task itself lists each round's checks and review.
If you later host the review page somewhere your team can reach behind a login, set
`CLICKUP_REVIEW_URL_TEMPLATE=https://host/path/{workflow_id}` and the link appears in every task.

## Turning it off
Delete either `.env` line (or set `FACTORY_DISABLE_CLICKUP=1` for one run). Existing tasks stay in
ClickUp and are no longer updated. Nothing is ever deleted by the factory.

## Notes
* Moving a card to another status by hand is allowed, but the next change to the workflow sets
  the status again.
* Edits to the card's title or description are overwritten at the next update.
* If ClickUp is unreachable, the update is retried twice, then waits for the workflow's next
  change; `factory clickup sync <id>` forces it.

## Full automation (backlog intake)

Besides the cards it keeps, the factory can **read** one list per repository: the **Backlog**
list next to the repository's **Workflows** list. Tasks a person sets to **ready for ai** there
are taken and run to a Draft MR while full automation is on. On those tasks the client may only
change the status (`ai: in progress`, `ai: mr ready`, `ai: failed`, `done`, `closed`) and add
comments. Link a list with `factory automation link-backlog <repo>`. Everything else:
`docs/server/AUTOMATION.md`.
