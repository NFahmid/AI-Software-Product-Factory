# Full automation

With **Full automation** switched on, the factory works through a ClickUp backlog by itself:

1. it takes the next task marked **ready for ai**;
2. it writes the stories, designs and builds the change;
3. it checks and reviews the change;
4. it opens a **Draft merge request**;
5. it then moves on to the next task.

It asks nobody anything while it does this. People only review and merge the MRs in GitLab, as
before.

When the switch is off, nothing changes from before: people run workflows from the menu and answer
every question themselves.

## How it works, in short

| Where | What happens |
|---|---|
| ClickUp, `<repo>` folder, list **Backlog** | A person writes a task (title and description; images or `.txt`/`.md` files may be attached) and sets its status to **ready for ai**. |
| Factory (automation service) | Takes the task (status **ai: in progress**) and creates a workflow on that repository. It runs PM, Design, Engineering, CI and Review with the correction loop, then opens the Draft MR. |
| ClickUp | Status **ai: mr ready**, plus a comment with the MR link, the cost and every decision the factory took. |
| GitLab | A person reviews the Draft MR. A comment `/factory revise` from a Developer (or above) makes the factory answer the review comments. Merging moves the ClickUp task to **done**; closing the MR moves it to **closed**. |
| When it cannot finish | Status **ai: failed**, plus a comment saying why and what was decided. The factory goes on with the next task. Moving the task back to **ready for ai** starts it again as a new workflow. |

The factory works on one task per repository at a time.

## What the factory decides on your behalf

Turning the switch on is a person's decision. That person's name is recorded, and every decision
below is written to the workflow's audit trail as taken **on their behalf**. Each record holds the
reason and the evidence.

| Question that normally waits for a person | Automatic answer | Limit (when it is reached, the task fails and the next one starts) |
|---|---|---|
| Approve the PM agent's user stories | approve | none |
| Approve the design (also when it is forced) | approve | none |
| Risky change set (deleted tests, install scripts, dependencies, CI files) | approve, and list it in the MR for the reviewer | none |
| The correction loop is used up | grant extra engineering runs once | `max_extra_iterations` (2) |
| Temporary failure (network, model provider) | retry after 5, 15 and 60 minutes | `max_transient_retries` (3) |
| A failed stage or engineering run | resume it | the policy's `max_resumes` (10) |
| The cost cap is reached | raise it | `max_cost_per_task_usd` ($10) |
| Push a branch and open the Draft MR | yes | only on repositories enabled for automation |

These limits apply to the whole service, not to a single task. When one is reached, no new task
starts; the factory does not wait for a person:

- `daily_budget_usd` ($30): spending per day.
- `max_tasks_per_day` (20): tasks started per day.
- `max_open_mrs_per_repo` (3): Draft MRs waiting for review per repository; 0 means no limit.

**Fail-safe:** if `failsafe_consecutive_failures` (3) tasks fail in a row, the factory turns full
automation off by itself.

**What it never does,** whatever the switch says:

- merge, approve or un-draft a merge request;
- push to an existing branch;
- work on a repository nobody enabled;
- touch a workflow a person started by hand.

The bot account stays a Developer.

## Setting it up

You need a dedicated machine: Ubuntu, about 8 GB RAM, 4 CPU and 100 GB disk.

1. **Prepare the machine.** Do this once.

   ```bash
   scp -r gtaf_factory/scripts/server ubuntu@<vm>:/tmp/gtaf-server
   ssh ubuntu@<vm> sudo bash /tmp/gtaf-server/provision_vm.sh
   ```

   This installs Docker, the database container and the services. It prints the `DATABASE_URL`
   to put in the settings file.
2. **Install the factory** from your PC. Write the settings file first: model key, GitLab bot,
   `CLICKUP_API_TOKEN`, `CLICKUP_ROOT_FOLDER_ID`, and the `DATABASE_URL` from step 1.

   ```bash
   gtaf_factory/scripts/deploy_wheel.sh --slice gtaf-factory.slice --env-file <settings file> ubuntu@<vm>
   ```

3. **Set the machine up.** On the VM, run `factory setup` (images and proxies). Then connect each
   repository in the menu: **Workspace & stacks → Repositories**. Run one workflow by hand on
   each repository once, so its tech stack and CI check list are set up.
4. **Link the backlogs.** In the menu, go to **Full automation → Repositories**, then either:
   - choose **All repositories** (or run `factory automation enable-repo --all --actor "<name>"`).
     Every connected repository is enabled and gets its **Backlog** list. A repository that
     cannot be set up (not allowed yet, no ClickUp access) is listed with the reason and left
     off; the others go ahead; or
   - pick one repository and choose **Enable automation here**, then **Link its ClickUp backlog
     list**.

   Linking creates or adopts the list **Backlog** next to the repository's **Workflows** list,
   in the repository's folder under the ClickUp root folder. You do not create the folder.

   Then, in ClickUp, add the statuses the factory names on that list (List settings → Statuses):
   - to do
   - ready for ai
   - ai: in progress
   - ai: mr ready
   - ai: failed
   - done
   - closed

5. **Start the services.**

   ```bash
   sudo systemctl start gtaf-factory-api gtaf-factory-automation
   ```

6. **Try it without pushing first.** Put `AUTOMATION_DRY_RUN=true` in `/etc/gtaf-factory/env`
   and restart the service. Turn automation on and mark two or three small tasks ready. A dry
   run covers the pickup, the stories, the automatic approvals, the design and the CI check-list
   setup, then stops before Engineering, because Engineering pushes a branch. Each task goes back
   to **to do** with a comment; a finished dry run is not counted as a failure. Check the
   stories, the design, the ClickUp comments and the decision log. Then set it back to `false`
   and, to see Engineering, CI, Review and the Draft MR, run one small task live on a test
   repository.
7. **Turn it on:** main menu → **Full automation → Turn full automation ON**, or
   `factory automation on --actor "<your name>"`.

## Day to day

| To... | Menu | Command |
|---|---|---|
| See if it is on, what it is doing, today's spend | Full automation | `factory automation status` |
| Turn it off (the current task stops after its step) | Full automation → Turn OFF | `factory automation off --actor "<name>"` |
| Read every decision taken on someone's behalf | Full automation → Automatic decisions | `factory automation log [workflow]` |
| See the tasks it took and how each ended | Full automation → Backlog tasks | `factory automation tasks` |
| Enable every repository and link its backlog | Full automation → Repositories → All repositories | `factory automation enable-repo --all --actor "<name>"` |
| Stop automation on every repository | Full automation → Repositories → Stop automation on all repositories | `factory automation disable-repo --all --actor "<name>"` |
| Change a limit | Full automation → Limits | `factory automation limits daily_budget_usd 20 --actor "<name>"` |
| Look at one automated workflow in detail | Workflows (as any workflow) | `factory`, then `/trace <id>` |
| Service logs | | `journalctl -u gtaf-factory-automation -f` |

**A task failed.** Read the comment on the ClickUp task: it says why the factory stopped and what
it decided. You then have two choices:

- fix the cause and move the task back to **ready for ai**; or
- open the workflow in the menu and resume it by hand. It then asks you, like any manual
  workflow.

**A person opened an automated workflow in the menu.** While the service drives a workflow,
the menu says it is being run by another process. When automation has stopped working on a
workflow, a person can resume it by hand.

## Settings (defaults; the menu can change the limits)

All of these go in `/etc/gtaf-factory/env`. See `gtaf_factory/resources/env.example` for the full
list.

- `AUTOMATION_MAX_EXTRA_ITERATIONS`, `AUTOMATION_MAX_COST_PER_TASK_USD`,
  `AUTOMATION_DAILY_BUDGET_USD`, `AUTOMATION_MAX_OPEN_MRS_PER_REPO`,
  `AUTOMATION_MAX_TASKS_PER_DAY`, `AUTOMATION_MAX_TRANSIENT_RETRIES`,
  `AUTOMATION_FAILSAFE_CONSECUTIVE_FAILURES`: the limit defaults.
- `AUTOMATION_POLL_SECONDS` (60): how often the backlog lists are read.
- `AUTOMATION_PICKUP_STATUS` (`ready for ai`): the status that hands a task over.
- `AUTOMATION_ALLOWED_CREATORS`: ClickUp user ids allowed to hand tasks over. Empty means anyone
  in the list.
- `AUTOMATION_DRY_RUN`: true stops each task before Engineering (which pushes a branch): pickup,
  PM, the automatic approvals, Design and the CI check-list setup run; nothing is pushed and no
  Draft MR is opened. The task goes back to **to do**.
- `AUTOMATION_AUTO_REVISE` (true): a `/factory revise` note starts a revision round.

## Not built yet

- **No ClickUp webhook.** Tasks are found by reading the lists every `AUTOMATION_POLL_SECONDS`.
- **No shared limit across manual and automated runs.** The service runs one task at a time, and a
  person may run a manual workflow next to it. The VM is sized for both.
- **No email or Slack messages.** ClickUp comments are the notification.
