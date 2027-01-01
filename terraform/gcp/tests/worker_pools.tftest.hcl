# terraform -chdir=terraform/gcp init -backend=false && terraform -chdir=terraform/gcp test
# worker_pools_on: the autoscaler's account (attached to the controls, or the
# operator's key file's), its grants limited to the cluster's names, and the
# pool workers' reads of their spec and release. Mocked.

mock_provider "google" {
  override_data {
    target = data.google_compute_machine_types.worker
    values = { machine_types = [{ name = "n2-standard-16", guest_cpus = 16, memory_mb = 65536 }] }
  }
  override_resource {
    target          = google_service_account.storage
    override_during = plan
    values          = { email = "tftest-storage@tftest.iam.gserviceaccount.com", name = "projects/tftest/serviceAccounts/tftest-storage@tftest.iam.gserviceaccount.com" }
  }
  override_resource {
    target          = google_service_account.autoscaler
    override_during = plan
    values          = { email = "tftest-scaler@tftest.iam.gserviceaccount.com" }
  }
}
mock_provider "google-beta" {}

variables {
  project               = "tftest"
  region                = "us-east1"
  zone                  = "us-east1-b"
  cluster_name          = "tftest"
  vpc_cidr              = "10.60.0.0/16"
  boot_image            = "projects/ubuntu-os-cloud/global/images/ubuntu-2404"
  deploy_ssh_pubkey     = "ssh-ed25519 AAAA"
  enable_backups        = false
  enable_storage_bucket = true
  state_bucket          = "tftest-state"
  nodes = [
    { name = "control-0", primary_role = "control", roles = ["control", "proxy"],
    internal_ip = "10.60.0.10", public_ip = true, nested_virt = false, boot_disk_gb = 50 },
    { name = "worker-0", primary_role = "worker", roles = ["worker"], machine_type = "n2-standard-16",
    internal_ip = "10.60.0.20", public_ip = false, nested_virt = true, data_disk_gb = 500, boot_disk_gb = 200, min_cpu_platform = "Intel Ice Lake" },
  ]
}

run "off_without_a_pool" {
  command = plan
  assert {
    condition     = length(google_service_account.autoscaler) == 0 && length(google_project_iam_member.autoscaler_instances) == 0
    error_message = "no pool, no autoscaler account or grants"
  }
  assert {
    condition     = length(google_compute_instance.node["control-0"].service_account) == 0
    error_message = "without a pool the control keeps no service account"
  }
  assert {
    condition     = google_compute_instance.node["worker-0"].min_cpu_platform == "Intel Ice Lake"
    error_message = "a node's min_cpu_platform reaches its instance"
  }
}

run "pool_with_an_attached_account" {
  command = plan
  variables {
    worker_pools_on = true
  }
  assert {
    condition     = google_service_account.autoscaler[0].account_id == "tftest-scaler"
    error_message = "the autoscaler's account is <cluster>-scaler"
  }
  assert {
    condition     = one(google_compute_instance.node["control-0"].service_account).email == "tftest-scaler@tftest.iam.gserviceaccount.com"
    error_message = "the control runs as the autoscaler's account"
  }
  assert {
    condition     = one(google_compute_instance.node["worker-0"].service_account).email == "tftest-storage@tftest.iam.gserviceaccount.com"
    error_message = "a static worker keeps the storage account"
  }
  assert {
    condition     = length(google_storage_bucket_iam_member.storage_key) == 0
    error_message = "no storage key, no grant for one"
  }
  assert {
    condition     = strcontains(google_project_iam_member.autoscaler_instances[0].condition[0].expression, "startsWith(\"boxd-tftest-\")")
    error_message = "instance admin only on the cluster's instance names"
  }
  assert {
    condition     = google_project_iam_member.pool_specs[0].condition[0].expression == "resource.name.extract(\"/secrets/{s}\").startsWith(\"boxd-tftest-spec-\")"
    error_message = "the workers read only the cluster's specs"
  }
  assert {
    condition     = google_storage_bucket_iam_member.pool_releases[0].bucket == "tftest-state" && strcontains(google_storage_bucket_iam_member.pool_releases[0].condition[0].expression, "/objects/tftest/releases/")
    error_message = "the workers read only the cluster's releases in the state bucket"
  }
  assert {
    condition     = output.worker_pool_gcp.service_account == "tftest-storage@tftest.iam.gserviceaccount.com"
    error_message = "the template's account is the storage account"
  }
}

run "pool_with_a_key_file" {
  command = plan
  variables {
    worker_pools_on   = true
    autoscaler_member = "serviceAccount:theirs@tftest.iam.gserviceaccount.com"
  }
  assert {
    condition     = length(google_service_account.autoscaler) == 0
    error_message = "with a key file terraform makes no account"
  }
  assert {
    condition     = length(google_compute_instance.node["control-0"].service_account) == 0
    error_message = "with a key file the control is not changed (attaching an account stops it)"
  }
  assert {
    condition     = google_project_iam_member.autoscaler_instances[0].member == "serviceAccount:theirs@tftest.iam.gserviceaccount.com"
    error_message = "the grants go to the key's account"
  }
}

run "static_workers_with_a_storage_key" {
  command = plan
  variables {
    worker_pools_on    = true
    storage_key_member = "serviceAccount:theirs-storage@tftest.iam.gserviceaccount.com"
  }
  assert {
    condition     = length(google_compute_instance.node["worker-0"].service_account) == 0
    error_message = "with a storage key the static worker gets no account (attaching stops it)"
  }
  assert {
    condition     = google_storage_bucket_iam_member.storage_key[0].member == "serviceAccount:theirs-storage@tftest.iam.gserviceaccount.com" && google_storage_bucket_iam_member.storage_key[0].role == "roles/storage.objectAdmin"
    error_message = "the key's account gets the storage bucket"
  }
  assert {
    condition     = output.worker_pool_gcp.service_account == "tftest-storage@tftest.iam.gserviceaccount.com"
    error_message = "pool workers still run as the storage account"
  }
  assert {
    condition     = one(google_compute_instance.node["control-0"].service_account).email == "tftest-scaler@tftest.iam.gserviceaccount.com"
    error_message = "the control's account is unchanged"
  }
}
