# terraform -chdir=terraform/aws init -backend=false && terraform -chdir=terraform/aws test
# [[worker_pools]]: the launch template, the subnets, the two roles. Mocked
# provider: no AWS credentials needed.

mock_provider "aws" {
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/tftest-worker-pool" }
  }
  mock_resource "aws_iam_instance_profile" {
    defaults = { arn = "arn:aws:iam::123456789012:instance-profile/tftest-worker-pool" }
  }
  mock_resource "aws_launch_template" {
    defaults = { arn = "arn:aws:ec2:us-east-1:123456789012:launch-template/lt-0123456789abcdef0" }
  }
  mock_resource "aws_security_group" {
    defaults = { arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-0123456789abcdef0" }
  }
  mock_resource "aws_key_pair" {
    defaults = { arn = "arn:aws:ec2:us-east-1:123456789012:key-pair/tftest-deploy" }
  }
  override_data {
    target = data.aws_ec2_instance_type.worker
    values = { default_vcpus = 32, memory_size = 131072 }
  }
}

variables {
  region              = "us-east-1"
  availability_zone   = "us-east-1a"
  cluster_name        = "tftest"
  vpc_cidr            = "10.70.0.0/16"
  public_subnet_cidr  = "10.70.0.0/24"
  private_subnet_cidr = "10.70.1.0/24"
  ami                 = "ami-0123456789abcdef0"
  deploy_ssh_pubkey   = "ssh-ed25519 AAAA"
  enable_backups      = false
  state_bucket        = "tftest-state"
  nodes = [
    { name = "control-0", primary_role = "control", roles = ["control", "proxy"],
    internal_ip = "10.70.0.10", public_ip = true, nested_virt = false, boot_disk_gb = 50 },
    { name = "control-1", primary_role = "control", roles = ["control"],
    internal_ip = "10.70.1.11", public_ip = false, nested_virt = false, boot_disk_gb = 50 },
  ]
}

run "no_pool_no_resources" {
  command = plan
  assert {
    condition     = length(aws_launch_template.worker_pool) == 0 && length(aws_iam_role.control) == 0 && length(aws_subnet.worker) == 0
    error_message = "nothing of a pool without one"
  }
  assert {
    condition     = aws_instance.node["control-0"].iam_instance_profile == "tftest-node"
    error_message = "controls keep the node profile without a pool"
  }
  assert {
    condition     = length(output.worker_subnet_ids) == 0 && output.worker_image_build == null
    error_message = "no pool outputs"
  }
}

run "pool_without_image_has_no_template" {
  command = plan
  variables {
    worker_pools = [{ name = "general", machine_type = "m8i.8xlarge", ami = "",
    instance_store = false, data_disk_gb = 500, boot_disk_gb = 200 }]
    worker_subnets = [{ availability_zone = "us-east-1b", cidr = "10.70.16.0/20" }]
  }
  assert {
    condition     = length(aws_launch_template.worker_pool) == 0
    error_message = "a pool with no image yet has no launch template"
  }
  assert {
    condition     = length(aws_iam_role.worker_pool) == 1 && length(aws_iam_instance_profile.control) == 1
    error_message = "the roles exist, for the image build"
  }
  assert {
    condition     = aws_instance.node["control-0"].iam_instance_profile == "tftest-control" && aws_instance.node["control-1"].iam_instance_profile == "tftest-control"
    error_message = "every control gets the autoscaler's profile"
  }
  assert {
    condition     = aws_subnet.worker["us-east-1b"].cidr_block == "10.70.16.0/20" && aws_subnet.worker["us-east-1b"].availability_zone == "us-east-1b"
    error_message = "a worker subnet per extra zone"
  }
}

run "pool_with_image" {
  command = apply
  variables {
    worker_pools = [{ name = "general", machine_type = "m8i.8xlarge", ami = "ami-0aaaaaaaaaaaaaaaa",
    instance_store = false, data_disk_gb = 500, boot_disk_gb = 200 }]
    worker_subnets = [{ availability_zone = "us-east-1b", cidr = "10.70.16.0/20" },
    { availability_zone = "us-east-1c", cidr = "10.70.32.0/20" }]
  }
  assert {
    condition     = aws_launch_template.worker_pool["general"].image_id == "ami-0aaaaaaaaaaaaaaaa" && aws_launch_template.worker_pool["general"].instance_type == "m8i.8xlarge"
    error_message = "the template launches the pool's image and type"
  }
  assert {
    condition     = aws_launch_template.worker_pool["general"].cpu_options[0].nested_virtualization == "enabled"
    error_message = "nested virtualization on"
  }
  assert {
    condition = (aws_launch_template.worker_pool["general"].metadata_options[0].http_tokens == "required"
      && aws_launch_template.worker_pool["general"].metadata_options[0].http_put_response_hop_limit == 1
    && aws_launch_template.worker_pool["general"].metadata_options[0].instance_metadata_tags == "enabled")
    error_message = "IMDSv2 only, one hop, tags in metadata"
  }
  assert {
    condition     = length(aws_launch_template.worker_pool["general"].network_interfaces) == 0
    error_message = "no network interfaces in the template: RunInstances names the subnet"
  }
  assert {
    condition     = length(aws_launch_template.worker_pool["general"].block_device_mappings) == 2
    error_message = "boot and data disk"
  }
  assert {
    condition     = length(output.worker_subnet_ids) == 3 && output.worker_subnet_ids[0] == aws_subnet.private[0].id
    error_message = "the private subnet first, then one per extra zone"
  }
  assert {
    condition     = output.worker_pools["general"].launch_template_id == aws_launch_template.worker_pool["general"].id
    error_message = "the template's id for autoscaler.toml"
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.worker_pool[0].policy, "parameter/boxd/tftest/worker/specs/*") && strcontains(aws_iam_role_policy.worker_pool[0].policy, "tftest-state/tftest/releases/*")
    error_message = "workers read only their cluster's specs and releases"
  }
  assert {
    condition = (strcontains(aws_iam_role_policy.autoscaler[0].policy, "\"ec2:ResourceTag/boxd:managed\":\"boxd-autoscaler\"")
    && !strcontains(aws_iam_role_policy.autoscaler[0].policy, "ModifyInstanceAttribute"))
    error_message = "terminate only what the autoscaler tagged"
  }
  assert {
    condition     = output.worker_pools["general"].launch_template_version == aws_launch_template.worker_pool["general"].latest_version && aws_launch_template.worker_pool["general"].update_default_version
    error_message = "the spec pins the template's latest version"
  }
  assert {
    condition     = aws_launch_template.worker_pool["general"].vpc_security_group_ids == toset([aws_security_group.internal.id])
    error_message = "pool workers sit in the internal group: worker to worker, worker to control, all ports"
  }
  assert {
    condition = (strcontains(aws_iam_role_policy.autoscaler[0].policy, "\"Sid\":\"LaunchTaggedInstances\"")
      && strcontains(aws_iam_role_policy.autoscaler[0].policy, "\"Sid\":\"LaunchFromThePoolTemplate\"")
      && strcontains(aws_iam_role_policy.autoscaler[0].policy, "\"aws:RequestTag/boxd:managed\":\"boxd-autoscaler\"")
      && strcontains(aws_iam_role_policy.autoscaler[0].policy, "\"ec2:CreateAction\":\"RunInstances\"")
      && strcontains(aws_iam_role_policy.autoscaler[0].policy, "ec2:DescribeInstanceStatus")
    && strcontains(aws_iam_role_policy.autoscaler[0].policy, "iam:PassRole"))
    error_message = "RunInstances split into the tagged instance and volume, and the template's resources; tags only at launch"
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.autoscaler[0].policy, aws_launch_template.worker_pool["general"].arn)
    error_message = "RunInstances only from the pool's template"
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.worker_pool[0].policy, "kms:Decrypt") && length(aws_iam_role_policy_attachment.worker_pool_ssm) == 1
    error_message = "workers decrypt their SecureString spec, and run SSM commands (the upgrade)"
  }
}

run "a_subnet_with_launch_off_stays_and_gets_no_launches" {
  command = apply
  variables {
    worker_pools = [{ name = "general", machine_type = "m8i.8xlarge", ami = "ami-0aaaaaaaaaaaaaaaa",
    instance_store = false, data_disk_gb = 500, boot_disk_gb = 200 }]
    worker_subnets = [{ availability_zone = "us-east-1b", cidr = "10.70.16.0/20" },
    { availability_zone = "us-east-1c", cidr = "10.70.32.0/20", launch = false }]
  }
  assert {
    condition     = contains(run.pool_with_image.worker_subnet_ids, aws_subnet.worker["us-east-1c"].id)
    error_message = "the subnet is kept as it is"
  }
  assert {
    condition     = join(",", output.worker_subnet_ids) == "${aws_subnet.private[0].id},${aws_subnet.worker["us-east-1b"].id}"
    error_message = "the autoscaler launches only in the others"
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.autoscaler[0].policy, "subnet/${aws_subnet.worker["us-east-1c"].id}")
    error_message = "its policy covers the subnet until it is gone"
  }
}

run "instance_store_pool" {
  command = plan
  variables {
    worker_pools = [{ name = "nvme", machine_type = "m8id.8xlarge", ami = "ami-0aaaaaaaaaaaaaaaa",
    instance_store = true, boot_disk_gb = 200 }]
  }
  assert {
    condition     = length(aws_launch_template.worker_pool["nvme"].block_device_mappings) == 1
    error_message = "no EBS data disk with an instance store"
  }
}

run "two_pools_refused" {
  command = plan
  variables {
    worker_pools = [
      { name = "a", machine_type = "m8i.8xlarge", ami = "", instance_store = false, data_disk_gb = 500, boot_disk_gb = 200 },
      { name = "b", machine_type = "m8i.8xlarge", ami = "", instance_store = false, data_disk_gb = 500, boot_disk_gb = 200 },
    ]
  }
  expect_failures = [var.worker_pools]
}
