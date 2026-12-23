# Cloud-side reaper of the pilot's training machines (reaper/reaper.py). A launcher that tags its
# instances with tickr:job, tickr:owner and tickr:kill-at (epoch seconds) at the fleet request gets
# a bound that needs no Mac, no boot wrapper and no guest. Every minute this function terminates a
# machine with both tags past its kill-at (or, without a valid kill-at, past its launch time +
# reaper_fallback_seconds, reported as a fault), tracks every requested or failed termination by
# id until EC2 shows it terminated and its end receipt is durable (an id that vanishes without
# EC2 ever showing it terminated stays pending for a person), records an end receipt of every
# ended machine of a dispatch as <run>/dispatch/<token>.end (create-only, an existing one read
# back) and writes a heartbeat conditionally on the version it read. Train machines without the
# owner tag are listed and left alone; IAM lets it terminate only machines with both tags.
# Every pilot machine it sees gets durable obligation objects (reaper_obligation_prefix): the
# identity first seen, the termination time EC2 showed, and a settle record once the end receipt
# is durable. They are written once and read at every pass, so the duty to end a machine and
# record its end survives a failed heartbeat read or write and a tag that later changes or fades.
# Monthly cost at the defaults: about 43,800 invocations of 128 MB for under a second each, inside
# the Lambda free tier and otherwise about $0.10, plus two S3 LISTs (heartbeat, obligations) and
# one PUT a minute (about $0.22 each) and one GET a minute (about $0.02), plus a few objects per
# machine; logs kept reaper_log_days. About $0.77 a month in all. Nothing else is billed.

data "archive_file" "reaper" {
  type        = "zip"
  source_file = "${path.module}/reaper/reaper.py"
  output_path = "${path.module}/.build/reaper.zip"
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "reaper" {
  name               = "tickr-training-reaper"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "reaper" {
  statement {
    sid       = "ListMachines"
    actions   = ["ec2:DescribeInstances"]
    resources = ["*"]
  }
  statement {
    sid       = "EndOnlyThePilotsMachines"
    actions   = ["ec2:TerminateInstances"]
    resources = ["arn:${local.partition}:ec2:${var.region}:${local.account}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/tickr:job"
      values   = [var.reaper_job]
    }
    condition {
      test     = "StringEquals"
      variable = "ec2:ResourceTag/tickr:owner"
      values   = [var.reaper_owner]
    }
  }
  statement {
    # A pilot machine whose tags were removed or changed after the reaper first saw it is still
    # the pilot's: it runs under the pilot's own instance profile, which tags cannot change. The
    # reaper ends it by the identity it stored at first sight, so this grant does not depend on
    # the machine's current tags.
    sid       = "EndMachinesOfThePilotProfile"
    actions   = ["ec2:TerminateInstances"]
    resources = ["arn:${local.partition}:ec2:${var.region}:${local.account}:instance/*"]
    condition {
      test     = "ArnEquals"
      variable = "ec2:InstanceProfile"
      values   = [aws_iam_instance_profile.pilot.arn]
    }
  }
  statement {
    # The heartbeat it reads first, and an end receipt that already exists (a 412 counts only
    # when the stored bytes are exactly the receipt it meant to write).
    sid     = "ReadItsLastHeartbeatAndExistingEndRecords"
    actions = ["s3:GetObject"]
    resources = [
      "${aws_s3_bucket.research.arn}/${var.reaper_heartbeat_key}",
      "${aws_s3_bucket.research.arn}/l1/search/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/Models/Entry/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/Models/Exit/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/${var.reaper_obligation_prefix}*",
    ]
  }
  statement {
    # Without s3:ListBucket, S3 answers a GET of a missing key with 403 AccessDenied instead of
    # 404 NoSuchKey; the first pass (no heartbeat yet) must see "none yet", not an unreadable one.
    # Listing is limited to the heartbeat key itself and to its own obligations.
    sid       = "TellAMissingHeartbeat"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.research.arn]
    condition {
      test     = "StringEquals"
      variable = "s3:prefix"
      values   = [var.reaper_heartbeat_key, var.reaper_obligation_prefix]
    }
  }
  statement {
    sid     = "EndRecordsAndHeartbeat"
    actions = ["s3:PutObject"]
    resources = [
      "${aws_s3_bucket.research.arn}/l1/search/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/Models/Entry/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/Models/Exit/*/run/*/dispatch/*.end",
      "${aws_s3_bucket.research.arn}/${var.reaper_heartbeat_key}",
      "${aws_s3_bucket.research.arn}/${var.reaper_obligation_prefix}*",
    ]
  }
  statement {
    sid       = "OwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.reaper.arn}:*"]
  }
}

resource "aws_iam_role_policy" "reaper" {
  name   = "reaper"
  role   = aws_iam_role.reaper.id
  policy = data.aws_iam_policy_document.reaper.json
}

resource "aws_cloudwatch_log_group" "reaper" {
  name              = "/aws/lambda/tickr-training-reaper"
  retention_in_days = var.reaper_log_days
}

resource "aws_lambda_function" "reaper" {
  function_name                  = "tickr-training-reaper"
  role                           = aws_iam_role.reaper.arn
  runtime                        = "python3.13"
  handler                        = "reaper.handler"
  filename                       = data.archive_file.reaper.output_path
  source_code_hash               = data.archive_file.reaper.output_base64sha256
  memory_size                    = 128
  timeout                        = var.reaper_timeout_seconds
  reserved_concurrent_executions = var.reaper_reserved_concurrency
  environment {
    variables = {
      REAPER_BUCKET            = aws_s3_bucket.research.id
      REAPER_JOB               = var.reaper_job
      REAPER_HEARTBEAT_KEY     = var.reaper_heartbeat_key
      REAPER_OWNER             = var.reaper_owner
      REAPER_PILOT_PROFILE_ARN = aws_iam_instance_profile.pilot.arn
      REAPER_FALLBACK_SECONDS  = tostring(var.reaper_fallback_seconds)
      REAPER_OBLIGATION_PREFIX = var.reaper_obligation_prefix
      REAPER_MAX_LIFE_SECONDS  = tostring(var.reaper_max_life_seconds)
      REAPER_GAP_SECONDS       = tostring(var.reaper_gap_seconds)
      REAPER_PASS_SECONDS      = tostring(var.reaper_timeout_seconds)
    }
  }
  depends_on = [aws_iam_role_policy.reaper, aws_cloudwatch_log_group.reaper]
}

resource "aws_cloudwatch_event_rule" "reaper" {
  name                = "tickr-training-reaper"
  description         = "Runs the training reaper every minute."
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "reaper" {
  rule = aws_cloudwatch_event_rule.reaper.name
  arn  = aws_lambda_function.reaper.arn
}

resource "aws_lambda_permission" "reaper" {
  statement_id  = "EventBridgeSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reaper.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.reaper.arn
}

# No lifecycle resource here. S3 keeps ONE lifecycle configuration per bucket and a Terraform
# lifecycle resource replaces it whole. The research bucket already carries a rule made outside
# Terraform (abort unfinished multipart uploads after 7 days, whole bucket), which bounds the parts
# of an upload a lost machine leaves. s3-lifecycle-read.sh (this folder) prints the configuration
# read-only; the launcher checks that such a rule covers its prefixes at every paste.

# The pilot's launch template: the train job's template with a short first shutdown. The boot
# wrapper's first line is `shutdown -h +<pilot_boot_minutes>`, before any install; the job's boot
# script replaces it with the launch's exact cutoff once it runs. So a machine whose guest never
# gets that far powers off by itself even if the reaper is broken.
# The pilot template's own instance profile: the same machine role as every training machine, under
# a name only pilot machines carry. The reaper's second termination grant is bound to it, so a pilot
# machine stays terminable when its tags are removed or changed after launch.
resource "aws_iam_instance_profile" "pilot" {
  name = "tickr-training-pilot"
  role = aws_iam_role.machine.name
}

resource "aws_launch_template" "pilot" {
  name                                 = "tickr-train-pilot"
  image_id                             = data.aws_ssm_parameter.ubuntu.value
  instance_type                        = var.jobs["train"].instance_types[0]
  instance_initiated_shutdown_behavior = "terminate"
  update_default_version               = true

  iam_instance_profile {
    arn = aws_iam_instance_profile.pilot.arn
  }

  network_interfaces {
    associate_public_ip_address = true
    security_groups             = [aws_security_group.machine.id]
    delete_on_termination       = true
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_size           = var.jobs["train"].disk_gb
      volume_type           = "gp3"
      throughput            = var.jobs["train"].disk_mbps
      encrypted             = true
      delete_on_termination = true
    }
  }

  # Instance tags readable from the instance metadata: the boot script binds its shutdown timer,
  # its money watchdog and its arming line to this instance's own tickr:run, tickr:dispatch and
  # tickr:kill-at (set by the launcher's fleet request), never to a shared key.
  metadata_options {
    http_tokens            = "required"
    http_endpoint          = "enabled"
    instance_metadata_tags = "enabled"
  }

  user_data = base64encode(templatefile("${path.module}/user-data.sh", {
    dispatch_boot       = "required"
    max_runtime_minutes = var.pilot_boot_minutes
    bucket              = aws_s3_bucket.research.id
    region              = var.region
    job                 = "train"
    job_script          = var.jobs["train"].script
    group               = local.job_groups["train"]
    max_failures        = var.job_max_failures
    max_unreadable      = var.job_max_unreadable_checks
    aws_cli_version     = var.installers.aws_cli_version
    aws_cli_sha256      = var.installers.aws_cli_sha256
    uv_version          = var.installers.uv_version
    uv_wheel_url        = var.installers.uv_wheel_url
    uv_sha256           = var.installers.uv_sha256
  }))

  tag_specifications {
    resource_type = "instance"
    tags = {
      "tickr:role"  = local.role_tag
      "tickr:job"   = "train"
      "tickr:owner" = var.reaper_owner
      Name          = "tickr-train-pilot"
    }
  }

  tag_specifications {
    resource_type = "volume"
    tags = {
      "tickr:role" = local.role_tag
    }
  }
}
