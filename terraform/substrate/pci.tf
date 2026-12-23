# PCI devices that guests can take, from pci_devices in devices.yaml.
# An API token can't pass a raw PCI address through, so each device becomes a
# cluster resource mapping that a VM's hostpci refers to by name.
locals {
  pci_devices = merge({}, [
    for node, d in module.registry.devices : {
      for name, p in try(d.pci_devices, {}) : name => merge(p, { node = node })
    }
  ]...)
}

resource "proxmox_hardware_mapping_pci" "this" {
  for_each = local.pci_devices

  name    = each.key
  comment = "Managed by hlac."

  map = [{
    id           = each.value.id
    node         = each.value.node
    path         = each.value.path
    iommu_group  = each.value.iommu_group
    subsystem_id = each.value.subsystem_id
  }]
}
