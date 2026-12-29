# [[worker_pools]]: workers boxd launches and deletes itself. boxd's autoscaler
# runs next to each control and, while that control leads, calls Compute
# Engine (crates/boxd-autoscaler, provider/gcp.rs): instances.insert from the
# pool's regional instance template into one of [gcp] worker_zones, and
# instances.delete, only of instances named boxd-<cluster>-*. A new instance
# boots the cluster's worker image as the storage engine's service account,
# reads its spec from Secret Manager and the release from the state bucket,
# and enrolls with the controls. The template and the image are the
# installer's (gcp_pool.py, gce_image.py), named by what is in them and kept
# until the cluster's spec names others; terraform makes only the accounts and
# what they may do. Nothing here exists without a pool.

locals {
  pools_on          = var.worker_pools_on
  attach_autoscaler = local.pools_on && var.autoscaler_member == ""
  autoscaler_member = local.attach_autoscaler ? "serviceAccount:${google_service_account.autoscaler[0].email}" : var.autoscaler_member
  # The names the autoscaler may make and delete: its instances (and their
  # disks, named after them), the cluster's worker images and pool templates,
  # and the cluster's subnet.
  instance_prefix = "boxd-${var.cluster_name}-"
  autoscaler_condition = join(" || ", [
    "resource.name.extract(\"/instances/{n}\").startsWith(\"${local.instance_prefix}\")",
    "resource.name.extract(\"/disks/{n}\").startsWith(\"${local.instance_prefix}\")",
    "resource.name.extract(\"/images/{n}\").startsWith(\"${var.cluster_name}-worker-\")",
    "resource.name.extract(\"/instanceTemplates/{n}\").startsWith(\"${var.cluster_name}-\")",
    "resource.name.endsWith(\"/subnetworks/${google_compute_subnetwork.subnet.name}\")",
  ])
}

resource "google_project_service" "pools" {
  for_each           = local.pools_on ? toset(["secretmanager.googleapis.com"]) : toset([])
  service            = each.value
  disable_on_destroy = false
}

# ---- the autoscaler, on the controls --------------------------------------------------

resource "google_service_account" "autoscaler" {
  count        = local.attach_autoscaler ? 1 : 0
  account_id   = "${var.cluster_name}-scaler"
  display_name = "boxd autoscaler (worker pools)"
  depends_on   = [google_project_service.services]
}

# Listing and reading instances, templates, images and zone operations: not
# limited by name (a list isn't a named resource).
resource "google_project_iam_member" "autoscaler_view" {
  count   = local.pools_on ? 1 : 0
  project = var.project
  role    = "roles/compute.viewer"
  member  = local.autoscaler_member
}

# Making and deleting instances, only of the cluster's names.
resource "google_project_iam_member" "autoscaler_instances" {
  count   = local.pools_on ? 1 : 0
  project = var.project
  role    = "roles/compute.instanceAdmin.v1"
  member  = local.autoscaler_member
  condition {
    title       = "boxd-${var.cluster_name}-pool"
    description = "Only the cluster's pool instances, their disks, images, templates and subnet"
    expression  = local.autoscaler_condition
  }
}

# The pool's workers run as the storage engine's account; launching one needs
# actAs on that account alone.
resource "google_service_account_iam_member" "autoscaler_act_as" {
  count              = local.pools_on ? 1 : 0
  service_account_id = google_service_account.storage[0].name
  role               = "roles/iam.serviceAccountUser"
  member             = local.autoscaler_member
}

# ---- the pool's workers ---------------------------------------------------------------

# Their spec: the secrets boxd-<cluster>-spec-* only (of this project: the
# binding is the project's).
resource "google_project_iam_member" "pool_specs" {
  count   = local.pools_on ? 1 : 0
  project = var.project
  role    = "roles/secretmanager.secretAccessor"
  member  = "serviceAccount:${google_service_account.storage[0].email}"
  condition {
    title      = "boxd-${var.cluster_name}-specs"
    expression = "resource.name.extract(\"/secrets/{s}\").startsWith(\"boxd-${var.cluster_name}-spec-\")"
  }
}

# Their release payload: <cluster>/releases/ in the state bucket only (a
# condition needs the bucket's uniform bucket-level access).
resource "google_storage_bucket_iam_member" "pool_releases" {
  count  = local.pools_on ? 1 : 0
  bucket = var.state_bucket
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.storage[0].email}"
  condition {
    title      = "boxd-${var.cluster_name}-releases"
    expression = "resource.name.startsWith(\"projects/_/buckets/${var.state_bucket}/objects/${var.cluster_name}/releases/\")"
  }
}

# What the installer makes the template and the image builder from.
output "worker_pool_gcp" {
  value = local.pools_on ? {
    subnet          = google_compute_subnetwork.subnet.self_link
    service_account = google_service_account.storage[0].email
  } : null
}
