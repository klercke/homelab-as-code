resource "proxmox_virtual_environment_vm" "substrate" {
  for_each = local.substrate

  name        = each.key
  description = "Managed by hlac in https://gitlab.com/klercke/homelab-as-code."
  node_name   = each.value.node
  vm_id       = module.registry.host_vmid[each.key]
  pool_id     = proxmox_virtual_environment_pool.crit[tostring(each.value.crit)].pool_id
  tags = sort([
    "hlac",
    "layer-${each.value.layer}",
    "fns-${module.registry.vlans[each.value.vlan].fns}",
    "role-${each.value.role}",
    "crit-${each.value.crit}",
  ])

  machine       = "q35"
  scsi_hardware = "virtio-scsi-single"

  agent {
    enabled = true # Must be enabled AFTER ansible base role is applied
  }

  cpu {
    cores = each.value.cores
    # Let GPU hosts use the full host CPU, since they can't migrate anyway.
    # Otherwise, use the maximum supported version across all hosts.
    type = try(each.value.gpu, null) != null ? "host" : "x86-64-v2-AES"
  }

  memory {
    dedicated = each.value.memory
    # Balloon floor. Equal to dedicated keeps the balloon device but never reclaims.
    # GPU hosts can't have memory ballooning.
    floating = try(each.value.gpu, null) != null ? 0 : try(each.value.memory_min, each.value.memory)
  }

  # Prevent memory ballooning changes from rebooting VMs so that the reboots
  # can be manually ordered.
  reboot_after_update = false

  disk {
    datastore_id = var.datastore_id
    import_from  = proxmox_download_file.rocky9[each.value.node].id
    interface    = "scsi0"
    size         = each.value.disk
    discard      = "on"
    ssd          = true
    iothread     = true
  }

  dynamic "disk" {
    for_each = try([each.value.data_disk], [])
    content {
      datastore_id = var.datastore_id
      interface    = "scsi1"
      size         = disk.value
      discard      = "on"
      ssd          = true
    }
  }

  dynamic "disk" {
    for_each = try([each.value.backup_disk], [])
    content {
      datastore_id = var.datastore_id
      interface    = "scsi2"
      size         = disk.value
      discard      = "on"
      ssd          = true
      backup       = false
    }
  }

  # A passed-through GPU, by its resource mapping in pci.tf.
  dynamic "hostpci" {
    for_each = try(each.value.gpu, null) != null ? [each.value.gpu] : []
    content {
      device  = "hostpci0"
      mapping = proxmox_hardware_mapping_pci.this[hostpci.value].name
      pcie    = true
    }
  }

  network_device {
    bridge      = "vmbr0"
    vlan_id     = module.registry.vlan_id[each.value.vlan]
    mac_address = module.registry.macs[each.key]
  }

  initialization {
    datastore_id = var.datastore_id
    interface    = "ide2"

    ip_config {
      ipv4 {
        address = module.registry.host_cidr_v4[each.key]
        gateway = module.registry.vlan_gateway_v4[each.value.vlan]
      }
    }

    dns {
      servers = [var.bootstrap_resolver]
    }

    user_account {
      username = "ansible"
      keys     = local.authorized_keys
    }
  }

  operating_system {
    type = "l26"
  }

  lifecycle {
    # Power state is managed by hand (stopping guests is how RAM gets freed),
    # so an apply never boots a VM that was shut down on purpose.
    ignore_changes = [node_name, started, initialization[0].datastore_id]

    precondition {
      condition = (
        module.registry.host_vmid[each.key] >= 100 &&
        module.registry.host_vmid[each.key] <= 999999999
      )
      error_message = "Derived VMID for ${each.key} is outside Proxmox's valid range."
    }
  }
}
