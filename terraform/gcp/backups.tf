resource "google_storage_bucket" "backups" {
  count = var.enable_backups ? 1 : 0
  # After the cluster, as GKE's and the storage bucket are, so two clusters fit in one project.
  # A cluster made before this has "<project>-backups" and keeps it: a bucket's name can't
  # change, and the replacement terraform would plan instead fails (force_destroy = false).
  name     = "${var.project}-${var.cluster_name}-backups"
  location = var.region
  project  = var.project

  uniform_bucket_level_access = true
  force_destroy               = false

  lifecycle {
    ignore_changes = [name]
  }

  depends_on = [google_project_service.services]
}

resource "google_service_account" "backups" {
  count        = var.enable_backups ? 1 : 0
  account_id   = "${var.cluster_name}-backups"
  display_name = "boxd backups writer (S3-interop HMAC)"
  depends_on   = [google_project_service.services]
}

resource "google_storage_bucket_iam_member" "backups_writer" {
  count  = var.enable_backups ? 1 : 0
  bucket = google_storage_bucket.backups[0].name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.backups[0].email}"
}

resource "google_storage_hmac_key" "backups" {
  count                 = var.enable_backups ? 1 : 0
  service_account_email = google_service_account.backups[0].email
}
