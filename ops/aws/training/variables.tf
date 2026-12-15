variable "region" {
  description = "AWS region for the training bucket and machine (us-east-1, next to the bot)."
  type        = string
  default     = "us-east-1"
}

variable "instance_type" {
  description = "Training machine type: CPU only, 32-64 vCPU and 128-256 GB RAM (training spec, stage 4)."
  type        = string
  default     = "c7a.16xlarge"
  validation {
    condition     = contains(var.allowed_instance_types, var.instance_type)
    error_message = "instance_type must be one of allowed_instance_types."
  }
}

variable "allowed_instance_types" {
  description = "The only machine types the research user may start (IAM condition): no GPU, no larger sizes. c7a.2xlarge (8 vCPU, 16 GB) is the small machine for downloads and runs that fit the 8 vCPU spot quota."
  type        = list(string)
  default     = ["c7a.16xlarge", "m7a.16xlarge", "c7a.2xlarge"]
}

variable "ondemand_instance_types" {
  description = "Machine types the research user may rent at the regular (on-demand) price, from the tickr-training-ondemand template; the first is that template's default. Small only: on-demand costs 3-4 times spot."
  type        = list(string)
  default     = ["c7a.2xlarge"]
  validation {
    condition     = length(var.ondemand_instance_types) > 0
    error_message = "ondemand_instance_types must name at least one type."
  }
}

variable "subnet_id" {
  description = "Subnet for the training machine; null = the first default subnet of the default VPC."
  type        = string
  default     = null
}

variable "disk_gb" {
  description = "Encrypted gp3 root disk of the training machine, in GB; deleted with the machine."
  type        = number
  default     = 500
}

variable "max_runtime_hours" {
  description = "Hard limit, in hours: the machine shuts itself down (and so terminates) this long after boot, whatever runs."
  type        = number
  default     = 24
}

variable "monthly_budget_usd" {
  description = "Monthly AWS budget for the whole account in USD: the bot (~80) plus the training sum the owner named."
  type        = number
  default     = 280
}

variable "budget_email" {
  description = "Address the budget alerts go to. Personal data: pass it at apply time (-var or an untracked tfvars file), never commit it."
  type        = string
}

variable "jobs" {
  description = "Research jobs run by an auto-restart group: script = boot script the job machine fetches from the bucket and runs; disk_gb = root disk in GB; disk_mbps = gp3 throughput in MB/s (null = AWS default 125); machines = most machines the group may run at once (the job script shares the work between them); instance_types = spot types the group may pick (first = template default)."
  type = map(object({
    script         = string
    disk_gb        = number
    disk_mbps      = optional(number)
    machines       = optional(number, 1)
    instance_types = list(string)
  }))
  default = {
    download = {
      script    = "scripts/tickboot.sh"
      disk_gb   = 300
      disk_mbps = 500
      # 4 x 16 = 64 vCPU of the 256 vCPU spot quota.
      machines       = 4
      instance_types = ["c7a.4xlarge", "m7a.4xlarge", "c6a.4xlarge", "m6a.4xlarge", "c7i.4xlarge", "c6i.4xlarge", "m6i.4xlarge"]
    }
    # Layer 1 settings search: several LightGBM fits side by side over the development package,
    # held in memory. Four fits at 10% rows on a 512 GB r-type left about 19% of memory free
    # (about 415 GB used), so only the 512 GB types (r-type .16xlarge); the job script refuses a
    # machine under its memory floor, which on a 256 GB m-type would make a start depend on which
    # pool AWS picks. r5a is left out: on the label build it gave the fewest rows per spot dollar.
    train = {
      script         = "scripts/l1boot.sh"
      disk_gb        = 500
      disk_mbps      = 500
      instance_types = ["r7a.16xlarge", "r6a.16xlarge", "r6i.16xlarge", "r7i.16xlarge", "r5.16xlarge"]
    }
    # Label tables, both passes of a build. The first pass (feature days side by side) is
    # memory-bound: about 9.9 GB a day measured on an m7i.16xlarge, so 256 GB holds about 23 days
    # on 64 vCPU and most cores idle; 512 GB holds about twice as many. The second pass is
    # CPU-bound (near 25 GB measured on the v14 build). r6a and r6i .16xlarge (64 vCPU, 512 GB):
    # at the 7-day highest spot price in us-east-1 read 2026-12-15 they cost less per hour than
    # every 256 GB m-type of 64 vCPU (r6a 1.10, r6i 1.43; m6a 1.62, m6i 1.85, m7a 1.95, m7i 2.43
    # $/h), and r6a has the CPU of m6a (the best m-type rate on the v14 build, 6,156 rows per
    # machine-second). The older r5/r5a and the r7 types are left out: per spot dollar they were
    # slower on the v14 build or cost more than m6a in that read. capacity-optimized picks a pool
    # by spare capacity, not price, so only types that are cheap enough go on the list.
    # 4 x 64 vCPU = the 256 vCPU spot quota, so it runs only while tickr-download and tickr-train
    # are at 0; the job script shares the days between the machines (create-only claims in the
    # bucket).
    labels = {
      script         = "scripts/labelboot.sh"
      disk_gb        = 500
      disk_mbps      = 500
      machines       = 4
      instance_types = ["r6a.16xlarge", "r6i.16xlarge"]
    }
  }

  validation {
    condition     = alltrue([for j in values(var.jobs) : j.machines >= 1])
    error_message = "Every job needs machines >= 1."
  }
}

variable "job_max_failures" {
  description = "Failed runs of a job (job script not fetched, or a non-zero exit) after which its auto-restart group stops itself; read by the boot wrapper."
  type        = number
  default     = 3
}

variable "job_max_unreadable_checks" {
  description = "Deadline checks in a row (one a minute, each read retried 5 times 3 s apart) whose jobs/<job>/until cannot be read before the boot wrapper stops the job and its group; one unreadable check (a passing S3, credentials or metadata failure) no longer stops a paid run. A failed check takes at least about 15 s of retries (longer when an aws call hangs, plus up to three head-object tries) plus the minute between checks, so the wrapper itself stops roughly this many minutes (and some) after the deadline turned unreadable; what bounds the cost regardless of the wrapper is the scheduled desired-capacity 0 at the deadline on the group and the power-off after max_runtime_minutes. Read by the boot wrapper."
  type        = number
  default     = 5
  validation {
    condition     = var.job_max_unreadable_checks >= 1
    error_message = "job_max_unreadable_checks must be 1 or more."
  }
}

variable "installers" {
  description = "The installers user-data.sh downloads and runs as root on every training machine, each pinned to one version and refused unless its file has this sha256. aws_cli_version: AWS CLI v2 release (https://awscli.amazonaws.com/awscli-exe-linux-x86_64-<version>.zip); aws_cli_sha256: sha256 of that zip. uv_version: uv release; uv_wheel_url: its manylinux x86_64 wheel on PyPI (only the uv binary inside is used); uv_sha256: sha256 of that wheel (PyPI shows it). To move a version: download the new file, run sha256sum on it, change version, URL and sha256 together."
  type = object({
    aws_cli_version = string
    aws_cli_sha256  = string
    uv_version      = string
    uv_wheel_url    = string
    uv_sha256       = string
  })
  default = {
    aws_cli_version = "2.39.0"
    aws_cli_sha256  = "6c89ce7ed7bc0a2520e2bc3eeedfea4e2eb2e7da2836860c9471871408404036"
    uv_version      = "0.11.32"
    uv_wheel_url    = "https://files.pythonhosted.org/packages/90/b0/114463d056b6b328d45557001e848b8ab15539bd8f4fa7a457ccb83e2b5d/uv-0.11.32-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
    uv_sha256       = "3da76cd4e2697de30928b8a8524bd39183ac1e08cb7e72833807c022b7cba6c4"
  }
  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.installers.aws_cli_sha256)) && can(regex("^[0-9a-f]{64}$", var.installers.uv_sha256))
    error_message = "installers: every sha256 must be 64 lowercase hex characters."
  }
}

variable "reaper_job" {
  description = "Value of the tickr:job tag whose machines the reaper (reaper.tf) may terminate past their tickr:kill-at; also the only tag value its TerminateInstances permission allows. Read by the reaper function and its IAM policy."
  type        = string
  default     = "train"
}

variable "reaper_heartbeat_key" {
  description = "Bucket key the reaper writes after every run (its time in epoch seconds, the machines it saw, terminated, found without a kill-at, and the end records it wrote); a launcher refuses to dispatch when it is stale. Read by the reaper function and its IAM policy."
  type        = string
  default     = "jobs/train/reaper-heartbeat"
}

variable "reaper_obligation_prefix" {
  description = "Bucket key prefix (ending in /) of the reaper's durable obligations: for every pilot machine it sees, <id>.json holds the identity first seen (run, dispatch token, kill-at, launch time), <id>.term the termination time EC2 showed, <id>.done that its end receipt is durable. Each object is written once, create-only; nothing is deleted. Read and written by the reaper function and its IAM policy."
  type        = string
  default     = "jobs/train/reaper-obligations/"
  validation {
    condition     = can(regex("^[a-z0-9/_-]+/$", var.reaper_obligation_prefix))
    error_message = "reaper_obligation_prefix: lowercase key characters ending in /."
  }
}

variable "reaper_max_life_seconds" {
  description = "Seconds after its EC2 launch time beyond which a pilot machine's tickr:kill-at is not a plausible deadline (a value in milliseconds, or any far-future number); such a kill-at counts as missing and the fallback applies. At least the launcher's longest dispatch window (20 h) plus clock reserve. Read by the reaper function, and reported in its heartbeat for the launcher to compare."
  type        = number
  default     = 86400
  validation {
    condition     = var.reaper_max_life_seconds >= 72000 && var.reaper_max_life_seconds <= 172800
    error_message = "reaper_max_life_seconds: between 72000 (20 h) and 172800 (48 h)."
  }
}

variable "reaper_gap_seconds" {
  description = "Seconds without a heartbeat after which the reaper's next pass records a gap (the schedule stopped, or every pass failed, for example a whole-store outage): a create-only object under reaper_obligation_prefix, listed in every later heartbeat, so a launcher treats a dispatch alive during the gap as unresolved until an exact-id read settles it. Three missed one-minute passes. Read by the reaper function."
  type        = number
  default     = 180
  validation {
    condition     = var.reaper_gap_seconds >= 120 && var.reaper_gap_seconds <= 600
    error_message = "reaper_gap_seconds: between 120 and 600."
  }
}

variable "reaper_timeout_seconds" {
  description = "Seconds one reaper run may take before Lambda stops it (it runs every minute, so under 60). Read by the reaper function."
  type        = number
  default     = 50
}

variable "reaper_log_days" {
  description = "Days the reaper's CloudWatch log lines are kept. Read by its log group."
  type        = number
  default     = 7
}

variable "reaper_owner" {
  description = "Value of the tickr:owner tag that marks a machine as the pilot launcher's: the reaper acts only on machines with it and tickr:job, and IAM allows termination only with both. The launcher (pilot.sh) sets the same value on the instance in its fleet request. Read by the reaper function, its IAM policy and the pilot template."
  type        = string
  default     = "pilot"
}

variable "reaper_fallback_seconds" {
  description = "Seconds after its EC2 launch time at which the reaper terminates a pilot machine whose tickr:kill-at is missing or invalid (the template's first shutdown is pilot_boot_minutes; this adds a reserve). Read by the reaper function."
  type        = number
  default     = 3600
}

variable "reaper_reserved_concurrency" {
  description = "Runs of the reaper reserved out of the account's Lambda concurrency: null (the default) reserves none, 1 reserves exactly one. An account whose concurrency limit is 10 cannot reserve any (Lambda keeps 10 unreserved), so null is the default. Two overlapping passes are safe without it: every write of a pass is conditional (the heartbeat If-Match on the version the pass read, obligations, gaps and end receipts create-only with the stored bytes adopted), so the later writer of a heartbeat writes nothing and no pending id is dropped; a throttled minute is a missed pass, which leaves a stale heartbeat or a stored gap and the launcher refuses. Read by the Lambda function resource."
  type        = number
  default     = null
  validation {
    condition     = var.reaper_reserved_concurrency == null ? true : var.reaper_reserved_concurrency == 1
    error_message = "The reaper's reserved concurrency is null (none) or exactly 1."
  }
}

variable "pilot_boot_minutes" {
  description = "Minutes after boot at which a machine of the pilot template (tickr-train-pilot) powers itself off unless its boot script has replaced that shutdown with the launch's exact cutoff: the guest-side bound that needs neither the reaper nor the boot script. Covers the wrapper's installs and the boot script's first lines (normally a few minutes). Read by the boot wrapper (its first line) through the pilot template."
  type        = number
  default     = 45
}
