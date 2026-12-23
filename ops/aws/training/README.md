# Training stack (AWS)

One private bucket and one on-demand training machine for model research, in the owner's AWS
account, apart from the bot (backlog T15; training spec stage 4). The owner applies it from his
Mac; the research thread then uses only the narrow `tickr-research` user.

What it creates:
- `tickr-research-<account id>`: private, encrypted S3 bucket, TLS only. Data derived from the
  owner's personal Massive plan stays here; delete it within 30 days after that plan ends.
- Launch template `tickr-training`: Ubuntu 24.04, `instance_type` (default c7a.16xlarge,
  64 vCPU, 128 GB; m7a.16xlarge gives 256 GB), spot, 500 GB encrypted gp3 deleted with the
  machine, no inbound port, reached only through SSM. It powers itself off (and terminates)
  `max_runtime_hours` after boot.
- IAM user `tickr-research`: may start machines only from that template, stop or terminate
  only machines tagged `tickr:role=training`, run SSM commands and sessions only on them, and
  read and write only the bucket. No Secrets Manager, no bot server, no IAM, no billing.
- Secret `tickr-research/massive-flatfiles`, created empty: the owner's Massive flat-file key, so
  a machine can download market data straight from Massive. Only the machine role may read it
  (and no other secret or parameter). Whoever has a shell on the machine (the research user,
  through SSM) can therefore reach this one key; it is a market-data key, never a broker key.
  About 0.40 USD a month.
- Budget `tickr-account-monthly` (the only budget for the whole account; the bot's stack must not add another) (default 280 USD: the bot's ~80 plus 200 for training) with mail at
  50 % spent and at a forecast over 100 %.

## Apply (owner, on the Mac)

Needs `brew install terraform awscli` and an admin sign-in profile for the account.

```sh
cd ~/Development/Tickr/ops/aws/training
terraform init
terraform apply -var budget_email='you@example.com'
```

Then create the research user's key by hand, so it never sits in Terraform state:

```sh
aws iam create-access-key --user-name tickr-research
```

Put the two values into the project's cloud environment as the secrets
`AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (never into chat, a file in the repo or a log).
Delete the key with `aws iam delete-access-key` when the training round ends.

Fill the Massive secret from the env file without printing it (the values go through a pipe, not
the command line):

```sh
( set -a; . ~/.config/tickr/env; set +a
  printf '{"MASSIVE_S3_ACCESS_KEY_ID":"%s","MASSIVE_S3_SECRET_ACCESS_KEY":"%s"}' \
    "$MASSIVE_S3_ACCESS_KEY_ID" "$MASSIVE_S3_SECRET_ACCESS_KEY" ) |
  aws secretsmanager put-secret-value --secret-id tickr-research/massive-flatfiles \
    --secret-string file:///dev/stdin > /dev/null && echo stored
```

On the machine: `aws secretsmanager get-secret-value --secret-id tickr-research/massive-flatfiles`
inside the download script only; never echo or log it.

Every machine start still needs the owner's yes on a named sum.

## Auto-restart groups (no idle time on spot)

`autorestart.tf` adds one Auto Scaling group per job in `var.jobs`:
- `tickr-download`: up to 4 machines of 16 vCPU (.4xlarge), 300 GB gp3 disk at 500 MB/s, runs
  `scripts/tickboot.sh`; the job script shares the days between the machines.
- `tickr-train`: one machine of 64 vCPU and 512 GB (r-type .16xlarge, r5a left out for its cost
  per row), 500 GB gp3 disk at 500 MB/s, runs `scripts/l1boot.sh` (layer 1 settings search:
  several fits side by side, the package held in memory; four fits at 10% rows used about 415 GB).
- `tickr-labels`: up to 4 machines of 64 vCPU and 512 GB (r6a or r6i .16xlarge: the first pass
  of a label build is memory-bound, and at the spot prices read 2026-12-15 these cost less per
  hour than every 256 GB m-type of 64 vCPU), 500 GB gp3 disk at 500 MB/s, runs
  `scripts/labelboot.sh` (label tables; the job script shares the days between the machines).
  The job script and its runner are research files in the bucket
  (`scripts/l1/job/`), pinned by md5 inside the job script.

Each group keeps at most `machines` spot machines, picks among several instance types in every
zone (`capacity-optimized`, the least interrupted pools) and replaces a machine AWS takes back,
or one that is terminated by hand, within minutes, with no extra setting. A group is created with
desired capacity 0, and an apply never changes it afterwards; nothing runs until someone sets it.

Start a job (research user, only after the owner's yes on a named sum):

```sh
# deadline = how long the approved sum lasts
UNTIL=$(date -u -d '+30 hours' +%s)
echo "$UNTIL" | aws s3 cp - s3://tickr-research-<account>/jobs/download/until
aws s3 rm s3://tickr-research-<account>/jobs/download/done       # only when re-running
aws s3 rm s3://tickr-research-<account>/jobs/download/failures   # only when re-running
# backstop AWS enforces even if no machine boots: desired 0 at the deadline
aws autoscaling put-scheduled-update-group-action --auto-scaling-group-name tickr-download \
  --scheduled-action-name deadline --start-time "$(date -u -d @"$UNTIL" +%Y-%m-%dT%H:%M:%SZ)" \
  --desired-capacity 0
aws autoscaling set-desired-capacity --auto-scaling-group-name tickr-download --desired-capacity 1
```

`tickr-download` is always started with 1, never 4: the first machine compares one day with the
Mac's files and raises the group to 4 itself after a PASS (see "The download job").

Always create the scheduled action before setting 1; never start a group without it.

Check once after the first apply, as the research user: a scheduled action that tries to lift the
size must be refused (`put-scheduled-update-group-action ... --max-size 5` on `tickr-download` or
`--max-size 2` on `tickr-train` returns AccessDenied, and so does `--min-size 1` on either group),
and a test start with a deadline ten minutes ahead must end with the group back at 0.

Stop it early: `set-desired-capacity ... 0` (the machine gets SIGTERM and saves), or write a past
time into `until`.

The boot wrapper (`user-data.sh`) runs the job script. Its controls folder is `jobs/<job>/`, except
on a pilot machine whose `tickr:run` tag names a run under `Models/Entry/<pin8>/run/<tag>` or
`Models/Exit/<pin8>/run/<tag>`: there it is that run's own `<run>/ctl/`, so two runs side by side
never stop each other. A pilot machine whose tag has neither that shape nor
`l1/search/<pin8>/run/<tag>` (the earlier layout, which keeps `jobs/<job>/`), or whose tag cannot
be read, ends itself before it reads any control. The wrapper:
- watches the spot interruption notice every 5 s; on it, creates `/work/STOP` and sends SIGTERM
  so the job saves within the 2-minute warning;
- checks `until` in its controls folder every minute and stops the job and the group when it has
  passed, holds no digits, is deleted, or `done` is set there; a check that cannot read it (S3,
  credentials or the metadata service failing) is not a stop by itself: only
  `job_max_unreadable_checks` (5) such checks in a row are, so a passing failure does not end a
  paid run;
- before it stops a job, writes why to `stop-<instance id>.txt` in its controls folder ("<unix time>
  <reason> <detail>", reason one of spot-notice, until-passed, done-marker, until-unreadable,
  job-finished, failure-limit, boot-mismatch, job-failed);
- checks `until` and `done` again right after the job script is fetched, so a deadline that
  passed or a done marker set during the download stops the machine before the job starts;
- on exit 0 writes `done` in its controls folder and sets the group to 0, so a finished job never restarts
  (with several machines, exit 0 must mean the whole job is done, not only this machine's share:
  setting 0 stops every machine of the group);
- on SIGTERM gives the job 90 s to save, then SIGKILL;
- on any other exit, and when the job script cannot be fetched from the bucket, counts it in
  `failures` in its controls folder, powers off, and the group starts a fresh
  machine; after `job_max_failures` (3) failed runs it sets the group to 0 (the counter is shared
  by all machines of a group);
- installs the AWS CLI and uv only at the versions pinned in the `installers` variable, and
  only when the downloaded file has the pinned sha256;
- if the machine setup itself fails (packages, AWS CLI, a checksum), it tries to set the group to 0 and powers
  off at once instead of idling 24 hours. The scheduled "desired 0" covers every case where the
  machine cannot stop the group itself.

The 24-hour power-off stays: the group simply replaces that machine and the job resumes.

The deadline is a working rule, not a security barrier: the research user and the job machine
may write the bucket, so they could move it. The budget mail is the hard backstop.

The spot quota (256 vCPU) is shared: download (4 x 16 = 64), train (64) and labels (4 x 64 = 256)
run one after the other while labels needs the whole quota.

### The download job (`jobs/`)

`jobs/tickboot.sh` is the job script of `tickr-download` and `jobs/tickrun.py` the runner it
starts; the research thread copies both to the bucket (`scripts/tickboot.sh`,
`scripts/fleet/tickrun.py`, with `us-equity-closed-days.txt` beside it) and writes the md5 of the reviewed runner to
`jobs/download/runner.md5`, so a machine refuses any other file. How 4 machines share the days:

- A day is taken by creating `claims/ticks/<day>.json` with `If-None-Match: *`; S3 lets only
  one machine create it. The holder refreshes it; a claim not refreshed for 20 minutes is taken
  over with `If-Match` on the stale object, again by one machine only.
- Only the claim holder converts and stores a day. A machine that finds its claim taken kills
  that day's converter. Scratch is per machine and per day; stored objects are per day.
- A day is done when the frozen converter's manifest exists and the stored tables have the
  sizes it records (plus the raw-archive record when `jobs/download/raw` says `on`).
- Exit 0 only when every day is done, whoever did it: before it ends, the runner reads every
  day of the list again in S3. A machine whose share is finished waits for the others.
  SIGTERM (spot notice): claims released, exit 3 inside a minute.
- Start the group with desired 1, never 4. The first machine converts one day into
  `fleet-test/` and compares it with the Mac's files of that day; no machine starts the runner
  before `jobs/download/crosscheck` says `PASS`. PASS: that machine raises the group to
  `jobs/download/machines` (default 4). FAIL: `until` := 0 and the group := 0, with nothing
  written outside `fleet-test/`. The comparison has a 45-minute lease (a replacement machine
  takes it over) and waiting for it has a 90-minute limit.
- A day without source files is a holiday only when `jobs/us-equity-closed-days.txt` lists it
  as closed. A session with a file missing, or files on a listed day, is a failed day.
- `jobs/download/pass` is required and says which part of the history the group works on:
  `open` (2021-11-16 .. 2026-11-19, the bucket's root) or `older` (2019-11-01 .. 2021-11-15, the
  two closed years, everything under `older/`, claims `ticks-older`, raw files under `raw/` as in
  the open pass). The older pass filters by its own type list
  (`reference/types-2019-11-01_2021-11-15.csv`, made by `jobs/build_types.py` with the rule of
  `types-5y.csv` and the earlier first day, md5 pinned in the job script): with the 5-year list
  the older days would lack every stock that left the market before the open range. A missing
  or unknown value refuses. Between the passes the research thread removes `done` and `failures`
  (both are one object for the job, not per pass), checks that `until` and the scheduled stop
  still hold the owner's stop time, writes the pass and starts the group with desired 1 again.
  It stays at one machine until the first older day is checked (keys only under `older/`).
  No older day can be compared with a Mac file: the evidence is the same frozen converter and
  runner, and a type list from the rule that reproduces the 5-year list byte for byte.
  Change the pass only after the running pass has written `done` and the group is at 0, never
  while machines work: a machine reads the pass once at its start, so a replacement would work
  on the other pass, and the first exit 0 of either pass stops the whole group.
- One converter per machine unless `jobs/download/conv` says `2`. Then each converter gets half
  of the cores and a memory limit by the machine's size (20GB each from 56 GB of memory, 10GB
  each below). A machine reads the switch once, at its start; writing `1` puts later machines back.
  A machine under 56 GB first makes a 32 GB swap file on its work disk (two large days together
  can need more memory than it has); if that fails it works with one converter.
  Before any day is made that way, a machine converts two of the Mac's days at the same time with
  those settings into `fleet-test2/` and compares both with the Mac's files
  (`jobs/download/crosscheck2-<threads>-<mem>`, one result per setting: a machine with other
  settings compares for itself); a FAIL writes the switch back to `1`.
- The raw archive is off unless `jobs/download/raw` says `on`. The owner's recorded decision is
  not to keep raw files; the research thread writes `on` only after he chooses the archive
  option on the launch card.

`tests/ops/test_tickrun.py` runs these rules in the runner's local test mode.

## Limits IAM cannot hold

A second template, `tickr-training-ondemand`, is the same machine at the regular price (never
taken back mid-run, about 3-4 times the spot price); the research user may start only
`ondemand_instance_types` (default c7a.2xlarge) from it. On-demand needs the account quota
"Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances" to cover 8 vCPU beside the bot.

`allowed_instance_types` also holds c7a.2xlarge (8 vCPU, 16 GB) for downloads and small runs
that fit the 8 vCPU spot quota of a new account.

The research user may start only `allowed_instance_types` (spot) and `ondemand_instance_types`
(on-demand) from these templates, but IAM cannot limit how many machines or their user data (so
the 24-hour power-off can be dropped). Those rest on:
- the account's EC2 vCPU quotas: in Service Quotas, "All Standard (A, C, D, H, I, M, R, T, Z) Spot
  Instance Requests" = 256, what the label job's four 64-vCPU machines need. At 256 the quota no
  longer limits the research user to one large machine: through the launch templates (not only
  through the groups) the research key can start up to 256 vCPU of spot, four 64-vCPU machines at
  once. The on-demand standard quota stays no higher than the bot plus one small machine (8 vCPU)
  needs. A new account starts lower than 256: request the spot increase well before the first
  label build, it can take a day;
- deleting the research key when the training round ends;
- the budget mail.

The research user can read the output of any SSM command run in the account
(`ssm:GetCommandInvocation` cannot be limited by resource). While this user exists, no SSM command
on the bot server may print anything secret.

## Reaper and pilot template (`reaper.tf`)

A launcher that sends a fleet request with `tickr-train-pilot` tags each instance in that same
request with `tickr:job=train`, `tickr:owner=<reaper_owner>`, `tickr:kill-at` (epoch seconds: its
money cutoff plus grace), `tickr:run` and `tickr:dispatch`. Two bounds then hold with no Mac, no
wrapper and no job script:

- the Lambda `tickr-training-reaper` runs every minute. It lists every machine tagged
  `tickr:job=train` and every machine of the pilot template's instance profile
  `tickr-training-pilot` (so a machine whose tags were removed before the first pass is still
  seen), each once. It acts on a machine first seen with `tickr:owner=<reaper_owner>` or with that
  profile, and on every machine it has stored an obligation for; IAM allows termination of a
  machine whose current tags carry `tickr:job=train` and the owner, or which has that profile.
  Other train machines are listed as foreign and left alone. It terminates such a machine past its
  `tickr:kill-at`. Without a valid kill-at the machine is a fault: it is listed as unbounded and
  terminated `reaper_fallback_seconds` (3600) after its EC2 launch time. A requested or failed
  termination stays in the heartbeat's `pending` by instance id, and is sent again each pass,
  until EC2 shows that machine terminated and its end receipt is durable. Only EC2 showing that
  exact id terminated, with its time, ends it: an id that EC2 no longer lists (even one it had
  acknowledged as shutting-down, for example after a long outage of the reaper) is reported under
  `vanished` and stays pending, so its dispatch keeps its full reservation and the launcher
  refuses; only a person clears it,
  after finding positive evidence of its end (CloudTrail's TerminateInstances answer for that id,
  or the console), by removing the id from the heartbeat's `pending` while the schedule is
  disabled, and writing the dispatch's end receipt from that evidence. For every ended machine with a run and a dispatch tag
  it stores an end receipt `<run>/dispatch/<dispatch>.end` (create-only): sorted JSON of its
  basis, the instance, run, token and end time, with no slack added. Basis `ec2`: EC2's
  termination time. Basis `terminal_observed_by`: a machine that shut itself down shows only
  "User initiated" with no date (StateReason Client.InstanceInitiatedShutdown), the normal end of
  a pilot machine; for a machine the reaper saw live first, the end is then bounded from above by
  the first EC2 answer that showed it terminated (`<id>.seen-end`, bound to the instance and its
  dispatch: the clock after that answer, rounded up, plus one second). A shutting-down reading,
  a termination request or an absent instance is no end. A machine first seen already
  terminated without a time stays held. Readers also accept the earlier four-field receipt. A 409 is retried at the
  next pass; on a 412 the stored object is read and counts only if it is exactly that receipt
  (other bytes stay an error for a person). Until then the id stays pending with the time EC2
  showed, so the receipt is written again even after EC2 stops listing the machine. Launcher releases that read
  a bare number there must not be used with this reaper: they cannot compute their ledger from a
  receipt, and they do not set the owner tag, so the reaper would leave their machines alone. The heartbeat
  (`jobs/train/reaper-heartbeat`) says whether the listing of every page succeeded (`complete`).
  A pass that cannot read the last heartbeat writes none, so the tracked ids are never dropped
  and the heartbeat grows stale. The heartbeat is written conditionally on the version the pass
  read (If-Match), so of two overlapping passes the later writer writes nothing. Overlap is safe
  without reserved concurrency (`reaper_reserved_concurrency`, default null; 1 reserves one run,
  which an account with a concurrency limit of 10 cannot do): every other write is create-only and
  adopts the stored bytes, and a throttled minute leaves a stale heartbeat or a stored gap, which
  the launcher refuses;
- `tickr-train-pilot` is the train template whose wrapper powers the machine off
  `pilot_boot_minutes` after boot (default 45) unless the job script has already replaced that
  shutdown with the launch's cutoff. Its wrapper (`dispatch_boot = "required"`) never runs the
  shared job script: it reads its own `tickr:dispatch` and `tickr:boot-md5` tags from the metadata
  service, fetches `<job script without .sh>-<dispatch>.sh` (written create-only by the launcher
  for that dispatch) and runs it only when its MD5 equals the tag. Missing or unreadable tags, a
  malformed token or digest, a script that cannot be fetched (three tries) or a different MD5 stop
  the machine with `boot-mismatch`, so a script another start wrote meanwhile never runs under
  this dispatch. A pilot machine is never a group member: it never sets the group's capacity and
  never counts in the shared failure counter (a failed job is recorded as `job-failed` and ends
  only that machine).

**Held machines.** The reaper never guesses an end. It puts a machine under `held` (in the
heartbeat, with an entry in `errors`) and leaves it to a person, or to the machine's own shutdown
timer and the launcher's kill-at bound, when:
- its termination is refused by the role's ownership condition (`UnauthorizedOperation` or
  `AccessDenied`: its tags were removed or changed after it was first seen); the machine still
  ends by its own shutdown, and the first-seen identity in `<obligations>/<id>.json` keeps the
  obligation, so the end receipt is written once EC2 shows it terminated;
- its first stored identity named no dispatch while a later pass saw run and dispatch tags (kept
  in `<id>.later`), so the end belongs to a dispatch that the identity does not prove;
- EC2 shows it terminated with no time.
A pass with no readable heartbeat whose obligation listing also fails writes no heartbeat at all:
it holds every id rather than dropping one, and the stale heartbeat makes the launcher refuse.

**No lifecycle resource.** S3 keeps one lifecycle configuration per bucket and a Terraform
lifecycle resource replaces it whole. The research bucket already has a rule made outside
Terraform that aborts unfinished multipart uploads after 7 days across the whole bucket, so this
stack creates none and never touches the bucket's lifecycle. The read-only `s3-lifecycle-read.sh`
(this folder) prints the configuration and says whether an enabled abort rule covers the pilot's
prefixes (`l1/search/`, `scripts/l1/`, `jobs/train/`, and for runs under the rebuilt store
`Models/Entry/`, `Models/Exit/`, `scripts/train2/`); the launcher checks the same at every paste.
Cost: the reaper is about 43,800 short invocations a month, inside the Lambda free tier and
otherwise about $0.10 a month; each pass lists the heartbeat key and writes the heartbeat, one S3
LIST and one PUT a minute, each 43,800 x $0.005 per 1000 = about $0.22 a month, plus one GET a
minute (about $0.02); plus a few MB of logs kept `reaper_log_days`. About $0.55 a month in all. The
template costs nothing.

After apply, as the owner:

```sh
aws events describe-rule --name tickr-training-reaper --query State --output text   # ENABLED
aws lambda get-function-configuration --function-name tickr-training-reaper --query State --output text   # Active
aws s3 cp s3://tickr-research-<account>/jobs/train/reaper-heartbeat - | head -c 300   # time within the last minute or two
```

## Check after apply

As the research user, before the first real start:

```sh
aws ec2 run-instances --launch-template LaunchTemplateName=tickr-training --dry-run
```

`DryRunOperation` = allowed. `UnauthorizedOperation` = tell the cloud-move thread.
Commit `.terraform.lock.hcl` after the first `terraform init`.
