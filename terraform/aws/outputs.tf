output "backups" {
  sensitive = true
  value = var.enable_backups ? {
    endpoint   = "https://s3.${var.region}.${data.aws_partition.current.dns_suffix}"
    bucket     = aws_s3_bucket.backups[0].bucket
    region     = var.region
    access_key = aws_iam_access_key.backups[0].id
    secret_key = aws_iam_access_key.backups[0].secret
  } : null
}

output "snapshot_archive" {
  sensitive = true
  value = var.enable_snapshot_archive ? {
    endpoint   = "https://s3.${var.region}.${data.aws_partition.current.dns_suffix}"
    bucket     = aws_s3_bucket.snapshot_archive[0].bucket
    region     = var.region
    access_key = aws_iam_access_key.snapshot_archive[0].id
    secret_key = aws_iam_access_key.snapshot_archive[0].secret
  } : null
}

# The storage engine's store, for the workers' bucket.toml (render.py). No
# endpoint: boxd's S3 client takes the region's own, as it did on the AWS
# end-to-end cluster. No conditional_put: boxd's default (probe) makes the
# bucket's open write, which is how apply tells a bad key.
output "storage_bucket" {
  sensitive = true
  value = var.enable_storage_bucket ? merge({
    kind       = "s3"
    bucket     = local.storage_bucket_name
    region     = var.region
    access_key = aws_iam_access_key.storage[0].id
    secret_key = aws_iam_access_key.storage[0].secret
  }, local.storage_express ? { s3_express = true } : {}) : null
}

output "nodes" {
  value = {
    for name, n in aws_instance.node : name => {
      internal_ip    = n.private_ip
      external_ip    = try(aws_eip.public[name].public_ip, null)
      instance_id    = n.id
      data_volume_id = try(aws_ebs_volume.data[name].id, null)
    }
  }
}

# [[worker_pools]]: the subnets the autoscaler launches into (the private one
# first) and each pool's launch template, for autoscaler.toml and the spec's
# launch_template_version.
output "worker_subnet_ids" {
  value = local.worker_subnet_ids
}

output "worker_pools" {
  value = {
    for name, lt in aws_launch_template.worker_pool : name => {
      launch_template_id      = lt.id
      launch_template_version = lt.latest_version
      image                   = lt.image_id
    }
  }
}

# What a worker image build launches with (ami.py).
output "worker_image_build" {
  value = local.pools_on ? {
    subnet_id         = local.private_subnet_id
    security_group_id = aws_security_group.internal.id
    instance_profile  = aws_iam_instance_profile.worker_pool[0].name
    key_name          = aws_key_pair.deploy.key_name
  } : null
}
