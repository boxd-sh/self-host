# [[worker_pools]]: workers boxd launches and terminates itself. boxd's
# autoscaler runs next to each control and, while that control leads, calls
# EC2 with the control's instance profile: RunInstances from the pool's launch
# template into one of the pool's subnets, and TerminateInstances, only on
# instances it tagged. A new instance boots the cluster's worker image, reads
# its spec from SSM Parameter Store and the release from the state bucket, and
# enrolls with the controls. Nothing here exists without a pool.

locals {
  pools_on = length(var.worker_pools) > 0
  # Pools that have an image: only they get a launch template.
  launchable_pools = { for p in var.worker_pools : p.name => p if p.ami != "" }
  # Where the autoscaler launches: not in a subnet with launch = false.
  launch_zones = [for s in var.worker_subnets : s.availability_zone if s.launch]
  worker_subnet_ids = local.pools_on ? concat([local.private_subnet_id],
    local.create_network ? [for az in sort(keys(aws_subnet.worker)) : aws_subnet.worker[az].id if contains(local.launch_zones, az)]
  : var.worker_subnet_ids) : []
  # What its policy allows: every worker subnet that exists. Terraform changes
  # the policy before the converge gives the autoscaler its new list, and a
  # launch refused in between would count as a failed one.
  allowed_subnet_ids = local.pools_on ? concat([local.private_subnet_id],
    local.create_network ? [for az in sort(keys(aws_subnet.worker)) : aws_subnet.worker[az].id]
  : var.worker_subnet_ids) : []
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  ec2_arn    = "arn:${local.partition}:ec2:${var.region}:${local.account_id}"
}

resource "aws_subnet" "worker" {
  for_each          = local.create_network && local.pools_on ? { for s in var.worker_subnets : s.availability_zone => s } : {}
  vpc_id            = aws_vpc.vpc[0].id
  cidr_block        = each.value.cidr
  availability_zone = each.key
  tags              = { Name = "${var.cluster_name}-workers-${each.key}" }
}

resource "aws_route_table_association" "worker" {
  for_each       = aws_subnet.worker
  subnet_id      = each.value.id
  route_table_id = aws_route_table.private[0].id
}

# ---- the pool's workers ---------------------------------------------------------------

resource "aws_iam_role" "worker_pool" {
  count = local.pools_on ? 1 : 0
  name  = "${var.cluster_name}-worker-pool"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "worker_pool_ssm" {
  count      = local.pools_on ? 1 : 0
  role       = aws_iam_role.worker_pool[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# The spec a new worker boots from, and the release it installs. Nothing else:
# the workers take no AWS action after their first boot.
resource "aws_iam_role_policy" "worker_pool" {
  count = local.pools_on ? 1 : 0
  name  = "boxd-worker-spec"
  role  = aws_iam_role.worker_pool[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "ReadWorkerSpecs"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath", "ssm:GetParameters", "ssm:GetParameter"]
        Resource = "arn:${local.partition}:ssm:${var.region}:${local.account_id}:parameter/boxd/${var.cluster_name}/worker/specs/*"
      },
      {
        Sid      = "DecryptWorkerSpecs"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = "*"
        Condition = { StringEquals = { "kms:ViaService" = [
          "ssm.${var.region}.amazonaws.com", "s3.${var.region}.amazonaws.com"
        ] } }
      }
      ], var.state_bucket == null ? [] : [{
        Sid      = "ReadReleases"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "arn:${local.partition}:s3:::${var.state_bucket}/${var.cluster_name}/releases/*"
    }])
  })
}

resource "aws_iam_instance_profile" "worker_pool" {
  count = local.pools_on ? 1 : 0
  name  = "${var.cluster_name}-worker-pool"
  role  = aws_iam_role.worker_pool[0].name
}

# One launch template per pool. No network interfaces in it: the autoscaler
# names the subnet in each RunInstances. Nested virtualization as on the
# static workers; the tags readable from instance metadata (the boot script
# reads its spec's name there); IMDSv2 only, one hop, so a machine on the
# worker never reaches it. The volumes are encrypted as the account's EBS
# default says, like the static nodes'.
resource "aws_launch_template" "worker_pool" {
  for_each = local.launchable_pools

  name                   = "${var.cluster_name}-${each.key}"
  image_id               = each.value.ami
  instance_type          = each.value.machine_type
  key_name               = aws_key_pair.deploy.key_name
  vpc_security_group_ids = [aws_security_group.internal.id]
  update_default_version = true
  ebs_optimized          = true

  iam_instance_profile {
    arn = aws_iam_instance_profile.worker_pool[0].arn
  }

  cpu_options {
    nested_virtualization = "enabled"
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "enabled"
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_type           = "gp3"
      volume_size           = each.value.boot_disk_gb
      delete_on_termination = true
    }
  }

  dynamic "block_device_mappings" {
    for_each = each.value.instance_store ? [] : [1]
    content {
      device_name = "/dev/sdf"
      ebs {
        volume_type           = "gp3"
        volume_size           = each.value.data_disk_gb
        iops                  = var.data_disk_iops
        throughput            = var.data_disk_throughput
        delete_on_termination = true
      }
    }
  }

  tag_specifications {
    resource_type = "network-interface"
    tags          = { "boxd:cluster" = var.cluster_name, "boxd:pool" = each.key }
  }

  lifecycle {
    precondition {
      condition     = !strcontains(each.value.machine_type, ".metal")
      error_message = "A worker pool's machine type can't be .metal."
    }
  }
}

# ---- the autoscaler, on the controls --------------------------------------------------

resource "aws_iam_role" "control" {
  count = local.pools_on ? 1 : 0
  name  = "${var.cluster_name}-control"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "control_ssm" {
  count      = local.pools_on ? 1 : 0
  role       = aws_iam_role.control[0].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

# What boxd-autoscaler calls (crates/boxd-autoscaler, provider/aws.rs). A
# launch only from the pool's templates, into its subnets, of the worker image,
# tagged as the cluster's; a termination only of an instance it tagged.
resource "aws_iam_role_policy" "autoscaler" {
  count = local.pools_on ? 1 : 0
  name  = "boxd-autoscaler"
  role  = aws_iam_role.control[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "Describe"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"]
        Resource = "*"
      },
      {
        Sid      = "LaunchTaggedInstances"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = ["${local.ec2_arn}:instance/*", "${local.ec2_arn}:volume/*"]
        Condition = { StringEquals = {
          "aws:RequestTag/boxd:cluster" = var.cluster_name
          "aws:RequestTag/boxd:managed" = "boxd-autoscaler"
        } }
      },
      {
        Sid    = "LaunchFromThePoolTemplate"
        Effect = "Allow"
        Action = "ec2:RunInstances"
        Resource = concat(
          [for lt in aws_launch_template.worker_pool : lt.arn],
          [for s in local.allowed_subnet_ids : "${local.ec2_arn}:subnet/${s}"],
          [aws_security_group.internal.arn, aws_key_pair.deploy.arn,
          "${local.ec2_arn}:network-interface/*"],
        )
      },
      {
        Sid      = "LaunchTheWorkerImage"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "arn:${local.partition}:ec2:${var.region}::image/*"
        Condition = { StringEquals = {
          "ec2:ResourceTag/boxd:role"    = "worker"
          "ec2:ResourceTag/boxd:cluster" = var.cluster_name
        } }
      },
      {
        Sid      = "TagAtLaunch"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = ["${local.ec2_arn}:instance/*", "${local.ec2_arn}:volume/*", "${local.ec2_arn}:network-interface/*"]
        Condition = { StringEquals = {
          "ec2:CreateAction"            = "RunInstances"
          "aws:RequestTag/boxd:cluster" = var.cluster_name
        } }
      },
      {
        Sid      = "TerminateItsOwn"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = {
          "ec2:ResourceTag/boxd:cluster" = var.cluster_name
          "ec2:ResourceTag/boxd:managed" = "boxd-autoscaler"
        } }
      },
      {
        Sid       = "PassTheWorkerRole"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.worker_pool[0].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
    ]
  })
}

resource "aws_iam_instance_profile" "control" {
  count = local.pools_on ? 1 : 0
  name  = "${var.cluster_name}-control"
  role  = aws_iam_role.control[0].name
}
