variable "project" { type = string }
variable "region" { type = string }
variable "zone" { type = string }
variable "cluster_name" { type = string }
variable "vpc_cidr" { type = string }
variable "boot_image" { type = string }

variable "deploy_ssh_pubkey" { type = string }

variable "nodes" {
  type = list(object({
    name         = string
    primary_role = string
    roles        = list(string)
    internal_ip  = string
    machine_type = optional(string)
    public_ip    = bool
    nested_virt  = bool
    data_disk_gb = optional(number)
    boot_disk_gb = number
    # [[nodes]] min_cpu_platform, e.g. "Intel Ice Lake" (null: any).
    min_cpu_platform = optional(string)
  }))
}

# [[worker_pools]] in cluster.toml: autoscaling.tf.
variable "worker_pools_on" {
  type    = bool
  default = false
}

# [gcp] autoscaler_key_file's service account ("serviceAccount:<email>"), or
# "": terraform makes the autoscaler's account and attaches it to the controls.
variable "autoscaler_member" {
  type    = string
  default = ""
}

# [gcp] storage_key_file's service account ("serviceAccount:<email>"), or "":
# the static workers run as the storage engine's account (attached).
variable "storage_key_member" {
  type    = string
  default = ""
}

# [gcp] state_bucket: the pool's workers read their release payload there.
variable "state_bucket" {
  type    = string
  default = ""
}

variable "mtu" {
  type    = number
  default = 8896
}

variable "machine_type_defaults" {
  type = map(string)
  default = {
    control    = "n2-standard-8"
    worker     = "n2-standard-32" # must support nested virtualization
    proxy      = "n2-standard-4"
    dns        = "n2-standard-4"
    console    = "n2-standard-4"
    metrics    = "n2-standard-8"
    monitoring = "n2-standard-4"
  }
}

# [storage_engine] declared in cluster.toml (and [gcp] auto_storage_bucket
# not false): storage_bucket.tf, and the worker instances get its service account.
variable "enable_storage_bucket" {
  type    = bool
  default = false
}

variable "enable_backups" {
  type    = bool
  default = true
}

variable "iap_range" {
  type    = string
  default = "35.235.240.0/20"
}

# The installer's effective [templates].sizes (configured or default) —
# checked against the real worker types in machine_sizes.tf.
variable "machine_sizes" {
  type = list(object({
    vcpu      = number
    memory_gb = number
  }))
  default = []
}

# [windows] in cluster.toml: the proxies take each Windows machine's RDP port
# (TCP 61000-65000).
variable "windows_rdp" {
  type    = bool
  default = false
}
