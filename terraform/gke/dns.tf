# ingress = "internal" with cloud_dns_forwarding: a Cloud DNS private
# forwarding zone for the cluster's zone, visible to the VPC, that forwards to
# each edge's internal load balancer (where boxd-dns answers). Queries go out
# from 35.199.192.0/19 over the VPC (forwarding_path = "private"), which the
# edge_cloud_dns firewall rule lets in. The zone serves only the VPCs it is
# bound to: clients on a VPN or an interconnect still need their own resolvers
# to forward the zone (to the VPC's Cloud DNS inbound policy, or to the edges).

locals {
  dns_project = var.cloud_dns_project != "" ? var.cloud_dns_project : local.network_project
}

resource "google_dns_managed_zone" "boxd_forwarding" {
  count       = var.cloud_dns_forwarding ? 1 : 0
  project     = local.dns_project
  name        = "${var.cluster_name}-boxd"
  dns_name    = "${var.zone}."
  description = "boxd ${var.cluster_name}: forwards ${var.zone} to the cluster's nameservers"
  visibility  = "private"

  private_visibility_config {
    networks {
      network_url = local.network_link
    }
  }

  forwarding_config {
    dynamic "target_name_servers" {
      for_each = google_compute_address.edge
      content {
        ipv4_address    = target_name_servers.value.address
        forwarding_path = "private"
      }
    }
  }

  lifecycle {
    precondition {
      condition     = local.internal && var.zone != ""
      error_message = "cloud_dns_forwarding needs ingress = \"internal\" and the zone."
    }
  }
  depends_on = [google_project_service.services]
}
