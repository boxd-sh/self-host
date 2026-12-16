# terraform -chdir=terraform/gke init -backend=false && terraform -chdir=terraform/gke test
# The GKE target's cloud side, applied against mocked providers: the cluster
# and network only with create_cluster, boxd's pools and edges in both modes.

mock_provider "google" {
  override_data {
    target = data.google_compute_machine_types.worker
    values = { machine_types = [{ name = "n2-standard-16", guest_cpus = 16, memory_mb = 65536 }] }
  }
  override_data {
    target = data.google_project.this
    values = { number = "123456789" }
  }
  override_data {
    target = data.google_container_cluster.existing
    values = {
      subnetwork      = "projects/tftest/regions/europe-west4/subnetworks/platform-nodes"
      release_channel = [{ channel = "REGULAR" }]
      ip_allocation_policy = [{
        cluster_ipv4_cidr_block  = "172.30.0.0/16"
        services_ipv4_cidr_block = "172.31.0.0/20"
      }]
    }
  }
  override_data {
    target = data.google_compute_subnetwork.existing
    values = {
      ip_cidr_range = "10.80.0.0/20"
      network       = "https://www.googleapis.com/compute/v1/projects/tftest/global/networks/platform"
      self_link     = "https://www.googleapis.com/compute/v1/projects/tftest/regions/europe-west4/subnetworks/platform-nodes"
    }
  }
  override_resource {
    target = google_container_node_pool.edge
    values = { instance_group_urls = ["https://www.googleapis.com/compute/v1/projects/tftest/zones/europe-west4-a/instanceGroupManagers/gke-edge-grp"] }
  }
  override_resource {
    target = google_service_account.node
    values = { email = "tftest-node@tftest.iam.gserviceaccount.com" }
  }
  override_resource {
    target = google_service_account.worker
    values = { email = "tftest-worker@tftest.iam.gserviceaccount.com" }
  }
}
mock_provider "google-beta" {}

variables {
  project               = "tftest"
  region                = "europe-west4"
  cluster_name          = "tftest"
  create_cluster        = true
  zones                 = ["europe-west4-a"]
  vpc_cidr              = "10.60.0.0/20"
  admin_cidrs           = ["203.0.113.4/32"]
  system_machine_type   = "e2-standard-4"
  system_nodes_per_zone = 3
  system_tainted        = false
  edge_machine_type     = "n2-standard-4"
  edge_count            = 2
  worker_machine_type   = "n2-standard-16"
  worker_nodes          = 2
  worker_local_ssd      = 4
  worker_secure_boot    = false
  ingress               = "public"
  edge_tcp_ports        = ["53", "80", "443", "9443", "10000-30000", "40000-60000"]
  edge_source_ranges    = ["0.0.0.0/0"]
  observability         = true
  dashboard_json        = "{\"displayName\": \"boxd\"}"
  enable_backups        = true
  kms_suffix            = "abc123"
  hold_start            = "2026-11-10T00:00:00Z"
  machine_sizes         = [{ vcpu = 2, memory_gb = 8 }]
  zone                  = "boxd.example.com"
}

run "create" {
  command = apply
  assert {
    condition     = length(google_container_cluster.boxd) == 1 && length(google_compute_network.vpc) == 1
    error_message = "create_cluster makes the cluster and its network"
  }
  assert {
    condition     = google_container_cluster.boxd[0].datapath_provider == "LEGACY_DATAPATH"
    error_message = "the legacy dataplane, not Dataplane V2"
  }
  assert {
    condition     = google_container_cluster.boxd[0].database_encryption[0].state == "ENCRYPTED"
    error_message = "Secrets encrypted with the KMS key"
  }
  assert {
    condition     = google_compute_network.vpc[0].mtu == 8896
    error_message = "VPC MTU 8896, so guests keep 1500 under Geneve"
  }
  assert {
    condition     = google_container_node_pool.worker.node_count == 2 && google_container_node_pool.worker.management[0].auto_repair == false
    error_message = "workers: the size given, never auto-repaired"
  }
  assert {
    condition     = google_container_node_pool.worker.node_config[0].advanced_machine_features[0].enable_nested_virtualization
    error_message = "nested virtualization on workers"
  }
  assert {
    condition     = google_container_node_pool.worker.node_config[0].local_nvme_ssd_block_config[0].local_ssd_count == 4
    error_message = "local NVMe SSDs as raw block"
  }
  assert {
    condition     = google_container_node_pool.worker.node_config[0].shielded_instance_config[0].enable_secure_boot == false
    error_message = "boxd's host kernel: Secure Boot off"
  }
  assert {
    condition     = length(google_container_node_pool.edge) == 2 && length(google_compute_forwarding_rule.edge) == 2
    error_message = "one pool and one load balancer per edge"
  }
  assert {
    condition     = google_compute_forwarding_rule.edge["0"].ip_protocol == "L3_DEFAULT" && google_compute_forwarding_rule.edge["0"].load_balancing_scheme == "EXTERNAL"
    error_message = "public edges: external passthrough, every protocol"
  }
  assert {
    condition     = length(google_container_node_pool.system.node_config[0].taint) == 0
    error_message = "the system pool of a cluster boxd made is not tainted (GKE's own pods run there)"
  }
  assert {
    condition     = length(google_monitoring_dashboard.boxd) == 1
    error_message = "observability makes the dashboard"
  }
  assert {
    condition     = length(google_storage_bucket.storage) == 0 && length(google_storage_bucket.backups) == 1
    error_message = "backups bucket by default, storage bucket only with the engine"
  }
}

run "existing" {
  command = apply
  variables {
    create_cluster            = false
    existing_cluster_name     = "platform"
    existing_cluster_location = "europe-west4"
    existing_vpc_mtu          = 1460
    vpc_cidr                  = ""
    admin_cidrs               = []
    system_nodes_per_zone     = 1
    system_tainted            = true
    kms_suffix                = ""
    hold_start                = ""
  }
  assert {
    condition     = length(google_container_cluster.boxd) == 0 && length(google_compute_network.vpc) == 0 && length(google_kms_key_ring.secrets) == 0
    error_message = "an existing cluster: no cluster, network or key made"
  }
  assert {
    condition     = google_container_node_pool.worker.cluster == "platform" && google_container_node_pool.worker.location == "europe-west4"
    error_message = "boxd's pools go in the existing cluster"
  }
  assert {
    condition     = output.gke.node_cidr == "10.80.0.0/20" && output.gke.pods_cidr == "172.30.0.0/16" && output.gke.vpc_mtu == 1460
    error_message = "the ranges and MTU come from the existing cluster"
  }
  assert {
    condition     = google_container_node_pool.system.node_config[0].taint[0].key == "boxd.sh/pool"
    error_message = "in your cluster every boxd pool is tainted"
  }
  assert {
    condition     = one(google_compute_firewall.pods_to_hosts[0].source_ranges) == "172.30.0.0/16"
    error_message = "the pod range reaches the host-network roles"
  }
  assert {
    condition     = google_compute_firewall.pods_to_hosts[0].project == "tftest"
    error_message = "same-project cluster: firewalls go in the cluster's project"
  }
}

run "shared_vpc" {
  command = apply
  override_data {
    target = data.google_container_cluster.existing
    values = {
      subnetwork      = "projects/host-proj/regions/europe-west4/subnetworks/shared-nodes"
      release_channel = [{ channel = "REGULAR" }]
      ip_allocation_policy = [{
        cluster_ipv4_cidr_block  = "172.30.0.0/16"
        services_ipv4_cidr_block = "172.31.0.0/20"
      }]
    }
  }
  override_data {
    target = data.google_compute_subnetwork.existing
    values = {
      ip_cidr_range = "10.80.0.0/20"
      network       = "https://www.googleapis.com/compute/v1/projects/host-proj/global/networks/shared"
      self_link     = "https://www.googleapis.com/compute/v1/projects/host-proj/regions/europe-west4/subnetworks/shared-nodes"
    }
  }
  variables {
    create_cluster            = false
    existing_cluster_name     = "platform"
    existing_cluster_location = "europe-west4"
    existing_vpc_mtu          = 8896
    vpc_cidr                  = ""
    admin_cidrs               = []
    system_nodes_per_zone     = 1
    system_tainted            = true
    ingress                   = "internal"
    edge_source_ranges        = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    kms_suffix                = ""
    hold_start                = ""
  }
  assert {
    condition     = google_compute_firewall.edge_ingress[0].project == "host-proj" && google_compute_firewall.pods_to_hosts[0].project == "host-proj"
    error_message = "Shared VPC: firewall rules are created in the host project"
  }
  assert {
    condition     = google_compute_forwarding_rule.edge["0"].subnetwork == "https://www.googleapis.com/compute/v1/projects/host-proj/regions/europe-west4/subnetworks/shared-nodes"
    error_message = "Shared VPC internal LB attaches to the host project's subnet"
  }
  assert {
    condition     = google_compute_forwarding_rule.edge["0"].allow_global_access == true
    error_message = "internal passthrough LB allows global access across regions / NCC Mesh"
  }
  assert {
    condition     = google_compute_firewall.edge_cloud_dns[0].project == "host-proj" && one(google_compute_firewall.edge_cloud_dns[0].source_ranges) == "35.199.192.0/19"
    error_message = "Shared VPC internal: Cloud DNS forwarders reach the edges, rule in the host project"
  }
  assert {
    condition     = length(google_dns_managed_zone.boxd_forwarding) == 0
    error_message = "no forwarding zone unless cloud_dns_forwarding"
  }
}

run "shared_vpc_cloud_dns_forwarding" {
  command = apply
  override_data {
    target = data.google_container_cluster.existing
    values = {
      subnetwork      = "projects/host-proj/regions/europe-west4/subnetworks/shared-nodes"
      release_channel = [{ channel = "REGULAR" }]
      ip_allocation_policy = [{
        cluster_ipv4_cidr_block  = "172.30.0.0/16"
        services_ipv4_cidr_block = "172.31.0.0/20"
      }]
    }
  }
  override_data {
    target = data.google_compute_subnetwork.existing
    values = {
      ip_cidr_range = "10.80.0.0/20"
      network       = "https://www.googleapis.com/compute/v1/projects/host-proj/global/networks/shared"
      self_link     = "https://www.googleapis.com/compute/v1/projects/host-proj/regions/europe-west4/subnetworks/shared-nodes"
    }
  }
  variables {
    create_cluster            = false
    existing_cluster_name     = "platform"
    existing_cluster_location = "europe-west4"
    vpc_cidr                  = ""
    admin_cidrs               = []
    system_nodes_per_zone     = 1
    system_tainted            = true
    ingress                   = "internal"
    edge_source_ranges        = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    kms_suffix                = ""
    hold_start                = ""
    cloud_dns_forwarding      = true
  }
  assert {
    condition     = google_dns_managed_zone.boxd_forwarding[0].project == "host-proj" && google_dns_managed_zone.boxd_forwarding[0].dns_name == "boxd.example.com." && google_dns_managed_zone.boxd_forwarding[0].visibility == "private"
    error_message = "Shared VPC: the forwarding zone goes in the host project, for the zone"
  }
  assert {
    condition     = one(one(google_dns_managed_zone.boxd_forwarding[0].private_visibility_config).networks).network_url == "https://www.googleapis.com/compute/v1/projects/host-proj/global/networks/shared"
    error_message = "the forwarding zone is visible to the cluster's VPC"
  }
  assert {
    condition     = length(one(google_dns_managed_zone.boxd_forwarding[0].forwarding_config).target_name_servers) == 2 && alltrue([for t in one(google_dns_managed_zone.boxd_forwarding[0].forwarding_config).target_name_servers : t.forwarding_path == "private"]) && toset([for t in one(google_dns_managed_zone.boxd_forwarding[0].forwarding_config).target_name_servers : t.ipv4_address]) == toset([for a in google_compute_address.edge : a.address])
    error_message = "one private-path target per edge, at the edge's internal address"
  }
  assert {
    condition     = !contains(keys(google_project_service.services), "dns.googleapis.com")
    error_message = "the zone is in the host project: its API is not enabled from the service project"
  }
  assert {
    condition     = output.cloud_dns_zone.project == "host-proj" && output.cloud_dns_zone.dns_name == "boxd.example.com."
    error_message = "the zone is in the outputs, for the DNS setup apply prints"
  }
}

run "cloud_dns_forwarding_same_project_and_own_project" {
  command = apply
  variables {
    ingress              = "internal"
    edge_source_ranges   = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    cloud_dns_forwarding = true
  }
  assert {
    condition     = google_dns_managed_zone.boxd_forwarding[0].project == "tftest" && contains(keys(google_project_service.services), "dns.googleapis.com")
    error_message = "the zone in the cluster's own project enables the Cloud DNS API there"
  }
  assert {
    condition     = length(google_compute_firewall.edge_cloud_dns) == 1
    error_message = "internal + manage_firewalls: the Cloud DNS forwarders' rule"
  }
}

run "cloud_dns_project_and_no_managed_firewalls" {
  command = apply
  variables {
    ingress              = "internal"
    edge_source_ranges   = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    cloud_dns_forwarding = true
    cloud_dns_project    = "dns-proj"
    manage_firewalls     = false
  }
  assert {
    condition     = google_dns_managed_zone.boxd_forwarding[0].project == "dns-proj" && !contains(keys(google_project_service.services), "dns.googleapis.com")
    error_message = "cloud_dns_project: the zone goes there, and its API is the operator's"
  }
  assert {
    condition     = length(google_compute_firewall.edge_cloud_dns) == 0
    error_message = "manage_firewalls = false: no Cloud DNS rule either"
  }
}


run "public_has_no_cloud_dns_rule_or_zone" {
  command = apply
  assert {
    condition     = length(google_compute_firewall.edge_cloud_dns) == 0 && length(google_dns_managed_zone.boxd_forwarding) == 0
    error_message = "public ingress: no Cloud DNS forwarding rule or zone"
  }
  assert {
    condition     = !contains(keys(google_project_service.services), "dns.googleapis.com")
    error_message = "no forwarding zone: the Cloud DNS API is not enabled"
  }
  assert {
    condition     = output.cloud_dns_zone == null
    error_message = "no forwarding zone in the outputs"
  }
}

run "no_managed_firewalls_and_dns_endpoint" {
  command = apply
  variables {
    dns_endpoint     = true
    manage_firewalls = false
  }
  assert {
    condition     = length(google_compute_firewall.edge_ingress) == 0 && length(google_compute_firewall.edge_health_checks) == 0 && length(google_compute_firewall.between_pools) == 0 && length(google_compute_firewall.pods_to_hosts) == 0
    error_message = "manage_firewalls = false creates no VPC firewall rules"
  }
  assert {
    condition     = google_container_cluster.boxd[0].control_plane_endpoints_config[0].dns_endpoint_config[0].allow_external_traffic == true
    error_message = "dns_endpoint = true enables external traffic on GKE's IAM-gated DNS endpoint"
  }
}

run "internal_stock_kernel" {
  command = apply
  variables {
    ingress            = "internal"
    internal_ips       = ["10.60.0.250"]
    edge_source_ranges = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]
    worker_secure_boot = true
    worker_local_ssd   = 0
    observability      = false
    dashboard_json     = ""
  }
  assert {
    condition     = google_compute_forwarding_rule.edge["0"].load_balancing_scheme == "INTERNAL" && google_compute_address.edge["0"].address_type == "INTERNAL" && google_compute_forwarding_rule.edge["0"].allow_global_access == true
    error_message = "internal edges: internal passthrough load balancers with global access"
  }
  assert {
    condition     = google_compute_address.edge["0"].address == "10.60.0.250"
    error_message = "internal_ips pins an edge's address"
  }
  assert {
    condition     = google_container_node_pool.worker.node_config[0].shielded_instance_config[0].enable_secure_boot
    error_message = "the stock kernel keeps Secure Boot"
  }
  assert {
    condition     = length(google_container_node_pool.worker.node_config[0].local_nvme_ssd_block_config) == 0
    error_message = "local_ssd = 0: no local SSDs"
  }
  assert {
    condition     = length(google_monitoring_dashboard.boxd) == 0 && google_container_cluster.boxd[0].monitoring_config[0].managed_prometheus[0].enabled == false
    error_message = "observability off: no dashboard, no managed Prometheus"
  }
}
