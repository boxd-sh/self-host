locals {
  nodes_by_name = { for n in var.nodes : n.name => n }
  public_nodes  = { for n in var.nodes : n.name => n if n.public_ip }
  disk_nodes = {
    for n in var.nodes : n.name => n.data_disk_gb
    if n.data_disk_gb != null
  }
  machine_types = {
    for n in var.nodes : n.name => coalesce(n.machine_type, var.machine_type_defaults[n.primary_role])
  }
  # The account each node runs as: a worker the storage engine's (its bucket),
  # unless [gcp] storage_key_file gives the workers a key; a control the
  # autoscaler's when terraform makes one (autoscaling.tf); null: none. Pool
  # workers run as the storage account by their template (autoscaling.tf).
  attach_storage = var.enable_storage_bucket && var.storage_key_member == ""
  node_service_accounts = {
    for n in var.nodes : n.name => (
      local.attach_storage && contains(n.roles, "worker") ? google_service_account.storage[0].email :
      local.attach_autoscaler && contains(n.roles, "control") ? google_service_account.autoscaler[0].email :
      null
    )
  }
}

resource "google_project_service" "services" {
  for_each = toset([
    "compute.googleapis.com",
    "iam.googleapis.com",      # backups and storage service accounts
    "iap.googleapis.com",      # ssh tunneling (the only ssh path)
    "publicca.googleapis.com", # ACME EAB minting for Google Trust Services
    "storage.googleapis.com"   # backups bucket + HMAC key
  ])
  service            = each.value
  disable_on_destroy = false
}

resource "google_compute_network" "vpc" {
  name                    = "${var.cluster_name}-vpc"
  auto_create_subnetworks = false
  mtu                     = var.mtu
  depends_on              = [google_project_service.services]
}

resource "google_compute_subnetwork" "subnet" {
  name          = "${var.cluster_name}-subnet"
  network       = google_compute_network.vpc.id
  ip_cidr_range = var.vpc_cidr
  region        = var.region
}

resource "google_compute_firewall" "internal" {
  name          = "${var.cluster_name}-internal"
  network       = google_compute_network.vpc.id
  source_ranges = [var.vpc_cidr]
  allow { protocol = "tcp" }
  allow { protocol = "udp" }
  allow { protocol = "icmp" }
}

resource "google_compute_router" "router" {
  name    = "${var.cluster_name}-router"
  network = google_compute_network.vpc.id
  region  = var.region
}

resource "google_compute_router_nat" "nat" {
  name                               = "${var.cluster_name}-nat"
  router                             = google_compute_router.router.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"

  # Workers egress for every microVM they host, often to one address (an LLM API's
  # :443), so the default 64 static ports per VM run out (OUT_OF_RESOURCES drops).
  # Dynamic allocation grows a VM's share on demand; it needs endpoint-independent
  # mapping off. Errors-only logging records drops without the cost of every flow.
  enable_dynamic_port_allocation      = true
  enable_endpoint_independent_mapping = false
  min_ports_per_vm                    = 256
  max_ports_per_vm                    = 8192
  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

resource "google_compute_firewall" "iap_ssh" {
  name          = "${var.cluster_name}-iap-ssh"
  network       = google_compute_network.vpc.id
  source_ranges = [var.iap_range]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

resource "google_compute_firewall" "proxy_public" {
  name          = "${var.cluster_name}-proxy-public"
  network       = google_compute_network.vpc.id
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["proxy"]
  allow {
    protocol = "tcp"
    # With [windows], each Windows machine's RDP port too (the proxy redirects the
    # band to its own RDP listener, which stays closed from outside).
    ports = concat(["80", "443", "9443", "10000-30000", "40000-60000"],
    var.windows_rdp ? ["61000-65000"] : [])
  }
}

resource "google_compute_firewall" "dns_public" {
  name          = "${var.cluster_name}-dns-public"
  network       = google_compute_network.vpc.id
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["dns"]
  allow {
    protocol = "tcp"
    ports    = ["53"]
  }
  allow {
    protocol = "udp"
    ports    = ["53"]
  }
}

resource "google_compute_address" "public" {
  for_each   = local.public_nodes
  name       = "${var.cluster_name}-${each.key}"
  region     = var.region
  depends_on = [google_project_service.services]
}

resource "google_compute_disk" "data" {
  for_each   = local.disk_nodes
  name       = "${var.cluster_name}-${each.key}-data"
  type       = "pd-ssd"
  size       = each.value
  zone       = var.zone
  depends_on = [google_project_service.services]
}

resource "google_compute_instance" "node" {
  for_each = local.nodes_by_name

  name             = each.key
  machine_type     = local.machine_types[each.key]
  zone             = var.zone
  tags             = each.value.roles
  min_cpu_platform = each.value.min_cpu_platform

  boot_disk {
    initialize_params {
      image = var.boot_image
      size  = each.value.boot_disk_gb
      type  = "pd-ssd"
    }
  }

  dynamic "attached_disk" {
    for_each = contains(keys(local.disk_nodes), each.key) ? [1] : []
    content {
      source      = google_compute_disk.data[each.key].id
      device_name = "boxd-data"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.subnet.id
    network_ip = each.value.internal_ip
    dynamic "access_config" {
      for_each = each.value.public_ip ? [1] : []
      content {
        nat_ip = google_compute_address.public[each.key].address
      }
    }
  }

  dynamic "advanced_machine_features" {
    for_each = each.value.nested_virt ? [1] : []
    content {
      enable_nested_virtualization = true
    }
  }

  can_ip_forward = true

  # The storage engine's account on workers: their bucket.toml names no key,
  # so boxd reaches the bucket through the metadata server as this account
  # (guests can't: the worker drops their traffic to 169.254.169.254); with
  # [gcp] storage_key_file, none (the key is in their bucket.toml). With
  # [[worker_pools]] and no [gcp] autoscaler_key_file, the autoscaler's on the
  # controls. Attaching one stops a running instance once
  # (allow_stopping_for_update).
  dynamic "service_account" {
    for_each = local.node_service_accounts[each.key] == null ? [] : [1]
    content {
      email  = local.node_service_accounts[each.key]
      scopes = ["cloud-platform"]
    }
  }

  metadata = {
    ssh-keys       = "ubuntu:${var.deploy_ssh_pubkey}"
    enable-oslogin = "FALSE"
  }

  allow_stopping_for_update = true

  # On a first apply the machine-type lookup waits for the Compute API, so
  # it runs at apply time; this keeps its vCPU check ahead of the instances.
  depends_on = [data.google_compute_machine_types.worker]

  lifecycle {
    ignore_changes = [
      metadata["ssh-keys"],
      boot_disk[0].initialize_params[0].image,
    ]
  }
}

